# 预制铺板批次追溯 HTTP 接口（Paving）

在现有「共用沟槽分段恢复与履约担保后端」同一进程、同一 SQLite 数据库上新增的一层**预制铺面板批次追溯**能力。
它解决的问题是：两批外观相同的铺面板混堆在少量堆位上，现场只记录“搬了几块”，签收单（凭据）事后才补齐；
当一批板被隔离时，道路管理方需要知道**哪些已铺米位仍然可以验收**，以及**最多要准备替换多少块板**。

- 实现：`road_trench/paving_solver.py`（纯批次分配求解器，无 IO 依赖）、
  `road_trench/paving.py`（工单/移动/凭据/批次服务与材料条件）、
  `road_trench/storage.py`（`paving_*` 表）、
  `road_trench/service.py`（验收材料条件闸门与米快照联动）、
  `road_trench/server.py`（路由与装配）。
- 自动化测试：`tests/test_paving.py`（24 个用例：纯求解器、服务规则、验收联动、并发不变量、重启持久化、HTTP）。
- 可复现演示：`python3 sample_paving.py`（真实子进程 HTTP 服务 + 全新 SQLite，含重启，30 项检查）。

所有响应沿用现有信封：成功 `{"ok": true, "data": {...}}`，失败
`{"ok": false, "error": {"code": "...", "message": "...", "details": {...}}}`。

---

## 1. 领域模型与硬限制

| 对象 | 说明 |
|---|---|
| 铺板工单 `work order` | 管理方开立，登记**纳管整数米位**、**堆位**、**批次**和每批板最初在各堆位的数量。工单 id 全局唯一。 |
| 米位 `meter` | 整数米桩；**每米安装一块板**。一个米位至多属于一个工单；已存在有效验收的米位不能加入新工单。 |
| 堆位 `stack` | 板的堆放位置，只观察实物总数，不区分板的个体身份。堆位 id 在工单内唯一。 |
| 批次 `batch` | 一工单 **1 或 2 个**批次；初始状态 `PENDING`（待放行），可登记 `RELEASED`（放行）或 `QUARANTINED`（隔离），隔离后可重新放行。 |
| 移动 `movement` | 按现场实际先后登记的一次实物移动，见下。 |
| 凭据 `evidence` | 核验人对已登记移动补交的凭据：指明其中**某一批恰有多少块**；可撤销。 |

每个工单的硬限制：**最多 2 个批次、4 个堆位、板总数 1..16 块**（纳管米位数也不超过 16）。
批次和板总数在工单生命周期内保持不变。

### 三种移动（每次登记给出起点、终点和块数）

| kind | 起点 → 终点 | 数量规则 |
|---|---|---|
| `TRANSFER` | 堆位 → 堆位 | 任意正整数，不能超过起点实际库存 |
| `INSTALL` | 堆位 → 空米位 | 恒为 1 块；目标米位必须为空 |
| `REMOVE` | 米位 → 堆位 | 恒为 1 块；拆回的是该米位原来那块板（其批号随板一起退回） |

不允许米位 → 米位直接移动。每次移动都不能超出来源实际库存，否则返回
`409 PAVING_STOCK_INSUFFICIENT`（空米位拆板为 `PAVING_METER_EMPTY`、向已占米位安装为
`PAVING_METER_OCCUPIED`）。

### 凭据规则

- 一条凭据挂在一条已登记移动上，声明 `{batch_id, quantity}`：该移动中这批板**恰好**有这么多块。
- 同一移动的同一批次至多一条 `VALID` 凭据（重复补交返回 `409 PAVING_EVIDENCE_EXISTS`，需先撤销）。
- 凭据数量不能超过移动块数；同一移动各批凭据数量之和也不能超过移动块数
  （`400 PAVING_EVIDENCE_QUANTITY_INVALID`）。
- 把所有仍有效的凭据放回移动实际发生的位置后，**必须至少存在一种符合完整记录的批次分配**。
  新增凭据若导致无解，返回 `409 PAVING_EVIDENCE_INFEASIBLE` 并回滚，**原状态完整保留**。
- 撤销只把凭据置为 `REVOKED`（历史行保留），同一 `(移动, 批次)` 随后可以重新补交；撤销约束只会减少
  限制，永远不会让记录变得无解。
- “同一块板在一次移动中只能去一个地方”由求解器按**每批可用库存 + 每米一块**精确保证。

### 操作编号幂等

工单内的每一次变更（登记移动、补交/撤销凭据、批次放行/隔离）都必须带调用方 `operation_id`：

- 同 `(工单, operation_id)` + 同内容：返回首次结果（重放，不重复生效）；
- 同 `operation_id` + 不同内容或不同种类：`409 PAVING_OPERATION_CONFLICT`。

