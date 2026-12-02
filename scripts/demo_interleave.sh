#!/usr/bin/env bash
# 交错操作端到端演示：
#   A. 长试算进行中，普通页申请/释放立即完成（即使改的是搬页落点/获选区间）；
#      试算仍按开始时读到的台账返回；确认时逐页比对 -> 冲突整批退回；
#      释放侵入页后重算，再确认成功；无关页变动不影响确认。
#   B. 试算进行中重置台账 -> 在途试算发布被拒（409，提示重新发起），新台账无待确认计划。
#
# 用法：
#   ./scripts/demo_interleave.sh
#   BASE_URL=http://host:8000 ./scripts/demo_interleave.sh
set -euo pipefail

BASE_URL="${BASE_URL:-http://localhost:8000}"
j() { python3 -m json.tool; }
# 从 stdin 的 JSON 里取字段：jget <path.with.digits>，数字段按数组下标处理
jget() {
python3 -c '
import sys, json
d = json.load(sys.stdin)
for part in sys.argv[1].split("."):
    d = d[int(part)] if part.isdigit() else d[part]
if isinstance(d, (dict, list)):
    print(json.dumps(d, ensure_ascii=False))
else:
    print(d)
' "$1"
}

PAGES='{
  "pages": [
    {"pfn": 0,  "owner": "db",    "movable": false},
    {"pfn": 1,  "owner": "db",    "movable": false},
    {"pfn": 2,  "owner": "app-x", "movable": true},
    {"pfn": 3}, {"pfn": 4}, {"pfn": 5}, {"pfn": 6}, {"pfn": 7},
    {"pfn": 8,  "owner": "app-y", "movable": true},
    {"pfn": 9,  "owner": "app-y", "movable": true},
    {"pfn": 10}, {"pfn": 11},
    {"pfn": 12, "owner": "app-z", "movable": true},
    {"pfn": 13}, {"pfn": 14}, {"pfn": 15}
  ]
}'
PLAN_REQ='{
  "move_budget": 2,
  "requests": [
    {"vm_id": "vm-a", "size": 4},
    {"vm_id": "vm-b", "size": 2},
    {"vm_id": "vm-c", "size": 4},
    {"vm_id": "vm-d", "size": 2},
    {"vm_id": "vm-e", "size": 2}
  ]
}'

echo "== 0. 健康检查 =="
curl -fsS "$BASE_URL/health" | j

echo
echo "== 1. 录入 16 页混合台账 =="
curl -fsS -X POST "$BASE_URL/admin/pages" -H 'Content-Type: application/json' \
  -d "$PAGES" | j

echo
echo "== 2. 先做一次瞬时试算（dry run），预测正式试算的搬页落点 =="
PROBE=$(curl -fsS -X POST "$BASE_URL/plans" -H 'Content-Type: application/json' -d "$PLAN_REQ")
echo "$PROBE" | j
DEST=$(echo "$PROBE" | jget 'moves.0.destination')
echo ">> 规划器确定性选出的搬页落点：pfn=$DEST"

echo
echo "== 3. 发起 800ms 长试算（后台），试算期间普通任务抢占落点 pfn=$DEST =="
curl -sS -o /tmp/hugepage_slow_plan.json -w '长试算 HTTP %{http_code}\n' \
  -X POST "$BASE_URL/plans" -H 'Content-Type: application/json' \
  -d "$(echo "$PLAN_REQ" | python3 -c 'import sys,json; d=json.load(sys.stdin); d["compute_delay_ms"]=800; print(json.dumps(d))')" &
PLAN_PID=$!
sleep 0.25  # 确保长试算已进入锁外计算阶段

T0=$(python3 -c 'import time; print(time.monotonic())')
curl -fsS -X POST "$BASE_URL/pages/allocate" -H 'Content-Type: application/json' \
  -d "{\"owner\": \"intruder\", \"pfn\": $DEST}" | j
T1=$(python3 -c 'import time; print(time.monotonic())')
python3 -c "print(f'>> 普通申请耗时 {(float($T1)-float($T0))*1000:.0f}ms（未等 800ms 试算结束）')"

# 试算期间普通释放也立即成功（释放另一个无关空闲页，验证释放路径同样不被锁）
curl -fsS -X POST "$BASE_URL/pages/allocate" -H 'Content-Type: application/json' \
  -d '{"owner": "job-1", "pfn": 15}' >/dev/null
curl -fsS -X POST "$BASE_URL/pages/free" -H 'Content-Type: application/json' \
  -d '{"pfn": 15}' | j

wait "$PLAN_PID"
SLOW=$(cat /tmp/hugepage_slow_plan.json)
echo "$SLOW" | j
PLAN_ID=$(echo "$SLOW" | jget 'plan_id')
SLOW_DEST=$(echo "$SLOW" | jget 'moves.0.destination')
echo ">> 长试算返回的搬页落点：pfn=$SLOW_DEST（按试算开始时的台账，仍是被抢占页）"
test "$SLOW_DEST" = "$DEST"

echo
echo "== 4. 确认旧计划 -> 预期 409 整批退回，冲突明细包含落点页快照/现值 =="
curl -sS -o /tmp/hugepage_conflict.json -w 'confirm HTTP %{http_code}\n' \
  -X POST "$BASE_URL/plans/$PLAN_ID/confirm"
cat /tmp/hugepage_conflict.json | j
echo ">> 计划状态：$(curl -fsS "$BASE_URL/plans/$PLAN_ID" | jget 'status')"

echo
echo "== 5. 释放侵入页后重新试算，再确认 -> 预期 200，搬页与预留一次完成 =="
curl -fsS -X POST "$BASE_URL/pages/free" -H 'Content-Type: application/json' \
  -d "{\"pfn\": $DEST}" | j
PLAN2=$(curl -fsS -X POST "$BASE_URL/plans" -H 'Content-Type: application/json' -d "$PLAN_REQ")
PLAN2_ID=$(echo "$PLAN2" | jget 'plan_id')
curl -fsS -X POST "$BASE_URL/plans/$PLAN2_ID/confirm" | j

echo
echo "== 6. 再开一轮试算，期间重置台账 -> 在途试算预期 409，提示重新发起 =="
curl -fsS -X POST "$BASE_URL/admin/pages" -H 'Content-Type: application/json' \
  -d "$PAGES" >/dev/null
curl -sS -o /tmp/hugepage_stale.json -w '重置期间的长试算 HTTP %{http_code}\n' \
  -X POST "$BASE_URL/plans" -H 'Content-Type: application/json' \
  -d "$(echo "$PLAN_REQ" | python3 -c 'import sys,json; d=json.load(sys.stdin); d["compute_delay_ms"]=800; print(json.dumps(d))')" &
STALE_PID=$!
sleep 0.25
curl -fsS -X POST "$BASE_URL/admin/pages" -H 'Content-Type: application/json' \
  -d '{"pages": [{"pfn": 0}, {"pfn": 1}, {"pfn": 2}, {"pfn": 3}]}' | j
wait "$STALE_PID"
cat /tmp/hugepage_stale.json | j
echo ">> 新台账 pending_plan_id：$(curl -fsS "$BASE_URL/state" | jget 'pending_plan_id')"
echo ">> 计划列表条数：$(curl -fsS "$BASE_URL/plans" | jget 'plans')（应为空列表）"
echo
echo "全部交错场景演示完成。"
