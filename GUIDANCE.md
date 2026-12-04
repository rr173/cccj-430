# 现场导行 HTTP 接口（Guidance）

在现有「共用沟槽分段恢复与履约担保后端」同一进程、同一 SQLite 数据库上新增的一层**施工区现场导行**能力。
它解决的问题是：临时等候点容量很小，通道方向/道路状态各异，引导员需要知道**先放哪一组走哪一条通道**，
避免两组走到半路才发现彼此占住了唯一的出口方向。

- 实现：`road_trench/guidance.py`（规则与保证算法）、`road_trench/storage.py`（`guidance_*` 表）、
  `road_trench/service.py`（新增连接内 `meter_access_state`，复用现有道路 OPEN 判定）、
  `road_trench/server.py`（路由与装配）。
- 自动化测试：`tests/test_guidance.py`（20 个用例，含纯算法、服务规则、HTTP 路由、并发竞争、
  多场地 id 隔离与重启持久化；与原有 4 个沟槽测试合计 `python3 -m unittest discover -s tests` 共 24 个）。
- 可复现演示：`python3 sample_guidance.py`（真实子进程 HTTP 服务 + 全新 SQLite，45 项检查）。

所有响应沿用现有信封：成功 `{"ok": true, "data": {...}}`，失败
`{"ok": false, "error": {"code": "...", "message": "...", "details": {...}}}`。

---

## 1. 领域模型与硬限制

| 对象 | 说明 |
|---|---|
| 导行场地 `venue` | 预先登记的一个导行区域；一次性登记即 `ENABLED`，也可先建 `DRAFT` 再增量登记、最后 `enable`。**启用后布局固定**，不能再加/改节点或通道。 |
| 节点 `node` | 两类：`WAIT`（入口或等候点，带正整数**容纳人数** `capacity`）与 `EXIT`（出口，无容量、不占名额、**只能作为终点，不能中转**）。 |
| 通道 `channel` | 连接两个节点；`direction` 为 `ONE_WAY`（只允许 `from_node_id -> to_node_id`）或 `BIDIRECTIONAL`（双向）。通道 id 在场地内唯一，节点 id 也在场地内唯一。 |
| 道路关联 | 通道可独立于沟槽（`road_start_m/road_end_m` 均省略），也可对应现有道路的一个**非空半开米段** `[road_start_m, road_end_m)`。后者只有当**该段每一个整数米**在现有接口 `GET /api/meters/{m}` 中的 `access.state` 都严格等于 `OPEN` 时才允许下发。`PLANNED_READY` 不算 `OPEN`。 |
| 小组 `group` | 同进同出；登记场地内唯一 `id`、正整数 `headcount`（人数）、`entry_node_id`（必须是 WAIT）、`exit_node_id`（必须是 EXIT 且为其指定出口）。 |
| 通行指令 `command` | 一张指令只移动**一个小组、走一条通道**；状态 `PENDING -> ARRIVED / RETURNED`。 |

每场最多：**7 个入口/等候点（WAIT）、3 个出口（EXIT）、5 个尚未抵达出口的已接纳小组（ADMITTED）**。

### 资源与名额账本（全部由状态推导，不另存计数）

对每个 WAIT 点 `p`：

- `occupied_headcount(p)` = 最后确认位置在 `p` 的 `ADMITTED` 小组人数之和。
  小组在入口被接纳时即计入入口；指令下发后**出发点原有名额继续保留**，直到回执落定。
- `reserved_headcount(p)` = 所有 `PENDING` 指令中目的地为 `p` 的指令人数之和（目的等候点所需名额）。
- 容量约束：`occupied(p) + reserved(p) + 新进入人数 <= capacity(p)`。出口不参与容量。

指令下发后同时保留四类资源，直到引导员回执：

1. 小组本身（同一小组至多一张 `PENDING`）；
2. 通道（**含反向**：同一通道 id 无论方向，至多一张 `PENDING`，数据库部分唯一索引兜底）；
3. 目的 WAIT 点的预留名额；
4. 出发点的原占名额（不释放）。

