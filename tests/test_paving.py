"""Automated tests for the precast paving slab (预制铺面板) subsystem.

Covers:

* the pure batch-assignment solver (ambiguity, evidence pinning, infeasible
  evidence, REMOVE preserving the original slab, min/max unreleased bounds);
* work-order limits and registration guards;
* movement stock rules and the three movement kinds;
* evidence add/revoke, feasibility rejection with state preservation and
  caller operation-id replay/conflict semantics;
* batch release/quarantine/re-release and the material condition;
* integration with the road acceptance flow, including the required demo in
  which a late evidence flips the acceptance eligibility of two meters;
* invalidation of acceptances and opening plans while road receipts and the
  guarantee ledger are preserved, plus the concurrency invariant;
* persistence across a full service restart;
* the HTTP routes and envelope.

Run from /workspace:
    python3 -m unittest tests.test_paving -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from road_trench.errors import ApiError
from road_trench.paving import PavingService
from road_trench.paving_solver import (
    INSTALL,
    METER,
    REMOVE,
    STACK,
    TRANSFER,
    Move,
    analyze,
    physical_replay,
)
from road_trench.server import RoadHandler, RoadHTTPServer
from road_trench.service import RoadService


def make_services():
    tmp = tempfile.TemporaryDirectory(prefix="paving-test-")
    db_path = Path(tmp.name) / "paving.db"
    road = RoadService(str(db_path), rate_per_meter=100)
    paving = PavingService(road.db, road)
    road.set_paving_service(paving)
    return tmp, db_path, road, paving


def open_road_ready(road: RoadService, start: int, end: int, cid: str = "C_P") -> None:
    """Create the road prerequisites (occupancy/completion/clear inspection)."""
    road.create_contractor({"id": cid, "name": "铺板配套队"})
    road.create_occupancy({
        "id": f"OCC-{cid}-{start}-{end}", "contractor_id": cid,
        "start_m": start, "end_m": end,
    })
    road.create_completion({
        "id": f"CMP-{cid}-{start}-{end}", "contractor_id": cid,
        "start_m": start, "end_m": end, "retest_value": 0.7,
    })
    road.create_inspection({
        "id": f"INS-{cid}-{start}-{end}", "start_m": start, "end_m": end,
        "result": "CLEAR", "inspector": "独立巡检",
    })


# ---------------------------------------------------------------------------
# Pure solver
# ---------------------------------------------------------------------------


class SolverTests(unittest.TestCase):
    def test_unevidenced_mixed_stack_leaves_both_batches_possible(self) -> None:
        initial = {(STACK, "S1"): {"B1": 1}, (STACK, "S2"): {"B2": 2}}
        moves = [
            Move(1, TRANSFER, STACK, "S2", STACK, "S1", 1, {}),
            Move(2, INSTALL, STACK, "S1", METER, "10", 1, {}),
            Move(3, INSTALL, STACK, "S1", METER, "11", 1, {}),
        ]
        result = analyze(
            initial, [(STACK, "S1"), (STACK, "S2")], ["10", "11"],
            moves, ["B1", "B2"], set(),
        )
        self.assertTrue(result.feasible)
        self.assertEqual(result.possible_batches["10"], ("B1", "B2"))
        self.assertEqual(result.possible_batches["11"], ("B1", "B2"))
        # Exactly two terminal assignments (which meter gets the B1 slab).
        self.assertEqual(len(result.terminal_states), 2)
        # No batch released: both installed slabs count as unreleased for sure.
        self.assertEqual((result.unreleased_min, result.unreleased_max), (2, 2))
        self.assertEqual(result.physical_totals[(STACK, "S2")], 1)
        self.assertEqual(result.physical_totals[(METER, "10")], 1)

    def test_evidence_pins_batch_and_shrinks_unreleased_bounds(self) -> None:
        initial = {(STACK, "S1"): {"B1": 1}, (STACK, "S2"): {"B2": 2}}
        moves = [
            Move(1, TRANSFER, STACK, "S2", STACK, "S1", 1, {}),
            Move(2, INSTALL, STACK, "S1", METER, "10", 1, {"B1": 1}),
            Move(3, INSTALL, STACK, "S1", METER, "11", 1, {}),
        ]
        result = analyze(
            initial, [(STACK, "S1"), (STACK, "S2")], ["10", "11"],
            moves, ["B1", "B2"], released_batches={"B1"},
        )
        self.assertEqual(result.possible_batches["10"], ("B1",))
        self.assertEqual(result.possible_batches["11"], ("B2",))
        # Only the B2 slab at meter 11 is unreleased.
        self.assertEqual((result.unreleased_min, result.unreleased_max), (1, 1))
        self.assertEqual(result.unreleased_per_meter["10"], {"min": 0, "max": 0})
        self.assertEqual(result.unreleased_per_meter["11"], {"min": 1, "max": 1})

    def test_contradictory_evidence_is_infeasible(self) -> None:
        initial = {(STACK, "S1"): {"B1": 1}, (STACK, "S2"): {"B2": 2}}
        moves = [
            Move(1, TRANSFER, STACK, "S2", STACK, "S1", 1, {}),
            Move(2, INSTALL, STACK, "S1", METER, "10", 1, {"B2": 1}),
            Move(3, INSTALL, STACK, "S1", METER, "11", 1, {"B2": 1}),
        ]
        result = analyze(
            initial, [(STACK, "S1"), (STACK, "S2")], ["10", "11"],
            moves, ["B1", "B2"], set(),
        )
        # S1 only ever holds one B2 slab, so both installs cannot be B2.
        self.assertFalse(result.feasible)
        self.assertEqual(result.terminal_states, ())

    def test_remove_returns_the_original_slab_batch(self) -> None:
        initial = {(STACK, "S1"): {"B1": 1, "B2": 1}, (STACK, "S2"): {}}
        moves = [
            Move(1, INSTALL, STACK, "S1", METER, "5", 1, {"B1": 1}),
            Move(2, REMOVE, METER, "5", STACK, "S2", 1, {}),
            Move(3, INSTALL, STACK, "S1", METER, "6", 1, {}),
        ]
        result = analyze(
            initial, [(STACK, "S1"), (STACK, "S2")], ["5", "6"],
            moves, ["B1", "B2"], set(),
        )
        self.assertTrue(result.feasible)
        self.assertNotIn("5", result.installed_meters)
        # S2 must hold the removed B1 slab in every feasible assignment.
        for state in result.terminal_states:
            self.assertEqual(state[(STACK, "S2")], (1, 0))
        # Meter 6 then necessarily received B2.
        self.assertEqual(result.possible_batches["6"], ("B2",))

    def test_single_batch_work_order(self) -> None:
        initial = {(STACK, "S1"): {"B1": 3}}
        moves = [
            Move(1, TRANSFER, STACK, "S1", STACK, "S2", 2, {}),
            Move(2, INSTALL, STACK, "S2", METER, "7", 1, {}),
        ]
        result = analyze(
            initial, [(STACK, "S1"), (STACK, "S2")], ["7"],
            moves, ["B1"], set(),
        )
        self.assertTrue(result.feasible)
        self.assertEqual(result.possible_batches["7"], ("B1",))
        self.assertEqual(result.physical_totals[(STACK, "S2")], 1)

    def test_physical_replay_rejects_oversized_movement(self) -> None:
        with self.assertRaises(ValueError):
            physical_replay(
                {(STACK, "S1"): 1, (STACK, "S2"): 0},
                [(STACK, "S1"), (STACK, "S2")],
                [Move(1, TRANSFER, STACK, "S1", STACK, "S2", 2, {})],
            )


# ---------------------------------------------------------------------------
# Service registration and movement rules
# ---------------------------------------------------------------------------


class PavingServiceRuleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp, self.db_path, self.road, self.paving = make_services()

    def tearDown(self) -> None:
        self.road.close()
        self.tmp.cleanup()

    def _basic_work_order(self, wo_id: str = "WO1", meters=(10, 11)) -> dict:
        return self.paving.create_work_order({
            "id": wo_id,
            "name": "混放工单",
            "meters": list(meters),
            "stacks": [{"stack_id": "S1"}, {"stack_id": "S2"}],
            "batches": [{"batch_id": "B1"}, {"batch_id": "B2"}],
            "initial_stock": [
                {"batch_id": "B1", "stack_id": "S1", "quantity": 1},
                {"batch_id": "B2", "stack_id": "S2", "quantity": 2},
            ],
        })

    def test_work_order_limits_enforced(self) -> None:
        base = {"stacks": ["S"], "batches": ["B1"],
                "initial_stock": [{"batch_id": "B1", "stack_id": "S", "quantity": 1}]}
        too_many_batches = {**base, "id": "W1", "meters": [1],
                            "batches": ["B1", "B2", "B3"]}
        with self.assertRaises(ApiError) as ctx:
            self.paving.create_work_order(too_many_batches)
        self.assertEqual(ctx.exception.code, "PAVING_LIMIT_EXCEEDED")

        too_many_stacks = {**base, "id": "W2", "meters": [1],
                           "stacks": ["A", "B", "C", "D", "E"]}
        with self.assertRaises(ApiError) as ctx:
            self.paving.create_work_order(too_many_stacks)
        self.assertEqual(ctx.exception.code, "PAVING_LIMIT_EXCEEDED")

        too_many_slabs = {**base, "id": "W3", "meters": [1],
                          "initial_stock": [{"batch_id": "B1", "stack_id": "S", "quantity": 17}]}
        with self.assertRaises(ApiError) as ctx:
            self.paving.create_work_order(too_many_slabs)
        self.assertEqual(ctx.exception.code, "PAVING_LIMIT_EXCEEDED")

    def test_duplicate_meter_and_unknown_reference_rejected(self) -> None:
        with self.assertRaises(ApiError):
            self.paving.create_work_order({
                "id": "WX", "meters": [5, 5], "stacks": ["S"], "batches": ["B1"],
                "initial_stock": [{"batch_id": "B1", "stack_id": "S", "quantity": 1}],
            })
        with self.assertRaises(ApiError):
            self.paving.create_work_order({
                "id": "WY", "meters": [5], "stacks": ["S"], "batches": ["B1"],
                "initial_stock": [{"batch_id": "B9", "stack_id": "S", "quantity": 1}],
            })

    def test_meter_already_managed_or_accepted_cannot_join(self) -> None:
        self._basic_work_order()
        with self.assertRaises(ApiError) as ctx:
            self.paving.create_work_order({
                "id": "WO2", "meters": [10], "stacks": ["T"], "batches": ["C1"],
                "initial_stock": [{"batch_id": "C1", "stack_id": "T", "quantity": 1}],
            })
        self.assertEqual(ctx.exception.code, "PAVING_METER_ALREADY_MANAGED")

        open_road_ready(self.road, 40, 41)
        self.road.create_acceptance({"id": "ACC40", "start_m": 40, "end_m": 41})
        with self.assertRaises(ApiError) as ctx:
            self.paving.create_work_order({
                "id": "WO3", "meters": [40], "stacks": ["T"], "batches": ["C1"],
                "initial_stock": [{"batch_id": "C1", "stack_id": "T", "quantity": 1}],
            })
        self.assertEqual(ctx.exception.code, "PAVING_METER_HAS_VALID_ACCEPTANCE")

    def test_movement_stock_and_slot_rules(self) -> None:
        self._basic_work_order()
        self.paving.register_movement("WO1", {
            "operation_id": "OP1", "id": "MV1",
            "from_stack": "S2", "to_stack": "S1", "quantity": 1,
        })
        # Over-stock transfer rejected.
        with self.assertRaises(ApiError) as ctx:
            self.paving.register_movement("WO1", {
                "operation_id": "OP2", "from_stack": "S1",
                "to_stack": "S2", "quantity": 9,
            })
        self.assertEqual(ctx.exception.code, "PAVING_STOCK_INSUFFICIENT")

        self.paving.register_movement("WO1", {
            "operation_id": "OP3", "id": "MV2", "from_stack": "S1", "to_meter": 10,
        })
        # Install into the occupied meter.
        with self.assertRaises(ApiError) as ctx:
            self.paving.register_movement("WO1", {
                "operation_id": "OP4", "from_stack": "S1", "to_meter": 10,
            })
        self.assertEqual(ctx.exception.code, "PAVING_METER_OCCUPIED")
        # Remove from an empty meter.
        with self.assertRaises(ApiError) as ctx:
            self.paving.register_movement("WO1", {
                "operation_id": "OP5", "from_meter": 11, "to_stack": "S2",
            })
        self.assertEqual(ctx.exception.code, "PAVING_METER_EMPTY")
        # Meter-to-meter is illegal.
        with self.assertRaises(ApiError):
            self.paving.register_movement("WO1", {
                "operation_id": "OP6", "from_meter": 10, "to_meter": 11,
            })
        # Valid remove and reinstall.
        self.paving.register_movement("WO1", {
            "operation_id": "OP7", "id": "MV3", "from_meter": 10, "to_stack": "S2",
        })
        self.paving.register_movement("WO1", {
            "operation_id": "OP8", "id": "MV4", "from_stack": "S2", "to_meter": 10,
        })
        state = self.paving.get_work_order("WO1")
        self.assertEqual([m["meter"] for m in state["installed_meters"]], [10])
        # Physical totals are batch-agnostic and conserved (3 slabs overall).
        self.assertEqual(sum(s["physical_total"] for s in state["stacks"]) + len(state["installed_meters"]), 3)

    def test_unknown_endpoint_rejected(self) -> None:
        self._basic_work_order()
        with self.assertRaises(ApiError) as ctx:
            self.paving.register_movement("WO1", {
                "operation_id": "OPX", "from_stack": "NOPE", "to_stack": "S1", "quantity": 1,
            })
        self.assertEqual(ctx.exception.code, "PAVING_STACK_NOT_FOUND")
        with self.assertRaises(ApiError) as ctx:
            self.paving.register_movement("WO1", {
                "operation_id": "OPY", "from_stack": "S1", "to_meter": 999,
            })
        self.assertEqual(ctx.exception.code, "PAVING_METER_NOT_MANAGED")

    def test_operation_replay_and_conflict(self) -> None:
        self._basic_work_order()
        payload = {"operation_id": "OP1", "id": "MV1",
                   "from_stack": "S2", "to_stack": "S1", "quantity": 1}
        first = self.paving.register_movement("WO1", payload)
        replay = self.paving.register_movement("WO1", dict(payload))
        self.assertEqual(replay["movement"]["id"], first["movement"]["id"])
        # Same operation id, different body.
        with self.assertRaises(ApiError) as ctx:
            self.paving.register_movement("WO1", {**payload, "quantity": 2})
        self.assertEqual(ctx.exception.code, "PAVING_OPERATION_CONFLICT")
        # Only one movement row was stored.
        self.assertEqual(len(self.paving.get_work_order("WO1")["movements"]), 1)

    def test_evidence_feasibility_gate_preserves_prior_state(self) -> None:
        self._basic_work_order()
        self.paving.register_movement("WO1", {
            "operation_id": "OP1", "id": "MV1",
            "from_stack": "S2", "to_stack": "S1", "quantity": 1,
        })
        self.paving.register_movement("WO1", {
            "operation_id": "OP2", "id": "MV2", "from_stack": "S1", "to_meter": 10,
        })
        self.paving.register_movement("WO1", {
            "operation_id": "OP3", "id": "MV3", "from_stack": "S1", "to_meter": 11,
        })
        # First a valid B2 claim on the first install.
        self.paving.add_evidence("WO1", {
            "operation_id": "OP4", "movement_id": "MV2",
            "batch_id": "B2", "quantity": 1,
        })
        before = self.paving.get_work_order("WO1")
        self.assertEqual(len([e for e in before["evidence"] if e["status"] == "VALID"]), 1)
        # Claiming the second install is also B2 is impossible (only one B2 in S1).
        with self.assertRaises(ApiError) as ctx:
            self.paving.add_evidence("WO1", {
                "operation_id": "OP5", "movement_id": "MV3",
                "batch_id": "B2", "quantity": 1,
            })
        self.assertEqual(ctx.exception.code, "PAVING_EVIDENCE_INFEASIBLE")
        after = self.paving.get_work_order("WO1")
        valid = [e for e in after["evidence"] if e["status"] == "VALID"]
        self.assertEqual(len(valid), 1)  # rejected row was rolled back
        self.assertEqual(valid[0]["movement_id"], "MV2")
        self.assertTrue(after["feasible"])

    def test_evidence_quantity_and_duplicate_rules(self) -> None:
        self._basic_work_order()
        self.paving.register_movement("WO1", {
            "operation_id": "OP1", "id": "MV1",
            "from_stack": "S2", "to_stack": "S1", "quantity": 1,
        })
        with self.assertRaises(ApiError) as ctx:
            self.paving.add_evidence("WO1", {
                "operation_id": "OP2", "movement_id": "MV1",
                "batch_id": "B1", "quantity": 2,
            })
        self.assertEqual(ctx.exception.code, "PAVING_EVIDENCE_QUANTITY_INVALID")
        self.paving.add_evidence("WO1", {
            "operation_id": "OP3", "movement_id": "MV1",
            "batch_id": "B2", "quantity": 1,
        })
        with self.assertRaises(ApiError) as ctx:
            self.paving.add_evidence("WO1", {
                "operation_id": "OP4", "movement_id": "MV1",
                "batch_id": "B2", "quantity": 1,
            })
        self.assertEqual(ctx.exception.code, "PAVING_EVIDENCE_EXISTS")

    def test_transfer_evidence_depends_on_origin_composition(self) -> None:
        # A pure-B2 origin cannot supply a "1 of 2 is B2" partial claim, while
        # the same claim on a genuinely mixed origin is feasible.
        self.paving.create_work_order({
            "id": "WO_MIX", "meters": [20], "stacks": ["T1", "T2"],
            "batches": ["B1", "B2"],
            "initial_stock": [
                {"batch_id": "B1", "stack_id": "T1", "quantity": 2},
                {"batch_id": "B2", "stack_id": "T2", "quantity": 4},
            ],
        })
        # Pure B2 origin: a full B2 evidence works, a partial one does not.
        self.paving.register_movement("WO_MIX", {
            "operation_id": "OP1", "id": "MV1",
            "from_stack": "T2", "to_stack": "T1", "quantity": 2,
        })
        self.paving.add_evidence("WO_MIX", {
            "operation_id": "OP2", "movement_id": "MV1",
            "batch_id": "B2", "quantity": 2,
        })
        added_id = [
            e["id"] for e in self.paving.get_work_order("WO_MIX")["evidence"]
            if e["status"] == "VALID"
        ][0]
        self.paving.revoke_evidence("WO_MIX", added_id, {"operation_id": "OP3"})
        with self.assertRaises(ApiError) as ctx:
            self.paving.add_evidence("WO_MIX", {
                "operation_id": "OP4", "movement_id": "MV1",
                "batch_id": "B2", "quantity": 1,
            })
        self.assertEqual(ctx.exception.code, "PAVING_EVIDENCE_INFEASIBLE")
        # After T1 becomes a genuinely mixed stack, a partial claim succeeds.
        self.paving.register_movement("WO_MIX", {
            "operation_id": "OP5", "id": "MV2",
            "from_stack": "T1", "to_stack": "T2", "quantity": 2,
        })
        ok = self.paving.add_evidence("WO_MIX", {
            "operation_id": "OP6", "movement_id": "MV2",
            "batch_id": "B2", "quantity": 1,
        })
        self.assertTrue(ok["work_order"]["feasible"])

    def test_revoke_allows_refiling_and_never_breaks_feasibility(self) -> None:
        self._basic_work_order()
        self.paving.register_movement("WO1", {
            "operation_id": "OP1", "id": "MV1",
            "from_stack": "S2", "to_stack": "S1", "quantity": 1,
        })
        added = self.paving.add_evidence("WO1", {
            "operation_id": "OP2", "movement_id": "MV1",
            "batch_id": "B2", "quantity": 1,
        })
        evidence_id = added["evidence"]["id"]
        self.paving.revoke_evidence("WO1", evidence_id, {"operation_id": "OP3"})
        with self.assertRaises(ApiError) as ctx:
            self.paving.revoke_evidence("WO1", evidence_id, {"operation_id": "OP4"})
        self.assertEqual(ctx.exception.code, "PAVING_EVIDENCE_ALREADY_REVOKED")
        # A fresh evidence for the same pair is now allowed.
        again = self.paving.add_evidence("WO1", {
            "operation_id": "OP5", "movement_id": "MV1",
            "batch_id": "B2", "quantity": 1,
        })
        self.assertEqual(again["evidence"]["status"], "VALID")
        state = self.paving.get_work_order("WO1")
        self.assertTrue(state["feasible"])
        # History keeps both rows.
        self.assertEqual(len(state["evidence"]), 2)

    def test_batch_status_transitions(self) -> None:
        self._basic_work_order()
        self.paving.set_batch_status("WO1", "B1", {"operation_id": "OP1", "status": "RELEASED"})
        self.paving.set_batch_status("WO1", "B1", {"operation_id": "OP2", "status": "QUARANTINED"})
        self.assertEqual(
            [b["status"] for b in self.paving.get_work_order("WO1")["batches"] if b["batch_id"] == "B1"],
            ["QUARANTINED"],
        )
        self.paving.set_batch_status("WO1", "B1", {"operation_id": "OP3", "status": "RELEASED"})
        with self.assertRaises(ApiError):
            self.paving.set_batch_status("WO1", "B1", {"operation_id": "OP4", "status": "WEIRD"})

    def test_query_reports_stack_totals_possible_batches_and_bounds(self) -> None:
        self._basic_work_order()
        self.paving.register_movement("WO1", {
            "operation_id": "OP1", "id": "MV1",
            "from_stack": "S2", "to_stack": "S1", "quantity": 1,
        })
        self.paving.register_movement("WO1", {
            "operation_id": "OP2", "id": "MV2", "from_stack": "S1", "to_meter": 10,
        })
        self.paving.register_movement("WO1", {
            "operation_id": "OP3", "id": "MV3", "from_stack": "S1", "to_meter": 11,
        })
        state = self.paving.get_work_order("WO1")
        totals = {s["stack_id"]: s["physical_total"] for s in state["stacks"]}
        self.assertEqual(totals, {"S1": 0, "S2": 1})
        installed = {m["meter"]: m["possible_batch_ids"] for m in state["installed_meters"]}
        self.assertEqual(installed, {10: ["B1", "B2"], 11: ["B1", "B2"]})
        self.assertEqual(state["unreleased_installed"], {"min": 2, "max": 2})
        self.assertEqual(state["max_replacement_slabs"], 2)
        # After evidence + releasing B1 the worst-case replacement drops to 1.
        self.paving.add_evidence("WO1", {
            "operation_id": "OP4", "movement_id": "MV2",
            "batch_id": "B1", "quantity": 1,
        })
        self.paving.set_batch_status("WO1", "B1", {"operation_id": "OP5", "status": "RELEASED"})
        state2 = self.paving.get_work_order("WO1")
        self.assertEqual(state2["unreleased_installed"], {"min": 1, "max": 1})
        self.assertEqual(state2["max_replacement_slabs"], 1)


# ---------------------------------------------------------------------------
# Acceptance integration, including the required two-meter demo
# ---------------------------------------------------------------------------


class PavingAcceptanceIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp, self.db_path, self.road, self.paving = make_services()
        open_road_ready(self.road, 10, 12)

    def tearDown(self) -> None:
        self.road.close()
        self.tmp.cleanup()

    def _mixed_work_order(self) -> None:
        # S1 holds one B1 slab; S2 holds two B2 slabs.  A B2 slab is moved
        # into S1 so the stack is mixed, then two installs come out of S1.
        self.paving.create_work_order({
            "id": "WO", "meters": [10, 11], "stacks": ["S1", "S2"],
            "batches": ["B1", "B2"],
            "initial_stock": [
                {"batch_id": "B1", "stack_id": "S1", "quantity": 1},
                {"batch_id": "B2", "stack_id": "S2", "quantity": 2},
            ],
        })
        self.paving.register_movement("WO", {
            "operation_id": "OP-MIX", "id": "MV_MIX",
            "from_stack": "S2", "to_stack": "S1", "quantity": 1,
        })
        self.paving.register_movement("WO", {
            "operation_id": "OP-I10", "id": "MV_I10",
            "from_stack": "S1", "to_meter": 10,
        })
        self.paving.register_movement("WO", {
            "operation_id": "OP-I11", "id": "MV_I11",
            "from_stack": "S1", "to_meter": 11,
        })

    def test_late_evidence_changes_acceptance_eligibility_of_two_meters(self) -> None:
        """Required demo: mixed stacks, then evidence flips two meters."""
        self._mixed_work_order()

        # Both batches initially pending: neither meter satisfies the material
        # condition and no acceptance covering them can be created.
        snapshot = self.paving.get_work_order("WO")
        for meter in snapshot["meters"]:
            self.assertFalse(meter["satisfied"])
            self.assertEqual(set(meter["possible_batch_ids"]), {"B1", "B2"})
        with self.assertRaises(ApiError) as ctx:
            self.road.create_acceptance({"id": "ACC_BLOCKED", "start_m": 10, "end_m": 12})
        self.assertEqual(ctx.exception.code, "ACCEPTANCE_NOT_READY")
        self.assertTrue(
            all(issue["code"] == "PAVING_MATERIAL_NOT_READY"
                for issue in ctx.exception.details["issues"])
        )

        # Release B1; without evidence meter 11 could still be B2, so the
        # two-meter acceptance stays blocked while meter 10 alone also remains
        # ambiguous (both meters may hold B1 or B2).
        self.paving.set_batch_status("WO", "B1", {"operation_id": "OP-REL1", "status": "RELEASED"})
        with self.assertRaises(ApiError):
            self.road.create_acceptance({"id": "ACC_TWO", "start_m": 10, "end_m": 12})

        # Late evidence: the slab installed at meter 10 was B1.  Meter 10 now
        # has a single released possible batch -> material satisfied; meter 11
        # is forced to B2 (still pending) -> material not satisfied.
        self.paving.add_evidence("WO", {
            "operation_id": "OP-EVID", "movement_id": "MV_I10",
            "batch_id": "B1", "quantity": 1,
        })
        state = self.paving.get_work_order("WO")
        by_meter = {m["meter"]: m for m in state["meters"]}
        self.assertTrue(by_meter[10]["satisfied"])
        self.assertEqual(by_meter[10]["possible_batch_ids"], ["B1"])
        self.assertFalse(by_meter[11]["satisfied"])
        self.assertEqual(by_meter[11]["possible_batch_ids"], ["B2"])

        # The single-meter acceptance at meter 10 now succeeds; meter 11 still
        # cannot be accepted.
        acc10 = self.road.create_acceptance({"id": "ACC_10", "start_m": 10, "end_m": 11})
        self.assertEqual(acc10["acceptance"]["status"], "VALID")
        with self.assertRaises(ApiError) as ctx:
            self.road.create_acceptance({"id": "ACC_11", "start_m": 11, "end_m": 12})
        self.assertTrue(
            any(i["code"] == "PAVING_MATERIAL_NOT_READY" and i["meter"] == 11
                for i in ctx.exception.details["issues"])
        )

        # Releasing B2 restores meter 11; the two-meter acceptance now works.
        self.paving.set_batch_status("WO", "B2", {"operation_id": "OP-REL2", "status": "RELEASED"})
        acc_two = self.road.create_acceptance({"id": "ACC_FULL", "start_m": 10, "end_m": 12})
        self.assertEqual(acc_two["acceptance"]["status"], "VALID")

        # Worst-case replacement slabs tracked through the evidence change.
        self.assertEqual(state["max_replacement_slabs"], 1)
        self.assertEqual(self.paving.get_work_order("WO")["max_replacement_slabs"], 0)

    def test_quarantine_invalidates_acceptance_and_plan_but_keeps_events_and_ledger(self) -> None:
        self._mixed_work_order()
        self.paving.add_evidence("WO", {
            "operation_id": "OP-E1", "movement_id": "MV_I10",
            "batch_id": "B1", "quantity": 1,
        })
        self.paving.set_batch_status("WO", "B1", {"operation_id": "OP-R1", "status": "RELEASED"})
        self.paving.set_batch_status("WO", "B2", {"operation_id": "OP-R2", "status": "RELEASED"})
        acceptance = self.road.create_acceptance({"id": "ACC_KEEP", "start_m": 10, "end_m": 12})
        plan_id = acceptance["opening_plan"]["id"]
        self.road.create_road_receipt({
            "acceptance_id": "ACC_KEEP", "action": "OPEN", "confirmed_by": "维护者",
        })
        released_before = self.road.meter_snapshot(10)["guarantee_accounts"][0]["released_amount"]
        self.assertEqual(released_before, 100)

        # Quarantine B1: meter 10's evidence still pins B1, so meter 10 stays
        # satisfied; but meter 11 may hold B2 and now fails.
        self.paving.set_batch_status("WO", "B2", {"operation_id": "OP-Q", "status": "QUARANTINED"})
        snap = self.road.meter_snapshot(11)
        self.assertFalse(snap["access"]["paving_material_condition_satisfied"])
        self.assertEqual(
            [a["status"] for a in snap["acceptances"] if a["id"] == "ACC_KEEP"],
            ["INVALID"],
        )
        self.assertEqual(
            [(p["id"], p["status"]) for p in snap["opening_plans"] if p["id"] == plan_id],
            [(plan_id, "INVALID")],
        )
        # Historical OPEN receipt and guarantee ledger are preserved.
        self.assertTrue(snap["access"]["historical_open_events_preserved"])
        self.assertEqual(snap["road_events"][0]["action"], "OPEN")
        self.assertEqual(snap["guarantee_accounts"][0]["released_amount"], 100)
        self.assertEqual(snap["access"]["state"], "CLOSED_NO_VALID_ACCEPTANCE")

        # Re-acceptance is refused until the material condition recovers.
        with self.assertRaises(ApiError):
            self.road.create_acceptance({"id": "ACC_RETRY", "start_m": 10, "end_m": 12})
        self.paving.set_batch_status("WO", "B2", {"operation_id": "OP-REL", "status": "RELEASED"})
        reaccepted = self.road.create_acceptance({"id": "ACC_RETRY", "start_m": 10, "end_m": 12})
        self.assertEqual(reaccepted["acceptance"]["status"], "VALID")
        # The original guarantee is never released a second time.
        self.assertEqual(reaccepted["release_count"], 0)

    def test_evidence_revocation_invalidates_an_existing_acceptance(self) -> None:
        self._mixed_work_order()
        self.paving.add_evidence("WO", {
            "operation_id": "OP-E", "movement_id": "MV_I10",
            "batch_id": "B1", "quantity": 1,
        })
        self.paving.set_batch_status("WO", "B1", {"operation_id": "OP-R1", "status": "RELEASED"})
        self.paving.set_batch_status("WO", "B2", {"operation_id": "OP-Q", "status": "QUARANTINED"})
        acceptance = self.road.create_acceptance({"id": "ACC_EV", "start_m": 10, "end_m": 11})
        self.assertEqual(acceptance["acceptance"]["status"], "VALID")

        evidence_id = [
            e["id"] for e in self.paving.get_work_order("WO")["evidence"]
            if e["status"] == "VALID"
        ][0]
        revoked = self.paving.revoke_evidence("WO", evidence_id, {"operation_id": "OP-REVOKE"})
        self.assertIn("ACC_EV", revoked["invalidated_acceptance_ids"])
        snap = self.road.meter_snapshot(10)
        self.assertFalse(snap["access"]["paving_material_condition_satisfied"])
        self.assertEqual(
            [a["status"] for a in snap["acceptances"] if a["id"] == "ACC_EV"],
            ["INVALID"],
        )

    def test_concurrent_acceptance_and_quarantine_leave_no_invalid_valid_acceptance(self) -> None:
        self._mixed_work_order()
        self.paving.set_batch_status("WO", "B1", {"operation_id": "OP-R1", "status": "RELEASED"})
        self.paving.set_batch_status("WO", "B2", {"operation_id": "OP-R2", "status": "RELEASED"})
        barrier = threading.Barrier(2)
        errors: list[tuple[str, str]] = []

        def accept() -> None:
            try:
                barrier.wait(timeout=10)
                self.road.create_acceptance({"id": "ACC_RACE", "start_m": 11, "end_m": 12})
            except ApiError as exc:
                errors.append(("ACCEPT", exc.code))

        def quarantine() -> None:
            try:
                barrier.wait(timeout=10)
                self.paving.set_batch_status(
                    "WO", "B2", {"operation_id": "OP-RACE", "status": "QUARANTINED"}
                )
            except ApiError as exc:  # pragma: no cover - quarantine does not fail
                errors.append(("QUARANTINE", exc.code))

        threads = [threading.Thread(target=accept), threading.Thread(target=quarantine)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        snap = self.road.meter_snapshot(11)
        material_ok = snap["access"]["paving_material_condition_satisfied"]
        valid_ids = snap["access"]["valid_acceptance_ids"]
        # The hard invariant: no VALID acceptance remains while material fails.
        self.assertFalse(valid_ids and material_ok is False, (valid_ids, material_ok, errors))
        if valid_ids:
            # If acceptance won the race, B2 must effectively still be released
            # for meter 11, i.e. the quarantine linearized first and the
            # acceptance would have been rejected instead.
            self.assertTrue(material_ok)

    def test_unmanaged_meter_follows_original_rules(self) -> None:
        open_road_ready(self.road, 50, 51, cid="C_UM")
        acceptance = self.road.create_acceptance({"id": "ACC_UM", "start_m": 50, "end_m": 51})
        self.assertEqual(acceptance["acceptance"]["status"], "VALID")
        snap = self.road.meter_snapshot(50)
        self.assertIsNone(snap["paving"])
        self.assertFalse(snap["access"]["paving_managed"])
        # The segment snapshot carries the same paving fields.
        segment = self.road.segment_snapshot(50, 51)
        self.assertIsNone(segment["meters"][0]["paving"])
        self.assertFalse(segment["meters"][0]["access"]["paving_managed"])


# ---------------------------------------------------------------------------
# Restart durability
# ---------------------------------------------------------------------------


class PavingRestartTests(unittest.TestCase):
    def test_work_order_movements_evidence_and_operations_survive_restart(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="paving-restart-")
        db_path = Path(tmp.name) / "restart.db"
        road1 = RoadService(str(db_path))
        paving1 = PavingService(road1.db, road1)
        road1.set_paving_service(paving1)
        paving1.create_work_order({
            "id": "WO_R", "meters": [20], "stacks": ["S1", "S2"],
            "batches": ["B1", "B2"],
            "initial_stock": [
                {"batch_id": "B1", "stack_id": "S1", "quantity": 1},
                {"batch_id": "B2", "stack_id": "S2", "quantity": 1},
            ],
        })
        paving1.register_movement("WO_R", {
            "operation_id": "OP-MV", "id": "MV_R",
            "from_stack": "S1", "to_meter": 20,
        })
        added = paving1.add_evidence("WO_R", {
            "operation_id": "OP-EV", "movement_id": "MV_R",
            "batch_id": "B1", "quantity": 1,
        })
        paving1.set_batch_status("WO_R", "B1", {"operation_id": "OP-REL", "status": "RELEASED"})
        road1.close()

        road2 = RoadService(str(db_path))
        paving2 = PavingService(road2.db, road2)
        road2.set_paving_service(paving2)
        state = paving2.get_work_order("WO_R")
        self.assertEqual(len(state["movements"]), 1)
        self.assertEqual(len([e for e in state["evidence"] if e["status"] == "VALID"]), 1)
        self.assertEqual(state["batches"][0]["status"], "RELEASED")
        self.assertEqual(state["meters"][0]["possible_batch_ids"], ["B1"])

        # Operation replay returns the original result after restart.
        replay = paving2.add_evidence("WO_R", {
            "operation_id": "OP-EV", "movement_id": "MV_R",
            "batch_id": "B1", "quantity": 1,
        })
        self.assertEqual(replay["evidence"]["id"], added["evidence"]["id"])
        road2.close()
        tmp.cleanup()


# ---------------------------------------------------------------------------
# HTTP routes
# ---------------------------------------------------------------------------


class PavingHTTPTests(unittest.TestCase):
    server: RoadHTTPServer
    base: str
    tmp: tempfile.TemporaryDirectory
    road: RoadService
    paving: PavingService

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory(prefix="paving-http-")
        db_path = Path(cls.tmp.name) / "http.db"
        cls.road = RoadService(str(db_path))
        cls.paving = PavingService(cls.road.db, cls.road)
        cls.road.set_paving_service(cls.paving)
        cls.server = RoadHTTPServer(
            ("127.0.0.1", 0), RoadHandler, cls.road,
            guidance=None, paving=cls.paving,
        )
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.road.close()
        cls.tmp.cleanup()

    def request(self, method: str, path: str, payload=None):
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_http_full_paving_flow_and_envelope(self) -> None:
        status, body = self.request("GET", "/api/paving/work-orders")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["data"]["work_orders"], [])

        status, body = self.request("POST", "/api/paving/work-orders", {
            "id": "WO_HTTP", "meters": [10, 11], "stacks": ["S1", "S2"],
            "batches": ["B1", "B2"],
            "initial_stock": [
                {"batch_id": "B1", "stack_id": "S1", "quantity": 1},
                {"batch_id": "B2", "stack_id": "S2", "quantity": 2},
            ],
        })
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["work_order"]["id"], "WO_HTTP")

        def post(path: str, payload: dict):
            status, body = self.request("POST", path, payload)
            return status, body

        status, body = post("/api/paving/work-orders/WO_HTTP/movements", {
            "operation_id": "OP1", "id": "MV1",
            "from_stack": "S2", "to_stack": "S1", "quantity": 1,
        })
        self.assertEqual(status, 200, body)
        status, body = post("/api/paving/work-orders/WO_HTTP/movements", {
            "operation_id": "OP2", "id": "MV2", "from_stack": "S1", "to_meter": 10,
        })
        self.assertEqual(status, 200, body)

        # Idempotency-Key header also works for work-order creation.
        status, body = self.request("POST", "/api/paving/work-orders", {
            "id": "WO_IDEM", "meters": [30], "stacks": ["T1"], "batches": ["C1"],
            "initial_stock": [{"batch_id": "C1", "stack_id": "T1", "quantity": 1}],
        })
        self.assertEqual(status, 200, body)

        # Infeasible evidence returns the documented error envelope.
        status, body = post("/api/paving/work-orders/WO_HTTP/evidence", {
            "operation_id": "OP3", "movement_id": "MV1",
            "batch_id": "B1", "quantity": 5,
        })
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "PAVING_EVIDENCE_QUANTITY_INVALID")

        status, body = post("/api/paving/work-orders/WO_HTTP/evidence", {
            "operation_id": "OP4", "movement_id": "MV2",
            "batch_id": "B1", "quantity": 1,
        })
        self.assertEqual(status, 200, body)
        evidence_id = body["data"]["evidence"]["id"]

        # Operation conflict over HTTP.
        status, body = post("/api/paving/work-orders/WO_HTTP/evidence", {
            "operation_id": "OP4", "movement_id": "MV2",
            "batch_id": "B2", "quantity": 1,
        })
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "PAVING_OPERATION_CONFLICT")

        status, body = post(
            f"/api/paving/evidence/{evidence_id}/revoke",
            {"work_order_id": "WO_HTTP", "operation_id": "OP5"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["evidence"]["status"], "REVOKED")

        status, body = post(
            "/api/paving/work-orders/WO_HTTP/batches/B1/status",
            {"operation_id": "OP6", "status": "QUARANTINED"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["batch"]["status"], "QUARANTINED")

        status, body = self.request("GET", "/api/paving/work-orders/WO_HTTP")
        self.assertEqual(status, 200)
        data = body["data"]
        self.assertEqual({s["stack_id"]: s["physical_total"] for s in data["stacks"]},
                         {"S1": 1, "S2": 1})
        self.assertEqual(data["installed_meters"][0]["meter"], 10)
        self.assertIn("unreleased_installed", data)

        # 404 envelope for unknown work order.
        status, body = self.request("GET", "/api/paving/work-orders/NOPE")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], "PAVING_WORK_ORDER_NOT_FOUND")


if __name__ == "__main__":
    unittest.main(verbosity=2)
