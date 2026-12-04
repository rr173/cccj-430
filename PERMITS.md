# 封道许可 HTTP 接口（Closure Permits）

在现有「共用沟槽分段恢复与履约担保后端」同一进程、同一 SQLite 数据库上新增的一层**错峰临时占道封道许可**能力。
它解决的问题是：同一施工区的几支队伍都要临时封路，管理方需要保证**任何一个班次，每一处沿街入口都仍能步行到至少一个对外出口**，
避免沿街门口在某个班次被完全断路。

- 实现：`road_trench/permit.py`（登记、核发排班、取消、现场开工/完工与查询）、
  `road_trench/permit_solver.py`（纯连通性判定与字典序最小排班求解器）、
  `road_trench/storage.py`（`permit_*` 表）、
  `road_trench/service.py`（既有道路 OPEN 判定拆出 `road_rule_access_state`，并叠加实际占道状态）、
  `road_trench/server.py`（路由与装配）。
- 自动化测试：`tests/test_permits.py`（38 个用例：纯求解器、服务规则、HTTP、并发线性化、与导行/道路子系统联动、重启持久化）。
- 可复现演示：`python3 sample_permits.py`（真实子进程 HTTP 服务 + 全新 SQLite，36 项检查，含进程重启）。

所有响应沿用现有信封：成功 `{"ok": true, "data": {...}}`，失败
`{"ok": false, "error": {"code": "...", "message": "...", "details": {...}}}`。

---

## 1. 领域模型与硬限制

本后端支持**一个施工区**。

| 对象 | 说明 |
|---|---|
| 施工区 `zone` | 一次性登记步行连接图，首批许可核发前为 `DRAFT`，**首批许可核发后固定为 `FIXED`，布局永不可改**。 |
| 节点 `node` | 两类：`STREET`（必须保通的沿街入口）与 `EXIT`（对外出口）。节点 id 在区内唯一。 |
| 连接 `edge` | **双向**。要么是独立便道（不带道路米段，恒可通行），要么关联现有道路的一个**非空半开米段** `[road_start_m, road_end_m)`。后者只有整段按既有规则为 `OPEN` 才可通行；**任何一米被施工封闭（含许可实际占道）即不可通行**；同一米可以影响多条连接。 |
| 申请 `application` | 队伍提交：唯一编号 `id`、`contractor_id`、要封闭的半开整数米段 `[start_m,end_m)`、连续占用班次数 `duration_shifts`、允许开工班次范围 `[window_start_shift, window_end_shift]`。状态 `SUBMITTED -> ISSUED`，**每个申请只能核发一次**。 |
| 许可 `permit` | 核发后产生，预定班次为 `[scheduled_start_shift, scheduled_start_shift + duration_shifts)`。状态 `SCHEDULED -> ACTIVE -> COMPLETED`，未开工可 `CANCELLED`。 |

硬限制：

- 新许可必须**完整落在当前班次起的 24 个班次** `[current_shift, current_shift + 24)` 内。
- 与该 24 班范围相交的、仍有效的既有许可（`SCHEDULED`/`ACTIVE`）与本次申请**合计最多 12 项**。
- 同一队伍在同一班次不能有两项占道（排班与现场开工都会复核）。

### 实际占道与预定封闭（关键区分）

- **预定封闭**：所有**未取消**许可（`SCHEDULED`/`ACTIVE`）的预定班次，在**核发排班**时计入，用于保证计划不错峰冲突。已 `COMPLETED` 或 `CANCELLED` 的许可不再占预定班次。
- **实际占道**：许可从**成功开工**延续到**确认完工**。即使超过预定窗口、即使服务重启，`ACTIVE` 许可都继续封闭其米段。
- 重叠封闭只有在**最后一项完工后**才退出道路通行判断。
- 现场开工复核以**当下道路状态 + 所有仍在施工（ACTIVE）的占道**为准（不是只看预定表）。

---

## 2. 排班与保通算法

### 连通性（`permit_solver.every_street_node_reaches_exit`）

给定封闭米段集合与当前道路 OPEN 判定，对每个 `STREET` 节点在无向图上做 BFS：

- 独立便道边始终保留；
- 道路关联边只要其米段中任一米在封闭集合内，或当前道路规则状态不为 `OPEN`，就删除该边；
- 出口为终止节点；要求**每个沿街入口都能到达至少一个 `EXIT`**，否则该班次不可行。

### 字典序最小排班（`find_lexicographically_minimal_schedule`）

核发一批申请时：

