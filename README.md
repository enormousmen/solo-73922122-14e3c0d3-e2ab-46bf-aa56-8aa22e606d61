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
| 普通页申请成功返回**分配号 `alloc_id`**，支持按号归还；搬页后分配号跟随到当前占用页 | `store.allocate` / `store.confirm_plan` 搬页联动 / `store.free_by_id` |
| 按页号释放（原端点）继续可用，经它释放同笔分配也算已归还；按号归还与按页号归还共用同一套幂等状态 | `store.free` / `store.free_by_id` |
| 同号归还重试幂等：页号已被重新分配也不会触碰新占用；重置台账后旧号失效（404） | `store.free_by_id` + `reset_pages` 清空分配台账 |
| 试算后计划依赖页只要换过一笔分配（即使页号、页主都相同），确认即整批退回 | 计划快照包含 `alloc_id`，`store.confirm_plan` 逐页比对 |
| 确认时计划依赖页若已变动，整批退回（HTTP 409）并提示重算 | `store.confirm_plan` 快照逐页比对（owner/movable/reserved/alloc_id） |
| 确认通过则一次完成搬页与预留（同一把锁内原子提交） | `store.confirm_plan` |

状态用 `state_version` 乐观版本号跟踪：任何成功的台账变更（普通申请/释放、
按号归还、确认提交、台账重置）都会让版本号 +1；幂等的同号重试不改任何页，
不推进版本号。试算时对计划依赖的每一页保存快照（含 `alloc_id`），确认时
逐页比对 `owner / movable / reserved / alloc_id`，任一不同即冲突。

### 分配号与搬页后的归还语义

普通页申请（`POST /pages/allocate`）成功后，响应体与页快照中都带有
`alloc_id`。大页确认搬走该页时，分配号随页一起迁移到搬页目的地，并更新
分配台账中该号当前指向的 pfn；即使同一笔分配被连续搬走多次，按号归还
（`POST /pages/free_by_id`）释放的始终是它**当前占用的页**，而不是申请时
的原页号。

- 按页号释放 `POST /pages/free` 行为不变：若该页来自普通申请，对应分配号
  同步标记为已归还。
- 已归还的分配号再次归还返回 200 `already_returned`，不修改任何页；即使
  原 pfn 已被另一笔分配占用，重试也不会动新占用。
- `POST /admin/pages` 重置会清空分配台账，旧号再用返回 404。
- `GET /state` 的每页快照含 `alloc_id`，并额外给出 `allocations` 列表；
  `GET /allocations/{alloc_id}` 可查单笔分配的当前 pfn 与归还状态。

## 目录结构

```
app/
  planner.py   # 纯函数规划器：对齐枚举、DFS 搜索、搬页落地约束
  store.py     # 线程安全内存存储、版本号、分配号台账、计划生命周期、确认提交
  main.py      # FastAPI 路由与 pydantic 校验
tests/
  test_planner.py     # 规划器单元测试（16 个）
  test_api.py         # API 集成测试（7 个，httpx ASGI 驱动）
  test_allocation.py  # 分配号集成测试（7 个：搬页后按号归还/幂等/页号复用/确认冲突）
scripts/demo.sh             # 纯 curl 端到端演示（试算/冲突/确认）
scripts/demo_allocation.sh  # 纯 curl 搬页后归还示例（分配号全语义）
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
# 申请成功返回 alloc_id（页快照里也带 alloc_id）
curl -X POST http://localhost:8000/pages/allocate \
  -H 'Content-Type: application/json' -d '{"owner": "job-1", "pfn": 14}'
# 按页号释放（原端点，仍可用；若该页来自普通申请，对应分配号同步标记已归还）
curl -X POST http://localhost:8000/pages/free \
  -H 'Content-Type: application/json' -d '{"pfn": 14}'
```

### 3.1 搬页后按分配号归还（完整脚本见 `scripts/demo_allocation.sh`）

