# 大页批量预留演练服务（FastAPI）

宿主机明明有空闲内存，却未必凑得齐虚拟机要的连续大页。本服务用 FastAPI 做
**大页批量预留演练**：录入物理页的归属与可移动状态，对一批虚拟机申请做试算，
给出获选区间、搬页清单与未满足申请；确认时做乐观并发控制，页已变动则整批退回。

## 业务规则

| 规则 | 实现位置 |
| --- | --- |
| 每批最多 6 台虚拟机，每台申请 2 或 4 页 | `app/main.py` 请求校验 + `app/planner.py` |
| 区间必须对齐且连续：2 页起点为偶数，4 页起点为 4 的倍数 | `planner.aligned_candidates` |
| 固定页（`movable=false`）不搬，含固定页/已预留页的区间直接淘汰 | `planner._is_blocking` / `_region_feasible` |
| 搬走的页必须落在**所有获选区间之外**的空闲页，且仍归原主 | `planner.plan_batch` 叶子可行性校验 + `store.confirm_plan` |
| 优化目标：先最大化满足申请数，同样多时最少搬页，且受搬页上限约束 | DFS 带回剪穷举（每批 ≤6，规模可控） |
| 试算计算在锁外进行，普通页申请/释放与台账重置全程不被阻塞（即使改的是获选区间或搬页落点） | `store.create_plan` 三段式：短锁取快照 → 锁外规划 → 短锁发布 |
| 试算按**开始计算时读到的台账快照**返回区间与搬页清单，不随期间的台账变动而漂移 | `store.create_plan` 冻结 `PageState` 副本，规划器只接触副本 |
| 确认时计划依赖页逐页比对快照，任一不同即整批退回（HTTP 409），不搬页不预留；无关页变动不影响确认 | `store.confirm_plan` 仅比对 `touch_pfns` 快照 |
| 试算期间可重置台账；取数后、发布前被重置的在途试算拒绝发布（HTTP 409），提示重新发起，新台账不残留待确认计划 | `store._epoch` 年代号 + `StalePlanError` |
| 确认通过则一次完成搬页与预留（同一把锁内原子提交） | `store.confirm_plan` |

状态用 `state_version` 乐观版本号跟踪：任何成功的台账变更（普通申请/释放、
确认提交、台账重置）都会让版本号 +1。试算时对计划依赖的每一页保存快照，
确认时逐页比对 `owner / movable / reserved`，任一不同即冲突。

另有一个独立的**台账年代号 `epoch`**：只有 `POST /admin/pages` 整体重置才 +1，
普通申请/释放不推进它。试算在阶段 1 记录年代号、阶段 3 发布前复核，跨过重置的
在途试算直接以 409 拒绝发布，避免旧台账算出的计划落到新台账上。

### 试算并发模型（三段式）

`POST /plans` 不再把规划计算放在锁内：

1. **短锁取数**：仅在校验与拷贝台账快照期间持锁（微秒级）；
2. **锁外计算**：DFS 在冻结的 `PageState` 副本上运行，期间普通页申请/释放、
   台账重置都能立即拿锁完成；
3. **短锁发布**：复核 `epoch` 未变后写入计划。被重置作废的在途试算返回 409，
   调用方需重新发起。

请求体可选 `compute_delay_ms`（默认 0）：让锁外计算额外睡眠若干毫秒，仅用于
演示/测试“长试算进行中”的交错场景，生产环境不传或传 0。

## 目录结构

```
app/
  planner.py   # 纯函数规划器：对齐枚举、DFS 搜索、搬页落地约束
  store.py     # 线程安全内存存储、版本号/年代号、三段式试算、计划生命周期、确认提交
  main.py      # FastAPI 路由与 pydantic 校验
tests/
  test_planner.py        # 规划器单元测试（16 个）
  test_api.py            # API 集成测试（7 个，httpx ASGI 驱动）
  test_concurrency.py    # 存储层线程交错测试（5 个）
  test_http_interleave.py# 真实 uvicorn 上的 HTTP 交错测试（2 个）
scripts/demo.sh             # 纯 curl 端到端演示
scripts/demo_interleave.sh # 试算中途抢占落点/重置台账的交错演示
Dockerfile
docker-compose.yml
requirements.txt
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 服务监听 http://localhost:8000，交互文档在 /docs
```