回执语义（实际位置以回执为准）：

- `ARRIVED`：小组最后确认位置变为指令 `to_node_id`；若目的地是其指定出口，则小组转为 `DELIVERED`，
  不再计入 5 组上限与保证计数；若目的地是 WAIT，则预留转为该点已占。
- `RETURNED`：小组最后确认位置回到 `from_node_id`（与下发前一致），目的预留与通道保留全部释放，出发点占用不变。
- 每张指令只有**第一个有效回执生效**：相同回执重送返回原结果（`replayed: true`）；
  已落定后收到**另一种结果**返回 `409 RECEIPT_CONFLICT`，不能覆盖。
- 道路临时关停**不影响**旧指令回执：道路通道在关停后仍可接受 `ARRIVED` 或 `RETURNED`。
- `PENDING` 指令持久化在 SQLite，**进程重启或封路都不会使其失效**。
- 不共享上述资源的指令可以同时在途（演示中有两条不同通道/不同小组的道路指令同时 PENDING）。

---

## 2. “当前能保证送达的组数”算法（安全闸门的核心）

查询响应中的 `guaranteed_deliverable` 与每个场景的 `max_deliverable` 由
`road_trench/guidance.py::evaluate_guarantee` 精确计算。

设当前有 `P` 张未决指令（`P <= 5`，因为每场最多 5 个未送达小组且每组至多一张未决）。

1. **枚举每种落定结果**：每张未决指令独立取 `ARRIVED` 或 `RETURNED`，共 `2^P <= 32` 种组合。
   - `ARRIVED`：该组位置改为指令目的地；若目的地正是其**指定出口**，该组立即算送达（`immediate_delivered`）并移出待行集合。
   - `RETURNED`：该组位置回到指令出发点。
   - 历史上已经 `DELIVERED` 的小组不参与计数。
2. 对每种结果，在**当前路况**下（道路关联通道仅当整段此刻 `OPEN` 才有边；独立通道恒可用），
   设想此后可以**任意选择合法顺序、逐组通行、之后下发的指令都顺利抵达**，求最多能让多少组到达**各自指定出口**。
   这是一个有界状态空间搜索（配置 = 每个在途小组所在节点或已送达；每次迁移移动一组沿一条可用定向通道；
   进入 WAIT 必须满足容量；进入非指定出口不计送达）。规模上限约 `(WAIT 数 + 2)^组数`，
   在场地限制下最坏约 5 ms/次（已基准测试）。
3. 取所有结果中最大值的**最小值**，即 `value = min over outcomes F(outcome)` —— 最坏情况下仍能保证送达的组数。

两个写闸门：

- **接纳 `POST .../groups`**：先在入口占位并做容量检查，然后把新组加入状态计算 `G_new`；
  必须 `G_new >= 接纳后 ADMITTED 组数`（即每种未决落定结果下所有组都能到各自出口），
  否则 `409 ADMISSION_NOT_GUARANTEED` 且事务回滚（占位一并撤销）。
  因此沉降/关停让部分组无路可走时，**接纳自动暂停**。
- **下发 `POST .../commands`**：除现场占用/资源/方向/道路检查外，把这张指令作为新的 `PENDING`
  （与现有未决一起枚举）计算 `G_after`，要求 `G_after >= G_before`；
  否则 `409 GUARANTEE_WOULD_DROP`，`details` 给出前后保证数、全部场景和 `next_actions_hint`（当前仍安全的下一步）。

查询里的 `next_actions` 用**完全相同的闸门**对每个候选指令做一次 dry-run，
只返回所有检查通过且保证数不下降的动作，并按 `(group_id, channel_id, to_node_id)` 排序，
供引导员直接选用。一次 `GET .../venues/{id}` 在**单个 SQLite 读事务快照**内同时读取导行状态与道路米状态，
因此查询、接纳、下发与道路状态变化不会读到互相矛盾的状态；下发的道路检查与指令插入在同一个
`BEGIN IMMEDIATE` 写事务中，道路 `CLOSE` 不可能在线性化顺序上插到检查与插入之间。

