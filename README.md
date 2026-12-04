# 共用沟槽分段恢复与履约担保后端

一个仅依赖 Python 标准库的 HTTP 后端，用于管理多个市政承包队共用的人行道沟槽：

- 沟槽按整数米桩的**半开区间** `[start_m, end_m)` 管理，即包含米段 `start_m ... end_m-1`。
- 多个承包队可以同时占用同一个米段；路面和通行状态按米段聚合，不按承包队重复开一次路面。
- 施工队提交完工区间和复测值。
- 分段验收要求区间内每个获准占用的承包队都有覆盖该米段的完工报告，并且存在覆盖该米段、在最新失效事件之后的有效 `CLEAR` 巡检。
- 占用时按“每队每米固定担保额”建立原始担保账户；分段验收按 `(承包队, 米)` 只释放一次。
- 验收后的缺陷可确认为承包队责任或公共地基沉降；支持冻结未退担保、追加一次原米额担保、多项缺陷去重、复核改判、未清追加撤销和已交追加转可退债权。
- 维护者确认实际 `OPEN/CLOSE` 回执；开放必须满足验收有效且无已确认重开。
- 迟到巡检发现未解决沉降时，验收和计划开放在同一事务内失效；历史通行事件保留。复核为误报后也必须重新巡检并重新验收。
- 所有状态保存在 SQLite 文件中，进程重启后可继续处理；并发写通过 `BEGIN IMMEDIATE`、WAL、唯一约束和进程内幂等键锁保证一致性。
- 在同一后端上新增**现场导行**子系统（`road_trench/guidance.py`，详见 [GUIDANCE.md](GUIDANCE.md)）：
  预登记最多 7 个入口/等候点、3 个出口和通道方向（通道可关联道路非空米段且须全段 `OPEN`）；
  小组同进同出、操作编号幂等；指令单组单通道，下发后保留组/通道（含反向）/目的预留/出发点占用；
  回执 `ARRIVED/RETURNED` 首次生效、重放不重复、冲突不覆盖，未决指令不因重启或封路失效；
  以「每种未决落定结果下逐组合法通行的最多送达数」的最小值作为保证送达组数，
  接纳要求全员可达、下发要求保证数不下降，并在同一快照中给出各组位置、未决指令、占用/预留、保证数和可下发下一步。
- 在同一后端上新增**预制铺板批次追溯**子系统（`road_trench/paving.py` + `paving_solver.py`，详见 [PAVING.md](PAVING.md)）：
  铺板工单登记纳管整数米位（每米一块）、最多 4 个堆位、最多 2 个批次（板总数 ≤16）及初始堆位库存；
  按实际先后登记堆位间搬运、取板安装到空米位、拆板退回堆位，均不得超出来源库存；
  核验人可对移动补交/撤销“某批恰有几块”的凭据，凭据使整份记录无批次分配解时拒绝并保留原状态；
  精确枚举所有可行批次分配，给出各已铺米位可能批号与未放行批次占板的最小/最大值（即最多需备替换板数）；
  纳管米位须已安装且所有可能批次均放行才满足材料条件，材料失效在同一事务内使相关有效验收与开放计划失效
  （历史通行回执与担保账项保留），恢复后须重新验收；工单内变更用调用方操作编号幂等，全部状态随重启持久化。
- 在同一后端上新增**封道许可**子系统（`road_trench/permit.py` + `permit_solver.py`，详见 [PERMITS.md](PERMITS.md)）：
  登记单个施工区的双向步行连接图（沿街入口/对外出口，连接可为独立便道或关联道路非空米段，后者整段 OPEN 才可通行），
  配置在首批许可核发后固定；队伍提交含米段、班次数与开工窗口的占道申请，管理方整批核发时按申请 id 排序取
  开工班次字典序最小的可行错峰方案（同队同班不重叠、每个班次每处沿街入口都能走到出口），整批有解才发；
  新许可限当前班次起 24 班内、视野内有效许可与本批合计 ≤12、每申请仅核发一次；未开工可取消并释放预定班次；
  现场开工按当下道路状态与所有仍在施工的占道复核同队占用与沿街保通，失败保持待开工，实际占道持续到确认完工
  （可超预定窗口、跨重启），活跃封闭在米段查询与导行道路联动中即时生效，紧急关停不受保通阻拦。

## 运行

要求 Python 3.10+（开发验证使用 Python 3.11），无需安装第三方包。