工单创建走全局 `Idempotency-Key` 请求头 / `idempotency_key` 字段机制（与既有接口一致）。

---

## 2. 批次分配求解与材料条件

### 2.1 求解器（`road_trench/paving_solver.py::analyze`）

状态只记录**每个位置上每批板各有多少块**（不追踪个体身份）。从初始堆位库存出发，按移动顺序做记忆化
深度优先枚举：

1. 对每条移动，先由其有效凭据确定“固定批数量”，其余块在各批次间枚举所有非负拆分；
2. 任一批的取出量不能超过起点该批当前数量；`INSTALL` 要求目标米位为空，`REMOVE` 要求米位上恰有一块；
3. 走完全部移动的状态即为一个**可行终态**；没有任何终态即记录无解。

工单上限（2 批、4 堆、16 板）使状态空间很小，枚举是精确的。查询接口基于全部可行终态同时计算：

- 每个已铺米位的**可能批号** `possible_batch_ids`（在某个可行终态中该米位出现过的批次）；
- 未放行（`PENDING` 或 `QUARANTINED`）批次在当前已铺米位合计占板数的**最小值/最大值**
  `unreleased_installed.min/max`——上下界按整份记录能同时成立的分配计算；
- `max_replacement_slabs` 即上述最大值：隔离场景下**最多要准备的替换板数**；
- 各堆位的**实物总数**（与批次无关，由移动账本直接重放，确定值）。

### 2.2 材料条件与验收联动

纳管米位只有在**已安装且所有可能批次均已放行**时才满足**材料条件**：

- 未安装：不满足；
- 已安装但某个可能批号未放行：不满足，`blocking_batch_ids` 列出阻断批次；
- 已安装且可能批号全部 `RELEASED`：满足。

与既有验收规则的衔接：

- **新建验收**：`POST /api/acceptances` 对区间内每个纳管米位检查材料条件，不满足时在 `issues` 中给出
  `PAVING_MATERIAL_NOT_READY`，整体返回 `409 ACCEPTANCE_NOT_READY`。未纳管米位完全按原规则办理。
- **既有有效验收**：任何铺板变更（移动、凭据补交/撤销、放行/隔离）提交后，若使某纳管米位失去材料条件，
  覆盖该米位的 `VALID` 验收及其开放计划在**同一事务内**立即置为 `INVALID`
  （原因 `PAVING_MATERIAL_CONDITION_LOST`）。
- **历史保留**：已经发生的 `OPEN/CLOSE` 通行回执和全部担保台账/已释放金额不删除、不回滚；
  材料条件恢复后必须**重新验收**才能再次开放，且原始担保不会重复释放。
- **并发**：所有写事务使用 `BEGIN IMMEDIATE` 串行化。验收与材料变更并发时，任何已提交状态都不会留下
  “材料不合格却仍有效”的验收——要么验收先提交而后被失效事务置无效，要么失效先线性化而验收被拒绝。
- 米快照 `GET /api/meters/{m}` 新增 `paving` 段（未纳管为 `null`）及
  `access.paving_managed` / `access.paving_material_condition_satisfied` 标志，道路接口随之反映通行变化。

---

## 3. 运行与测试

```bash
# 要求 Python 3.10+，仅标准库
cd /workspace

# 启动（与原有沟槽/导行服务同一个进程/数据库）
python3 -m road_trench.server \
  --db /workspace/data/road.db \
  --host 127.0.0.1 --port 8080 --rate 100

# 全部自动化测试（24 个既有 + 24 个铺板，共 48 个）
python3 -m unittest discover -s /workspace/tests -v

# 仅铺板测试
python3 -m unittest tests.test_paving -v

# 可复现演示（自建临时库、真实子进程、含重启）
python3 sample_paving.py
# 期望末尾：== 完成：30 项检查，失败 0 项 == / PAVING SAMPLE OK
```

所有数据保存在同一个 SQLite 文件中；工单、移动、凭据和操作编号在服务进程重启后继续可用。

---

## 4. HTTP 接口

### 4.1 开立铺板工单

`POST /api/paving/work-orders`

```bash
curl -s -X POST http://127.0.0.1:8080/api/paving/work-orders \
  -H 'Content-Type: application/json' -d '{
    "id": "WO_MIX",
    "name": "混放铺板工单",
    "meters": [10, 11],
    "stacks": [
      {"stack_id": "S1", "label": "主堆位"},
      {"stack_id": "S2", "label": "备用堆位"}
    ],
    "batches": [
      {"batch_id": "B1", "label": "批号一"},
      {"batch_id": "B2", "label": "批号二"}
    ],
    "initial_stock": [
      {"batch_id": "B1", "stack_id": "S1", "quantity": 1},
      {"batch_id": "B2", "stack_id": "S2", "quantity": 2}
    ]
  }'
```