1. 申请按 **id 升序**排序，开工班次序列的字典序即按此顺序定义。
2. 汇总既有未取消许可的预定班次（每班次的封闭米段 + 占用队伍）作为固定底图。
3. 以当前巡检、验收、道路回执决定的通行状态作为**各班次底图**（道路关联边的当前 OPEN 性只在核发当时求一次）。
4. 对每个申请，在其窗口与 24 班视野的交集内，按开工班次**从小到大**尝试；约束：
   - 同队同班不重叠（对既有许可与本批暂定分配都检查）；
   - 该申请占用的每个班次，叠加其封闭后所有沿街入口仍可达某出口。
5. 深度优先搜索找到的**第一个完整可行分配**就是开工班次序列**字典序最小**的可行方案。
6. **整批有解才核发**；无解或申请冲突（编号不存在、重复、已核发）时**一张也不发**，事务回滚。

---

## 3. 现场开工复核

队伍只可在**预定窗口内凭许可报开工**（当前班次 `>= scheduled_start_shift`；许可须仍为 `SCHEDULED`）。
开工事务内重新检查：

1. 许可状态（未取消、未开工、未完工）；
2. 当前班次不早于预定开工班次（`BEFORE_SCHEDULED_SHIFT`）；
3. **同队占用**：该队没有其他 `ACTIVE` 许可（`SAME_TEAM_OCCUPATION_ACTIVE`）；
4. **沿街保通**：把所有 `ACTIVE` 占道米段加上本许可即将封闭的米段，按当下道路状态判定每个沿街入口仍可达某出口（`STREET_ACCESS_LOST`，返回被困入口与封闭米段）。

任一不满足返回 `409 PERMIT_START_REJECTED`，**许可仍为 `SCHEDULED`，阻塞解除后可重试**。
成功则许可转 `ACTIVE` 并记录开工班次；实际占道持续到 `complete`。

> **上一班超时的处理**：上一份许可未在预定窗口结束前完工时仍 `ACTIVE`。下一份许可到点报开工会因同队占用或保通失败被拒（保持 `SCHEDULED`）；
> 等上一份确认完工、封闭解除后，下一份即可在更晚班次成功开工。

### 紧急关停不受保通阻拦

既有 `/api/road-receipts` 的 `CLOSE`（紧急关停）照常办理，**不经过**许可排班/保通闸门。
但关停后：新的许可现场开工会把该道路状态纳入复核；导行子系统新下发的道路关联指令会被 `ROAD_SEGMENT_NOT_OPEN` 拒绝；**已下发的导行指令仍按原规则接受实际回执**。

---

## 4. 接口一览

| 方法 | 路径 | 作用 |
|---|---|---|
| POST | `/api/permits/zone` | 一次性登记施工区步行图（节点 + 双向连接），首批核发后固定 |
| GET | `/api/permits/zone` | 施工区快照：节点、连接及当前道路 OPEN/实际占道可用性、当前班次、活跃封闭米段 |
| POST | `/api/permits/applications` | 队伍提交占道申请 |
| GET | `/api/permits/applications?status=` | 申请列表（可按 `SUBMITTED/ISSUED` 过滤） |
| GET | `/api/permits/applications/{application_id}` | 单个申请（含关联 `permit_id`） |
| POST | `/api/permits/grants` | 管理方一次核发一批（`application_ids` + `operation_id`） |
| GET | `/api/permits?status=&contractor_id=` | 许可列表（含预定班次、事件、是否实际占道） |
| GET | `/api/permits/{permit_id}` | 单个许可详情 |
| POST | `/api/permits/{permit_id}/start` | 现场报开工（保通/同队复核，失败保持 SCHEDULED） |
| POST | `/api/permits/{permit_id}/complete` | 确认完工，解除实际占道 |
| POST | `/api/permits/{permit_id}/cancel` | 取消未开工许可，保留记录并释放预定班次 |
| POST | `/api/permits/site/shift` | 登记当前班次（只能前移；同班为幂等空操作） |
| GET | `/api/permits/site` | 当前班次、许可/申请计数、活跃占道 |
| GET | `/api/permits/shifts/{shift}` | 某班次规划视图：预定/实际封闭米段与各入口可达出口 |

既有 `GET /api/meters/{m}` 与 `GET /api/segments/...` 的 `access.state` 在有活跃许可占道时返回
`CLOSED_PERMIT_OCCUPATION`，并新增 `access.road_rule_state`（纯道路规则状态）与 `active_permit_occupations`（占道许可列表）。

### 幂等与并发

- 核发、取消、开工、完工、推进班次、登记施工区均接受调用方 `operation_id`：
  同编号同请求体重放返回首次结果（`replayed: true`）；**同编号改内容返回 `409 PERMIT_OPERATION_CONFLICT`**。
- 也支持通用 `Idempotency-Key` 请求头（全后端统一机制）。
- 所有写操作在 `BEGIN IMMEDIATE` 事务内完成，核发、现场开工与道路状态变化并发时按某一先后顺序线性生效；
  全部状态存于原 SQLite 文件，进程重启后申请、许可、现场记录与当前班次都可继续使用。

