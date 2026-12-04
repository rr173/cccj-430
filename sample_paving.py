#!/usr/bin/env python3
"""Reproducible precast paving slab (预制铺面板) demo for the trench backend.

Starts the real HTTP server on an ephemeral port with a fresh SQLite database
and walks through the material-traceability rules added in
``road_trench/paving.py``:

  1. Two visually identical slab batches (B1 released, B2 pending) are mixed
     into one stack via an unevidenced transfer and installed at two managed
     meters.  Without evidence neither meter can be accepted; a late evidence
     pinning the first install to B1 flips meter 10 to acceptable while meter
     11 is forced onto the still-pending B2, and the worst-case replacement
     count drops from two slabs to one.
  2. Quarantine/release transitions invalidate and later restore material
     conditions; an acceptances-and-OPEN flow proves that existing valid
     acceptances and opening plans are invalidated in the same transaction
     while historical OPEN receipts and the guarantee ledger are preserved,
     and re-acceptance is required after recovery.
  3. Infeasible evidence is rejected with the prior state retained, operation
     ids replay/conflict correctly, and a full process restart keeps the work
     order, movements, evidence and operations usable.

Run:
    cd /workspace && python3 sample_paving.py
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from sample_concurrency import http_request, start_server, stop_server

WORKSPACE = Path(__file__).resolve().parent


class PavingDemo:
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

    def post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        status, body = http_request("POST", self.base_url + path, payload)
        if status != 200 or not body.get("ok"):
            raise AssertionError(
                f"POST {path} failed: HTTP {status} {json.dumps(body, ensure_ascii=False)}"
            )
        return body["data"]

    def get(self, path: str) -> dict[str, Any]:
        status, body = http_request("GET", self.base_url + path)
        if status != 200 or not body.get("ok"):
            raise AssertionError(f"GET {path} failed: HTTP {status} {body}")
        return body["data"]

    def post_error(self, path: str, payload: dict[str, Any], expected_code: str) -> dict[str, Any]:
        status, body = http_request("POST", self.base_url + path, payload)
        ok = (
            body.get("ok") is False
            and body["error"]["code"] == expected_code
            and status in (400, 404, 409)
        )
        self.check(ok, f"{path} -> {expected_code} (got HTTP {status} {body.get('error', {}).get('code')})", body)
        return body.get("error", {})

    def work_order(self, wo_id: str = "WO_MIX") -> dict[str, Any]:
        return self.get(f"/api/paving/work-orders/{wo_id}")

    def meter(self, meter: int) -> dict[str, Any]:
        return self.get(f"/api/meters/{meter}")


def make_road_ready(demo: PavingDemo, start: int, end: int, cid: str = "C_DEMO") -> None:
    demo.post("/api/contractors", {"id": cid, "name": "铺板演示队"})
    demo.post("/api/occupancies", {
        "id": f"OCC-{cid}", "contractor_id": cid, "start_m": start, "end_m": end,
    })
    demo.post("/api/completions", {
        "id": f"CMP-{cid}", "contractor_id": cid,
        "start_m": start, "end_m": end, "retest_value": 0.9,
    })
    demo.post("/api/inspections", {
        "id": f"INS-{cid}", "start_m": start, "end_m": end,
        "result": "CLEAR", "inspector": "独立巡检",
    })


def main() -> int:
    db_dir = Path(tempfile.mkdtemp(prefix="road-trench-paving-"))
    db_path = db_dir / "paving.db"
    print(f"[paving] database: {db_path}")
    process, base = start_server(db_path)
    demo = PavingDemo(base)
    try:
        print("\n== 1. 开立工单：两个批次、两个堆位、纳管米位 10/11 ==")
        make_road_ready(demo, 10, 12)
        demo.post("/api/paving/work-orders", {
            "id": "WO_MIX", "name": "混放铺板工单",
            "meters": [10, 11],
            "stacks": [{"stack_id": "S1", "label": "主堆位"}, {"stack_id": "S2", "label": "备用堆位"}],
            "batches": [{"batch_id": "B1", "label": "批号一"}, {"batch_id": "B2", "label": "批号二"}],
            "initial_stock": [
                {"batch_id": "B1", "stack_id": "S1", "quantity": 1},
                {"batch_id": "B2", "stack_id": "S2", "quantity": 2},
            ],
        })
        state = demo.work_order()
        demo.check(
            {s["stack_id"]: s["physical_total"] for s in state["stacks"]} == {"S1": 1, "S2": 2},
            "初始堆位实物总数 S1=1, S2=2",
            state["stacks"],
        )
        demo.check(all(b["status"] == "PENDING" for b in state["batches"]), "两批初始均为待放行")

        print("\n== 2. 混放并铺到两处米位（无凭据，批号不可区分）==")
        demo.post("/api/paving/work-orders/WO_MIX/movements", {
            "operation_id": "OP-MIX", "id": "MV_MIX",
            "from_stack": "S2", "to_stack": "S1", "quantity": 1,
        })
        demo.post("/api/paving/work-orders/WO_MIX/movements", {
            "operation_id": "OP-I10", "id": "MV_I10", "from_stack": "S1", "to_meter": 10,
        })
        demo.post("/api/paving/work-orders/WO_MIX/movements", {
            "operation_id": "OP-I11", "id": "MV_I11", "from_stack": "S1", "to_meter": 11,
        })
        state = demo.work_order()
        by_meter = {m["meter"]: m for m in state["meters"]}
        demo.check(
            by_meter[10]["possible_batch_ids"] == ["B1", "B2"]
            and by_meter[11]["possible_batch_ids"] == ["B1", "B2"],
            "无凭据时两处米位都可能是 B1 或 B2",
        )
        demo.check(state["max_replacement_slabs"] == 2, "最多要准备替换 2 块板", state["unreleased_installed"])
        demo.check(
            all(not m["satisfied"] for m in state["meters"]),
            "两批未放行，两处米位材料条件均不满足",
        )
        demo.post_error(
            "/api/acceptances",
            {"id": "ACC_BLOCKED", "start_m": 10, "end_m": 12},
            "ACCEPTANCE_NOT_READY",
        )

        print("\n== 3. 补证改变两处米位的验收资格（题目要求演示）==")
        demo.post("/api/paving/work-orders/WO_MIX/batches/B1/status",
                  {"operation_id": "OP-REL-B1", "status": "RELEASED"})
        # Before evidence, meter 11 could still be B1/B2; two-meter acceptance stays blocked.
        demo.post_error(
            "/api/acceptances",
            {"id": "ACC_TWO_EARLY", "start_m": 10, "end_m": 12},
            "ACCEPTANCE_NOT_READY",
        )
        demo.post("/api/paving/work-orders/WO_MIX/evidence", {
            "operation_id": "OP-EVID-I10", "movement_id": "MV_I10",
            "batch_id": "B1", "quantity": 1,
        })
        state = demo.work_order()
        by_meter = {m["meter"]: m for m in state["meters"]}
        demo.check(by_meter[10]["satisfied"] and by_meter[10]["possible_batch_ids"] == ["B1"],
                   "补证后米位 10 锁定为已放行 B1，材料条件满足", by_meter[10])
        demo.check(
            (not by_meter[11]["satisfied"]) and by_meter[11]["possible_batch_ids"] == ["B2"],
            "米位 11 被迫是待放行 B2，材料条件不满足",
            by_meter[11],
        )
        demo.check(state["max_replacement_slabs"] == 1, "最坏替换数下降为 1", state["unreleased_installed"])

        acc10 = demo.post("/api/acceptances", {"id": "ACC_10", "start_m": 10, "end_m": 11})
        demo.check(acc10["acceptance"]["status"] == "VALID", "米位 10 单米验收通过")
        demo.post_error(
            "/api/acceptances",
            {"id": "ACC_11", "start_m": 11, "end_m": 12},
            "ACCEPTANCE_NOT_READY",
        )
        demo.post("/api/road-receipts", {
            "acceptance_id": "ACC_10", "action": "OPEN", "confirmed_by": "维护者-吴师傅",
        })
        snap10 = demo.meter(10)
        demo.check(snap10["access"]["state"] == "OPEN", "米位 10 已开放通行", snap10["access"])

        print("\n== 4. 隔离 B2：与已铺米位 11 相关的验收联动（本例先放行 B2 再隔离演示失效）==")
        demo.post("/api/paving/work-orders/WO_MIX/batches/B2/status",
                  {"operation_id": "OP-REL-B2", "status": "RELEASED"})
        acc_full = demo.post("/api/acceptances", {"id": "ACC_FULL", "start_m": 10, "end_m": 12})
        demo.check(acc_full["acceptance"]["status"] == "VALID", "B2 放行后两米验收通过")

        demo.post("/api/paving/work-orders/WO_MIX/batches/B2/status",
                  {"operation_id": "OP-Q-B2", "status": "QUARANTINED"})
        snap11 = demo.meter(11)
        demo.check(
            [a["status"] for a in snap11["acceptances"] if a["id"] == "ACC_FULL"] == ["INVALID"],
            "隔离后覆盖米位 11 的验收立即失效",
        )
        demo.check(
            all(p["status"] == "INVALID" for p in snap11["opening_plans"]),
            "对应开放计划立即失效",
        )
        # The historical OPEN receipt covered [10,11); it stays on meter 10 even
        # though the later two-meter acceptance (and its plans) are now invalid.
        snap10_after = demo.meter(10)
        demo.check(
            snap10_after["access"]["historical_open_events_preserved"]
            and [e["action"] for e in snap10_after["road_events"]] == ["OPEN"],
            "历史 OPEN 通行回执保留",
            snap10_after["road_events"],
        )
        demo.check(
            snap10_after["guarantee_accounts"][0]["released_amount"] == 100,
            "担保账项保留，不回滚已释放金额",
        )
        demo.post_error(
            "/api/acceptances",
            {"id": "ACC_RETRY", "start_m": 10, "end_m": 12},
            "ACCEPTANCE_NOT_READY",
        )
        demo.post("/api/paving/work-orders/WO_MIX/batches/B2/status",
                  {"operation_id": "OP-REL-B2-AGAIN", "status": "RELEASED"})
        reaccepted = demo.post("/api/acceptances", {"id": "ACC_RETRY", "start_m": 10, "end_m": 12})
        demo.check(reaccepted["acceptance"]["status"] == "VALID", "材料恢复后重新验收通过")
        demo.check(reaccepted["release_count"] == 0, "原始担保不重复释放")

        print("\n== 5. 无解凭据拒绝且保留原状态；操作编号重放/冲突 ==")
        # MV_I11 cannot be B1: the only B1 slab was evidenced into meter 10.
        demo.post_error(
            "/api/paving/work-orders/WO_MIX/evidence",
            {"operation_id": "OP-BAD-EVID", "movement_id": "MV_I11",
             "batch_id": "B1", "quantity": 1},
            "PAVING_EVIDENCE_INFEASIBLE",
        )
        state_after = demo.work_order()
        demo.check(
            all(e["status"] != "VALID" or not (e["movement_id"] == "MV_I11" and e["batch_id"] == "B1")
                for e in state_after["evidence"]),
            "被拒凭据未写入，原状态保留",
        )
        replay = demo.post("/api/paving/work-orders/WO_MIX/evidence", {
            "operation_id": "OP-EVID-I10", "movement_id": "MV_I10",
            "batch_id": "B1", "quantity": 1,
        })
        demo.check(replay["evidence"]["movement_id"] == "MV_I10", "同号同内容重放返回原凭据")
        demo.post_error(
            "/api/paving/work-orders/WO_MIX/evidence",
            {"operation_id": "OP-EVID-I10", "movement_id": "MV_I10",
             "batch_id": "B2", "quantity": 1},
            "PAVING_OPERATION_CONFLICT",
        )
        # Physical stock guard.
        demo.post_error(
            "/api/paving/work-orders/WO_MIX/movements",
            {"operation_id": "OP-OVERSTOCK", "from_stack": "S1",
             "to_stack": "S2", "quantity": 9},
            "PAVING_STOCK_INSUFFICIENT",
        )

        print("\n== 6. 进程重启后工单、移动、凭据、操作编号继续可用 ==")
    finally:
        stderr = stop_server(process)
        if "Traceback" in stderr:
            print(stderr[-4000:], file=sys.stderr)
            return 1

    process2, base2 = start_server(db_path)
    try:
        demo2 = PavingDemo(base2)
        state = demo2.work_order()
        demo2.check(len(state["movements"]) == 3, "重启后 3 条移动记录仍在", len(state["movements"]))
        demo2.check(
            len([e for e in state["evidence"] if e["status"] == "VALID"]) == 1,
            "重启后有效凭据仍在",
        )
        replay = demo2.post("/api/paving/work-orders/WO_MIX/movements", {
            "operation_id": "OP-I10", "id": "MV_I10", "from_stack": "S1", "to_meter": 10,
        })
        demo2.check(replay["movement"]["movement_id"] == "MV_I10", "重启后操作编号重放返回原结果")
        # New operations keep working after restart.
        demo2.post("/api/paving/work-orders/WO_MIX/batches/B1/status",
                   {"operation_id": "OP-POST-RESTART", "status": "QUARANTINED"})
        snap10 = demo2.meter(10)
        demo2.check(
            snap10["access"]["paving_material_condition_satisfied"] is False,
            "重启后隔离 B1 立即反映到道路接口",
        )
    finally:
        stderr2 = stop_server(process2)
        if "Traceback" in stderr2:
            print(stderr2[-4000:], file=sys.stderr)
            return 1

    print(f"\n== 完成：{demo.checks + demo2.checks} 项检查，失败 {len(demo.failures) + len(demo2.failures)} 项 ==")
    if demo.failures or demo2.failures:
        print("FAILURES:", demo.failures + demo2.failures)
        return 1
    print("PAVING SAMPLE OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