```bash
cd /workspace
python3 -m road_trench.server \
  --db /workspace/data/road.db \
  --host 127.0.0.1 \
  --port 8080 \
  --rate 100
```

也可以直接运行脚本：`python3 /workspace/road_trench/server.py --port 8080`。

参数也可通过环境变量提供：

- `ROAD_TRENCH_DB`：SQLite 路径，默认 `data/road_trench.db`
- `ROAD_TRENCH_HOST`，默认 `127.0.0.1`
- `ROAD_TRENCH_PORT`，默认 `8080`
- `GUARANTEE_PER_METER`：每米固定担保额，默认 `100`（整数记账单位）

健康检查：

```bash
curl -s http://127.0.0.1:8080/api/health
```

所有成功响应使用：

```json
{"ok": true, "data": {...}}
```

错误响应使用：

```json
{"ok": false, "error": {"code": "ACCEPTANCE_NOT_READY", "message": "...", "details": {...}}}
```

POST 请求支持 `Idempotency-Key: <key>` 请求头；相同键和相同请求体的重放返回首次响应。各创建接口也接受客户端指定的 `id` 和 `idempotency_key`。

## 可复现小样例与测试

### 并发分段验收 + 巡检更正

```bash
cd /workspace
python3 sample_concurrency.py
```

该脚本会：

1. 在临时目录启动真实 HTTP 服务（临时端口和全新 SQLite）；
2. 让甲、乙两队同时占用 `[0,4)`；
3. 用屏障同时发出 8 个重复、相邻、重叠的分段验收请求；
4. 再用屏障并发提交迟到的 `[0,2)` 未解决沉降巡检更正和两个重叠验收；
5. 断言失效、拒绝、只释放一次、历史 OPEN 记录保留、误报复核后必须重验重收；
6. 演示同队同米两项缺陷只追加一次、付款、最后一项改判后已交追加变成可退债权。

最近一次运行结果为 `41 项检查，失败 0 项`，并输出 `SAMPLE OK`。并发竞争的具体哪个验收先提交会有线性化顺序差异，但脚本断言的不变量确定。

### 重启继续处理

```bash
python3 verify_restart.py
```

该脚本启动第一个服务创建数据后终止进程，再用同一 SQLite 文件启动第二个服务，验证占用、验收、释放和余额仍在，并在重启后继续确认 OPEN 回执和缺陷追加。

### 现场导行（临时等候点调度）

```bash
python3 sample_guidance.py
```

该脚本在临时目录启动真实 HTTP 服务，用 45 项检查演示新增的现场导行接口（详见 [GUIDANCE.md](GUIDANCE.md)）：

1. 交叉锁小场地：一条表面上目的点还有空位、下发后最坏结果会卡死其他组的指令被
   `GUARANTEE_WOULD_DROP` 拒绝（保证送达组数 2→0），查询给出安全顺序；
2. 道路联动通道在指令下发与回执之间被 `CLOSE` 关停：旧指令仍可接受 `ARRIVED/RETURNED`，
   新道路下发被 `ROAD_SEGMENT_NOT_OPEN` 拒绝，独立通道上的其他组继续导行，无路组存在时暂停接纳；
3. 操作编号重放/同号改内容冲突、回执幂等/冲突、不共享资源指令同时在途、进程重启后未决指令仍可结清。

导行规则单元/HTTP 测试：

```bash
python3 -m unittest tests.test_guidance -v
```

### 预制铺板批次追溯（混堆补证与隔离替换）

```bash
python3 sample_paving.py
```

该脚本在临时目录启动真实 HTTP 服务（含一次进程重启），用 30 项检查演示铺板接口（详见 [PAVING.md](PAVING.md)）：

1. 两批外观相同的板混堆后铺到两处米位：无凭据时两处米位批号均不可区分、材料条件均不满足、最多备 2 块替换板；
2. 事后补证锁定第一处米位为已放行批次：该米位验收资格恢复、第二处米位被迫为待放行批次仍被拒绝，最坏替换数降为 1；
3. 隔离使有效验收与开放计划在同一事务失效而历史 OPEN 回执和担保账项保留，材料恢复后须重新验收且担保不重复释放；
4. 无解凭据被拒绝且原状态保留、操作编号重放/同号改内容冲突、库存与空米位校验、重启后工单/移动/凭据/操作编号继续可用。

铺板规则单元/HTTP 测试：

```bash
python3 -m unittest tests.test_paving -v
```

### 封道许可（错峰临时占道）