---

## 5. 典型调用流程

### 5.1 登记施工区

```bash
curl -s -X POST http://127.0.0.1:8080/api/permits/zone -H 'Content-Type: application/json' -d '{
  "id": "Z1",
  "name": "单施工区",
  "entrances": [{"id": "E1"}, {"id": "E2"}],
  "exits": [{"id": "X"}],
  "edges": [
    {"id": "EA", "from_node_id": "E1", "to_node_id": "X", "road_start_m": 0, "road_end_m": 1},
    {"id": "EB", "from_node_id": "E2", "to_node_id": "X", "road_start_m": 1, "road_end_m": 2},
    {"id": "EW", "from_node_id": "E1", "to_node_id": "E2"}
  ]
}'
```

`EA`/`EB` 关联道路米段，需整段 `OPEN` 才可通行；`EW` 是独立便道。登记时会静态校验节点/连接引用、非空米段，
并要求无任何封闭时每个入口已能到达某出口，否则 `400 PERMIT_GRAPH_DISCONNECTED`。

### 5.2 提交申请并整批核发

```bash
curl -s -X POST http://127.0.0.1:8080/api/permits/applications -H 'Content-Type: application/json' -d '{
  "id": "APP_A", "contractor_id": "TA", "start_m": 0, "end_m": 1,
  "duration_shifts": 2, "window_start_shift": 0, "window_end_shift": 10
}'

curl -s -X POST http://127.0.0.1:8080/api/permits/grants -H 'Content-Type: application/json' -d '{
  "application_ids": ["APP_A", "APP_B"], "operation_id": "GRANT-1"
}'
```

返回字典序最小的可行 `start_shifts` 与生成的许可；无解时 `409 PERMIT_BATCH_INFEASIBLE` 且不发任何许可。

### 5.3 现场班次、开工与完工

```bash
curl -s -X POST http://127.0.0.1:8080/api/permits/site/shift -H 'Content-Type: application/json' \
  -d '{"current_shift": 2, "operation_id": "SHIFT-2"}'

curl -s -X POST http://127.0.0.1:8080/api/permits/PERMIT_xxx/start -H 'Content-Type: application/json' \
  -d '{"operation_id": "START-1", "confirmed_by": "TA 工长"}'

curl -s -X POST http://127.0.0.1:8080/api/permits/PERMIT_xxx/complete -H 'Content-Type: application/json' \
  -d '{"operation_id": "DONE-1", "confirmed_by": "TA 工长"}'
```

### 5.4 查询核对

```bash
curl -s http://127.0.0.1:8080/api/permits/applications/APP_A
curl -s http://127.0.0.1:8080/api/permits/PERMIT_xxx
curl -s http://127.0.0.1:8080/api/permits/shifts/2
curl -s http://127.0.0.1:8080/api/meters/0
```

许可详情中的 `scheduled_shifts` 给出预定班次、`actually_occupying` 给出当前是否实际占道、`events` 给出开工/完工/取消现场记录。

---

## 6. 错误码

| code | HTTP | 含义 |
|---|---|---|
| `PERMIT_ZONE_NOT_FOUND` / `PERMIT_ZONE_ALREADY_REGISTERED` | 404 / 409 | 施工区未登记 / 已登记（仅支持一个） |
| `PERMIT_GRAPH_DISCONNECTED` | 400 | 登记图在无封闭时就有入口到不了出口 |
| `PERMIT_BATCH_CONFLICT` | 409 | 批次含未知/重复申请 |
| `APPLICATION_ALREADY_ISSUED` | 409 | 申请已核发过一次 |
| `APPLICATION_ID_CONFLICT` | 409 | 申请编号已存在 |
| `PERMIT_BATCH_INFEASIBLE` | 409 | 无可行错峰方案（或超出 24 班视野） |
| `PERMIT_GRANT_LIMIT_EXCEEDED` | 409 | 视野内有效许可 + 本批超过 12 项 |
| `PERMIT_START_REJECTED` | 409 | 开工复核失败（`details.reasons` 给出具体原因），许可仍待开工 |
| `PERMIT_NOT_CANCELLABLE` / `PERMIT_ALREADY_CANCELLED` | 409 | 已开工不可取消 / 已取消 |
| `PERMIT_NOT_ACTIVE` / `PERMIT_ALREADY_ACTIVE` / `PERMIT_ALREADY_COMPLETED` | 409 | 现场状态机冲突 |
| `SHIFT_CANNOT_MOVE_BACK` | 409 | 当前班次只能前移 |
| `PERMIT_OPERATION_CONFLICT` | 409 | 同操作编号改内容 |
| `PERMIT_NOT_FOUND` / `APPLICATION_NOT_FOUND` | 404 | 许可/申请不存在 |