---

## 3. 运行与测试

```bash
# 要求 Python 3.10+，仅标准库
cd /workspace

# 启动（与原有沟槽服务同一个进程/数据库）
python3 -m road_trench.server \
  --db /workspace/data/road.db \
  --host 127.0.0.1 --port 8080 --rate 100

# 全部自动化测试（原有 4 个沟槽测试 + 20 个导行测试，共 24 个）
python3 -m unittest discover -s /workspace/tests -v

# 仅导行测试
python3 -m unittest tests.test_guidance -v

# 可复现演示（自建临时库、真实子进程、含重启）
python3 sample_guidance.py
# 期望末尾：== 完成：45 项检查，失败 0 项 == / GUIDANCE SAMPLE OK
```

`sample_guidance.py` 完整演示了题目要求的两个画面（见第 6 节），并额外验证操作编号重放/改号冲突、
回执幂等/冲突、两条不共享指令同时在途、进程重启后未决指令仍可结清。

---

## 4. HTTP 接口

### 4.1 登记场地（一次性完整布局并启用）

`POST /api/guidance/venues`

```bash
curl -s -X POST http://127.0.0.1:8080/api/guidance/venues \
  -H 'Content-Type: application/json' -d '{
    "id": "V1",
    "name": "沟槽后端临时导行场",
    "waiting_points": [
      {"id": "E", "capacity": 10, "label": "主入口"},
      {"id": "W", "capacity": 2,  "label": "只容一个两人小组的等候点"}
    ],
    "exits": [{"id": "X", "label": "出口"}],
    "channels": [
      {"id": "CH_EW", "from_node_id": "E", "to_node_id": "W", "direction": "BIDIRECTIONAL"},
      {"id": "CH_WX", "from_node_id": "W", "to_node_id": "X", "direction": "ONE_WAY",
       "road_start_m": 0, "road_end_m": 2, "label": "对应已 OPEN 的道路米段 [0,2)"}
    ]
  }'
```

- `waiting_points` 长度 1..7，每项 `{id, capacity(正整数), label?}`；
- `exits` 长度 1..3，每项 `{id, label?}`；节点 id 不得重复，WAIT 与 EXIT id 也不能同名；
- `channels` 每项 `{id, from_node_id, to_node_id, direction?(默认 BIDIRECTIONAL),
  road_start_m?/road_end_m?(必须成对), label?}`；端点必须是本场地已登记节点，`from != to`，
  不能从 EXIT 出发，道路段非空且 ≤1000 米；
- 成功返回该场地的**完整统一快照**（结构同 `GET .../{id}`），`venue.status = "ENABLED"`。
- 同 id 场地重复登记 → `409 GUIDANCE_VENUE_EXISTS`。

增量登记（可选）：`POST /api/guidance/venues` 只给 `{"id":"V2","name":"..."}` 创建 `DRAFT`；
然后 `POST /api/guidance/venues/V2/nodes`、`POST .../channels` 逐个加布局；
`POST /api/guidance/venues/V2/enable` 校验至少 1 WAIT、1 EXIT、1 通道后置为 `ENABLED`。
启用后再改布局 → `409 VENUE_LAYOUT_FROZEN`。

### 4.2 场地列表 / 统一现场查询

```bash
GET /api/guidance/venues
GET /api/guidance/venues/V1
```

`GET /api/guidance/venues/{id}` 在同一快照中返回：