- `meters`：1..16 个互不重复的非负整数（也支持 `{"meter": 10}` 对象形式）；
- `stacks`：1..4 个，字符串 id 或 `{"stack_id", "label?}`；
- `batches`：1..2 个，字符串 id 或 `{"batch_id", "label?}`；
- `initial_stock`：每项 `{batch_id, stack_id, quantity(>0)}`，引用的批次/堆位必须已声明，
  每个声明批次至少一块，全部数量之和 1..16；
- 米位已被其他工单纳管 → `409 PAVING_METER_ALREADY_MANAGED`；
  米位已存在有效验收 → `409 PAVING_METER_HAS_VALID_ACCEPTANCE`；
  超限 → `400 PAVING_LIMIT_EXCEEDED`。
- 响应即工单完整快照（见 4.6）。

### 4.2 登记一次移动

`POST /api/paving/work-orders/{work_order_id}/movements`

```bash
# 堆位间搬运
curl -s -X POST http://127.0.0.1:8080/api/paving/work-orders/WO_MIX/movements \
  -H 'Content-Type: application/json' -d '{
    "operation_id": "OP-MIX", "id": "MV_MIX",
    "from_stack": "S2", "to_stack": "S1", "quantity": 1
  }'

# 从堆位取一块安装到空米位（quantity 隐含为 1）
curl -s -X POST http://127.0.0.1:8080/api/paving/work-orders/WO_MIX/movements \
  -H 'Content-Type: application/json' -d '{
    "operation_id": "OP-I10", "id": "MV_I10",
    "from_stack": "S1", "to_meter": 10
  }'

# 从米位拆一块退回堆位
curl -s -X POST http://127.0.0.1:8080/api/paving/work-orders/WO_MIX/movements \
  -H 'Content-Type: application/json' -d '{
    "operation_id": "OP-RM", "id": "MV_RM",
    "from_meter": 10, "to_stack": "S2"
  }'
```

端点字段支持扁平形式（`from_stack/to_stack/from_meter/to_meter`），也支持嵌套对象：
`"from": {"type": "STACK", "stack_id": "S1"}`、`"to": {"type": "METER", "meter": 10}`。
`id` 可省略（服务端生成）。响应包含 `movement`、本次失效的 `invalidated_acceptance_ids`
和变更后的工单快照 `work_order`。

### 4.3 补交凭据

`POST /api/paving/work-orders/{work_order_id}/evidence`

```bash
curl -s -X POST http://127.0.0.1:8080/api/paving/work-orders/WO_MIX/evidence \
  -H 'Content-Type: application/json' -d '{
    "operation_id": "OP-EVID-I10",
    "movement_id": "MV_I10",
    "batch_id": "B1",
    "quantity": 1,
    "note": "签收单 #4471"
  }'
```

无解时返回 `409 PAVING_EVIDENCE_INFEASIBLE` 且不留任何痕迹；成功响应含 `evidence`、
`invalidated_acceptance_ids` 和最新工单快照。

### 4.4 撤销凭据

`POST /api/paving/evidence/{evidence_id}/revoke`

```bash
curl -s -X POST http://127.0.0.1:8080/api/paving/evidence/12/revoke \
  -H 'Content-Type: application/json' -d '{
    "work_order_id": "WO_MIX",
    "operation_id": "OP-REVOKE-1",
    "note": "签收单作废"
  }'
```

凭据主键 `evidence_id` 来自查询响应中的 `evidence[].id`；body 必须带 `work_order_id` 用于操作编号作用域。
重复撤销返回 `409 PAVING_EVIDENCE_ALREADY_REVOKED`。

### 4.5 批次放行 / 隔离 / 重新放行

`POST /api/paving/work-orders/{work_order_id}/batches/{batch_id}/status`

```bash
curl -s -X POST http://127.0.0.1:8080/api/paving/work-orders/WO_MIX/batches/B2/status \
  -H 'Content-Type: application/json' -d '{"operation_id": "OP-Q1", "status": "QUARANTINED"}'
```

`status` 接受 `RELEASED`（别名 `RELEASE/PASS/CLEARED`）或 `QUARANTINED`
（别名 `QUARANTINE/ISOLATE/HOLD/BLOCKED`）。响应给出 `batch`、`previous_status`、
本次失效的验收 id 和最新工单快照。

### 4.6 查询工单

`GET /api/paving/work-orders` 列出工单；`GET /api/paving/work-orders/{work_order_id}` 返回单一快照：