> 台账是**进程内内存存储**，compose 固定单 uvicorn worker；多 worker 会各自持有
> 独立状态。重启容器即清空。

不用 Docker 时的本地启动方式：

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 可运行的 API 请求

完整脚本见 `scripts/demo.sh`（基础流程）与 `scripts/demo_interleave.sh`
（交错操作，服务起来后直接执行）。核心请求：

### 1. 录入物理页台账

```bash
curl -X POST http://localhost:8000/admin/pages \
  -H 'Content-Type: application/json' \
  -d '{"pages": [
    {"pfn": 0, "owner": "db", "movable": false},
    {"pfn": 1, "owner": "db", "movable": false},
    {"pfn": 2, "owner": "app-x", "movable": true},
    {"pfn": 3},
    {"pfn": 4}
  ]}'
```

### 2. 批量试算

```bash
curl -X POST http://localhost:8000/plans \
  -H 'Content-Type: application/json' \
  -d '{
    "compute_delay_ms": 0,
    "move_budget": 2,
    "requests": [
      {"vm_id": "vm-a", "size": 4},
      {"vm_id": "vm-b", "size": 2},
      {"vm_id": "vm-c", "size": 2}
    ]
  }'
```

`compute_delay_ms` 可选（默认 0），大于 0 时规划计算在锁外额外睡眠指定毫秒，
用来稳定复现“试算进行中”的并发交错。返回 `satisfied`（获选区间）、`moves`
（搬页清单：源页/原主/目的地）、`unsatisfied`（未满足申请及原因
`no_feasible_region` 或 `move_budget_exceeded`）。

### 3. 试算期间普通页申请/释放（不被试算阻塞，命中落点/区间也照常）

```bash
curl -X POST http://localhost:8000/pages/allocate \
  -H 'Content-Type: application/json' -d '{"owner": "job-1", "pfn": 14}'
curl -X POST http://localhost:8000/pages/free \
  -H 'Content-Type: application/json' -d '{"pfn": 14}'
```

### 4. 试算期间重置台账（在途试算发布时 409，需重新发起）

```bash
curl -X POST http://localhost:8000/admin/pages \
  -H 'Content-Type: application/json' -d '{"pages": [{"pfn": 0}, {"pfn": 1}]}'
# 尚未发布的长试算随后返回：
# HTTP 409 {"detail": "台账在试算期间被重置，本次试算基于旧台账，请重新发起试算"}
```

### 5. 确认（冲突则 409 整批退回，只比对计划用到的页）

```bash
curl -X POST http://localhost:8000/plans/<plan_id>/confirm
```

冲突响应体 `detail.conflicts` 给出每一页的试算快照与当前值；释放侵入页后
重新 `POST /plans` 拿新计划再确认即可。

### 其他端点

| 方法/路径 | 作用 |
| --- | --- |
| `GET /health` | 健康检查 |
| `GET /state` | 查看全部物理页与当前版本号 |
| `GET /plans` / `GET /plans/{id}` | 计划列表/详情 |
| `POST /plans/{id}/cancel` | 取消待确认计划 |

## 实测结果

实测环境无 Docker，使用与镜像相同的 Python 3.11 + 锁定依赖版本，直接跑
uvicorn 验证；测试与演示均可在容器内原样复现（`docker compose up --build`
后执行 `scripts/demo_interleave.sh`）。

### 单元/集成测试

```
$ python3 -m unittest discover -s tests
Ran 30 tests in 2.4s
OK（连续 3 轮稳定通过）
```