```bash
cd /workspace
python3 sample_permits.py
```

该脚本在临时目录启动真实 HTTP 服务（含一次进程重启），用 36 项检查演示封道许可接口（详见 [PERMITS.md](PERMITS.md)）：

1. 两条替代通路（各自关联一段道路米段，另有入口间独立便道）各自可封、但同班会完全断路，整批核发时求解器自动把两支队伍排到不同班次（字典序最小开工序列），无解批次一张不发；
2. 上一班超时未完工时，下一份许可到点开工被保通/同队复核拒绝且保持待开工，上一份确认完工后下一份才成功开工；实际占道可超预定窗口并跨重启持续，米段查询与导行道路联动即时反映封闭；
3. 未开工许可取消后释放预定班次并保留记录、操作编号重放/同号改内容冲突、24 班视野与 12 项上限、重启后状态完整保留。

封道许可规则单元/HTTP 测试：

```bash
python3 -m unittest tests.test_permits -v
```

导行接口一览（完整调用说明与保证算法见 [GUIDANCE.md](GUIDANCE.md)）：

| 方法 | 路径 | 作用 |
|---|---|---|
| POST | `/api/guidance/venues` | 一次性登记并启用场地完整布局（或仅建 DRAFT） |
| GET | `/api/guidance/venues` | 场地列表与计数 |
| GET | `/api/guidance/venues/{venue_id}` | 同一快照：各组位置、未决指令、点已占/预留、保证送达数、可下发下一步 |
| POST | `/api/guidance/venues/{venue_id}/nodes` | 草稿场地增加 WAIT/EXIT 节点（启用后冻结） |
| POST | `/api/guidance/venues/{venue_id}/channels` | 草稿场地增加通道（可关联非空道路米段） |
| POST | `/api/guidance/venues/{venue_id}/enable` | 校验并启用场地，布局随即固定 |
| POST | `/api/guidance/venues/{venue_id}/groups` | 接纳小组（调用方 `operation_id`；入口占位 + 全员可达保证） |
| POST | `/api/guidance/venues/{venue_id}/commands` | 下发一张单组单通道指令（占用/道路/资源/保证数不下降闸门） |
| POST | `/api/guidance/commands/{command_id}/receipts` | 回执 `ARRIVED` / `RETURNED`，首次结果为准 |

### 规则单元测试

```bash
python3 -m unittest discover -s /workspace/tests -v
```