```json
{
  "work_order": {"id": "WO_MIX", "status": "OPEN", "...": "..."},
  "limits": {"max_stacks": 4, "max_batches": 2, "max_slabs": 16},
  "stacks": [
    {"stack_id": "S1", "label": "主堆位", "physical_total": 0},
    {"stack_id": "S2", "label": "备用堆位", "physical_total": 1}
  ],
  "meters": [
    {"meter": 10, "installed": true, "possible_batch_ids": ["B1"],
     "satisfied": true, "blocking_batch_ids": [],
     "unreleased_min": 0, "unreleased_max": 0},
    {"meter": 11, "installed": true, "possible_batch_ids": ["B2"],
     "satisfied": false, "blocking_batch_ids": ["B2"],
     "unreleased_min": 1, "unreleased_max": 1}
  ],
  "batches": [
    {"batch_id": "B1", "status": "RELEASED", "released": true},
    {"batch_id": "B2", "status": "PENDING", "released": false}
  ],
  "initial_stock": [{"batch_id": "B1", "stack_id": "S1", "quantity": 1}],
  "movements": [{"movement_id": "MV_I10", "kind": "INSTALL", "...": "..."}],
  "evidence": [{"id": 1, "movement_id": "MV_I10", "batch_id": "B1",
                "quantity": 1, "status": "VALID"}],
  "installed_meters": [
    {"meter": 10, "possible_batch_ids": ["B1"], "unreleased_min": 0, "unreleased_max": 0},
    {"meter": 11, "possible_batch_ids": ["B2"], "unreleased_min": 1, "unreleased_max": 1}
  ],
  "unreleased_installed": {"min": 1, "max": 1},
  "max_replacement_slabs": 1,
  "feasible": true,
  "released_batch_ids": ["B1"]
}
```

米快照 `GET /api/meters/{meter}` 对纳管米位额外返回：

```json
{
  "access": {
    "state": "CLOSED_NO_VALID_ACCEPTANCE",
    "paving_managed": true,
    "paving_material_condition_satisfied": false
  },
  "paving": {
    "work_order_id": "WO_MIX",
    "meter": 11,
    "installed": true,
    "possible_batch_ids": ["B2"],
    "satisfied": false,
    "blocking_batch_ids": ["B2"],
    "unreleased_min": 1,
    "unreleased_max": 1
  }
}
```

### 4.7 接口一览

| 方法 | 路径 | 作用 |
|---|---|---|
| POST | `/api/paving/work-orders` | 开立铺板工单（支持 `Idempotency-Key`） |
| GET | `/api/paving/work-orders` | 工单列表 |
| GET | `/api/paving/work-orders/{id}` | 工单快照：堆位实物总数、米位可能批号、未放行上下界、替换板上限 |
| POST | `/api/paving/work-orders/{id}/movements` | 登记搬运/安装/拆回（`operation_id` 幂等） |
| POST | `/api/paving/work-orders/{id}/evidence` | 补交移动凭据（无解拒绝并保留原状态） |
| POST | `/api/paving/evidence/{evidence_id}/revoke` | 撤销一条凭据 |
| POST | `/api/paving/work-orders/{id}/batches/{batch_id}/status` | 放行/隔离/重新放行 |

---

## 5. 端到端小样例：补证如何改变两处米位的验收资格

初始：`S1 = [B1×1]`，`S2 = [B2×2]`，米位 10、11 纳管，两批均待放行。

1. `MV_MIX`：`S2 -> S1` 搬 1 块（无凭据），`S1` 成为 B1/B2 混堆；
2. `MV_I10`：`S1 -> 米位10` 装 1 块；`MV_I11`：`S1 -> 米位11` 装 1 块；
3. 此时两处米位的可能批号都是 `[B1, B2]`，材料条件均不满足，两米验收被
   `ACCEPTANCE_NOT_READY / PAVING_MATERIAL_NOT_READY` 拒绝，`max_replacement_slabs = 2`；
4. 放行 B1 后，补交凭据 `MV_I10 中 B1 恰 1 块`：
   - 米位 10 可能批号收敛为 `[B1]`（已放行）→ **材料条件满足，单米验收通过**；
   - 米位 11 被迫为 `[B2]`（仍待放行）→ **材料条件不满足，验收继续被拒**；
   - `unreleased_installed = {min: 1, max: 1}`，最多准备替换板数降到 **1**；
5. 放行 B2 后米位 11 恢复，两米验收通过；若随后隔离 B2，覆盖米位 11 的有效验收和开放计划在同一事务
   失效，历史 OPEN 回执与担保账项保留，重新放行并重新验收后才能再次开放。

该流程在 `sample_paving.py` 与 `tests/test_paving.py::PavingAcceptanceIntegrationTests
::test_late_evidence_changes_acceptance_eligibility_of_two_meters` 中自动化演示。
