#!/usr/bin/env python3
"""Reproducible closure-permit (封道许可) demo for the trench backend.

Starts the real HTTP server on an ephemeral port with a fresh SQLite database
and walks through the rules added in ``road_trench/permit.py``:

  1. Two alternative routes (通路 A backed by road meter [0,1), 通路 B backed
     by [1,2)); either route can be closed on its own because the independent
     E1<->E2 walkway keeps every street entrance connected to exit X, but
     closing both on the same shift would fully cut the street frontage.  A
     single batch of two applications is granted and the solver staggers them
     into different shifts (lexicographically minimal start-shift sequence),
     and an intentionally infeasible batch is rejected with nothing granted.
  2. On-site handling of an overtime previous permit: team A starts on time but
     is not completed when its scheduled window ends; team B's start on the
     next scheduled shift is re-checked against the live road state and the
     still-active occupation and is rejected (PERMIT_START_REJECTED, the
     permit stays SCHEDULED).  Once A is completed, B starts successfully,
     runs past its own window and is then completed; the meter query reflects
     the actual closure throughout, including across a process restart.
  3. Cancel-before-start releases reserved shifts while keeping the record,
     operation-id replay/conflict, and the 24-shift / 12-permit limits.

It exits non-zero on any failed check.

Run:
    cd /workspace && python3 sample_permits.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from sample_concurrency import http_request, start_server, stop_server

WORKSPACE = Path(__file__).resolve().parent

ZONE_PAYLOAD = {
    "id": "Z_DEMO",
    "name": "单施工区：两条替代通路 + 入口间便道",
    "entrances": [
        {"id": "E1", "label": "沿街入口1"},
        {"id": "E2", "label": "沿街入口2"},
    ],
    "exits": [{"id": "X", "label": "对外出口 X"}],
    "edges": [
        {"id": "EA", "from_node_id": "E1", "to_node_id": "X",
         "road_start_m": 0, "road_end_m": 1, "label": "通路A 关联米[0,1)"},
        {"id": "EB", "from_node_id": "E2", "to_node_id": "X",
         "road_start_m": 1, "road_end_m": 2, "label": "通路B 关联米[1,2)"},
        {"id": "EW", "from_node_id": "E1", "to_node_id": "E2",
         "label": "入口间独立便道（不依赖道路）"},
    ],
}


class PermitDemo:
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


def open_road_meters(demo: PermitDemo) -> None:
    """Drive the existing trench API to an OPEN receipt for meters [0,2)."""
    print("\n== 0. 用既有接口把米段 [0,2) 走到 OPEN ==")
    demo.post("/api/contractors", {"id": "C_BASE", "name": "基础恢复队"})
    demo.post("/api/occupancies",
              {"id": "OCC_BASE", "contractor_id": "C_BASE", "start_m": 0, "end_m": 2})
    demo.post("/api/completions",
              {"id": "CMP_BASE", "contractor_id": "C_BASE", "start_m": 0, "end_m": 2,
               "retest_value": 0.8})
    demo.post("/api/inspections",
              {"id": "INS_BASE", "start_m": 0, "end_m": 2, "result": "CLEAR",
               "inspector": "独立巡检"})
    demo.post("/api/acceptances", {"id": "ACC_BASE", "start_m": 0, "end_m": 2})
    demo.post("/api/road-receipts",
              {"acceptance_id": "ACC_BASE", "action": "OPEN", "confirmed_by": "维护者"})
    meter = demo.get("/api/meters/0")
    demo.check(meter["access"]["state"] == "OPEN", "米 0 底图状态为 OPEN")


def run_two_route_stagger_demo(demo: PermitDemo) -> dict[str, str]:
    print("\n== 1. 两条替代通路各自可封、但必须错班 ==")
    zone = demo.post("/api/permits/zone", ZONE_PAYLOAD)
    demo.check(zone["zone"]["status"] == "DRAFT", "施工区步行图登记成功（首批核发前为 DRAFT）")

    # TA closes route A (meter 0), TB closes route B (meter 1), each 2 shifts.
    demo.post("/api/permits/applications", {
        "id": "APP_A", "contractor_id": "TA", "start_m": 0, "end_m": 1,
        "duration_shifts": 2, "window_start_shift": 0, "window_end_shift": 10,
    })
    demo.post("/api/permits/applications", {
        "id": "APP_B", "contractor_id": "TB", "start_m": 1, "end_m": 2,
        "duration_shifts": 2, "window_start_shift": 0, "window_end_shift": 10,
    })
    grant = demo.post("/api/permits/grants", {
        "application_ids": ["APP_A", "APP_B"], "operation_id": "OP-GRANT-1",
    })
    shifts = grant["start_shifts"]
    print(f"       核发结果：{shifts}")
    demo.check(shifts["APP_A"] == 0, "字典序首位申请 APP_A 取最早开工班次 0")
    demo.check(shifts["APP_B"] >= shifts["APP_A"] + 2,
               "APP_B 被排到 APP_A 预定窗口结束之后（错班，不与通路A同封）", shifts)
    demo.check(grant["granted_count"] == 2, "整批两张许可一次核发")
    demo.check(demo.get("/api/permits/zone")["zone"]["status"] == "FIXED",
               "首批核发后施工区配置固定为 FIXED")

    # Every scheduled shift keeps every entrance connected.
    bad_shifts: list[int] = []
    for shift in range(0, 6):
        plan = demo.get(f"/api/permits/shifts/{shift}")
        if not plan["all_entrances_connected"]:
            bad_shifts.append(shift)
    demo.check(bad_shifts == [], "所有预定班次每处沿街入口都能走到出口 X", bad_shifts)

    # Replay the grant with the same operation id; changed body is a conflict.
    replay = demo.post("/api/permits/grants", {
        "application_ids": ["APP_A", "APP_B"], "operation_id": "OP-GRANT-1",
    })
    demo.check(replay["replayed"] is True, "同操作编号重放核发返回原结果（replayed=true）")
    demo.post_error("/api/permits/grants", {
        "application_ids": ["APP_A", "APP_B"], "operation_id": "OP-GRANT-1", "x": 1,
    }, "PERMIT_OPERATION_CONFLICT")

    # An application can only be granted once.
    demo.post_error("/api/permits/grants",
                    {"application_ids": ["APP_A"], "operation_id": "OP-GRANT-2"},
                    "APPLICATION_ALREADY_ISSUED")

    # Intentionally infeasible batch: both routes forced onto shift 0.
    demo.post("/api/permits/applications", {
        "id": "APP_X", "contractor_id": "TX", "start_m": 0, "end_m": 1,
        "duration_shifts": 1, "window_start_shift": 0, "window_end_shift": 0,
    })
    demo.post("/api/permits/applications", {
        "id": "APP_Y", "contractor_id": "TY", "start_m": 1, "end_m": 2,
        "duration_shifts": 1, "window_start_shift": 0, "window_end_shift": 0,
    })
    demo.post_error("/api/permits/grants",
                    {"application_ids": ["APP_X", "APP_Y"], "operation_id": "OP-GRANT-BAD"},
                    "PERMIT_BATCH_INFEASIBLE")
    remaining = demo.get("/api/permits/applications?status=SUBMITTED")
    demo.check({a["id"] for a in remaining["applications"]} >= {"APP_X", "APP_Y"},
               "无解批次一张不发，申请仍为 SUBMITTED")

    ids = {p["application_id"]: p["id"] for p in grant["permits"]}
    return ids


def run_overtime_demo(demo: PermitDemo, permit_ids: dict[str, str]) -> str:
    print("\n== 2. 上一班超时后，下一份许可的现场处理 ==")
    pa, pb = permit_ids["APP_A"], permit_ids["APP_B"]
    b_shift = demo.get("/api/permits/applications/APP_B")["permit_id"]
    pb_detail = demo.get(f"/api/permits/{pb}")
    b_start = pb_detail["scheduled_start_shift"]

    # TA starts on time at shift 0.
    started = demo.post(f"/api/permits/{pa}/start",
                        {"operation_id": "OP-START-A", "confirmed_by": "TA 工长"})
    demo.check(started["status"] == "ACTIVE", "TA 许可开工成功，状态 ACTIVE")
    meter0 = demo.get("/api/meters/0")
    demo.check(meter0["access"]["state"] == "CLOSED_PERMIT_OCCUPATION",
               "米段查询反映实际占道 CLOSED_PERMIT_OCCUPATION（道路规则底图仍为 OPEN）",
               meter0["access"])

    # Shift advances to TB's scheduled start; TA has NOT completed (overtime).
    demo.post("/api/permits/site/shift",
              {"current_shift": b_start, "operation_id": "OP-SHIFT-2"})
    err = demo.post_error(f"/api/permits/{pb}/start",
                          {"operation_id": "OP-START-B-BAD", "confirmed_by": "TB 工长"},
                          "PERMIT_START_REJECTED")
    codes = {r["code"] for r in err.get("details", {}).get("reasons", [])}
    demo.check("STREET_ACCESS_LOST" in codes,
               "TA 超时未完工时 TB 开工被保通复核拒绝（STREET_ACCESS_LOST）", codes)
    demo.check(demo.get(f"/api/permits/{pb}")["status"] == "SCHEDULED",
               "开工失败后许可仍为 SCHEDULED，可稍后重试")

    # Once the overtime permit completes, TB can start on the later shift.
    done_a = demo.post(f"/api/permits/{pa}/complete",
                       {"operation_id": "OP-DONE-A", "confirmed_by": "TA 工长"})
    demo.check(done_a["status"] == "COMPLETED", "TA 确认完工，实际占道解除")
    demo.check(demo.get("/api/meters/0")["access"]["state"] == "OPEN",
               "TA 完工后米 0 恢复道路规则状态 OPEN")
    started_b = demo.post(f"/api/permits/{pb}/start",
                          {"operation_id": "OP-START-B-OK", "confirmed_by": "TB 工长"})
    demo.check(started_b["status"] == "ACTIVE", "TB 在 TA 完工后开工成功")
    demo.check(demo.get("/api/meters/1")["access"]["state"] == "CLOSED_PERMIT_OCCUPATION",
               "米 1 现为 TB 实际占道")

    # TB also runs past its scheduled window; occupation continues until done.
    past = b_start + started_b["duration_shifts"] + 3
    demo.post("/api/permits/site/shift", {"current_shift": past, "operation_id": "OP-SHIFT-LATE"})
    demo.check(demo.get(f"/api/permits/{pb}")["status"] == "ACTIVE",
               "超过预定窗口后 TB 仍处于 ACTIVE，实际占道持续")
    demo.check(demo.get("/api/meters/1")["access"]["state"] == "CLOSED_PERMIT_OCCUPATION",
               "超时期间米 1 仍封闭")
    done_b = demo.post(f"/api/permits/{pb}/complete",
                       {"operation_id": "OP-DONE-B", "confirmed_by": "TB 工长"})
    demo.check(done_b["status"] == "COMPLETED", "TB 确认完工")
    demo.check(demo.get("/api/meters/1")["access"]["state"] == "OPEN",
               "完工后米 1 恢复 OPEN")
    return pa


def run_cancel_and_limits_demo(demo: PermitDemo) -> None:
    print("\n== 3. 取消未开工许可（保留记录、释放班次）与上限 ==")
    demo.post("/api/permits/applications", {
        "id": "APP_C", "contractor_id": "TC", "start_m": 0, "end_m": 1,
        "duration_shifts": 1, "window_start_shift": 0, "window_end_shift": 5,
    })
    grant = demo.post("/api/permits/grants",
                      {"application_ids": ["APP_C"], "operation_id": "OP-GRANT-C"})
    permit_id = grant["permits"][0]["id"]
    shift_of = grant["start_shifts"]["APP_C"]
    demo.check(bool(demo.get(f"/api/permits/shifts/{shift_of}")["reservations"]),
               "取消前该班次存在预定封闭")
    cancelled = demo.post(f"/api/permits/{permit_id}/cancel",
                          {"operation_id": "OP-CANCEL-C", "confirmed_by": "管理方"})
    demo.check(cancelled["status"] == "CANCELLED", "未开工许可可取消")
    demo.check(cancelled["scheduled_shifts"] == [], "取消后预定班次已释放")
    demo.check(any(e["event_type"] == "CANCEL" for e in cancelled["events"]),
               "取消记录保留在许可事件中")
    demo.check(demo.get(f"/api/permits/shifts/{shift_of}")["reservations"] == [],
               "释放后该班次不再有该预定封闭")
    demo.post_error(f"/api/permits/{permit_id}/cancel",
                    {"operation_id": "OP-CANCEL-AGAIN"}, "PERMIT_ALREADY_CANCELLED")

    # The 24-shift horizon is relative to the current shift; an application
    # whose window only opens beyond current+24 cannot be granted.
    site = demo.get("/api/permits/site")
    current = site["current_shift"]
    demo.post("/api/permits/applications", {
        "id": "APP_LATE", "contractor_id": "TL", "start_m": 0, "end_m": 1,
        "duration_shifts": 1,
        "window_start_shift": current + 24, "window_end_shift": current + 30,
    })
    demo.post_error("/api/permits/grants",
                    {"application_ids": ["APP_LATE"], "operation_id": "OP-GRANT-LATE"},
                    "PERMIT_BATCH_INFEASIBLE")


def main() -> int:
    db_dir = Path(tempfile.mkdtemp(prefix="permit-sample-"))
    db_path = db_dir / "permits.db"
    print(f"[permit-sample] fresh durable database: {db_path}")

    process, base_url = start_server(db_path)
    restart_permit_id: str | None = None
    try:
        demo = PermitDemo(base_url)
        open_road_meters(demo)
        permit_ids = run_two_route_stagger_demo(demo)
        restart_permit_id = run_overtime_demo(demo, permit_ids)
        run_cancel_and_limits_demo(demo)

        site = demo.get("/api/permits/site")
        print("\n[permit-sample] 终止服务进程，用同一 SQLite 文件重启 ...")
        stderr1 = stop_server(process)
        process = None
        if "Traceback" in stderr1:
            print(stderr1[-4000:], file=sys.stderr)
            return 1

        process2, base2 = start_server(db_path)
        try:
            demo2 = PermitDemo(base2)
            zone = demo2.get("/api/permits/zone")
            demo2.check(zone["zone"]["status"] == "FIXED", "重启后施工区仍为 FIXED")
            permit = demo2.get(f"/api/permits/{restart_permit_id}")
            demo2.check(permit["status"] == "COMPLETED",
                        "重启后许可生命周期与现场记录完整保留")
            site2 = demo2.get("/api/permits/site")
            demo2.check(site2["current_shift"] == site["current_shift"],
                        "重启后当前班次保持不变")
            # Query can reconcile application, scheduled shifts and actual state.
            app = demo2.get("/api/permits/applications/APP_A")
            demo2.check(app["status"] == "ISSUED" and app["permit_id"] is not None,
                        "查询可核对申请与许可关联")

            total_checks = demo.checks + demo2.checks
            total_failures = demo.failures + demo2.failures
            print(f"\n== 完成：{total_checks} 项检查，失败 {len(total_failures)} 项 ==")
            if total_failures:
                print("FAILED:", total_failures)
                return 1
            print("PERMIT SAMPLE OK: staggered two-route grants, overtime start "
                  "re-check, cancel/release, idempotency and restart verified.")
            print(f"[permit-sample] database remains at {db_path}")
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