覆盖：对齐枚举、固定页阻挡、已预留页阻挡、预算剪枝、同等满足数下少搬页优先、
区间重叠不重复分配、搬页目的地必须在获选区间之外（无处落地时降级次优组合）、
6 台上限与 422 校验、确认冲突 409 整批退回、重算后提交、预留页/取消/顶替状态机，
以及新增的交错场景：

- 长试算计算期间普通申请/释放毫秒级返回（断言等待 < 100ms，试算本身睡 300ms）；
- 试算中途落点被普通任务占用：试算仍按快照返回原落点，确认 409 且无任何
  搬页/预留落库；
- 无关页 allocate+free（版本号推进两次）不影响确认，计划正常 200 提交；
- 试算取数后重置台账：在途试算发布抛 `StalePlanError`，新台账无待确认计划；
- 真实 uvicorn socket 上用两个线程并发打 `/plans` 与 `/pages/allocate`，
  验证修复在实际 HTTP 请求路径上生效（HTTP 409 与错误文案）。

### 交错演示（`scripts/demo_interleave.sh` 实跑摘要）

16 页混合台账（固定页 pfn0/1，可移动占用 pfn2/8/9/12），5 台混合申请、预算 2：

- 瞬时 dry-run 预测搬页落点 **pfn13**（pfn2 的 `app-x` 搬到 13）。
- 发起 800ms 长试算，250ms 后普通任务申请 pfn13：**77ms 返回 200**，没有等待
  试算结束；普通释放 pfn15 同样立即成功。
- 长试算返回的清单仍是 `pfn2 -> pfn13`（按试算开始时的台账快照），
  `state_version` 停在试算取数时的 2，`current_version` 已推进到 5。
- 确认旧计划 → **HTTP 409**，冲突明细给出 pfn13 的快照（空闲）与现值
  （owner=intruder），计划置 `rejected`，台账无任何预留。
- 释放 pfn13 后重新试算并确认 → **HTTP 200**，搬页与预留一次完成。
- 再开 800ms 长试算，期间 `POST /admin/pages` 重置台账 → 试算发布收到
  **HTTP 409「台账在试算期间被重置……请重新发起试算」**，新台账
  `pending_plan_id=null`、计划列表为空。

### 修复前对照

用 git 中修复前的 `store.py` 做对照（给规划函数注入 500ms 延迟模拟长 DFS）：
试算进行中普通 `allocate` 被阻塞 **402ms**；修复后同一操作 < 100ms，
800 次并发 allocate/free 压测零异常。

## 设计取舍与余项

- 试算与写操作的并发采用「快照 + 短临界区 + 乐观确认」而非长事务锁：规划在
  不可变 `PageState` 副本上进行，天然无锁；写操作只在各自的微秒级临界区内排队。
  代价是试算结果可能在返回时已过时，由确认环节的逐页快照比对兜底，冲突即整批
  退回，语义与题目要求一致。
- `epoch` 与 `state_version` 故意分开：普通页操作只动版本号，避免把无关页变更
  误判成“台账重置”；只有整体重置推进年代号，专门拦截跨重置的在途试算。
- `compute_delay_ms` 是显式的测试钩子（默认 0、无额外开销），让交错演示不依赖
  时序运气；真实 DFS 在当前规模（≤6 申请）下本就是毫秒级。
- 规划器用 DFS 穷举而非整数规划：每批 ≤6 个申请、候选区间数量小，穷举可在
  毫秒级给出确定最优解，且便于实现“满足数优先、搬页数其次”的字典序 tie-break。
- 搬页目的地按 pfn 升序选取区间外空闲页，保证结果可复现；未模拟真实 NUMA/
  cache 亲和性。
- 数据仅存内存，重启即失；如需持久化可在 `store.py` 背后接数据库，规划器
  本身是纯函数，不需要改动。
- 单进程单 worker 模型；横向扩展需要把台账迁到共享存储并加重试/分布式锁。