```json
{
  "venue": {"id": "V1", "name": "...", "status": "ENABLED"},
  "limits": {"max_waiting_points": 7, "max_exits": 3, "max_active_groups": 5},
  "nodes": [
    {
      "id": "W", "node_type": "WAIT", "capacity": 2, "label": "...",
      "occupied_headcount": 0, "reserved_headcount": 2, "available_headcount": 0,
      "groups_confirmed_here": [{"group_id": "GA", "headcount": 2, "status": "ADMITTED"}],
      "delivered_groups": []
    },
    {"id": "X", "node_type": "EXIT", "capacity": null,
     "occupied_headcount": 0, "reserved_headcount": 0, "available_headcount": null,
     "delivered_groups": [{"group_id": "GB", "headcount": 2}]}
  ],
  "channels": [
    {
      "id": "CH_WX", "from_node_id": "W", "to_node_id": "X", "direction": "ONE_WAY",
      "road_linked": true, "road_start_m": 0, "road_end_m": 2,
      "road_open": true, "meter_states": {"0": "OPEN", "1": "OPEN"},
      "non_open_meters": null, "usable_now": true,
      "allowed_moves": [{"from_node_id": "W", "to_node_id": "X"}],
      "pending_command_id": null
    }
  ],
  "groups": [
    {"id": "GA", "headcount": 2, "entry_node_id": "E", "exit_node_id": "X",
     "last_confirmed_node_id": "W", "status": "ADMITTED",
     "pending_command_id": "CMD_...", "created_at": "...", "delivered_at": null}
  ],
  "commands": [ { "id": "CMD_...", "group_id": "GA", "channel_id": "CH_WX",
                  "from_node_id": "W", "to_node_id": "X", "headcount": 2,
                  "status": "PENDING", "operation_id": "OP-D1",
                  "receipt_result": null, "receipt_confirmed_by": null, ... } ],
  "pending_commands": [ ... ],
  "occupancy": {"by_node": {"E": {"occupied_headcount": 2, "reserved_headcount": 0},
                            "W": {"occupied_headcount": 0, "reserved_headcount": 2}},
                "active_group_count": 1, "active_group_limit": 5},
  "guarantee": {
    "value": 1,
    "scenarios": [
      {"index": 0, "settlements": [{"command_id": "CMD_...", "result": "RETURNED"}],
       "immediate_delivered": 0, "max_deliverable": 1}
    ]
  },
  "guaranteed_deliverable": 1,
  "next_actions": [
    {"action_id": "GA|CH_WX|W->X", "group_id": "GA", "channel_id": "CH_WX",
     "from_node_id": "W", "to_node_id": "X", "headcount": 2,
     "checks": {"group_free": true, "channel_free": true, "position_confirmed": true,
                "direction_allowed": true, "road_open": true,
                "destination_capacity": true, "guarantee_non_decrease": true},
     "guaranteed_before": 1, "guaranteed_after": 1}
  ],
  "snapshot_at": "2026-12-04T..."
}
```

引导员轮询这一个接口即可同时看到：各组最后确认位置、未决指令、各点已占/预留人数、
当前保证送达组数、现在可下发的下一步。

### 4.3 接纳新小组（使用调用方操作编号）

`POST /api/guidance/venues/{venue_id}/groups`

```bash
curl -s -X POST http://127.0.0.1:8080/api/guidance/venues/V1/groups \
  -H 'Content-Type: application/json' -d '{
    "operation_id": "OP-ADM-GA",
    "id": "GA",
    "headcount": 2,
    "entry_node_id": "E",
    "exit_node_id": "X"
  }'
```

- `operation_id` **必填**，在场地内唯一；`id` 可省略（服务生成 `GRP_<hex>`）。
- 成功返回 `{"group": {...}, "guaranteed_deliverable": N, "guarantee": {...}}`。
- 用**相同 `operation_id` + 相同请求内容**原样重送：返回首次成功响应（结构逐字段一致）。
- 同号但内容（规范化 JSON 哈希）不同 → `409 GUIDANCE_OPERATION_CONFLICT`。
- 失败的接纳不写操作记录、不占任何状态；修正后可用同一操作号重试。
- 常见拒绝：`VENUE_NOT_ENABLED`、`GROUP_EXISTS`、`VENUE_GROUP_LIMIT`（第 6 组）、
  `WAITPOINT_CAPACITY_EXCEEDED`（入口占位超员）、`ADMISSION_NOT_GUARANTEED`（无法保证全部送达）。

