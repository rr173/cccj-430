"""Automated tests for the on-site guidance (现场导行) subsystem.

Covers the exact guarantee oracle, the cross-lock trap rejection, operation
idempotency/conflicts, receipt state-machine rules, resource exclusivity,
road OPEN gating across closure, admission pause, restart durability and the
HTTP routes (including the unified consistent snapshot).

Run from /workspace:
    python3 -m unittest discover -s tests -v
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
from road_trench.guidance import (
    ARRIVED,
    BIDIRECTIONAL,
    GROUP_DELIVERED,
    ONE_WAY,
    PENDING,
    RETURNED,
    GuidanceService,
    RChannel,
    RGroup,
    RNode,
    RPending,
    evaluate_guarantee,
)
from road_trench.server import RoadHandler, RoadHTTPServer
from road_trench.service import RoadService


def make_services():
    tmp = tempfile.TemporaryDirectory(prefix="guidance-test-")
    db_path = Path(tmp.name) / "guidance.db"
    road = RoadService(str(db_path), rate_per_meter=100)
    guidance = GuidanceService(road.db, road)
    return tmp, db_path, road, guidance


def open_road_segment(road: RoadService, start: int = 0, end: int = 3, cid: str = "C_G") -> str:
    """Drive the existing trench API through to an OPEN receipt for [start,end)."""
    road.create_contractor({"id": cid, "name": "导行配套队"})
    road.create_occupancy({
        "id": f"OCC-{cid}-{start}-{end}", "contractor_id": cid,
        "start_m": start, "end_m": end,
    })
    road.create_completion({
        "id": f"CMP-{cid}-{start}-{end}", "contractor_id": cid,
        "start_m": start, "end_m": end, "retest_value": 0.6,
    })
    road.create_inspection({
        "id": f"INS-{cid}-CLEAR-{start}-{end}", "start_m": start, "end_m": end,
        "result": "CLEAR", "inspector": "独立巡检",
    })
    acc = road.create_acceptance({
        "id": f"ACC-{cid}-{start}-{end}", "start_m": start, "end_m": end,
    })
    acceptance_id = acc["acceptance"]["id"]
    road.create_road_receipt({
        "acceptance_id": acceptance_id,
        "action": "OPEN", "confirmed_by": "维护者-吴师傅",
    })
    return acceptance_id


TRAP_LAYOUT = {
    "id": "V_TRAP",
    "name": "交叉锁小场地",
    "waiting_points": [
        {"id": "E", "capacity": 10},
        {"id": "W", "capacity": 2},
        {"id": "Q", "capacity": 2},
    ],
    "exits": [{"id": "X"}, {"id": "Y"}],
    "channels": [
        {"id": "CH_EW", "from_node_id": "E", "to_node_id": "W", "direction": ONE_WAY},
        {"id": "CH_WQ", "from_node_id": "W", "to_node_id": "Q", "direction": ONE_WAY},
        {"id": "CH_QX", "from_node_id": "Q", "to_node_id": "X", "direction": ONE_WAY},
        {"id": "CH_QW", "from_node_id": "Q", "to_node_id": "W", "direction": ONE_WAY},
        {"id": "CH_WY", "from_node_id": "W", "to_node_id": "Y", "direction": ONE_WAY},
    ],
}


class OracleTests(unittest.TestCase):
    def test_simple_chain_delivers_sequentially_with_capacity(self) -> None:
        nodes = {
            "E": RNode("E", "WAIT", 10),
            "W": RNode("W", "WAIT", 2),
            "X": RNode("X", "EXIT", None),
        }
        channels = [
            RChannel("C1", "E", "W", one_way=False, road_open=True),
            RChannel("C2", "W", "X", one_way=True, road_open=True),
        ]
        groups = [RGroup("G1", 2, "E", "X"), RGroup("G2", 2, "E", "X")]
        result = evaluate_guarantee(nodes, channels, groups, [])
        self.assertEqual(result["value"], 2)
        self.assertEqual(len(result["scenarios"]), 1)

    def test_cross_lock_trap_drops_guarantee_in_arrived_outcome(self) -> None:
        nodes = {
            "E": RNode("E", "WAIT", 10),
            "W": RNode("W", "WAIT", 2),
            "Q": RNode("Q", "WAIT", 2),
            "X": RNode("X", "EXIT", None),
            "Y": RNode("Y", "EXIT", None),
        }
        channels = [
            RChannel("CH_EW", "E", "W", one_way=True, road_open=True),
            RChannel("CH_WQ", "W", "Q", one_way=True, road_open=True),
            RChannel("CH_QX", "Q", "X", one_way=True, road_open=True),
            RChannel("CH_QW", "Q", "W", one_way=True, road_open=True),
            RChannel("CH_WY", "W", "Y", one_way=True, road_open=True),
        ]
        # Admission configuration: GA at E (target X), GB registered at Q (target Y).
        groups = [RGroup("GA", 2, "E", "X"), RGroup("GB", 2, "Q", "Y")]
        self.assertEqual(evaluate_guarantee(nodes, channels, groups, [])["value"], 2)

        # Prospective tempting command GA E->W.
        prospective = [RPending("C_BAD", "GA", 2, "E", "W")]
        result = evaluate_guarantee(nodes, channels, groups, prospective)
        self.assertEqual(result["value"], 0)
        by_mask = {s["index"]: s["max_deliverable"] for s in result["scenarios"]}
        self.assertEqual(by_mask[0], 2)  # RETURNED -> original safe configuration
        self.assertEqual(by_mask[1], 0)  # ARRIVED  -> cyclic capacity lock

    def test_pending_arrival_at_designated_exit_counts(self) -> None:
        nodes = {"W": RNode("W", "WAIT", 4), "X": RNode("X", "EXIT", None)}
        channels = [RChannel("C", "W", "X", one_way=True, road_open=True)]
        groups = [RGroup("GA", 2, "W", "X")]
        pending = [RPending("C1", "GA", 2, "W", "X")]
        result = evaluate_guarantee(nodes, channels, groups, pending)
        self.assertEqual(result["value"], 1)
        arrived = result["scenarios"][1]
        self.assertEqual(arrived["immediate_delivered"], 1)
        self.assertEqual(arrived["max_deliverable"], 1)

    def test_closed_road_channel_has_no_edges(self) -> None:
        nodes = {"E": RNode("E", "WAIT", 10), "W": RNode("W", "WAIT", 2),
                 "X": RNode("X", "EXIT", None)}
        channels = [
            RChannel("C1", "E", "W", one_way=False, road_open=True),
            RChannel("C2", "W", "X", one_way=True, road_open=False),  # road closed
        ]
        groups = [RGroup("G1", 2, "E", "X")]
        self.assertEqual(evaluate_guarantee(nodes, channels, groups, [])["value"], 0)

    def test_capacity_blocks_oversized_move(self) -> None:
        nodes = {"E": RNode("E", "WAIT", 10), "W": RNode("W", "WAIT", 1),
                 "X": RNode("X", "EXIT", None)}
        channels = [RChannel("C1", "E", "W", one_way=True, road_open=True),
                    RChannel("C2", "W", "X", one_way=True, road_open=True)]
        groups = [RGroup("G1", 2, "E", "X")]  # group bigger than W capacity
        self.assertEqual(evaluate_guarantee(nodes, channels, groups, [])["value"], 0)


class GuidanceServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp, self.db_path, self.road, self.g = make_services()

    def tearDown(self) -> None:
        self.road.close()
        self.tmp.cleanup()

    def test_registration_limits_and_validation(self) -> None:
        with self.assertRaises(ApiError) as ctx:
            self.g.register_venue({
                "id": "V_BIG_W", "name": "too many waits",
                "waiting_points": [{"id": f"W{i}", "capacity": 1} for i in range(8)],
                "exits": [{"id": "X"}], "channels": [],
            })
        self.assertEqual(ctx.exception.code, "VENUE_LIMIT_EXCEEDED")

        with self.assertRaises(ApiError) as ctx:
            self.g.register_venue({
                "id": "V_BIG_X", "name": "too many exits",
                "waiting_points": [{"id": "E", "capacity": 10}],
                "exits": [{"id": f"X{i}"} for i in range(4)], "channels": [],
            })
        self.assertEqual(ctx.exception.code, "VENUE_LIMIT_EXCEEDED")

        with self.assertRaises(ApiError) as ctx:
            self.g.register_venue({
                "id": "V_BAD_CAP", "waiting_points": [{"id": "E", "capacity": 0}],
                "exits": [{"id": "X"}], "channels": [],
            })
        self.assertEqual(ctx.exception.code, "VALIDATION_ERROR")

        with self.assertRaises(ApiError) as ctx:
            self.g.register_venue({
                "id": "V_BAD_REF", "waiting_points": [{"id": "E", "capacity": 10}],
                "exits": [{"id": "X"}],
                "channels": [{"id": "C", "from_node_id": "E", "to_node_id": "GHOST"}],
            })
        self.assertEqual(ctx.exception.code, "VALIDATION_ERROR")

        self.g.register_venue({"id": "V1", "name": "ok",
                               "waiting_points": [{"id": "E", "capacity": 10}],
                               "exits": [{"id": "X"}],
                               "channels": [{"id": "C", "from_node_id": "E", "to_node_id": "X"}]})
        with self.assertRaises(ApiError) as ctx:
            self.g.register_venue({"id": "V1", "waiting_points": [{"id": "E2", "capacity": 1}],
                                   "exits": [{"id": "X2"}], "channels": []})
        self.assertEqual(ctx.exception.code, "GUIDANCE_VENUE_EXISTS")

    def test_draft_layout_freezes_after_enable(self) -> None:
        self.g.create_venue_draft({"id": "V_DRAFT", "name": "draft"})
        self.g.add_node("V_DRAFT", {"id": "E", "node_type": "WAIT", "capacity": 5})
        self.g.add_node("V_DRAFT", {"id": "X", "node_type": "EXIT"})
        self.g.add_channel("V_DRAFT", {"id": "C", "from_node_id": "E", "to_node_id": "X"})
        state = self.g.enable_venue("V_DRAFT")
        self.assertEqual(state["venue"]["status"], "ENABLED")
        # Enabling an already-enabled venue is idempotent.
        self.assertEqual(self.g.enable_venue("V_DRAFT")["venue"]["status"], "ENABLED")

        with self.assertRaises(ApiError) as ctx:
            self.g.add_node("V_DRAFT", {"id": "W9", "node_type": "WAIT", "capacity": 1})
        self.assertEqual(ctx.exception.code, "VENUE_LAYOUT_FROZEN")
        with self.assertRaises(ApiError) as ctx:
            self.g.add_channel("V_DRAFT", {"id": "C2", "from_node_id": "E", "to_node_id": "X"})
        self.assertEqual(ctx.exception.code, "VENUE_LAYOUT_FROZEN")

    def test_enable_requires_layout(self) -> None:
        self.g.create_venue_draft({"id": "V_EMPTY"})
        with self.assertRaises(ApiError) as ctx:
            self.g.enable_venue("V_EMPTY")
        self.assertEqual(ctx.exception.code, "VENUE_LAYOUT_INCOMPLETE")

    def test_cross_lock_trap_rejected_then_safe_order_delivers(self) -> None:
        self.g.register_venue(TRAP_LAYOUT)
        ga = self.g.admit_group("V_TRAP", {
            "operation_id": "OP-ADM-GA", "id": "GA", "headcount": 2,
            "entry_node_id": "E", "exit_node_id": "X",
        })
        self.assertEqual(ga["guaranteed_deliverable"], 1)
        gb = self.g.admit_group("V_TRAP", {
            "operation_id": "OP-ADM-GB", "id": "GB", "headcount": 2,
            "entry_node_id": "Q", "exit_node_id": "Y",
        })
        self.assertEqual(gb["guaranteed_deliverable"], 2)

        state = self.g.venue_state("V_TRAP")
        self.assertEqual(state["guaranteed_deliverable"], 2)
        self.assertEqual([a["action_id"] for a in state["next_actions"]], ["GB|CH_QW|Q->W"])

        # The tempting command: W shows free capacity for GA's 2 people, yet...
        with self.assertRaises(ApiError) as ctx:
            self.g.dispatch_command("V_TRAP", {
                "operation_id": "OP-BAD-GA-EW", "group_id": "GA",
                "channel_id": "CH_EW", "from_node_id": "E",
            })
        self.assertEqual(ctx.exception.code, "GUARANTEE_WOULD_DROP")
        details = ctx.exception.details
        self.assertEqual(details["guaranteed_before"], 2)
        self.assertEqual(details["guaranteed_after"], 0)
        self.assertEqual(
            [(a["group_id"], a["channel_id"]) for a in details["next_actions_hint"]],
            [("GB", "CH_QW")],
        )

        # Operation idempotency for a successful dispatch.
        d1 = self.g.dispatch_command("V_TRAP", {
            "operation_id": "OP-D-GB-QW", "group_id": "GB",
            "channel_id": "CH_QW", "from_node_id": "Q",
        })
        cid1 = d1["command"]["id"]
        replay = self.g.dispatch_command("V_TRAP", {
            "operation_id": "OP-D-GB-QW", "group_id": "GB",
            "channel_id": "CH_QW", "from_node_id": "Q",
        })
        self.assertEqual(replay["command"]["id"], cid1)
        with self.assertRaises(ApiError) as ctx:
            self.g.dispatch_command("V_TRAP", {
                "operation_id": "OP-D-GB-QW", "group_id": "GB",
                "channel_id": "CH_QW", "from_node_id": "Q", "note": "changed body",
            })
        self.assertEqual(ctx.exception.code, "GUIDANCE_OPERATION_CONFLICT")

        # Duplicate identical receipt applies once; a conflicting one loses.
        r1 = self.g.apply_receipt(cid1, {"result": ARRIVED, "confirmed_by": "guide"})
        self.assertEqual(r1["group"]["last_confirmed_node_id"], "W")
        dup = self.g.apply_receipt(cid1, {"result": ARRIVED})
        self.assertTrue(dup["replayed"])
        with self.assertRaises(ApiError) as ctx:
            self.g.apply_receipt(cid1, {"result": RETURNED})
        self.assertEqual(ctx.exception.code, "RECEIPT_CONFLICT")

        def move(op: str, group: str, channel: str, frm: str, result: str = ARRIVED):
            d = self.g.dispatch_command("V_TRAP", {
                "operation_id": op, "group_id": group,
                "channel_id": channel, "from_node_id": frm,
            })
            return self.g.apply_receipt(d["command"]["id"], {"result": result})

        move("OP-D-GB-WY", "GB", "CH_WY", "W")
        move("OP-D-GA-EW", "GA", "CH_EW", "E")
        move("OP-D-GA-WQ", "GA", "CH_WQ", "W")
        final = move("OP-D-GA-QX", "GA", "CH_QX", "Q")
        self.assertEqual(final["group"]["status"], "DELIVERED")
        self.assertEqual(final["group"]["last_confirmed_node_id"], "X")

        state = self.g.venue_state("V_TRAP")
        self.assertEqual({g["id"]: g["status"] for g in state["groups"]},
                         {"GA": "DELIVERED", "GB": "DELIVERED"})
        self.assertEqual(state["guaranteed_deliverable"], 0)
        # All reservations released.
        for node in state["nodes"]:
            self.assertEqual(node["reserved_headcount"], 0, node["id"])

    def test_entry_capacity_and_active_group_limit(self) -> None:
        self.g.register_venue({
            "id": "V_CAP", "waiting_points": [{"id": "E", "capacity": 2}],
            "exits": [{"id": "X"}],
            "channels": [{"id": "C", "from_node_id": "E", "to_node_id": "X"}],
        })
        self.g.admit_group("V_CAP", {"operation_id": "A1", "id": "G1", "headcount": 2,
                                     "entry_node_id": "E", "exit_node_id": "X"})
        with self.assertRaises(ApiError) as ctx:
            self.g.admit_group("V_CAP", {"operation_id": "A2", "id": "G2", "headcount": 1,
                                         "entry_node_id": "E", "exit_node_id": "X"})
        self.assertEqual(ctx.exception.code, "WAITPOINT_CAPACITY_EXCEEDED")

        # Bigger venue for the five-group cap.
        self.g.register_venue({
            "id": "V_FIVE", "waiting_points": [{"id": "E", "capacity": 100}],
            "exits": [{"id": "X"}],
            "channels": [{"id": "C", "from_node_id": "E", "to_node_id": "X"}],
        })
        for i in range(5):
            self.g.admit_group("V_FIVE", {
                "operation_id": f"OP-A{i}", "id": f"F{i}", "headcount": 1,
                "entry_node_id": "E", "exit_node_id": "X",
            })
        with self.assertRaises(ApiError) as ctx:
            self.g.admit_group("V_FIVE", {
                "operation_id": "OP-A5", "id": "F5", "headcount": 1,
                "entry_node_id": "E", "exit_node_id": "X",
            })
        self.assertEqual(ctx.exception.code, "VENUE_GROUP_LIMIT")

    def test_command_resource_exclusivity_and_concurrent_disjoint(self) -> None:
        self.g.register_venue({
            "id": "V_RES",
            "waiting_points": [
                {"id": "EA", "capacity": 10}, {"id": "WA", "capacity": 10},
                {"id": "EB", "capacity": 10}, {"id": "WB", "capacity": 10},
            ],
            "exits": [{"id": "X"}],
            "channels": [
                {"id": "CA", "from_node_id": "EA", "to_node_id": "WA", "direction": BIDIRECTIONAL},
                {"id": "CAX", "from_node_id": "WA", "to_node_id": "X"},
                {"id": "CB", "from_node_id": "EB", "to_node_id": "WB", "direction": BIDIRECTIONAL},
                {"id": "CBX", "from_node_id": "WB", "to_node_id": "X"},
            ],
        })
        self.g.admit_group("V_RES", {"operation_id": "OA", "id": "GA", "headcount": 2,
                                     "entry_node_id": "EA", "exit_node_id": "X"})
        self.g.admit_group("V_RES", {"operation_id": "OB", "id": "GB", "headcount": 2,
                                     "entry_node_id": "EB", "exit_node_id": "X"})
        self.g.admit_group("V_RES", {"operation_id": "OC", "id": "GC", "headcount": 1,
                                     "entry_node_id": "EA", "exit_node_id": "X"})

        da = self.g.dispatch_command("V_RES", {"operation_id": "DA1", "group_id": "GA",
                                               "channel_id": "CA", "from_node_id": "EA"})
        # Same group cannot hold two commands (origin still EA until receipt).
        with self.assertRaises(ApiError) as ctx:
            self.g.dispatch_command("V_RES", {"operation_id": "DA2", "group_id": "GA",
                                               "channel_id": "CA", "from_node_id": "EA"})
        self.assertEqual(ctx.exception.code, "GROUP_ALREADY_IN_TRANSIT")
        # Another group at the same origin cannot use the reserved channel,
        # including its reverse direction.
        with self.assertRaises(ApiError) as ctx:
            self.g.dispatch_command("V_RES", {"operation_id": "DC1", "group_id": "GC",
                                               "channel_id": "CA", "from_node_id": "EA"})
        self.assertEqual(ctx.exception.code, "CHANNEL_BUSY")
        # A command from a node the group has not confirmed is rejected first.
        with self.assertRaises(ApiError) as ctx:
            self.g.dispatch_command("V_RES", {"operation_id": "DA3", "group_id": "GA",
                                             "channel_id": "CAX", "from_node_id": "WA"})
        self.assertEqual(ctx.exception.code, "GROUP_POSITION_MISMATCH")

        # Disjoint resources may be in flight together.
        db = self.g.dispatch_command("V_RES", {"operation_id": "DB2", "group_id": "GB",
                                               "channel_id": "CB", "from_node_id": "EB"})
        state = self.g.venue_state("V_RES")
        self.assertEqual(len(state["pending_commands"]), 2)
        wa = next(n for n in state["nodes"] if n["id"] == "WA")
        wb = next(n for n in state["nodes"] if n["id"] == "WB")
        ea = next(n for n in state["nodes"] if n["id"] == "EA")
        self.assertEqual((wa["occupied_headcount"], wa["reserved_headcount"]), (0, 2))
        self.assertEqual(wb["reserved_headcount"], 2)
        # Origin quota is retained while the command is pending: GA (2) and GC (1).
        self.assertEqual(ea["occupied_headcount"], 3)

        # Settle both ARRIVED; reservations convert to confirmed occupancy.
        self.g.apply_receipt(da["command"]["id"], {"result": ARRIVED})
        self.g.apply_receipt(db["command"]["id"], {"result": ARRIVED})
        state = self.g.venue_state("V_RES")
        wa = next(n for n in state["nodes"] if n["id"] == "WA")
        ea = next(n for n in state["nodes"] if n["id"] == "EA")
        self.assertEqual(wa["occupied_headcount"], 2)
        self.assertEqual(wa["reserved_headcount"], 0)
        self.assertEqual(ea["occupied_headcount"], 1)  # GC still at EA

    def test_returned_receipt_releases_destination_hold_and_allows_retry(self) -> None:
        self.g.register_venue({
            "id": "V_RET", "waiting_points": [{"id": "E", "capacity": 10}, {"id": "W", "capacity": 2}],
            "exits": [{"id": "X"}],
            "channels": [
                {"id": "C1", "from_node_id": "E", "to_node_id": "W"},
                {"id": "C2", "from_node_id": "W", "to_node_id": "X"},
            ],
        })
        self.g.admit_group("V_RET", {"operation_id": "OA", "id": "GA", "headcount": 2,
                                     "entry_node_id": "E", "exit_node_id": "X"})
        d1 = self.g.dispatch_command("V_RET", {"operation_id": "D1", "group_id": "GA",
                                               "channel_id": "C1", "from_node_id": "E"})
        # Guide confirms the group turned back to the origin.
        r = self.g.apply_receipt(d1["command"]["id"], {"result": RETURNED})
        self.assertEqual(r["command"]["status"], RETURNED)
        self.assertEqual(r["group"]["last_confirmed_node_id"], "E")
        state = self.g.venue_state("V_RET")
        w = next(n for n in state["nodes"] if n["id"] == "W")
        e = next(n for n in state["nodes"] if n["id"] == "E")
        self.assertEqual((w["reserved_headcount"], w["occupied_headcount"]), (0, 0))
        self.assertEqual(e["occupied_headcount"], 2)
        # Channel is free again and the same move can be dispatched.
        d1b = self.g.dispatch_command("V_RET", {"operation_id": "D1B", "group_id": "GA",
                                               "channel_id": "C1", "from_node_id": "E"})
        self.assertEqual(d1b["command"]["status"], PENDING)
        self.g.apply_receipt(d1b["command"]["id"], {"result": ARRIVED})
        d2 = self.g.dispatch_command("V_RET", {"operation_id": "D2", "group_id": "GA",
                                               "channel_id": "C2", "from_node_id": "W"})
        # Even an exit-bound command accepts a RETURNED actual result.
        self.g.apply_receipt(d2["command"]["id"], {"result": RETURNED})
        state = self.g.venue_state("V_RET")
        ga = next(g for g in state["groups"] if g["id"] == "GA")
        self.assertEqual(ga["last_confirmed_node_id"], "W")
        self.assertEqual(ga["status"], "ADMITTED")

    def test_road_channel_open_gating_and_closure_between_dispatch_and_receipt(self) -> None:
        acc_id = open_road_segment(self.road, 0, 3)
        # The connection-scoped helper must agree with the public snapshot.
        conn = self.road.db.connect()
        try:
            for m in range(3):
                self.assertEqual(
                    self.road.meter_access_state(conn, m),
                    self.road.meter_snapshot(m)["access"]["state"],
                )
        finally:
            conn.close()

        self.g.register_venue({
            "id": "V_ROAD",
            "waiting_points": [
                {"id": "EA", "capacity": 10}, {"id": "WA", "capacity": 4},
                {"id": "EB", "capacity": 10}, {"id": "WB", "capacity": 4},
            ],
            "exits": [{"id": "X"}],
            "channels": [
                {"id": "CEA", "from_node_id": "EA", "to_node_id": "WA", "direction": BIDIRECTIONAL},
                {"id": "CR1", "from_node_id": "WA", "to_node_id": "X",
                 "direction": ONE_WAY, "road_start_m": 0, "road_end_m": 1},
                {"id": "CEB", "from_node_id": "EB", "to_node_id": "WB", "direction": BIDIRECTIONAL},
                {"id": "CR2", "from_node_id": "WB", "to_node_id": "X",
                 "direction": ONE_WAY, "road_start_m": 1, "road_end_m": 2},
            ],
        })
        self.g.admit_group("V_ROAD", {"operation_id": "OA", "id": "GA", "headcount": 2,
                                      "entry_node_id": "EA", "exit_node_id": "X"})
        self.g.admit_group("V_ROAD", {"operation_id": "OB", "id": "GB", "headcount": 2,
                                      "entry_node_id": "EB", "exit_node_id": "X"})
        da = self.g.dispatch_command("V_ROAD", {"operation_id": "MA", "group_id": "GA",
                                                "channel_id": "CEA", "from_node_id": "EA"})
        self.g.apply_receipt(da["command"]["id"], {"result": ARRIVED})
        db = self.g.dispatch_command("V_ROAD", {"operation_id": "MB", "group_id": "GB",
                                                "channel_id": "CEB", "from_node_id": "EB"})
        self.g.apply_receipt(db["command"]["id"], {"result": ARRIVED})

        ca = self.g.dispatch_command("V_ROAD", {"operation_id": "RA", "group_id": "GA",
                                               "channel_id": "CR1", "from_node_id": "WA"})
        cb = self.g.dispatch_command("V_ROAD", {"operation_id": "RB", "group_id": "GB",
                                               "channel_id": "CR2", "from_node_id": "WB"})
        state = self.g.venue_state("V_ROAD")
        road_chs = {c["id"]: c for c in state["channels"] if c["road_linked"]}
        self.assertTrue(road_chs["CR1"]["usable_now"])
        self.assertTrue(road_chs["CR2"]["usable_now"])

        # Road temporary CLOSE lands between dispatch and receipts.
        self.road.create_road_receipt({
            "acceptance_id": acc_id, "action": "CLOSE", "confirmed_by": "维护者-吴师傅",
        })
        state = self.g.venue_state("V_ROAD")
        road_chs = {c["id"]: c for c in state["channels"] if c["road_linked"]}
        self.assertFalse(road_chs["CR1"]["usable_now"])
        self.assertFalse(road_chs["CR2"]["usable_now"])
        self.assertEqual(road_chs["CR1"]["meter_states"], {0: "CLOSED"})
        # Pending commands are not invalidated by closure.
        self.assertEqual({c["id"] for c in state["pending_commands"]},
                         {ca["command"]["id"], cb["command"]["id"]})

        # Old commands still accept both actual outcomes.
        ra = self.g.apply_receipt(ca["command"]["id"], {"result": ARRIVED, "confirmed_by": "引导员"})
        self.assertEqual(ra["group"]["status"], GROUP_DELIVERED)
        rb = self.g.apply_receipt(cb["command"]["id"], {"result": RETURNED, "confirmed_by": "引导员"})
        self.assertEqual(rb["group"]["last_confirmed_node_id"], "WB")
        self.assertEqual(rb["group"]["status"], "ADMITTED")

        # A NEW road command after closure is refused by the road gate.
        with self.assertRaises(ApiError) as ctx:
            self.g.dispatch_command("V_ROAD", {"operation_id": "RX", "group_id": "GB",
                                              "channel_id": "CR2", "from_node_id": "WB"})
        self.assertEqual(ctx.exception.code, "ROAD_SEGMENT_NOT_OPEN")

        # A defect/reopening blocking the segment also flips the helper state.
        self.road.create_defect({
            "id": "DEF_ROAD_M1", "start_m": 1, "end_m": 2,
            "responsibility": "PUBLIC_FOUNDATION", "confirmed_by": "道路管理方",
        })
        conn = self.road.db.connect()
        try:
            self.assertEqual(self.road.meter_access_state(conn, 1), "BLOCKED_REOPEN")
        finally:
            conn.close()

    def test_admission_pauses_when_closure_strands_groups(self) -> None:
        open_road_segment(self.road, 0, 1)
        self.g.register_venue({
            "id": "V_STRAND",
            "waiting_points": [{"id": "E", "capacity": 10}, {"id": "W", "capacity": 4}],
            "exits": [{"id": "X"}],
            "channels": [
                {"id": "C1", "from_node_id": "E", "to_node_id": "W", "direction": BIDIRECTIONAL},
                {"id": "C2", "from_node_id": "W", "to_node_id": "X",
                 "road_start_m": 0, "road_end_m": 1},
            ],
        })
        self.g.admit_group("V_STRAND", {"operation_id": "OA", "id": "GA", "headcount": 2,
                                       "entry_node_id": "E", "exit_node_id": "X"})
        d = self.g.dispatch_command("V_STRAND", {"operation_id": "D1", "group_id": "GA",
                                                "channel_id": "C1", "from_node_id": "E"})
        self.g.apply_receipt(d["command"]["id"], {"result": ARRIVED})
        self.road.create_road_receipt({
            "acceptance_id": "ACC-C_G-0-1", "action": "CLOSE", "confirmed_by": "吴师傅",
        })
        # GA is parked at W whose only exit channel is now road-closed.
        state = self.g.venue_state("V_STRAND")
        self.assertEqual(state["guaranteed_deliverable"], 0)
        with self.assertRaises(ApiError) as ctx:
            self.g.admit_group("V_STRAND", {"operation_id": "OB", "id": "GB", "headcount": 1,
                                            "entry_node_id": "E", "exit_node_id": "X"})
        self.assertEqual(ctx.exception.code, "ADMISSION_NOT_GUARANTEED")
        self.assertEqual(ctx.exception.details["active_groups"], 2)

    def test_pending_commands_and_operations_survive_service_restart(self) -> None:
        tmp2 = tempfile.TemporaryDirectory(prefix="guidance-restart-")
        db_path = Path(tmp2.name) / "restart.db"
        road1 = RoadService(str(db_path))
        g1 = GuidanceService(road1.db, road1)
        g1.register_venue({
            "id": "V_R", "waiting_points": [{"id": "E", "capacity": 10}, {"id": "W", "capacity": 2}],
            "exits": [{"id": "X"}],
            "channels": [
                {"id": "C1", "from_node_id": "E", "to_node_id": "W"},
                {"id": "C2", "from_node_id": "W", "to_node_id": "X"},
            ],
        })
        g1.admit_group("V_R", {"operation_id": "OP-A", "id": "GA", "headcount": 2,
                               "entry_node_id": "E", "exit_node_id": "X"})
        d = g1.dispatch_command("V_R", {"operation_id": "OP-D", "group_id": "GA",
                                        "channel_id": "C1", "from_node_id": "E"})
        cid = d["command"]["id"]
        road1.close()

        # Simulate process restart: brand-new service objects on the same file.
        road2 = RoadService(str(db_path))
        g2 = GuidanceService(road2.db, road2)
        state = g2.venue_state("V_R")
        self.assertEqual(len(state["pending_commands"]), 1)
        self.assertEqual(state["pending_commands"][0]["id"], cid)
        # Operation replay still returns the original result.
        replay = g2.dispatch_command("V_R", {"operation_id": "OP-D", "group_id": "GA",
                                            "channel_id": "C1", "from_node_id": "E"})
        self.assertEqual(replay["command"]["id"], cid)
        # The pending command can still be settled after restart.
        r = g2.apply_receipt(cid, {"result": ARRIVED})
        self.assertEqual(r["command"]["status"], ARRIVED)
        road2.close()
        tmp2.cleanup()

    def test_identical_ids_in_two_venues_are_isolated(self) -> None:
        layout = {
            "waiting_points": [{"id": "E", "capacity": 10}, {"id": "W", "capacity": 2}],
            "exits": [{"id": "X"}],
            "channels": [
                {"id": "C1", "from_node_id": "E", "to_node_id": "W"},
                {"id": "C2", "from_node_id": "W", "to_node_id": "X"},
            ],
        }
        for venue_id in ("V_A", "V_B"):
            self.g.register_venue({**layout, "id": venue_id, "name": venue_id})
            self.g.admit_group(venue_id, {
                "operation_id": f"OP-{venue_id}-GA", "id": "GA", "headcount": 2,
                "entry_node_id": "E", "exit_node_id": "X",
            })
            d = self.g.dispatch_command(venue_id, {
                "operation_id": f"OP-{venue_id}-D1", "group_id": "GA",
                "channel_id": "C1", "from_node_id": "E",
            })
            self.assertEqual(d["command"]["status"], PENDING)

        # Each venue independently reports its own pending command; the shared
        # ids in the other venue do not leak into busy checks.
        sa = self.g.venue_state("V_A")
        sb = self.g.venue_state("V_B")
        self.assertEqual(len(sa["pending_commands"]), 1)
        self.assertEqual(len(sb["pending_commands"]), 1)
        self.assertNotEqual(sa["pending_commands"][0]["id"], sb["pending_commands"][0]["id"])

        # A second command for GA in V_B is blocked by V_B's own pending command,
        # not by V_A's (the scoped check finds the venue-local row).
        with self.assertRaises(ApiError) as ctx:
            self.g.dispatch_command("V_B", {
                "operation_id": "OP-VB-D2", "group_id": "GA",
                "channel_id": "C1", "from_node_id": "E",
            })
        self.assertEqual(ctx.exception.code, "GROUP_ALREADY_IN_TRANSIT")

        # Receipts are addressed by globally unique command id and settle the
        # correct venue-local group even though group/node ids repeat.
        cid_a = sa["pending_commands"][0]["id"]
        cid_b = sb["pending_commands"][0]["id"]
        ra = self.g.apply_receipt(cid_a, {"result": ARRIVED})
        rb = self.g.apply_receipt(cid_b, {"result": RETURNED})
        self.assertEqual(ra["group"]["venue_id"], "V_A")
        self.assertEqual(ra["group"]["last_confirmed_node_id"], "W")
        self.assertEqual(rb["group"]["venue_id"], "V_B")
        self.assertEqual(rb["group"]["last_confirmed_node_id"], "E")

    def test_concurrent_same_channel_dispatch_has_single_winner(self) -> None:
        self.g.register_venue({
            "id": "V_RACE",
            "waiting_points": [{"id": "E", "capacity": 100}, {"id": "W", "capacity": 100}],
            "exits": [{"id": "X"}],
            "channels": [
                {"id": "C1", "from_node_id": "E", "to_node_id": "W"},
                {"id": "C2", "from_node_id": "W", "to_node_id": "X"},
            ],
        })
        for i in range(5):
            self.g.admit_group("V_RACE", {"operation_id": f"OA{i}", "id": f"G{i}", "headcount": 1,
                                          "entry_node_id": "E", "exit_node_id": "X"})
        barrier = threading.Barrier(5)
        outcomes: list[tuple[str, str]] = []
        lock = threading.Lock()

        def dispatch(i: int) -> None:
            try:
                barrier.wait(timeout=10)
                d = self.g.dispatch_command("V_RACE", {
                    "operation_id": f"OD{i}", "group_id": f"G{i}",
                    "channel_id": "C1", "from_node_id": "E",
                })
                with lock:
                    outcomes.append(("OK", d["command"]["id"]))
            except ApiError as exc:
                with lock:
                    outcomes.append(("ERR", exc.code))

        threads = [threading.Thread(target=dispatch, args=(i,)) for i in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        winners = [o for o in outcomes if o[0] == "OK"]
        errors = [o[1] for o in outcomes if o[0] == "ERR"]
        self.assertEqual(len(winners), 1, outcomes)
        self.assertTrue(all(code in {"CHANNEL_BUSY", "GROUP_ALREADY_IN_TRANSIT",
                                    "WAITPOINT_CAPACITY_EXCEEDED", "GUARANTEE_WOULD_DROP",
                                    "COMMAND_RESOURCE_CONFLICT"} for code in errors), errors)
        state = self.g.venue_state("V_RACE")
        self.assertEqual(len(state["pending_commands"]), 1)


class GuidanceHTTPTests(unittest.TestCase):
    server: RoadHTTPServer
    base: str
    tmp: tempfile.TemporaryDirectory
    road: RoadService
    guidance: GuidanceService
    thread: threading.Thread

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory(prefix="guidance-http-")
        db_path = Path(cls.tmp.name) / "http.db"
        cls.road = RoadService(str(db_path))
        cls.guidance = GuidanceService(cls.road.db, cls.road)
        from road_trench.paving import PavingService

        cls.paving = PavingService(cls.road.db, cls.road)
        cls.road.set_paving_service(cls.paving)
        cls.server = RoadHTTPServer(
            ("127.0.0.1", 0), RoadHandler, cls.road, cls.guidance, cls.paving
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

    def test_health_and_empty_venue_list(self) -> None:
        status, body = self.request("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        status, body = self.request("GET", "/api/guidance/venues")
        self.assertEqual(status, 200)
        self.assertEqual(body["data"], [])

    def test_http_full_flow_and_unified_snapshot(self) -> None:
        layout = {
            "id": "V_HTTP",
            "waiting_points": [{"id": "E", "capacity": 6}, {"id": "W", "capacity": 2}],
            "exits": [{"id": "X"}],
            "channels": [
                {"id": "C1", "from_node_id": "E", "to_node_id": "W", "direction": BIDIRECTIONAL},
                {"id": "C2", "from_node_id": "W", "to_node_id": "X"},
            ],
        }
        status, body = self.request("POST", "/api/guidance/venues", layout)
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["data"]["venue"]["status"], "ENABLED")

        status, body = self.request("POST", "/api/guidance/venues/V_HTTP/groups", {
            "operation_id": "HTTP-ADM-1", "id": "GH", "headcount": 2,
            "entry_node_id": "E", "exit_node_id": "X",
        })
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["guaranteed_deliverable"], 1)

        # Replay returns the original result.
        status, replay = self.request("POST", "/api/guidance/venues/V_HTTP/groups", {
            "operation_id": "HTTP-ADM-1", "id": "GH", "headcount": 2,
            "entry_node_id": "E", "exit_node_id": "X",
        })
        self.assertEqual(status, 200)
        self.assertEqual(replay["data"]["group"]["id"], "GH")

        # Same operation id with changed content is rejected with the envelope.
        status, conflict = self.request("POST", "/api/guidance/venues/V_HTTP/groups", {
            "operation_id": "HTTP-ADM-1", "id": "GH", "headcount": 3,
            "entry_node_id": "E", "exit_node_id": "X",
        })
        self.assertEqual(status, 409)
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["error"]["code"], "GUIDANCE_OPERATION_CONFLICT")

        status, body = self.request("POST", "/api/guidance/venues/V_HTTP/commands", {
            "operation_id": "HTTP-DISP-1", "group_id": "GH", "channel_id": "C1",
            "from_node_id": "E",
        })
        self.assertEqual(status, 200, body)
        cid = body["data"]["command"]["id"]

        status, state_body = self.request("GET", "/api/guidance/venues/V_HTTP")
        self.assertEqual(status, 200)
        state = state_body["data"]
        self.assertEqual(state["groups"][0]["last_confirmed_node_id"], "E")
        self.assertEqual(len(state["pending_commands"]), 1)
        w = next(n for n in state["nodes"] if n["id"] == "W")
        self.assertEqual((w["occupied_headcount"], w["reserved_headcount"]), (0, 2))
        self.assertIn("guaranteed_deliverable", state)
        self.assertIsInstance(state["next_actions"], list)

        status, body = self.request("POST", f"/api/guidance/commands/{cid}/receipts",
                                    {"result": "ARRIVED", "confirmed_by": "http-guide"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["command"]["status"], ARRIVED)

        status, body = self.request("POST", f"/api/guidance/commands/{cid}/receipts",
                                    {"result": "ARRIVED"})
        self.assertEqual(status, 200)
        self.assertTrue(body["data"]["replayed"])

        status, missing = self.request("GET", "/api/guidance/venues/NOPE")
        self.assertEqual(status, 404)
        self.assertEqual(missing["error"]["code"], "GUIDANCE_VENUE_NOT_FOUND")

        status, not_found_route = self.request("GET", "/api/guidance/nonsense")
        self.assertEqual(status, 404)

    def test_http_draft_lifecycle_and_receipt_404(self) -> None:
        status, body = self.request("POST", "/api/guidance/venues", {"id": "V_DRAFT_HTTP", "name": "draft"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["venue"]["status"], "DRAFT")

        status, body = self.request("POST", "/api/guidance/venues/V_DRAFT_HTTP/nodes",
                                    {"id": "E", "node_type": "WAIT", "capacity": 3})
        self.assertEqual(status, 200, body)
        status, body = self.request("POST", "/api/guidance/venues/V_DRAFT_HTTP/nodes",
                                    {"id": "X", "node_type": "EXIT"})
        self.assertEqual(status, 200, body)
        status, body = self.request("POST", "/api/guidance/venues/V_DRAFT_HTTP/channels",
                                    {"id": "C", "from_node_id": "E", "to_node_id": "X"})
        self.assertEqual(status, 200, body)
        status, body = self.request("POST", "/api/guidance/venues/V_DRAFT_HTTP/enable", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["venue"]["status"], "ENABLED")

        # Layout is frozen over HTTP.
        status, body = self.request("POST", "/api/guidance/venues/V_DRAFT_HTTP/nodes",
                                    {"id": "W", "node_type": "WAIT", "capacity": 1})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "VENUE_LAYOUT_FROZEN")

        # Receipt for an unknown command.
        status, body = self.request("POST", "/api/guidance/commands/CMD_GHOST/receipts",
                                    {"result": "ARRIVED"})
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], "COMMAND_NOT_FOUND")


if __name__ == "__main__":
    unittest.main(verbosity=2)