## 接口一览

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/api/health` | 健康检查和当前每米担保额 |
| POST | `/api/contractors` | 登记承包队 |
| GET | `/api/contractors` | 承包队列表 |
| POST | `/api/occupancies` | 提交并确认一段占用，同时建立每米担保扣留 |
| GET | `/api/occupancies?contractor_id=` | 占用列表 |
| POST | `/api/completions` | 提交完工区间和复测值 |
| GET | `/api/completions?contractor_id=` | 完工报告列表 |
| POST | `/api/inspections` | 提交独立巡检结果 `CLEAR` / `SETTLEMENT_UNRESOLVED` |
| POST | `/api/inspections/{id}/correct` | 更正/替代某巡检；新结果为沉降时触发失效 |
| GET | `/api/inspections` | 巡检列表 |
| POST | `/api/acceptances` | 分段验收；满足条件时批准并释放首次队米担保 |
| GET | `/api/acceptances` | 验收列表及有效/失效状态 |
| POST | `/api/road-receipts` | 维护者确认实际 `OPEN` / `CLOSE` 回执 |
| POST | `/api/defects` | 提交缺陷；可直接带 `responsibility` 确认责任 |
| POST | `/api/defects/{id}/confirm` | 对已提交缺陷确认 `CONTRACTOR` 或 `PUBLIC_FOUNDATION` |
| GET | `/api/defects` | 缺陷列表 |
| GET | `/api/reopenings` | 重开单列表 |
| POST | `/api/reopenings/{id}/close` | 维护者确认重开区间已闭合 |
| POST | `/api/reviews` | 复核缺陷责任或巡检结论 |
| GET | `/api/reviews` | 复核记录 |
| POST | `/api/guarantee-payments` | 登记追加担保付款 |
| GET | `/api/guarantee-accounts?contractor_id=` | 队米担保账户和余额 |
| GET | `/api/ledger?contractor_id=&meter=&limit=` | 不可变担保台账 |
| GET | `/api/refund-claims` | 可退债权列表 |
| POST | `/api/refund-claims/{id}/settle` | 登记可退债权已退款 |
| GET | `/api/meters/{meter}` | 按单个整数米查询完整快照 |
| GET | `/api/segments/{start_m}/{end_m}` | 按半开米段查询，含每米状态和汇总 |
| GET | `/api/segments?start_m=0&end_m=4` | 同上的查询参数形式 |
| POST | `/api/paving/work-orders` | 开立预制铺板工单（纳管米位/堆位/批次/初始库存） |
| GET | `/api/paving/work-orders` | 铺板工单列表 |
| GET | `/api/paving/work-orders/{id}` | 工单快照：堆位实物总数、米位可能批号、未放行上下界、替换板上限 |
| POST | `/api/paving/work-orders/{id}/movements` | 登记堆位搬运/安装/拆回（调用方操作编号幂等） |
| POST | `/api/paving/work-orders/{id}/evidence` | 为已登记移动补交批次凭据（无解则拒绝并保留原状态） |
| POST | `/api/paving/evidence/{evidence_id}/revoke` | 撤销一条已录凭据 |
| POST | `/api/paving/work-orders/{id}/batches/{batch_id}/status` | 批次放行/隔离/重新放行 |
| POST | `/api/permits/zone` | 一次性登记施工区步行图（首批核发后固定） |
| GET | `/api/permits/zone` | 施工区快照与连接当前可用性 |
| POST | `/api/permits/applications` | 队伍提交占道申请 |
| GET | `/api/permits/applications` | 申请列表（可按 status 过滤） |
| GET | `/api/permits/applications/{id}` | 单个申请及其许可关联 |
| POST | `/api/permits/grants` | 整批核发相容许可（字典序最小错峰，调用方操作编号幂等） |
| GET | `/api/permits` | 许可列表（可按 status/contractor_id 过滤） |
| GET | `/api/permits/{id}` | 许可详情：预定班次、现场事件、是否实际占道 |
| POST | `/api/permits/{id}/start` | 现场报开工（同队/保通复核，失败保持待开工） |
| POST | `/api/permits/{id}/complete` | 确认完工，解除实际占道 |
| POST | `/api/permits/{id}/cancel` | 取消未开工许可并释放预定班次 |
| POST | `/api/permits/site/shift` | 登记当前班次（只能前移） |
| GET | `/api/permits/site` | 当前班次与计数、活跃占道 |
| GET | `/api/permits/shifts/{shift}` | 某班次封闭米段与沿街保通核对 |

## 典型调用流程

### 1. 登记并授权占用

```bash
curl -s -X POST http://127.0.0.1:8080/api/contractors \
  -H 'Content-Type: application/json' \
  -d '{"id":"C_A","name":"甲市政承包队"}'

curl -s -X POST http://127.0.0.1:8080/api/occupancies \
  -H 'Content-Type: application/json' \
  -d '{
    "id":"OCC_A_0_4",
    "contractor_id":"C_A",
    "start_m":0,
    "end_m":4
  }'
```

`[0,4)` 对甲队建立 4 个 `(C_A,m)` 账户，每个原始担保额为 `rate=100`，总扣留 `400`。乙队可对同一区间再建立自己的 4 个账户。

### 2. 施工队报完工和复测值

```bash
curl -s -X POST http://127.0.0.1:8080/api/completions \
  -H 'Content-Type: application/json' \
  -d '{
    "id":"CMP_A_0_4",
    "contractor_id":"C_A",
    "start_m":0,
    "end_m":4,
    "retest_value":1.6,
    "note":"完工复测"
  }'
```

`retest_value` 记录为复测数值（示例单位可理解为毫米沉降量）。是否可验收由独立巡检结果和完工覆盖共同决定。

### 3. 独立巡检无未解决沉降

```bash
curl -s -X POST http://127.0.0.1:8080/api/inspections \
  -H 'Content-Type: application/json' \
  -d '{
    "id":"INS_CLEAR_0_4",
    "start_m":0,
    "end_m":4,
    "result":"CLEAR",
    "inspector":"独立巡检-周岚"
  }'
```

结果别名也接受 `NO_SETTLEMENT/PASS/OK` 和 `UNRESOLVED/SETTLEMENT/FAIL`。

### 4. 分段验收并释放担保

```bash
curl -s -X POST http://127.0.0.1:8080/api/acceptances \
  -H 'Content-Type: application/json' \
  -d '{"id":"ACC_0_2","start_m":0,"end_m":2,"approver":"道路管理方"}'