### 4.4 下发通行指令（使用调用方操作编号）

`POST /api/guidance/venues/{venue_id}/commands`

```bash
curl -s -X POST http://127.0.0.1:8080/api/guidance/venues/V1/commands \
  -H 'Content-Type: application/json' -d '{
    "operation_id": "OP-DISP-1",
    "group_id": "GA",
    "channel_id": "CH_EW",
    "from_node_id": "E"
  }'
```

- `from_node_id` 必须等于该组**最后确认位置**，且是通道端点；
  `ONE_WAY` 通道还必须与登记方向一致；`BIDIRECTIONAL` 按 `from` 自动解析 `to`
  （可带 `to_node_id` 做交叉校验）。
- 若目的地是 EXIT，必须等于该组登记的 `exit_node_id`，否则 `EXIT_NOT_DESIGNATED`。
- 道路关联通道此刻非全 `OPEN` → `ROAD_SEGMENT_NOT_OPEN`（`details.meter_states` 给出每米状态）。
- 组已有未决指令 → `GROUP_ALREADY_IN_TRANSIT`；通道已有未决指令（含反向）→ `CHANNEL_BUSY`。
- 目的 WAIT 容量不足 → `WAITPOINT_CAPACITY_EXCEEDED`。
- 保证数下降 → `GUARANTEE_WOULD_DROP`（见第 2 节）。
- 成功返回 `{"command": {...PENDING...}, "group": {...}, "guaranteed_deliverable": G_after,
  "guarantee_before": G_before, "guarantee_after": {...}}`，并持久化操作编号与响应供重放。

### 4.5 引导员回执（已抵达 / 已退回）

`POST /api/guidance/commands/{command_id}/receipts`

```bash
# 已抵达目的点（若目的是指定出口则小组送达）
curl -s -X POST http://127.0.0.1:8080/api/guidance/commands/CMD_xxx/receipts \
  -H 'Content-Type: application/json' \
  -d '{"result": "ARRIVED", "confirmed_by": "引导员-小周", "note": "全组通过"}'

# 或确认已退回出发点
curl -s -X POST http://127.0.0.1:8080/api/guidance/commands/CMD_xxx/receipts \
  -H 'Content-Type: application/json' \
  -d '{"result": "RETURNED", "confirmed_by": "引导员-小周"}'
```

`result` 接受 `ARRIVED/ARRIVE/REACHED` 与 `RETURNED/RETURN/BACK` 等别名。
返回 `{"command": {...}, "group": {...}, "replayed": false}`；重复相同回执返回 `replayed: true`
且状态不再变化；冲突结果 → `409 RECEIPT_CONFLICT`；未知指令 → `404 COMMAND_NOT_FOUND`。
**回执不检查道路当前状态**，所以封路期间旧指令的两种实际结果都能入账。

> 所有 POST 也继续支持现有 `Idempotency-Key: <key>` 请求头（或 body 内 `idempotency_key`）的
> 传输层幂等；导行业务自身的 `operation_id` 是题目要求的、按场地隔离的操作编号。两者可独立使用。

### 4.6 与现有道路接口的衔接（道路通道 OPEN 的来源）

道路通道引用的米段状态完全由现有沟槽后端决定，典型准备流程与 README 相同：

