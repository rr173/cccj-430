"""Focused rule tests for the durable road-trench service.

Run from /workspace:
    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from road_trench.errors import ApiError
from road_trench.service import RoadService


class RoadServiceRuleTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="road-trench-test-")
        self.db_path = Path(self._tmp.name) / "test.db"
        self.service = RoadService(str(self.db_path), rate_per_meter=100)

    def tearDown(self) -> None:
        self.service.close()
        self._tmp.cleanup()

    def ready_segment(self, start: int = 0, end: int = 2, contractor: str = "C1") -> None:
        self.service.create_contractor({"id": contractor, "name": "测试队"})
        self.service.create_occupancy({
            "id": f"OCC-{contractor}",
            "contractor_id": contractor,
            "start_m": start,
            "end_m": end,
        })
        self.service.create_completion({
            "id": f"CMP-{contractor}",
            "contractor_id": contractor,
            "start_m": start,
            "end_m": end,
            "retest_value": 1.0,
        })
        self.service.create_inspection({
            "id": "INS-CLEAR",
            "start_m": start,
            "end_m": end,
            "result": "CLEAR",
            "inspector": "测试巡检",
        })
        self.service.create_acceptance({
            "id": "ACC-BASE",
            "start_m": start,
            "end_m": end,
        })

    def test_public_defect_blocks_but_never_charges_team(self) -> None:
        self.ready_segment(0, 2)
        defect = self.service.create_defect({
            "id": "DEF-PUBLIC",
            "start_m": 0,
            "end_m": 1,
            "responsibility": "PUBLIC_FOUNDATION",
            "confirmed_by": "道路管理方",
        })
        self.assertEqual(defect["defect"]["responsibility"], "PUBLIC_FOUNDATION")
        self.assertEqual(defect["reopening"]["reason"], "PUBLIC_FOUNDATION")
        self.assertNotIn("additional_charges", defect)

        meter0 = self.service.meter_snapshot(0)
        self.assertEqual(meter0["access"]["state"], "BLOCKED_REOPEN")
        self.assertEqual(meter0["additional_charges"], [])
        account = meter0["guarantee_accounts"][0]
        self.assertEqual((account["held_amount"], account["released_amount"], account["frozen_amount"]), (0, 100, 0))

        with self.assertRaises(ApiError) as ctx:
            self.service.create_acceptance({"id": "ACC-NEW", "start_m": 0, "end_m": 1})
        self.assertEqual(ctx.exception.code, "ACCEPTANCE_NOT_READY")
        self.assertTrue(any(i["code"] == "ACTIVE_REOPENING" for i in ctx.exception.details["issues"]))

        self.service.close_reopening("REOP-DEF-PUBLIC", {"confirmed_by": "维护者"})
        new_acc = self.service.create_acceptance({"id": "ACC-AFTER-CLOSE", "start_m": 0, "end_m": 1})
        self.assertEqual(new_acc["release_count"], 0)  # original release happened once

    def test_multiple_contractor_defects_charge_once_and_last_reversal_cancels(self) -> None:
        self.ready_segment(0, 1)
        d1 = self.service.create_defect({
            "id": "DEF-1", "start_m": 0, "end_m": 1,
            "responsibility": "CONTRACTOR", "contractor_id": "C1",
        })
        d2 = self.service.create_defect({
            "id": "DEF-2", "start_m": 0, "end_m": 1,
            "responsibility": "CONTRACTOR", "contractor_id": "C1",
        })
        charge_id = d1["additional_charges"][0]["id"]
        self.assertEqual(d2["additional_charges"][0]["id"], charge_id)
        self.assertEqual(d1["additional_amount_total"], 100)
        self.assertEqual(d2["additional_amount_total"], 100)

        review_one = self.service.create_review({
            "target_type": "DEFECT", "target_id": "DEF-2",
            "decision": "OVERTURN_INVALID", "reviewer": "复核",
        })
        self.assertEqual(review_one["resolved_additional_charges"], [])
        meter = self.service.meter_snapshot(0)
        self.assertEqual([c["id"] for c in meter["additional_charges"] if c["status"] == "ACTIVE"], [charge_id])

        review_last = self.service.create_review({
            "target_type": "DEFECT", "target_id": "DEF-1",
            "decision": "OVERTURN_INVALID", "reviewer": "复核",
        })
        resolved = review_last["resolved_additional_charges"][0]
        self.assertEqual(resolved["charge"]["status"], "CANCELLED")
        self.assertEqual(resolved["charge"]["outstanding_amount"], 0)
        self.assertIsNone(resolved["refund_claim"])

        meter = self.service.meter_snapshot(0)
        self.assertEqual(meter["additional_charges"][0]["status"], "CANCELLED")
        self.assertEqual(meter["refund_claims"], [])
        cancellation = [e for e in meter["ledger"] if e["entry_type"] == "ADDITIONAL_GUARANTEE_CANCELLED"]
        self.assertEqual(sum(e["amount"] for e in cancellation), 100)

    def test_paid_additional_becomes_refund_claim_on_last_reversal(self) -> None:
        self.ready_segment(3, 4)
        defect = self.service.create_defect({
            "id": "DEF-PAID", "start_m": 3, "end_m": 4,
            "responsibility": "CONTRACTOR", "contractor_id": "C1",
        })
        charge_id = defect["additional_charges"][0]["id"]
        paid = self.service.record_guarantee_payment({
            "charge_id": charge_id, "amount": 100, "paid_by": "team finance",
        })
        self.assertEqual(paid["additional_charge"]["paid_amount"], 100)

        review = self.service.create_review({
            "target_type": "DEFECT", "target_id": "DEF-PAID",
            "decision": "OVERTURN_TO_PUBLIC", "reviewer": "复核",
        })
        resolved = review["resolved_additional_charges"][0]
        self.assertEqual(resolved["charge"]["status"], "REFUNDABLE")
        self.assertEqual(resolved["refund_claim"]["amount"], 100)
        claims = self.service.list_refund_claims()
        self.assertEqual(len(claims), 1)
        settled = self.service.settle_refund_claim(claims[0]["id"], {"paid_by": "finance"})
        self.assertEqual(settled["refund_claim"]["status"], "PAID")

    def test_concurrent_overlapping_acceptances_release_each_team_meter_once(self) -> None:
        self.service.create_contractor({"id": "C_A", "name": "A"})
        self.service.create_contractor({"id": "C_B", "name": "B"})
        for contractor in ("C_A", "C_B"):
            self.service.create_occupancy({"id": f"OCC-{contractor}", "contractor_id": contractor, "start_m": 0, "end_m": 4})
            self.service.create_completion({"id": f"CMP-{contractor}", "contractor_id": contractor, "start_m": 0, "end_m": 4, "retest_value": 1})
        self.service.create_inspection({"id": "INS-OK", "start_m": 0, "end_m": 4, "result": "CLEAR", "inspector": "巡检"})

        intervals = [(0, 1), (1, 2), (2, 3), (3, 4), (0, 2), (1, 3), (2, 4), (0, 4)]
        barrier = threading.Barrier(len(intervals))
        errors: list[BaseException] = []

        def accept(index: int, interval: tuple[int, int]) -> None:
            try:
                barrier.wait(timeout=10)
                self.service.create_acceptance({
                    "id": f"ACC-CONC-{index}",
                    "start_m": interval[0],
                    "end_m": interval[1],
                })
            except BaseException as exc:  # collected and asserted below
                errors.append(exc)

        threads = [threading.Thread(target=accept, args=(i, interval)) for i, interval in enumerate(intervals)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(errors, [])

        for meter in range(4):
            snapshot = self.service.meter_snapshot(meter)
            self.assertEqual(len(snapshot["release_allocations"]), 2, meter)
            self.assertEqual({r["contractor_id"] for r in snapshot["release_allocations"]}, {"C_A", "C_B"})
        accounts = self.service.list_guarantee_accounts()
        self.assertEqual(len(accounts), 8)
        self.assertTrue(all(a["released_amount"] == 100 and a["held_amount"] == 0 for a in accounts))


if __name__ == "__main__":
    unittest.main(verbosity=2)
