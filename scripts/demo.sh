#!/usr/bin/env bash
# 大页批量预留演练 —— 可运行 API 请求示例（纯 curl + python3 美化 JSON）。
# 用法：
#   ./scripts/demo.sh            # 默认 http://localhost:8000
#   BASE_URL=http://host:8000 ./scripts/demo.sh
set -euo pipefail

BASE_URL="${BASE_URL:-http://localhost:8000}"
j() { python3 -m json.tool; }

echo "== 0. 健康检查 =="
curl -fsS "$BASE_URL/health" | j

echo
echo "== 1. 录入 16 个物理页（固定页 / 可移动占用页 / 空闲页混合） =="
curl -fsS -X POST "$BASE_URL/admin/pages" -H 'Content-Type: application/json' -d '{
  "pages": [
    {"pfn": 0,  "owner": "db",    "movable": false},
    {"pfn": 1,  "owner": "db",    "movable": false},
    {"pfn": 2,  "owner": "app-x", "movable": true},
    {"pfn": 3},
    {"pfn": 4},
    {"pfn": 5},
    {"pfn": 6},
    {"pfn": 7},
    {"pfn": 8,  "owner": "app-y", "movable": true},
    {"pfn": 9,  "owner": "app-y", "movable": true},
    {"pfn": 10},
    {"pfn": 11},
    {"pfn": 12, "owner": "app-z", "movable": true},
    {"pfn": 13},
    {"pfn": 14},
    {"pfn": 15}
  ]
}' | j

echo
echo "== 2. 试算：5 台虚拟机（2/4 页混合），搬页上限 2 =="
PLAN_JSON=$(curl -fsS -X POST "$BASE_URL/plans" -H 'Content-Type: application/json' -d '{
  "move_budget": 2,
  "requests": [
    {"vm_id": "vm-a", "size": 4},
    {"vm_id": "vm-b", "size": 2},
    {"vm_id": "vm-c", "size": 4},
    {"vm_id": "vm-d", "size": 2},
    {"vm_id": "vm-e", "size": 2}
  ]
}')
echo "$PLAN_JSON" | j
PLAN_ID=$(echo "$PLAN_JSON" | python3 -c 'import sys,json; print(json.load(sys.stdin)["plan_id"])')

echo
echo "== 3. 试算期间普通页照常申请/释放（占用 pfn14 再释放） =="
curl -fsS -X POST "$BASE_URL/pages/allocate" -H 'Content-Type: application/json' \
  -d '{"owner": "job-1", "pfn": 14}' | j
curl -fsS -X POST "$BASE_URL/pages/free" -H 'Content-Type: application/json' \
  -d '{"pfn": 14}' | j

echo
echo "== 4. 确认前改动计划依赖页：普通申请占用第一个获选区间的首页 =="
FIRST_PFN=$(echo "$PLAN_JSON" | python3 -c 'import sys,json; print(json.load(sys.stdin)["satisfied"][0]["start_pfn"])')
curl -fsS -X POST "$BASE_URL/pages/allocate" -H 'Content-Type: application/json' \
  -d "{\"owner\": \"intruder\", \"pfn\": $FIRST_PFN}" | j

echo
echo "== 5. 确认旧计划 -> 预期 409 整批退回并提示重算 =="
curl -sS -o /tmp/hugepage_conflict.json -w 'HTTP %{http_code}\n' \
  -X POST "$BASE_URL/plans/$PLAN_ID/confirm"
cat /tmp/hugepage_conflict.json | j

echo
echo "== 6. 释放侵入页并重新试算 =="
curl -fsS -X POST "$BASE_URL/pages/free" -H 'Content-Type: application/json' \
  -d "{\"pfn\": $FIRST_PFN}" | j
PLAN2_JSON=$(curl -fsS -X POST "$BASE_URL/plans" -H 'Content-Type: application/json' -d '{
  "move_budget": 2,
  "requests": [
    {"vm_id": "vm-a", "size": 4},
    {"vm_id": "vm-b", "size": 2},
    {"vm_id": "vm-c", "size": 4},
    {"vm_id": "vm-d", "size": 2},
    {"vm_id": "vm-e", "size": 2}
  ]
}')
echo "$PLAN2_JSON" | j
PLAN2_ID=$(echo "$PLAN2_JSON" | python3 -c 'import sys,json; print(json.load(sys.stdin)["plan_id"])')
echo
echo "== 7. 确认新计划 -> 预期 200，一次完成搬页和预留 =="
curl -fsS -X POST "$BASE_URL/plans/$PLAN2_ID/confirm" | j

echo
echo "== 8. 查看最终台账（预留页 reserved=true，搬走的页仍归原主） =="
curl -fsS "$BASE_URL/state" | j

echo
echo "== 9. 校验类请求：第 7 台虚拟机应被 422 拒绝 =="
curl -sS -o /tmp/hugepage_422.json -w 'HTTP %{http_code}\n' \
  -X POST "$BASE_URL/plans" -H 'Content-Type: application/json' -d '{
    "move_budget": 0,
    "requests": [
      {"vm_id": "v1", "size": 2}, {"vm_id": "v2", "size": 2},
      {"vm_id": "v3", "size": 2}, {"vm_id": "v4", "size": 2},
      {"vm_id": "v5", "size": 2}, {"vm_id": "v6", "size": 2},
      {"vm_id": "v7", "size": 2}
    ]
  }'
cat /tmp/hugepage_422.json | j