```bash
curl -s -X POST .../api/contractors   -d '{"id":"C_G","name":"导行配套队"}'
curl -s -X POST .../api/occupancies   -d '{"id":"OCC_0_3","contractor_id":"C_G","start_m":0,"end_m":3}'
curl -s -X POST .../api/completions   -d '{"id":"CMP_0_3","contractor_id":"C_G","start_m":0,"end_m":3,"retest_value":0.5}'
curl -s -X POST .../api/inspections   -d '{"id":"INS_CLEAR","start_m":0,"end_m":3,"result":"CLEAR","inspector":"巡检"}'
curl -s -X POST .../api/acceptances    -d '{"id":"ACC_0_3","start_m":0,"end_m":3}'
curl -s -X POST .../api/road-receipts  -d '{"acceptance_id":"ACC_0_3","action":"OPEN","confirmed_by":"吴师傅"}'
# 此后 [0,3) 三米 access.state 均为 OPEN，引用 [0,1)/[1,2)/[0,3) 的通道才可下发。
# 临时关停：
curl -s -X POST .../api/road-receipts -d '{"acceptance_id":"ACC_0_3","action":"CLOSE","confirmed_by":"吴师傅"}'
```

沉降巡检更正、缺陷/重开等任何会改变米状态的既有操作，都会被导行快照与下发闸门实时看到。

---

## 5. 错误码一览（导行新增）

| HTTP | code | 触发条件 |
|---|---|---|
| 400 | `VALIDATION_ERROR` / `INVALID_JSON` | 字段缺失/类型错、区间或方向非法等 |
| 404 | `GUIDANCE_VENUE_NOT_FOUND` / `GUIDANCE_NODE_NOT_FOUND` / `GROUP_NOT_FOUND` / `CHANNEL_NOT_FOUND` / `COMMAND_NOT_FOUND` | 引用不存在 |
| 409 | `GUIDANCE_VENUE_EXISTS` / `GUIDANCE_NODE_EXISTS` | id 冲突 |
| 409 | `VENUE_LIMIT_EXCEEDED` | 超过 7 WAIT / 3 EXIT |
| 409 | `VENUE_GROUP_LIMIT` | 已达 5 个未送达小组 |
| 409 | `VENUE_LAYOUT_FROZEN` | 启用后改布局 |
| 409 | `VENUE_LAYOUT_INCOMPLETE` / `VENUE_NOT_ENABLED` | 草稿未启用或缺布局 |
| 409 | `WAITPOINT_CAPACITY_EXCEEDED` | 入口/目的点人数超容量 |
| 409 | `GROUP_EXISTS` | 场地内小组 id 重复 |
| 409 | `CHANNEL_ENDPOINT_MISMATCH` / `CHANNEL_DIRECTION_NOT_ALLOWED` | 方向/端点不符 |
| 409 | `GROUP_POSITION_MISMATCH` | 下发起点不是最后确认位置 |
| 409 | `EXIT_NOT_DESIGNATED` | 指令目的地是别的出口 |
| 409 | `ROAD_SEGMENT_NOT_OPEN` | 道路关联米段未全部 OPEN（含每米状态） |
| 409 | `GROUP_ALREADY_IN_TRANSIT` / `CHANNEL_BUSY` / `COMMAND_RESOURCE_CONFLICT` | 资源被未决指令占用 |
| 409 | `GUARANTEE_WOULD_DROP` | 下发会使保证送达组数下降（含安全提示） |
| 409 | `ADMISSION_NOT_GUARANTEED` | 接纳后不能保证所有组到达指定出口 |
| 409 | `RECEIPT_CONFLICT` | 不同回执结果试图覆盖首次结果 |
| 409 | `GUIDANCE_OPERATION_CONFLICT` | 同操作编号改内容 |

---

## 6. 演示脚本展示的两个关键画面

`python3 sample_guidance.py`（45 项检查）用一个真实 HTTP 服务和全新 SQLite 自动跑完：

### 画面 A：表面有空位、走过去却卡死其他组的指令（交叉锁）

小场地 `V_TRAP`：

```
E(容量10) --CH_EW 单向--> W(容量2) --CH_WQ 单向--> Q(容量2) --CH_QX 单向--> X(GA 指定出口)
                                          ^                    |
                                          └──── CH_QW 单向 ────┘
Q 是 GB 的登记入口；GB(2人) 指定出口 Y，路线 Q --CH_QW--> W --CH_WY--> Y
```

