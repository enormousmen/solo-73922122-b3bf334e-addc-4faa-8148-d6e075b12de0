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
| 试算期间普通页照常申请/释放 | `POST /pages/allocate`、`POST /pages/free` 不锁计划 |
| 确认时计划依赖页若已变动，整批退回（HTTP 409）并提示重算 | `store.confirm_plan` 快照逐页比对 |
| 确认通过则一次完成搬页与预留（同一把锁内原子提交） | `store.confirm_plan` |

状态用 `state_version` 乐观版本号跟踪：任何成功的台账变更（普通申请/释放、
确认提交、台账重置）都会让版本号 +1。试算时对计划依赖的每一页保存快照，
确认时逐页比对 `owner / movable / reserved`，任一不同即冲突。

## 目录结构

```
app/
  planner.py   # 纯函数规划器：对齐枚举、DFS 搜索、搬页落地约束
  store.py     # 线程安全内存存储、版本号、计划生命周期、确认提交
  main.py      # FastAPI 路由与 pydantic 校验
tests/
  test_planner.py  # 规划器单元测试（16 个）
  test_api.py      # API 集成测试（7 个，httpx ASGI 驱动）
scripts/demo.sh    # 纯 curl 端到端演示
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

完整脚本见 `scripts/demo.sh`（服务起来后直接 `./scripts/demo.sh`）。核心请求：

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
    "move_budget": 2,
    "requests": [
      {"vm_id": "vm-a", "size": 4},
      {"vm_id": "vm-b", "size": 2},
      {"vm_id": "vm-c", "size": 2}
    ]
  }'
```

返回 `satisfied`（获选区间）、`moves`（搬页清单：源页/原主/目的地）、
`unsatisfied`（未满足申请及原因 `no_feasible_region` 或 `move_budget_exceeded`）。

### 3. 试算期间普通页申请/释放

```bash
curl -X POST http://localhost:8000/pages/allocate \
  -H 'Content-Type: application/json' -d '{"owner": "job-1", "pfn": 14}'
curl -X POST http://localhost:8000/pages/free \
  -H 'Content-Type: application/json' -d '{"pfn": 14}'
```

### 4. 确认（冲突则 409 整批退回）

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
uvicorn 验证；测试与演示均可在容器内原样复现。

### 单元/集成测试

```
$ python3 -m unittest discover -s tests
.......................
Ran 23 tests in 0.190s
OK
```

覆盖：对齐枚举、固定页阻挡、已预留页阻挡、预算剪枝、同等满足数下少搬页优先、
区间重叠不重复分配、搬页目的地必须在获选区间之外（无处落地时降级次优组合）、
6 台上限与 422 校验、确认冲突 409 整批退回、重算后提交、预留页/取消/顶替状态机。

### 端到端演示（`scripts/demo.sh` 实跑摘要）

16 页混合台账（固定页 pfn0/1，可移动占用 pfn2/8/9/12），5 台混合申请、预算 2：

- 试算满足 4 台（vm-a@4×4、vm-b@2×2、vm-d@10×2、vm-e@14×2），**搬 1 页**：
  pfn2 的 `app-x` → pfn13（目的地在全部获选区间之外）；vm-c 因空间/预算未满足。
- 试算期间对 pfn14 的普通申请与释放正常成功。
- 确认前普通申请占用获选区间首页 pfn4 → 确认返回 **HTTP 409**，计划置为
  `rejected`，冲突明细包含试算快照与当前值。
- 释放 pfn4 后重新试算并确认 → **HTTP 200**，版本号推进，搬页与预留一次完成：
  获选区间全部 `reserved=true` 且归属对应虚拟机；pfn13 的 owner 仍为 `app-x`。
- 第 7 台虚拟机的请求被 **HTTP 422** 拒绝（每批最多 6 台）。

## 设计取舍与余项

- 规划器用 DFS 穷举而非整数规划：每批 ≤6 个申请、候选区间数量小，穷举可在
  毫秒级给出确定最优解，且便于实现“满足数优先、搬页数其次”的字典序 tie-break。
- 搬页目的地按 pfn 升序选取区间外空闲页，保证结果可复现；未模拟真实 NUMA/
  cache 亲和性。
- 数据仅存内存，重启即失；如需持久化可在 `store.py` 背后接数据库，规划器
  本身是纯函数，不需要改动。
- 单进程单 worker 模型；横向扩展需要把台账迁到共享存储并加重试/分布式锁。