```

若米 `0,1` 上的所有获准占用者均有完工覆盖且清检条件满足，事务会：

- 创建 `VALID` 验收；
- 创建对应的计划开放单 `PLAN-ACC_0_2`；
- 为每个尚未释放的 `(承包队,米)` 写一条 `release_allocations` 和 `ORIGINAL_RELEASE` 台账；
- 将账户 `held_amount` 清零、`released_amount` 增加 100。

再次提交相同、重复或重叠验收时，已有 `(contractor_id,meter)` 唯一释放记录，因此不会第二次退款。

### 5. 维护者确认实际开放

```bash
curl -s -X POST http://127.0.0.1:8080/api/road-receipts \
  -H 'Content-Type: application/json' \
  -d '{
    "acceptance_id":"ACC_0_2",
    "action":"OPEN",
    "confirmed_by":"维护者-吴师傅"
  }'
```

`OPEN` 确认时会重新检查验收仍为 `VALID`、没有覆盖该区间的 `OPEN` 重开单、没有有效未解决沉降巡检。`CLOSE` 回执同样持久化；条件变化不会删除此前事件。

### 6. 迟到沉降更正导致失效

```bash
curl -s -X POST http://127.0.0.1:8080/api/inspections/INS_CLEAR_0_4/correct \
  -H 'Content-Type: application/json' \
  -d '{
    "id":"INS_CORR_0_2",
    "start_m":0,
    "end_m":2,
    "result":"SETTLEMENT_UNRESOLVED",
    "settlement_mm":12.5,
    "inspector":"独立巡检-周岚"
  }'
```

该事务会把所有与 `[0,2)` 相交的 `VALID` 验收改为 `INVALID`，并把对应 `opening_plans` 改为 `INVALID`。已经写入的 `road_events` 和已经释放的原始担保台账不删除；这符合“历史通行记录不撤销、历史退款保持”的要求。

若后续复核为误报：

```bash
curl -s -X POST http://127.0.0.1:8080/api/reviews \
  -H 'Content-Type: application/json' \
  -d '{
    "target_type":"INSPECTION",
    "target_id":"INS_CORR_0_2",
    "decision":"OVERTURN_FALSE_ALARM",
    "reviewer":"复核员-陈慎",
    "reason":"设备校准错误"
  }'
```

这只把巡检置为 `OVERTURNED`，不会复活旧验收或旧计划。必须再提交一条序号晚于失效巡检的 `CLEAR` 巡检，再创建新验收，然后才能确认新的 `OPEN` 回执。

### 7. 缺陷责任与追加担保

直接确认队责缺陷：

```bash
curl -s -X POST http://127.0.0.1:8080/api/defects \
  -H 'Content-Type: application/json' \
  -d '{
    "id":"DEF_A_M3_1",
    "start_m":3,
    "end_m":4,
    "responsibility":"CONTRACTOR",
    "contractor_id":"C_A",
    "confirmed_by":"道路管理方"
  }'
```

事务行为：

- 创建 `OPEN` 重开单 `REOP-DEF_A_M3_1`，阻止通行和新验收；
- 对缺陷区间内每个 `(C_A,m)`：
  - 若仍有未退原始担保，将其 `frozen_amount` 置为当前 `held_amount`，并写冻结台账；
  - 若原始担保已退，则创建或复用该队米的 `ACTIVE` 追加担保，金额等于该米原担保额 `100`；
- 同一 `(C_A,m)` 的后续有效队责缺陷只链接到同一笔 `additional_charges`，不会再追加。

公共地基沉降只创建 `PUBLIC_FOUNDATION` 重开阻断，不创建任何 `additional_charges`。

追加担保付款：

```bash
curl -s -X POST http://127.0.0.1:8080/api/guarantee-payments \
  -H 'Content-Type: application/json' \
  -d '{"charge_id":"AC_...","amount":100,"paid_by":"C_A 财务"}'
```

复核推翻最后一项队责缺陷：

```bash
curl -s -X POST http://127.0.0.1:8080/api/reviews \
  -H 'Content-Type: application/json' \
  -d '{
    "target_type":"DEFECT",
    "target_id":"DEF_A_M3_1",
    "decision":"OVERTURN_TO_PUBLIC",
    "reviewer":"复核员-陈慎",
    "reason":"改判公共地基"
  }'
