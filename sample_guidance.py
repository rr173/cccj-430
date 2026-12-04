#!/usr/bin/env python3
"""Reproducible on-site guidance (现场导行) demo for the trench backend.

Starts the real HTTP server on an ephemeral port with a fresh SQLite database
and walks through the rules added in ``road_trench/guidance.py``:

  1. A small "cross-lock" venue where a command looks like it has vacant
     destination capacity (``GA: E -> W``; W holds exactly one 2-person group)
     but its ARRIVED outcome locks both groups in a cyclic capacity trap.
     The dispatch is rejected with ``GUARANTEE_WOULD_DROP`` (guaranteed count
     2 -> 0) and the query's ``next_actions`` names the safe first move
     (``GB: Q -> W``).  The safe ordering then delivers every group.
  2. A road-linked venue whose channel backs the real ``[0,3)`` meter segment
     of the existing road API (driven through contractor/occupancy/completion/
     inspection/acceptance/OPEN receipt).  Two non-sharing road commands are
     in flight when a maintainer CLOSE receipt shuts the road between dispatch
     and receipt.  Both old commands still settle (one ARRIVED, one RETURNED);
     a new road dispatch is refused; a group on a standalone channel keeps
     moving; admitting another group is paused because the closure strands
     GB.
  3. A process restart with a PENDING command: the second server on the same
     SQLite file still shows the unresolved command and can settle it.

It also verifies caller operation-id replay/conflict and receipt
idempotency/conflict over HTTP.  Exits non-zero on any failed check.

Run:
    cd /workspace && python3 sample_guidance.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from sample_concurrency import http_request, start_server, stop_server

WORKSPACE = Path(__file__).resolve().parent


class GuideDemo:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url
        self.checks = 0
        self.failures: list[str] = []

    def check(self, condition: bool, label: str, details: Any = None) -> None:
        self.checks += 1
        if condition:
            print(f"  PASS  {label}")
        else:
            self.failures.append(label)
            print(f"  FAIL  {label}\n        details={details}")

    def req(self, method: str, path: str, payload: dict[str, Any] | None = None):
        return http_request(method, self.base_url + path, payload)

    def post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        status, body = self.req("POST", path, payload)
        if status != 200 or not body.get("ok"):
            raise AssertionError(f"POST {path} failed: HTTP {status} {json.dumps(body, ensure_ascii=False)}")
        return body["data"]

    def get(self, path: str) -> dict[str, Any]:
        status, body = self.req("GET", path)
        if status != 200 or not body.get("ok"):
            raise AssertionError(f"GET {path} failed: HTTP {status} {json.dumps(body, ensure_ascii=False)}")
        return body["data"]

    def post_error(self, path: str, payload: dict[str, Any], expected_code: str) -> dict[str, Any]:
        status, body = self.req("POST", path, payload)
        ok = status == 409 and body.get("ok") is False and body["error"]["code"] == expected_code
        self.check(ok, f"{path} -> {expected_code} (got HTTP {status} {body.get('error', {}).get('code')})", body)
        return body.get("error", {})

    def receipt(self, command_id: str, result: str, by: str = "引导员-小周") -> dict[str, Any]:
        return self.post(f"/api/guidance/commands/{command_id}/receipts",
                         {"result": result, "confirmed_by": by})


TRAP_LAYOUT = {
    "id": "V_TRAP",
    "name": "交叉锁小场地：W/Q 各只能容一个两人小组",
    "waiting_points": [
        {"id": "E", "capacity": 10, "label": "主入口（大队集合）"},
        {"id": "W", "capacity": 2, "label": "临时等候点 W（容 2 人）"},
        {"id": "Q", "capacity": 2, "label": "临时等候点 Q（容 2 人）"},
    ],
    "exits": [
        {"id": "X", "label": "GA 指定出口 X"},
        {"id": "Y", "label": "GB 指定出口 Y"},
    ],
    "channels": [
        {"id": "CH_EW", "from_node_id": "E", "to_node_id": "W", "direction": "ONE_WAY", "label": "E→W"},
        {"id": "CH_WQ", "from_node_id": "W", "to_node_id": "Q", "direction": "ONE_WAY", "label": "W→Q（GA 去 X）"},
        {"id": "CH_QX", "from_node_id": "Q", "to_node_id": "X", "direction": "ONE_WAY", "label": "Q→X"},
        {"id": "CH_QW", "from_node_id": "Q", "to_node_id": "W", "direction": "ONE_WAY", "label": "Q→W（GB 交叉）"},
        {"id": "CH_WY", "from_node_id": "W", "to_node_id": "Y", "direction": "ONE_WAY", "label": "W→Y（GB 去 Y）"},
    ],
}

ROAD_LAYOUT = {
    "id": "V_ROAD",
    "name": "沟槽后端道路联动场地",
    "waiting_points": [
        {"id": "EA", "capacity": 10}, {"id": "WA", "capacity": 4},
        {"id": "EB", "capacity": 10}, {"id": "WB", "capacity": 4},
        {"id": "EC", "capacity": 10}, {"id": "WC", "capacity": 4},
    ],
    "exits": [{"id": "X", "label": "共用出口 X"}],
    "channels": [
        {"id": "CH_EA_WA", "from_node_id": "EA", "to_node_id": "WA", "direction": "BIDIRECTIONAL"},
        {"id": "CH_R1", "from_node_id": "WA", "to_node_id": "X", "direction": "ONE_WAY",
         "road_start_m": 0, "road_end_m": 1, "label": "对应道路米段 [0,1)"},
        {"id": "CH_EB_WB", "from_node_id": "EB", "to_node_id": "WB", "direction": "BIDIRECTIONAL"},
        {"id": "CH_R2", "from_node_id": "WB", "to_node_id": "X", "direction": "ONE_WAY",
         "road_start_m": 1, "road_end_m": 2, "label": "对应道路米段 [1,2)"},
        {"id": "CH_EC_WC", "from_node_id": "EC", "to_node_id": "WC", "direction": "BIDIRECTIONAL"},
        {"id": "CH_SC", "from_node_id": "WC", "to_node_id": "X", "direction": "ONE_WAY",
         "label": "独立导行通道（不依赖沟槽路面）"},
        {"id": "CH_SA", "from_node_id": "WA", "to_node_id": "X", "direction": "ONE_WAY",
         "label": "WA 独立旁路"},
    ],
}


def run_trap_demo(demo: GuideDemo) -> None:
    print("\n== 场景一：表面有空位、走过去却卡死其他组的指令 ==")
    venue = demo.post("/api/guidance/venues", TRAP_LAYOUT)
    demo.check(venue["venue"]["status"] == "ENABLED", "小场地一次性登记并启用（3 等候点/2 出口/5 通道）")

    ga = demo.post("/api/guidance/venues/V_TRAP/groups", {
        "operation_id": "OP-ADM-GA", "id": "GA", "headcount": 2,
        "entry_node_id": "E", "exit_node_id": "X",
    })
    demo.check(ga["guaranteed_deliverable"] == 1, "接纳 GA（2 人，E→X）后保证送达数=1")
    gb = demo.post("/api/guidance/venues/V_TRAP/groups", {
        "operation_id": "OP-ADM-GB", "id": "GB", "headcount": 2,
        "entry_node_id": "Q", "exit_node_id": "Y",
    })
    demo.check(gb["guaranteed_deliverable"] == 2, "接纳 GB（2 人，Q→Y）后保证送达数=2")

    state = demo.get("/api/guidance/venues/V_TRAP")
    demo.check(state["guaranteed_deliverable"] == 2, "统一查询：当前能保证送达 2 组")
    action_ids = [a["action_id"] for a in state["next_actions"]]
    demo.check(action_ids == ["GB|CH_QW|Q->W"],
               "查询给出的唯一下一步是先放 GB 走 Q→W（而不是诱惑性的 GA E→W）", action_ids)
    w_node = next(n for n in state["nodes"] if n["id"] == "W")
    demo.check(w_node["capacity"] == 2 and w_node["occupied_headcount"] == 0
               and w_node["reserved_headcount"] == 0,
               "W 点表面确有空位（容量 2，已占 0，预留 0）", w_node)

    # The tempting command passes every local check but the guarantee gate.
    err = demo.post_error("/api/guidance/venues/V_TRAP/commands", {
        "operation_id": "OP-BAD-GA-EW", "group_id": "GA",
        "channel_id": "CH_EW", "from_node_id": "E",
    }, "GUARANTEE_WOULD_DROP")
    demo.check(err["details"]["guaranteed_before"] == 2
               and err["details"]["guaranteed_after"] == 0,
               "把 GA E→W 纳入未决后，最坏落定结果只能送达 0 组（交叉锁）", err["details"])
    hints = [(a["group_id"], a["channel_id"], a["from_node_id"], a["to_node_id"])
             for a in err["details"].get("next_actions_hint", [])]
    demo.check(hints == [("GB", "CH_QW", "Q", "W")], "拒绝响应直接给出安全顺序提示", hints)

    # Operation id replay / conflict at the HTTP layer.
    replay = demo.post("/api/guidance/venues/V_TRAP/groups", {
        "operation_id": "OP-ADM-GA", "id": "GA", "headcount": 2,
        "entry_node_id": "E", "exit_node_id": "X",
    })
    demo.check(replay["group"]["id"] == "GA", "相同操作编号+相同内容原样重送，取回原接纳结果")
    demo.post_error("/api/guidance/venues/V_TRAP/groups", {
        "operation_id": "OP-ADM-GA", "id": "GA", "headcount": 3,
        "entry_node_id": "E", "exit_node_id": "X",
    }, "GUIDANCE_OPERATION_CONFLICT")

    # Safe order: GB crosses Q->W first and exits at Y.
    d1 = demo.post("/api/guidance/venues/V_TRAP/commands", {
        "operation_id": "OP-D-GB-QW", "group_id": "GB",
        "channel_id": "CH_QW", "from_node_id": "Q",
    })
    cid1 = d1["command"]["id"]
    d1_replay = demo.post("/api/guidance/venues/V_TRAP/commands", {
        "operation_id": "OP-D-GB-QW", "group_id": "GB",
        "channel_id": "CH_QW", "from_node_id": "Q",
    })
    demo.check(d1_replay["command"]["id"] == cid1, "下发操作编号重放返回同一张指令")
    r1 = demo.receipt(cid1, "ARRIVED")
    demo.check(r1["command"]["status"] == "ARRIVED"
               and r1["group"]["last_confirmed_node_id"] == "W",
               "回执 ARRIVED：GB 实际抵达 W，预留转为已占")
    dup = demo.receipt(cid1, "ARRIVED")
    demo.check(dup.get("replayed") is True, "重送相同回执只生效一次（返回原结果）")
    demo.post_error(f"/api/guidance/commands/{cid1}/receipts",
                    {"result": "RETURNED", "confirmed_by": "引导员"}, "RECEIPT_CONFLICT")

    demo.receipt(demo.post("/api/guidance/venues/V_TRAP/commands", {
        "operation_id": "OP-D-GB-WY", "group_id": "GB",
        "channel_id": "CH_WY", "from_node_id": "W",
    })["command"]["id"], "ARRIVED")
    gb_state = demo.get("/api/guidance/venues/V_TRAP")
    gb = next(g for g in gb_state["groups"] if g["id"] == "GB")
    demo.check(gb["status"] == "DELIVERED" and gb["last_confirmed_node_id"] == "Y",
               "GB 经 W→Y 抵达指定出口，成为历史送达组")

    # Then GA follows the now-clear chain.
    for op, ch, frm in [
        ("OP-D-GA-EW", "CH_EW", "E"),
        ("OP-D-GA-WQ", "CH_WQ", "W"),
        ("OP-D-GA-QX", "CH_QX", "Q"),
    ]:
        cmd = demo.post("/api/guidance/venues/V_TRAP/commands", {
            "operation_id": op, "group_id": "GA", "channel_id": ch, "from_node_id": frm,
        })
        rec = demo.receipt(cmd["command"]["id"], "ARRIVED")
        demo.check(rec["command"]["status"] == "ARRIVED", f"GA 沿 {ch} 通行并回执抵达")

    final = demo.get("/api/guidance/venues/V_TRAP")
    statuses = {g["id"]: g["status"] for g in final["groups"]}
    demo.check(statuses == {"GA": "DELIVERED", "GB": "DELIVERED"}, "安全顺序下两组均抵达各自指定出口", statuses)
    demo.check(all(n["reserved_headcount"] == 0 for n in final["nodes"]), "结清后所有点预留人数归零")
    demo.check(final["guaranteed_deliverable"] == 0, "无在途/未达组时保证送达数为 0")


def setup_open_road(demo: GuideDemo) -> str:
    print("\n== 场景二准备：沿用现有沟槽接口把 [0,3) 米段开到 OPEN ==")
    demo.post("/api/contractors", {"id": "C_GUIDE", "name": "导行配套市政队"})
    demo.post("/api/occupancies", {"id": "OCC_G_0_3", "contractor_id": "C_GUIDE",
                                  "start_m": 0, "end_m": 3})
    demo.post("/api/completions", {"id": "CMP_G_0_3", "contractor_id": "C_GUIDE",
                                   "start_m": 0, "end_m": 3, "retest_value": 0.5})
    demo.post("/api/inspections", {"id": "INS_G_CLEAR", "start_m": 0, "end_m": 3,
                                   "result": "CLEAR", "inspector": "独立巡检-周岚"})
    acc = demo.post("/api/acceptances", {"id": "ACC_G_0_3", "start_m": 0, "end_m": 3})
    demo.check(acc["release_count"] == 3, "验收 [0,3) 并释放 3 个队米担保")
    opened = demo.post("/api/road-receipts", {
        "acceptance_id": "ACC_G_0_3", "action": "OPEN", "confirmed_by": "维护者-吴师傅",
    })
    demo.check(opened["road_event"]["action"] == "OPEN", "维护者确认 OPEN 回执")
    seg = demo.get("/api/segments?start_m=0&end_m=3")
    states = seg["summary"]["states"]
    demo.check(all(s == "OPEN" for s in states.values()),
               "现有接口判定米 0/1/2 全部 OPEN", states)
    return "ACC_G_0_3"


def run_closure_demo(demo: GuideDemo, acceptance_id: str) -> None:
    print("\n== 场景二：关停发生在下发与回执之间，现场如何继续导行 ==")
    demo.post("/api/guidance/venues", ROAD_LAYOUT)
    demo.post("/api/guidance/venues/V_ROAD/groups", {
        "operation_id": "OP-R-ADM-GA", "id": "GA", "headcount": 2,
        "entry_node_id": "EA", "exit_node_id": "X",
    })
    demo.post("/api/guidance/venues/V_ROAD/groups", {
        "operation_id": "OP-R-ADM-GB", "id": "GB", "headcount": 2,
        "entry_node_id": "EB", "exit_node_id": "X",
    })
    gd = demo.post("/api/guidance/venues/V_ROAD/groups", {
        "operation_id": "OP-R-ADM-GD", "id": "GD", "headcount": 2,
        "entry_node_id": "EC", "exit_node_id": "X",
    })
    demo.check(gd["guaranteed_deliverable"] == 3, "路况 OPEN 时三组均有路线，保证送达 3 组")

    # Position GA at WA and GB at WB via settled standalone moves.
    m = demo.post("/api/guidance/venues/V_ROAD/commands", {
        "operation_id": "OP-R-MA1", "group_id": "GA", "channel_id": "CH_EA_WA", "from_node_id": "EA",
    })
    demo.receipt(m["command"]["id"], "ARRIVED")
    m = demo.post("/api/guidance/venues/V_ROAD/commands", {
        "operation_id": "OP-R-MB1", "group_id": "GB", "channel_id": "CH_EB_WB", "from_node_id": "EB",
    })
    demo.receipt(m["command"]["id"], "ARRIVED")

    # Two commands over DIFFERENT road channels / groups share no resource: both in flight.
    ca = demo.post("/api/guidance/venues/V_ROAD/commands", {
        "operation_id": "OP-R-RA", "group_id": "GA", "channel_id": "CH_R1", "from_node_id": "WA",
    })
    cb = demo.post("/api/guidance/venues/V_ROAD/commands", {
        "operation_id": "OP-R-RB", "group_id": "GB", "channel_id": "CH_R2", "from_node_id": "WB",
    })
    c_a, c_b = ca["command"]["id"], cb["command"]["id"]
    demo.check(c_a != c_b and ca["guaranteed_deliverable"] >= 2,
               "两条不共享资源的道路指令同时在途", {"c_a": c_a, "c_b": c_b})

    # ---- road closure lands exactly between dispatch and receipt ----
    closed = demo.post("/api/road-receipts", {
        "acceptance_id": acceptance_id, "action": "CLOSE", "confirmed_by": "维护者-吴师傅",
        "note": "临时关停：米段维修",
    })
    demo.check(closed["road_event"]["action"] == "CLOSE", "维护者登记 CLOSE 回执，道路照常关停")

    state = demo.get("/api/guidance/venues/V_ROAD")
    road_chs = {c["id"]: c for c in state["channels"] if c["road_linked"]}
    demo.check(road_chs["CH_R1"]["usable_now"] is False
               and road_chs["CH_R1"]["meter_states"] == {"0": "CLOSED"},
               "查询同一快照显示 CH_R1 所对米段不再全 OPEN", road_chs["CH_R1"].get("meter_states"))
    demo.check(road_chs["CH_R2"]["usable_now"] is False
               and road_chs["CH_R2"]["meter_states"] == {"1": "CLOSED"},
               "CH_R2 同样不可下发", road_chs["CH_R2"].get("meter_states"))
    pending_ids = {c["id"] for c in state["pending_commands"]}
    demo.check(pending_ids == {c_a, c_b}, "封路没有使未决指令失效，两条指令仍为 PENDING", pending_ids)

    # Old commands still accept both actual outcomes.
    ra = demo.receipt(c_a, "ARRIVED", "引导员-小周")
    demo.check(ra["group"]["status"] == "DELIVERED" and ra["group"]["last_confirmed_node_id"] == "X",
               "关停后旧指令 C_A 的 ARRIVED 回执仍被接受：GA 已抵达出口")
    rb = demo.receipt(c_b, "RETURNED", "引导员-小周")
    demo.check(rb["command"]["status"] == "RETURNED"
               and rb["group"]["last_confirmed_node_id"] == "WB"
               and rb["group"]["status"] == "ADMITTED",
               "关停后旧指令 C_B 的 RETURNED 回执仍被接受：GB 退回 WB，名额释放")

    # New dispatch over the now-closed road channel is refused.
    demo.post_error("/api/guidance/venues/V_ROAD/commands", {
        "operation_id": "OP-R-RX", "group_id": "GB", "channel_id": "CH_R2", "from_node_id": "WB",
    }, "ROAD_SEGMENT_NOT_OPEN")

    # Other groups that still have legal routes keep moving on standalone channels.
    g1 = demo.post("/api/guidance/venues/V_ROAD/commands", {
        "operation_id": "OP-R-GD1", "group_id": "GD", "channel_id": "CH_EC_WC", "from_node_id": "EC",
    })
    demo.receipt(g1["command"]["id"], "ARRIVED")
    g2 = demo.post("/api/guidance/venues/V_ROAD/commands", {
        "operation_id": "OP-R-GD2", "group_id": "GD", "channel_id": "CH_SC", "from_node_id": "WC",
    })
    rec = demo.receipt(g2["command"]["id"], "ARRIVED")
    demo.check(rec["group"]["status"] == "DELIVERED", "GD 走独立通道继续导行并送达")

    state = demo.get("/api/guidance/venues/V_ROAD")
    gb = next(g for g in state["groups"] if g["id"] == "GB")
    gd = next(g for g in state["groups"] if g["id"] == "GD")
    demo.check(gb["status"] == "ADMITTED" and gb["last_confirmed_node_id"] == "WB",
               "GB 因道路关停滞留 WB（唯一出口方向已关）", gb)
    demo.check(gd["status"] == "DELIVERED", "GD 不受封路影响已送达")
    demo.check(state["guaranteed_deliverable"] == 0,
               "当前能保证送达组数=0（仅剩无路可走的 GB）", state["guarantee"]["scenarios"])
    next_pairs = [(a["group_id"], a["channel_id"], a["from_node_id"], a["to_node_id"])
                  for a in state["next_actions"]]
    demo.check(("GB", "CH_EB_WB", "WB", "EB") in next_pairs
               and not any(a["channel_id"] in {"CH_R1", "CH_R2"} for a in state["next_actions"]),
               "下一步只给 GB 合法退回动作，不再给道路通道", next_pairs)

    # Admission is paused while closure strands groups.
    err = demo.post_error("/api/guidance/venues/V_ROAD/groups", {
        "operation_id": "OP-R-ADM-GE", "id": "GE", "headcount": 1,
        "entry_node_id": "EC", "exit_node_id": "X",
    }, "ADMISSION_NOT_GUARANTEED")
    demo.check(err["details"]["guaranteed_deliverable"] == 1
               and err["details"]["active_groups"] == 2,
               "暂停接纳：加入 GE 后最坏情况只能保证 1/2 组（GB 无路）", err["details"])


def run_restart_setup(demo: GuideDemo) -> str:
    print("\n== 场景三：未决指令不因进程重启失效（重启前建数据） ==")
    demo.post("/api/guidance/venues", {
        "id": "V_RESTART", "name": "重启验证场",
        "waiting_points": [{"id": "E", "capacity": 10}, {"id": "W", "capacity": 2}],
        "exits": [{"id": "X"}],
        "channels": [
            {"id": "C1", "from_node_id": "E", "to_node_id": "W"},
            {"id": "C2", "from_node_id": "W", "to_node_id": "X"},
        ],
    })
    demo.post("/api/guidance/venues/V_RESTART/groups", {
        "operation_id": "OP-RE-ADM", "id": "GR", "headcount": 2,
        "entry_node_id": "E", "exit_node_id": "X",
    })
    d = demo.post("/api/guidance/venues/V_RESTART/commands", {
        "operation_id": "OP-RE-DISP", "group_id": "GR", "channel_id": "C1", "from_node_id": "E",
    })
    cid = d["command"]["id"]
    state = demo.get("/api/guidance/venues/V_RESTART")
    demo.check(len(state["pending_commands"]) == 1 and state["pending_commands"][0]["id"] == cid,
               "重启前存在一张 PENDING 指令", cid)
    return cid


def main() -> int:
    db_dir = Path(tempfile.mkdtemp(prefix="guidance-sample-"))
    db_path = db_dir / "guidance.db"
    print(f"[guidance-sample] fresh durable database: {db_path}")

    process, base_url = start_server(db_path)
    try:
        demo = GuideDemo(base_url)
        run_trap_demo(demo)
        acceptance_id = setup_open_road(demo)
        run_closure_demo(demo, acceptance_id)
        cid_restart = run_restart_setup(demo)

        # Restart phase: stop the process, start a fresh one on the same DB.
        print("\n[guidance-sample] 终止第一个服务进程，用同一 SQLite 文件重启 ...")
        stderr1 = stop_server(process)
        process = None
        if "Traceback" in stderr1:
            print(stderr1[-4000:], file=sys.stderr)
            return 1

        process2, base2 = start_server(db_path)
        try:
            restart_demo = GuideDemo(base2)
            state = restart_demo.get("/api/guidance/venues/V_RESTART")
            restart_demo.check(state["pending_commands"][0]["id"] == cid_restart,
                              "重启后同一未决指令仍在（状态来自 SQLite，无内存依赖）")
            rec = restart_demo.receipt(cid_restart, "ARRIVED")
            restart_demo.check(rec["command"]["status"] == "ARRIVED"
                               and rec["group"]["last_confirmed_node_id"] == "W",
                               "重启后仍可对旧未决指令回执 ARRIVED")
            d2 = restart_demo.post("/api/guidance/venues/V_RESTART/commands", {
                "operation_id": "OP-RE-DISP2", "group_id": "GR", "channel_id": "C2", "from_node_id": "W",
            })
            rec2 = restart_demo.receipt(d2["command"]["id"], "ARRIVED")
            restart_demo.check(rec2["group"]["status"] == "DELIVERED",
                               "重启后继续导行，GR 经 C2 抵达出口")

            total_checks = demo.checks + restart_demo.checks
            total_failures = demo.failures + restart_demo.failures
            print(f"\n== 完成：{total_checks} 项检查，失败 {len(total_failures)} 项 ==")
            if total_failures:
                print("FAILED:", total_failures)
                return 1
            print("GUIDANCE SAMPLE OK: trap ordering, closure-between-dispatch-receipt, "
                  "idempotency and restart persistence verified.")
            print(f"[guidance-sample] database remains at {db_path}")
            return 0
        finally:
            stderr2 = stop_server(process2)
            if "Traceback" in stderr2:
                print(stderr2[-4000:], file=sys.stderr)
    finally:
        if process is not None:
            stop_server(process)


if __name__ == "__main__":
    raise SystemExit(main())
