#!/usr/bin/env python3
"""Verify that all records and balances survive a full HTTP server restart.

It starts the real server twice against the same SQLite file:
  - first process creates a contractor/occupancy/completion/inspection/acceptance;
  - the process is terminated;
  - a second process opens the same database and continues with a maintainer
    OPEN receipt and a post-restart defect/accounting operation.

Run:
    python3 verify_restart.py
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

from sample_concurrency import http_request, start_server, stop_server


def post(base: str, path: str, payload: dict) -> dict:
    status, body = http_request("POST", base + path, payload)
    if status != 200 or not body.get("ok"):
        raise AssertionError(f"POST {path} failed: {status} {body}")
    return body["data"]


def get(base: str, path: str) -> dict:
    status, body = http_request("GET", base + path)
    if status != 200 or not body.get("ok"):
        raise AssertionError(f"GET {path} failed: {status} {body}")
    return body["data"]


def main() -> int:
    db_dir = Path(tempfile.mkdtemp(prefix="road-trench-restart-"))
    db_path = db_dir / "restart.db"
    print(f"[restart] database: {db_path}")

    process1, base1 = start_server(db_path)
    try:
        post(base1, "/api/contractors", {"id": "C_R", "name": "重启验证队"})
        post(base1, "/api/occupancies", {"id": "OCC_R_0_2", "contractor_id": "C_R", "start_m": 0, "end_m": 2})
        post(base1, "/api/completions", {"id": "CMP_R_0_2", "contractor_id": "C_R", "start_m": 0, "end_m": 2, "retest_value": 0.8})
        post(base1, "/api/inspections", {"id": "INS_R_CLEAR", "start_m": 0, "end_m": 2, "result": "CLEAR", "inspector": "巡检-重启"})
        accepted = post(base1, "/api/acceptances", {"id": "ACC_R_0_2", "start_m": 0, "end_m": 2})
        assert accepted["release_count"] == 2, accepted
        meter0 = get(base1, "/api/meters/0")
        assert meter0["access"]["state"] == "PLANNED_READY", meter0["access"]
        print("[restart] first process created acceptance and released 2 meter guarantees")
    finally:
        stderr1 = stop_server(process1)
        if "Traceback" in stderr1:
            print(stderr1[-4000:], file=sys.stderr)
            return 1

    process2, base2 = start_server(db_path)
    try:
        health = get(base2, "/api/health")
        assert health["status"] == "ok", health
        meter0 = get(base2, "/api/meters/0")
        meter1 = get(base2, "/api/meters/1")
        assert any(o["id"] == "OCC_R_0_2" for o in meter0["occupancies"]), "occupancy lost after restart"
        assert any(a["id"] == "ACC_R_0_2" and a["status"] == "VALID" for a in meter0["acceptances"]), "acceptance lost"
        assert len(meter0["release_allocations"]) == 1 and meter0["release_allocations"][0]["amount"] == 100
        assert meter0["guarantee_accounts"][0]["released_amount"] == 100
        assert meter1["guarantee_accounts"][0]["released_amount"] == 100
        print("[restart] second process read occupancy, acceptance, release and balances")

        receipt = post(base2, "/api/road-receipts", {"acceptance_id": "ACC_R_0_2", "action": "OPEN", "confirmed_by": "维护者-重启"})
        assert receipt["road_event"]["action"] == "OPEN"
        meter0_after_open = get(base2, "/api/meters/0")
        assert meter0_after_open["access"]["state"] == "OPEN", meter0_after_open["access"]
        print("[restart] second process accepted a new maintainer OPEN receipt")

        defect = post(base2, "/api/defects", {
            "id": "DEF_R_0",
            "start_m": 0,
            "end_m": 1,
            "responsibility": "CONTRACTOR",
            "contractor_id": "C_R",
            "confirmed_by": "道路管理方",
        })
        charge = defect["additional_charges"][0]
        assert charge["amount"] == 100 and charge["status"] == "ACTIVE", charge
        meter0_after_defect = get(base2, "/api/meters/0")
        assert meter0_after_defect["access"]["state"] == "BLOCKED_REOPEN", meter0_after_defect["access"]
        assert any(c["id"] == charge["id"] for c in meter0_after_defect["additional_charges"])
        print("[restart] second process continued with defect and additional guarantee accounting")
    finally:
        stderr2 = stop_server(process2)
        if "Traceback" in stderr2:
            print(stderr2[-4000:], file=sys.stderr)
            return 1

    print("RESTART_VERIFY_OK: state persisted across process restart and processing continued")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