- 接纳 `GA(2,E→X)` 与 `GB(2,Q→Y)` 后，保证数 `G=2`，查询的唯一下一步是 **`GB Q→W`**。
- 诱惑指令 **`GA E→W`** 下发时，W 点容量 2、已占 0、预留 0，本地占用检查完全通过；
  但把它纳入未决后枚举两种落定：`RETURNED` 回到原状态仍可送 2 组；`ARRIVED` 后
  GA 占满 W、GB 占满 Q，而两人各需进入对方占满的节点（W→Q / Q→W 都因容量不足），
  形成循环死锁，最坏只能送 **0** 组 → 服务返回 `GUARANTEE_WOULD_DROP (2→0)` 并提示安全动作。
- 按提示先放 GB：`Q→W` 回执抵达、`W→Y` 回执送达；再放 GA 沿 `E→W→Q→X` 逐段结清，两组全部送达。

### 画面 B：关停发生在下发与回执之间

场地 `V_ROAD` 的 `CH_R1`（W_A→X，对应道路 `[0,1)`）与 `CH_R2`（W_B→X，对应 `[1,2)`）
由现有沟槽接口把 `[0,3)` 验收并确认 OPEN 后才可下发；另有独立通道 `CH_SC`（W_C→X）不依赖路面。

1. GA、GB 分别先到 W_A、W_B；GD 在 E_C 待命。
2. 同时下发 `GA W_A→X`（CH_R1）与 `GB W_B→X`（CH_R2）——资源不共享，两条指令同时 PENDING。
3. 维护者对 `ACC_G_0_3` 登记 `CLOSE`，道路三米立即变为 `CLOSED`（导行查询同一快照显示两通道 `usable_now=false`，但两条未决指令仍在）。
4. 对旧指令分别回执 **`ARRIVED`（GA 送达）** 与 **`RETURNED`（GB 退回 W_B）**——关停后两种实际结果都被接受。
5. 此时对 CH_R2 的**新**下发被 `ROAD_SEGMENT_NOT_OPEN` 拒绝；GD 走独立通道 `E_C→W_C→X` 正常送达。
6. GB 唯一出口方向随道路关停而无路，查询保证数变 0、下一步只剩合法退回 `W_B→E_B`；
   此时再接纳 GE 被 `ADMISSION_NOT_GUARANTEED (1/2)` 暂停——但仍能移动的 GD 已继续完成导行。
7. 脚本还会杀掉服务进程、用同一 SQLite 文件重启：V_RESTART 中那张 PENDING 指令仍在，重启后回执与后续下发照常完成。

---

## 7. 并发、一致性与持久化实现要点

- 所有导行业务表在同一个 SQLite 文件、同一个 `Database`（WAL、`busy_timeout=30s`）上；
  写事务统一 `BEGIN IMMEDIATE`，并发写线性化；`guidance_commands` 上对
  `(venue_id, group_id)` 与 `(venue_id, channel_id)` 的 PENDING 部分唯一索引提供数据库级资源兜底。
- 操作编号幂等记录 `guidance_operations` 与业务变更在同一事务提交；进程内无需保留业务状态。
- 统一查询使用单连接只读事务快照；下发/接纳在单个立即写事务内完成「读道路状态 + 规则计算 + 写指令/小组/操作」，
  与道路 `OPEN/CLOSE`、巡检失效、缺陷重开等写事务串行化，杜绝矛盾状态。
- 保证算法是纯函数、无外部依赖、有界搜索；场地规模上限保证延迟（最大规模约 5 ms 单次评估）。
- 重启验证：`tests/test_guidance.py::test_pending_commands_and_operations_survive_service_restart`
  用同一 DB 文件重建服务对象；`sample_guidance.py` 用真实子进程杀/启验证。