```bash
# 申请拿到 alloc_id；该页之后被大页确认搬走一次或多次
curl -X POST http://localhost:8000/pages/allocate \
  -H 'Content-Type: application/json' -d '{"owner": "job-1", "pfn": 4}'
#   -> {"pfn": 4, "owner": "job-1", ..., "alloc_id": "eec9975a04ef"}

# 按号归还：释放该分配当前占用的页（搬页目的地），无需知道它现在在哪个 pfn
curl -X POST http://localhost:8000/pages/free_by_id \
  -H 'Content-Type: application/json' -d '{"alloc_id": "eec9975a04ef"}'
#   -> {"status": "freed", "allocation": {... "returned": true, "pfn": null}, "page": {...}}

# 同号重试幂等；页号即使已被重新分配也不会动新占用
curl -X POST http://localhost:8000/pages/free_by_id \
  -H 'Content-Type: application/json' -d '{"alloc_id": "eec9975a04ef"}'
#   -> {"status": "already_returned", ...}

# 查询单笔分配当前落在哪个页
curl http://localhost:8000/allocations/eec9975a04ef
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
| `GET /state` | 查看全部物理页（含 `alloc_id`）、分配台账与当前版本号 |
| `POST /pages/allocate` | 普通页申请，响应含分配号 `alloc_id` |
| `POST /pages/free` | 按页号释放（原端点；联动标记分配号已归还） |
| `POST /pages/free_by_id` | 按分配号归还，命中当前占用页；重试幂等；未知/失效号返回 404 |
| `GET /allocations/{alloc_id}` | 查询单笔分配的当前 pfn 与归还状态 |
| `GET /plans` / `GET /plans/{id}` | 计划列表/详情 |
| `POST /plans/{id}/cancel` | 取消待确认计划 |

## 实测结果

实测环境无 Docker，使用与镜像相同的 Python 3.11 + 锁定依赖版本，直接跑
uvicorn 验证；测试与演示均可在容器内原样复现。

### 单元/集成测试

```
$ python3 -m unittest discover -s tests
..............................
Ran 30 tests in 0.440s
OK
```

覆盖：对齐枚举、固定页阻挡、已预留页阻挡、预算剪枝、同等满足数下少搬页优先、
区间重叠不重复分配、搬页目的地必须在获选区间之外（无处落地时降级次优组合）、
6 台上限与 422 校验、确认冲突 409 整批退回、重算后提交、预留页/取消/顶替状态机；
以及分配号全语义：申请返回分配号、**连续两次搬页后按号仍命中当前占用页**、
按原页号释放失败而按号成功、同号重试幂等且不推进版本号、页号复用后旧号不伤人、
按页号释放联动标记归还、同页号同页主换分配号确认即整批退回、重置后旧号 404。

### 搬页后归还演示（`scripts/demo_allocation.sh` 实跑摘要）

13 页混合台账（固定页 pfn0/1/9/11，可移动占用 pfn2/8，其余空闲）：

- 在 pfn4 普通申请拿到 `alloc_id`；试算确认大页 `[4,8)` 后该分配被搬到 pfn3，
  `GET /allocations/{id}` 显示当前 pfn 已变为 3。
- 按原页号 `POST /pages/free {"pfn":4}` 返回 **409**（pfn4 已是预留页）；
  `POST /pages/free_by_id` 返回 **200 `freed`**，释放的是 pfn3。
- 同号重试返回 **200 `already_returned`** 且 `state_version` 不变；pfn3 被新
  分配占用后再用旧号重试，新占用的 `alloc_id` 原样保留。
- 试算后把计划依赖的 pfn3 释放并由**同一页主**重新申请（页号/owner 相同、
  `alloc_id` 不同），确认返回 **409**，冲突明细同时给出新旧两个分配号。
- 重置台账后旧分配号归还/查询均返回 **404**。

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
- 分配号用 12 位 uuid hex，在单进程内存台账内与计划号同策略；分配台账与页
  快照双向引用（`Page.alloc_id` ↔ `Allocation.pfn`），搬页在同一把锁内同步
  两端，按号归还路径上还保留了一次一致性断言作为不变量防线。
- 已归还的分配记录保留到下次重置，仅用于幂等应答（`already_returned`），
  不占用页；如需控制内存可在重置外再加定期清理。
- 数据仅存内存，重启即失；如需持久化可在 `store.py` 背后接数据库，规划器
  本身是纯函数，不需要改动。
- 单进程单 worker 模型；横向扩展需要把台账迁到共享存储并加重试/分布式锁。
- 本次交付环境没有 Docker 守护进程，`docker compose` 配置未改动且无需改动
  （代码仍在 `app/` 内、依赖版本已锁定）；本地以与镜像一致的 Python 3.11 +
  锁定依赖实测，容器内可原样复现全部测试与两个演示脚本。