```

决策支持：

- `UPHOLD`：维持原责任；
- `OVERTURN_TO_PUBLIC`：队责改判公共地基，删除该缺陷的队责链接，解除/转换追加，并把重开原因改为公共；
- `OVERTURN_INVALID`：缺陷责任被完全推翻，取消重开单并处理追加。

当一笔追加不再有任何有效队责缺陷链接时：

- 未付款部分：追加单改为 `CANCELLED`，写 `ADDITIONAL_GUARANTEE_CANCELLED`；
- 已付款部分：追加单改为 `REFUNDABLE`，同时生成等额 `refund_claims` 可退债权和台账；
- 不会重新创建或重新发放最初的 `ORIGINAL_HOLD`。

## 按米段查询

```bash
curl -s http://127.0.0.1:8080/api/meters/0 | python3 -m json.tool
curl -s 'http://127.0.0.1:8080/api/segments?start_m=0&end_m=4' | python3 -m json.tool
```

单个米快照包含：

- 当前通行/开放状态：`OPEN`、`CLOSED`、`PLANNED_READY`、`BLOCKED_SETTLEMENT`、`BLOCKED_REOPEN`、`CLOSED_NO_VALID_ACCEPTANCE`；
- 覆盖该米的占用、完工、巡检、验收、开放计划和 `OPEN/CLOSE` 事件；
- 每队担保账户、释放记录、冻结额、追加担保、付款和可退债权；
- 缺陷、重开单和最近台账；
- `historical_open_events_preserved`，用于确认历史通行记录未被失效操作删除。

## 并发与重启实现要点

- HTTP 层使用 `ThreadingHTTPServer`，每个请求使用独立 SQLite 连接。
- 所有写事务使用 `BEGIN IMMEDIATE`，将并发写线性化；`busy_timeout=30000` 和 WAL 降低锁冲突。
- `release_allocations` 对 `(contractor_id,meter)` 建唯一约束；`additional_charges` 用部分唯一索引保证每个队米最多一笔 `ACTIVE` 追加。
- 验收资格检查、验收插入、释放和开放计划创建在同一事务内；巡检失效、验收失效、计划失效也在同一事务内。
- 客户端幂等键在进程内按 key 加锁，并在 `idempotency_records` 保存请求哈希和响应，适合重试和重复提交。
- 数据库是普通 SQLite 文件；服务进程不持有必须内存保留的业务状态。`verify_restart.py` 已验证终止进程后用同一文件重启可继续处理。

## 目录

```text
road_trench/
  __init__.py
  errors.py       # API 错误类型
  storage.py      # SQLite schema、连接和事务（含 guidance_* 导行表、paving_* 铺板表与 permit_* 封道许可表）
  service.py      # 全部业务规则、台账和查询快照（含连接内道路 OPEN 判定、铺板材料条件闸门与许可实际占道叠加）
  guidance.py     # 现场导行：布局/小组/指令/回执、保证送达 oracle 与 HTTP 业务
  paving_solver.py# 预制铺板：纯批次分配求解器（可行终态枚举、可能批号、未放行上下界）
  paving.py       # 预制铺板：工单/移动/凭据/批次服务、材料条件与验收失效联动
  permit_solver.py# 封道许可：纯连通性判定与字典序最小错峰排班求解器
  permit.py       # 封道许可：施工区/申请/核发/取消/现场开工完工/查询服务
  server.py       # 标准库 HTTP 路由和启动入口
sample_concurrency.py   # 可复现并发验收 + 巡检更正样例
sample_guidance.py      # 现场导行可复现演示（交叉锁/封路回执/重启，45 项检查）
sample_paving.py        # 预制铺板可复现演示（混堆补证改变两处米位验收资格/隔离失效/重启，30 项检查）
sample_permits.py       # 封道许可可复现演示（两替代通路错峰核发/上一班超时现场处理/取消/重启，36 项检查）
verify_restart.py       # 进程重启持久化验证
GUIDANCE.md             # 现场导行接口调用说明与保证算法
PAVING.md               # 预制铺板批次追溯接口调用说明与求解/材料条件规则
PERMITS.md              # 封道许可接口调用说明与排班/保通/现场复核规则
tests/test_service_rules.py
tests/test_guidance.py   # 导行规则、oracle、HTTP、并发与重启测试
tests/test_paving.py     # 铺板求解器、服务规则、验收联动、并发不变量与重启/HTTP 测试
tests/test_permits.py    # 封道许可求解器、服务规则、HTTP、并发、导行联动与重启测试
README.md
```
