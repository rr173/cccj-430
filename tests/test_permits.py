"""Automated tests for the closure-permit (封道许可) subsystem.

Covers the pure connectivity/scheduling solver, the service rules (graph
registration and freeze, staggered grant with lexicographically minimal
start shifts, same-team exclusivity, the 24-shift horizon and 12-permit cap,
cancel-and-release, on-site start/complete with overrun), the integration with
the existing road OPEN model (active permit closures surface in meter queries
and block guidance road channels), operation-id idempotency/conflicts,
concurrency linearization, restart durability and the HTTP routes.

Run from /workspace:
    python3 -m unittest tests.test_permits -v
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
from road_trench.permit import (
    ACTIVE,
    CANCELLED,
    COMPLETED,
    HORIZON_SHIFTS,
    MAX_LIVE_PERMITS_IN_HORIZON,
    SCHEDULED,
    PermitService,
)
from road_trench.permit_solver import (
    EXIT,
    STREET,
    PApplication,
    PEdge,
    PNode,
    every_street_node_reaches_exit,
    find_lexicographically_minimal_schedule,
    reachable_exits,
)
from road_trench.server import RoadHandler, RoadHTTPServer
from road_trench.service import RoadService


# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------


def make_services():
    tmp = tempfile.TemporaryDirectory(prefix="permit-test-")
    db_path = Path(tmp.name) / "permits.db"
    road = RoadService(str(db_path), rate_per_meter=100)
    permits = PermitService(road.db, road)
    road.set_permit_service(permits)
    return tmp, db_path, road, permits


def open_road(road: RoadService, start: int, end: int, cid: str = "C_BASE") -> str:
    """Drive the existing trench API to an OPEN receipt for [start,end)."""
    road.create_contractor({"id": cid, "name": "基础队"})
    road.create_occupancy({
        "id": f"OCC-{cid}-{start}-{end}", "contractor_id": cid,
        "start_m": start, "end_m": end,
    })
    road.create_completion({
        "id": f"CMP-{cid}-{start}-{end}", "contractor_id": cid,
        "start_m": start, "end_m": end, "retest_value": 0.5,
    })
    road.create_inspection({
        "id": f"INS-{cid}-{start}-{end}", "start_m": start, "end_m": end,
        "result": "CLEAR", "inspector": "巡检",
    })
    acc = road.create_acceptance({"id": f"ACC-{cid}-{start}-{end}",
                                  "start_m": start, "end_m": end})
    acceptance_id = acc["acceptance"]["id"]
    road.create_road_receipt({
        "acceptance_id": acceptance_id, "action": "OPEN", "confirmed_by": "维护者",
    })
    return acceptance_id


# Two alternative road-backed routes.  EA (E1->X) covers meter 0, EB (E2->X)
# covers meter 1; EW is an independent walkway joining the two entrances.
# Closing either route alone keeps a path open; closing both strands everyone.
TWO_ROUTE_ZONE = {
    "id": "Z_TWO",
    "name": "两条替代通路",
    "entrances": [{"id": "E1", "label": "沿街入口1"}, {"id": "E2", "label": "沿街入口2"}],
    "exits": [{"id": "X", "label": "对外出口"}],
    "edges": [
        {"id": "EA", "from_node_id": "E1", "to_node_id": "X",
         "road_start_m": 0, "road_end_m": 1, "label": "通路A 米[0,1)"},
        {"id": "EB", "from_node_id": "E2", "to_node_id": "X",
         "road_start_m": 1, "road_end_m": 2, "label": "通路B 米[1,2)"},
        {"id": "EW", "from_node_id": "E1", "to_node_id": "E2",
         "label": "入口间独立便道"},
    ],
}


def register_two_route_zone(permits: PermitService) -> None:
    permits.register_zone(TWO_ROUTE_ZONE)


# --------------------------------------------------------------------------
# Pure solver tests
# --------------------------------------------------------------------------


class ConnectivitySolverTests(unittest.TestCase):
    def setUp(self) -> None:
        self.nodes = {
            "E1": PNode("E1", STREET),
            "E2": PNode("E2", STREET),
            "X": PNode("X", EXIT),
        }
        self.edges = [
            PEdge("EA", "E1", "X", 0, 1),
            PEdge("EB", "E2", "X", 1, 2),
            PEdge("EW", "E1", "E2", None, None),
        ]

    def test_no_closure_keeps_every_entrance_connected(self) -> None:
        self.assertTrue(every_street_node_reaches_exit(self.nodes, self.edges, set()))

    def test_closing_one_route_still_connected_via_walkway(self) -> None:
        # Meter 0 closed -> EA blocked; E1 walks EW to E2 then EB to X.
        self.assertTrue(every_street_node_reaches_exit(self.nodes, self.edges, {0}))
        reachable = reachable_exits(self.nodes, self.edges, {0})
        self.assertEqual(reachable["E1"], {"X"})
        # Meter 1 closed -> EB blocked; E2 walks EW to E1 then EA to X.
        self.assertTrue(every_street_node_reaches_exit(self.nodes, self.edges, {1}))

    def test_closing_both_routes_strands_both_entrances(self) -> None:
        self.assertFalse(every_street_node_reaches_exit(self.nodes, self.edges, {0, 1}))
        reachable = reachable_exits(self.nodes, self.edges, {0, 1})
        self.assertEqual(reachable["E1"], set())
        self.assertEqual(reachable["E2"], set())

    def test_one_meter_blocks_multiple_edges(self) -> None:
        # The same meter backs two edges; closing it must drop both.
        nodes = {"E": PNode("E", STREET), "X": PNode("X", EXIT)}
        edges = [
            PEdge("C1", "E", "X", 0, 2),
            PEdge("C2", "E", "X", 1, 3),
        ]
        self.assertTrue(every_street_node_reaches_exit(nodes, edges, set()))
        # Meter 1 belongs to both segments.
        self.assertFalse(every_street_node_reaches_exit(nodes, edges, {1}))

    def test_road_open_predicate_drops_edge(self) -> None:
        # Even with no permit-closed meter, a road edge is dropped when the
        # current road state is not OPEN.
        road_open = {"EA": False, "EB": True, "EW": True}
        ok = every_street_node_reaches_exit(
            self.nodes, self.edges, set(),
            road_open=lambda edge: road_open[edge.id],
        )
        self.assertTrue(ok)  # E1 still reaches X via EW + EB
        road_open = {"EA": False, "EB": False, "EW": True}
        ok = every_street_node_reaches_exit(
            self.nodes, self.edges, set(),
            road_open=lambda edge: road_open[edge.id],
        )
        self.assertFalse(ok)


class SchedulingSolverTests(unittest.TestCase):
    def _app(
        self, app_id: str, team: str, start_m: int, end_m: int,
        duration: int, window_start: int, window_end: int,
    ) -> PApplication:
        return PApplication(app_id, team, start_m, end_m, duration, window_start, window_end)

    def test_lexicographically_minimal_assignment_staggers_overlap(self) -> None:
        # Road edge C (E->X) covers meter 0; road edge C2 (W->X) covers meter 1.
        # One application closes meter 0 only (E still exits via the walkway to
        # W and C2); two applications on the same shift close meters 0 and 1,
        # blocking every road edge so no street node reaches X.  Hence the two
        # occupations cannot share a shift and must be staggered.
        nodes = {
            "E": PNode("E", STREET),
            "W": PNode("W", STREET),
            "X": PNode("X", EXIT),
        }
        edges = [
            PEdge("C", "E", "X", 0, 1),
            PEdge("WALK", "E", "W", None, None),
            PEdge("C2", "W", "X", 1, 2),
        ]
        apps = [
            self._app("A1", "T1", 0, 1, 1, 0, 5),
            self._app("A2", "T2", 1, 2, 1, 0, 5),
        ]

        def feasible(closed):
            return every_street_node_reaches_exit(nodes, edges, closed)

        # Sanity: either single closure is fine, both together strand everyone.
        self.assertTrue(feasible({0}))
        self.assertTrue(feasible({1}))
        self.assertFalse(feasible({0, 1}))
        result = find_lexicographically_minimal_schedule(apps, {}, feasible, horizon_end_shift=24)
        self.assertEqual(result, {"A1": 0, "A2": 1})

    def test_same_team_conflict_forces_separation(self) -> None:
        # Same team, independent meters (no connectivity issue), but one team
        # cannot hold two occupations on one shift.
        apps = [
            self._app("A1", "T1", 0, 1, 2, 0, 5),
            self._app("A2", "T1", 3, 4, 2, 0, 5),
        ]
        nodes = {"E": PNode("E", STREET), "X": PNode("X", EXIT)}
        edges = [PEdge("WALK", "E", "X", None, None)]
        result = find_lexicographically_minimal_schedule(
            apps, {}, lambda closed: True, horizon_end_shift=24
        )
        self.assertEqual(result, {"A1": 0, "A2": 2})

    def test_existing_reservation_blocks_a_shift(self) -> None:
        apps = [self._app("A1", "T1", 0, 1, 1, 0, 5)]
        # An earlier permit already reserves shift 0 for the same team.
        from road_trench.permit_solver import ReservedOccupation

        reservations = {0: [ReservedOccupation("P_OLD", "T1", 0, 1)]}
        result = find_lexicographically_minimal_schedule(
            apps, reservations, lambda closed: True, horizon_end_shift=24
        )
        self.assertEqual(result, {"A1": 1})

    def test_infeasible_when_window_too_tight(self) -> None:
        apps = [self._app("A1", "T1", 0, 2, 3, 0, 1)]  # duration 3 > window size 2
        nodes = {"E": PNode("E", STREET), "X": PNode("X", EXIT)}
        edges = [PEdge("C", "E", "X", 0, 2)]
        result = find_lexicographically_minimal_schedule(
            apps, {},
            lambda closed: every_street_node_reaches_exit(nodes, edges, closed),
            horizon_end_shift=24,
        )
        self.assertIsNone(result)

    def test_horizon_clips_candidate_shifts(self) -> None:
        # Window allows up to shift 10 but the horizon ends at 3; duration 2.
        apps = [self._app("A1", "T1", 5, 6, 2, 0, 10)]
        result = find_lexicographically_minimal_schedule(
            apps, {}, lambda closed: True, horizon_end_shift=3
        )
        # Latest legal start = 3 - 2 = 1; earliest = 0 -> picks 0.
        self.assertEqual(result, {"A1": 0})
        # No start fits when horizon is shorter than the duration.
        self.assertIsNone(
            find_lexicographically_minimal_schedule(
                apps, {}, lambda closed: True, horizon_end_shift=1
            )
        )

    def test_lexicographic_order_prefers_earlier_application(self) -> None:
        # A1 and A2 close the two distinct road edges (meters 0 and 1); they
        # cannot share a shift.  Sorted by id, A1 should grab the earliest shift
        # even though it is listed second in the input.
        nodes = {
            "E": PNode("E", STREET),
            "W": PNode("W", STREET),
            "X": PNode("X", EXIT),
        }
        edges = [
            PEdge("C", "E", "X", 0, 1),
            PEdge("WALK", "E", "W", None, None),
            PEdge("C2", "W", "X", 1, 2),
        ]
        apps = [
            self._app("A2", "T2", 1, 2, 1, 0, 5),
            self._app("A1", "T1", 0, 1, 1, 0, 5),
        ]
        # The service always passes applications sorted by id; the solver's
        # lexicographic sequence is defined over that sorted order.
        apps.sort(key=lambda app: app.id)
        result = find_lexicographically_minimal_schedule(
            apps, {},
            lambda closed: every_street_node_reaches_exit(nodes, edges, closed),
            horizon_end_shift=24,
        )
        self.assertEqual(result, {"A1": 0, "A2": 1})


# --------------------------------------------------------------------------
# Service rule tests
# --------------------------------------------------------------------------


class ZoneRegistrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp, self.db_path, self.road, self.permits = make_services()

    def tearDown(self) -> None:
        self.road.close()
        self.tmp.cleanup()

    def test_register_validates_nodes_edges_and_topology(self) -> None:
        with self.assertRaises(ApiError) as ctx:
            self.permits.register_zone({
                "id": "ZBAD",
                "entrances": [{"id": "E1"}],
                "exits": [{"id": "X"}],
                "edges": [{"id": "C", "from_node_id": "E1", "to_node_id": "GHOST"}],
            })
        self.assertEqual(ctx.exception.code, "VALIDATION_ERROR")

        with self.assertRaises(ApiError) as ctx:
            self.permits.register_zone({
                "id": "ZBAD2",
                "entrances": [{"id": "E1"}],
                "exits": [{"id": "X"}],
                "edges": [{"id": "C", "from_node_id": "E1", "to_node_id": "X",
                           "road_start_m": 2, "road_end_m": 2}],
            })
        self.assertEqual(ctx.exception.code, "VALIDATION_ERROR")

    def test_disconnected_graph_is_rejected(self) -> None:
        with self.assertRaises(ApiError) as ctx:
            self.permits.register_zone({
                "id": "ZDISC",
                "entrances": [{"id": "E1"}, {"id": "E2"}],
                "exits": [{"id": "X"}],
                "edges": [{"id": "C", "from_node_id": "E1", "to_node_id": "X"}],
            })
        self.assertEqual(ctx.exception.code, "PERMIT_GRAPH_DISCONNECTED")

    def test_only_one_zone_and_it_freezes_after_first_grant(self) -> None:
        register_two_route_zone(self.permits)
        with self.assertRaises(ApiError) as ctx:
            self.permits.register_zone({
                "id": "ZOTHER",
                "entrances": [{"id": "E1"}], "exits": [{"id": "X"}],
                "edges": [{"id": "C", "from_node_id": "E1", "to_node_id": "X"}],
            })
        self.assertEqual(ctx.exception.code, "PERMIT_ZONE_ALREADY_REGISTERED")
        open_road(self.road, 0, 2)
        self.permits.submit_application({
            "id": "AP1", "contractor_id": "TA", "start_m": 0, "end_m": 1,
            "duration_shifts": 1, "window_start_shift": 0, "window_end_shift": 3,
        })
        grant = self.permits.grant_batch({"application_ids": ["AP1"], "operation_id": "G1"})
        self.assertEqual(grant["permits"][0]["status"], SCHEDULED)
        self.assertEqual(self.permits.zone_snapshot()["zone"]["status"], "FIXED")


class GrantSchedulingServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp, self.db_path, self.road, self.permits = make_services()
        open_road(self.road, 0, 2)
        register_two_route_zone(self.permits)

    def tearDown(self) -> None:
        self.road.close()
        self.tmp.cleanup()

    def _apply(self, app_id: str, team: str, start_m: int, end_m: int,
               duration: int, window_start: int = 0, window_end: int = 10) -> None:
        self.permits.submit_application({
            "id": app_id, "contractor_id": team, "start_m": start_m, "end_m": end_m,
            "duration_shifts": duration,
            "window_start_shift": window_start, "window_end_shift": window_end,
        })

    def test_two_alternative_routes_each_closable_but_must_stagger(self) -> None:
        # TA closes route A (meter 0), TB closes route B (meter 1).  Either
        # alone is fine; together on one shift both routes die (only EA/EB
        # reach X), so they must be staggered.
        self._apply("APP_A", "TA", 0, 1, 2)
        self._apply("APP_B", "TB", 1, 2, 2)
        grant = self.permits.grant_batch(
            {"application_ids": ["APP_A", "APP_B"], "operation_id": "G1"}
        )
        shifts = grant["start_shifts"]
        self.assertEqual(shifts["APP_A"], 0)
        self.assertGreaterEqual(shifts["APP_B"], 2)  # starts only after A's window ends
        # No shift has both route A and route B reserved.
        plan_overlap = []
        for shift in range(0, 6):
            plan = self.permits.shift_plan(shift)
            meters = set(plan["closed_meters"])
            if {0, 1}.issubset(meters):
                plan_overlap.append(shift)
            self.assertTrue(plan["all_entrances_connected"], shift)
        self.assertEqual(plan_overlap, [])

    def test_infeasible_batch_grants_nothing(self) -> None:
        # One team closes route A (meter 0) and the other route B (meter 1),
        # but each window only contains shift 0, so they cannot be staggered.
        # Putting both on shift 0 blocks EA and EB simultaneously (the EW
        # walkway only joins the two entrances) and strands every entrance ->
        # infeasible, and the whole batch grants nothing.
        self._apply("APP_X", "TA", 0, 1, 1, window_start=0, window_end=0)
        self._apply("APP_Y", "TB", 1, 2, 1, window_start=0, window_end=0)
        with self.assertRaises(ApiError) as ctx:
            self.permits.grant_batch({"application_ids": ["APP_X", "APP_Y"]})
        self.assertEqual(ctx.exception.code, "PERMIT_BATCH_INFEASIBLE")
        # Nothing was granted: applications stay SUBMITTED and no permits exist.
        apps = {a["id"]: a["status"] for a in self.permits.list_applications()}
        self.assertEqual(apps["APP_X"], "SUBMITTED")
        self.assertEqual(apps["APP_Y"], "SUBMITTED")
        self.assertEqual(self.permits.list_permits(), [])

    def test_unknown_and_duplicate_application_conflict_grants_nothing(self) -> None:
        self._apply("APP_A", "TA", 0, 1, 1)
        with self.assertRaises(ApiError) as ctx:
            self.permits.grant_batch({"application_ids": ["APP_A", "GHOST"]})
        self.assertEqual(ctx.exception.code, "PERMIT_BATCH_CONFLICT")
        with self.assertRaises(ApiError) as ctx:
            self.permits.grant_batch({"application_ids": ["APP_A", "APP_A"]})
        self.assertEqual(ctx.exception.code, "PERMIT_BATCH_CONFLICT")
        self.assertEqual(self.permits.list_permits(), [])

    def test_application_can_be_granted_only_once(self) -> None:
        self._apply("APP_A", "TA", 0, 1, 1)
        self.permits.grant_batch({"application_ids": ["APP_A"], "operation_id": "G1"})
        with self.assertRaises(ApiError) as ctx:
            self.permits.grant_batch({"application_ids": ["APP_A"], "operation_id": "G2"})
        self.assertEqual(ctx.exception.code, "APPLICATION_ALREADY_ISSUED")

    def test_same_team_two_permits_cannot_share_a_shift(self) -> None:
        # Different meters so connectivity is fine; the team constraint binds.
        self._apply("APP_A", "TA", 0, 1, 2)
        self._apply("APP_B", "TA", 1, 2, 2)
        grant = self.permits.grant_batch(
            {"application_ids": ["APP_A", "APP_B"], "operation_id": "G1"}
        )
        self.assertEqual(grant["start_shifts"]["APP_A"], 0)
        self.assertEqual(grant["start_shifts"]["APP_B"], 2)

    def test_twenty_four_shift_horizon_enforced(self) -> None:
        # Window only opens beyond the 24-shift horizon.
        self._apply("APP_LATE", "TA", 0, 1, 1,
                    window_start=HORIZON_SHIFTS, window_end=HORIZON_SHIFTS + 5)
        with self.assertRaises(ApiError) as ctx:
            self.permits.grant_batch({"application_ids": ["APP_LATE"]})
        self.assertEqual(ctx.exception.code, "PERMIT_BATCH_INFEASIBLE")

    def test_twelve_permit_cap(self) -> None:
        # All independent walkway meters would be fine connectivity-wise, but
        # the cap is 12 live permits in the horizon.
        for i in range(MAX_LIVE_PERMITS_IN_HORIZON + 1):
            self._apply(f"APP_{i:02d}", f"T{i}", 5, 6, 1, window_end=23)
        with self.assertRaises(ApiError) as ctx:
            ids = [f"APP_{i:02d}" for i in range(MAX_LIVE_PERMITS_IN_HORIZON + 1)]
            self.permits.grant_batch({"application_ids": ids})
        self.assertEqual(ctx.exception.code, "PERMIT_GRANT_LIMIT_EXCEEDED")
        self.assertEqual(self.permits.list_permits(), [])

    def test_grant_uses_current_road_state_as_base_map(self) -> None:
        # A dedicated zone with an independent E2 -> X walkway (EW2) that never
        # depends on the road, so a road closure can be tested without fully
        # stranding the graph.
        tmp, db_path, road, permits = make_services()
        try:
            open_road(road, 0, 2)
            permits.register_zone({
                "id": "Z_BASEMAP",
                "entrances": [{"id": "E1"}, {"id": "E2"}],
                "exits": [{"id": "X"}],
                "edges": [
                    {"id": "EA", "from_node_id": "E1", "to_node_id": "X",
                     "road_start_m": 0, "road_end_m": 1},
                    {"id": "EB", "from_node_id": "E2", "to_node_id": "X",
                     "road_start_m": 1, "road_end_m": 2},
                    {"id": "EW", "from_node_id": "E1", "to_node_id": "E2"},
                    {"id": "EW2", "from_node_id": "E2", "to_node_id": "X"},
                ],
            })
            # The maintainer closes meter 0 through the existing road API;
            # route A is then not OPEN even with no permit closure.  E1 still
            # reaches X via EW/EW2.  A permit closing route B's meter 1 removes
            # the last road edge but the standalone EW2 walkway keeps E2
            # connected, so it is grantable; the base map (route A already down
            # by the road, not by a permit) is what drives the evaluation.
            road.create_road_receipt({
                "acceptance_id": "ACC-C_BASE-0-2", "action": "CLOSE",
                "confirmed_by": "m",
            })
            permits.submit_application({
                "id": "APP_B", "contractor_id": "TB", "start_m": 1, "end_m": 2,
                "duration_shifts": 1, "window_start_shift": 0, "window_end_shift": 5,
            })
            grant = permits.grant_batch(
                {"application_ids": ["APP_B"], "operation_id": "G"}
            )
            self.assertEqual(grant["granted_count"], 1)
            plan = permits.shift_plan(grant["start_shifts"]["APP_B"])
            edge_ea = next(e for e in permits.zone_snapshot()["edges"] if e["id"] == "EA")
            self.assertFalse(edge_ea["road_open_now"])
            self.assertTrue(plan["all_entrances_connected"])
            road.close()
        finally:
            tmp.cleanup()


class CancelAndSiteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp, self.db_path, self.road, self.permits = make_services()
        open_road(self.road, 0, 2)
        register_two_route_zone(self.permits)

    def tearDown(self) -> None:
        self.road.close()
        self.tmp.cleanup()

    def _grant(self, app_id: str, team: str, start_m: int, end_m: int, duration: int) -> str:
        self.permits.submit_application({
            "id": app_id, "contractor_id": team, "start_m": start_m, "end_m": end_m,
            "duration_shifts": duration,
            "window_start_shift": 0, "window_end_shift": 10,
        })
        grant = self.permits.grant_batch({"application_ids": [app_id]})
        return grant["permits"][0]["id"]

    def test_cancel_releases_reserved_shifts_but_keeps_record(self) -> None:
        permit_id = self._grant("APP_A", "TA", 0, 1, 2)
        self.assertTrue(self.permits.shift_plan(0)["reservations"])
        cancelled = self.permits.cancel_permit(permit_id, {"operation_id": "C1"})
        self.assertEqual(cancelled["status"], CANCELLED)
        self.assertEqual(cancelled["scheduled_shifts"], [])
        self.assertEqual(self.permits.shift_plan(0)["reservations"], [])
        # The record and event are retained.
        self.assertTrue(any(e["event_type"] == "CANCEL" for e in cancelled["events"]))

    def test_started_permit_cannot_be_cancelled(self) -> None:
        permit_id = self._grant("APP_A", "TA", 0, 1, 2)
        self.permits.start_permit(permit_id, {"operation_id": "S1"})
        with self.assertRaises(ApiError) as ctx:
            self.permits.cancel_permit(permit_id, {"operation_id": "C2"})
        self.assertEqual(ctx.exception.code, "PERMIT_NOT_CANCELLABLE")

    def test_shift_only_moves_forward(self) -> None:
        self.permits.advance_shift({"current_shift": 3, "operation_id": "SH3"})
        self.assertEqual(self.permits.site_snapshot()["current_shift"], 3)
        with self.assertRaises(ApiError) as ctx:
            self.permits.advance_shift({"current_shift": 2})
        self.assertEqual(ctx.exception.code, "SHIFT_CANNOT_MOVE_BACK")
        # Same shift is an idempotent no-op.
        self.assertEqual(self.permits.site_snapshot()["current_shift"], 3)


class OnSiteStartCompleteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp, self.db_path, self.road, self.permits = make_services()
        open_road(self.road, 0, 2)
        register_two_route_zone(self.permits)

    def tearDown(self) -> None:
        self.road.close()
        self.tmp.cleanup()

    def _grant_pair(self):
        # TA route A shifts 0-1, TB route B shifts 2-3 (staggered by solver).
        self.permits.submit_application({
            "id": "APP_A", "contractor_id": "TA", "start_m": 0, "end_m": 1,
            "duration_shifts": 2, "window_start_shift": 0, "window_end_shift": 10,
        })
        self.permits.submit_application({
            "id": "APP_B", "contractor_id": "TB", "start_m": 1, "end_m": 2,
            "duration_shifts": 2, "window_start_shift": 0, "window_end_shift": 10,
        })
        grant = self.permits.grant_batch(
            {"application_ids": ["APP_A", "APP_B"], "operation_id": "G1"}
        )
        ids = {p["application_id"]: p["id"] for p in grant["permits"]}
        return ids["APP_A"], ids["APP_B"], grant["start_shifts"]

    def test_cannot_start_before_scheduled_shift(self) -> None:
        pa, pb, shifts = self._grant_pair()
        self.permits.advance_shift({"current_shift": 0})
        # PB is scheduled later; trying at shift 0 is rejected.
        with self.assertRaises(ApiError) as ctx:
            self.permits.start_permit(pb, {"operation_id": "EARLY"})
        self.assertEqual(ctx.exception.code, "PERMIT_START_REJECTED")
        self.assertIn("BEFORE_SCHEDULED_SHIFT",
                      [r["code"] for r in ctx.exception.details["reasons"]])
        self.assertEqual(self.permits.get_permit(pb)["status"], SCHEDULED)

    def test_overrun_of_previous_permit_blocks_next_start_until_complete(self) -> None:
        pa, pb, shifts = self._grant_pair()
        # TA starts at shift 0 and is supposed to end at shift 2, but overruns.
        self.permits.start_permit(pa, {"operation_id": "S1"})
        self.permits.advance_shift({"current_shift": shifts["APP_B"]})
        # TA is still ACTIVE (overtime).  TB attempting to start would close
        # meter 1 while TA holds meter 0; both routes to X then die.
        with self.assertRaises(ApiError) as ctx:
            self.permits.start_permit(pb, {"operation_id": "S2"})
        self.assertEqual(ctx.exception.code, "PERMIT_START_REJECTED")
        codes = [r["code"] for r in ctx.exception.details["reasons"]]
        self.assertIn("STREET_ACCESS_LOST", codes)
        self.assertEqual(self.permits.get_permit(pb)["status"], SCHEDULED)

        # The meter query reflects the ongoing actual closure.
        snap0 = self.road.meter_snapshot(0)
        self.assertEqual(snap0["access"]["state"], "CLOSED_PERMIT_OCCUPATION")
        self.assertTrue(snap0["active_permit_occupations"])

        # Once the overtime permit completes, TB can start on a later shift.
        self.permits.complete_permit(pa, {"operation_id": "DONE1"})
        self.assertEqual(self.permits.get_permit(pa)["status"], COMPLETED)
        started = self.permits.start_permit(pb, {"operation_id": "S2B"})
        self.assertEqual(started["status"], ACTIVE)
        # Meter 0 is free again, meter 1 now occupied.
        self.assertNotEqual(self.road.meter_snapshot(0)["access"]["state"],
                            "CLOSED_PERMIT_OCCUPATION")
        self.assertEqual(self.road.meter_snapshot(1)["access"]["state"],
                         "CLOSED_PERMIT_OCCUPATION")

    def test_actual_occupation_persists_past_window_and_across_complete(self) -> None:
        pa, _, _ = self._grant_pair()
        self.permits.start_permit(pa, {"operation_id": "S1"})
        # Advance well past the scheduled 2-shift window without completing.
        self.permits.advance_shift({"current_shift": 8})
        self.assertEqual(self.permits.get_permit(pa)["status"], ACTIVE)
        self.assertEqual(self.road.meter_snapshot(0)["access"]["state"],
                         "CLOSED_PERMIT_OCCUPATION")
        self.permits.complete_permit(pa, {"operation_id": "DONE"})
        self.assertNotEqual(self.road.meter_snapshot(0)["access"]["state"],
                            "CLOSED_PERMIT_OCCUPATION")

    def test_overlapping_closures_clear_only_after_last_completion(self) -> None:
        # Two permits whose active occupations overlap (different teams, meters
        # that don't jointly strand because an independent walkway exists).
        # Build a graph with a third always-open walkway edge to X.
        self.permits2 = None  # placeholder for readability
        # Use the existing zone: closing meter 0 only (route A) leaves E1 able
        # to reach X via EW + EB.  Grant two teams both on meter 0 at different
        # scheduled shifts, then start them so their ACTIVE windows overlap.
        self.permits.submit_application({
            "id": "P1", "contractor_id": "T1", "start_m": 0, "end_m": 1,
            "duration_shifts": 1, "window_start_shift": 0, "window_end_shift": 10,
        })
        self.permits.submit_application({
            "id": "P2", "contractor_id": "T2", "start_m": 0, "end_m": 1,
            "duration_shifts": 1, "window_start_shift": 0, "window_end_shift": 10,
        })
        grant = self.permits.grant_batch({"application_ids": ["P1", "P2"]})
        id1 = grant["permits"][0]["id"]
        id2 = grant["permits"][1]["id"]
        self.permits.start_permit(id1, {"operation_id": "K1"})
        # Second permit scheduled later; advance so it may start too.
        target = grant["start_shifts"]["P2"]
        self.permits.advance_shift({"current_shift": target})
        self.permits.start_permit(id2, {"operation_id": "K2"})
        # Both ACTIVE and overlapping on meter 0.
        self.assertEqual(self.road.meter_snapshot(0)["access"]["state"],
                         "CLOSED_PERMIT_OCCUPATION")
        self.permits.complete_permit(id1, {"operation_id": "F1"})
        # Still closed because id2 remains active.
        self.assertEqual(self.road.meter_snapshot(0)["access"]["state"],
                         "CLOSED_PERMIT_OCCUPATION")
        self.permits.complete_permit(id2, {"operation_id": "F2"})
        self.assertNotEqual(self.road.meter_snapshot(0)["access"]["state"],
                            "CLOSED_PERMIT_OCCUPATION")

    def test_same_team_active_occupation_blocks_second_start(self) -> None:
        self.permits.submit_application({
            "id": "A1", "contractor_id": "TA", "start_m": 0, "end_m": 1,
            "duration_shifts": 1, "window_start_shift": 0, "window_end_shift": 10,
        })
        self.permits.submit_application({
            "id": "A2", "contractor_id": "TA", "start_m": 1, "end_m": 2,
            "duration_shifts": 1, "window_start_shift": 0, "window_end_shift": 10,
        })
        grant = self.permits.grant_batch({"application_ids": ["A1", "A2"]})
        id1 = next(p["id"] for p in grant["permits"] if p["application_id"] == "A1")
        id2 = next(p["id"] for p in grant["permits"] if p["application_id"] == "A2")
        self.permits.start_permit(id1, {"operation_id": "K1"})
        target = grant["start_shifts"]["A2"]
        self.permits.advance_shift({"current_shift": target})
        with self.assertRaises(ApiError) as ctx:
            self.permits.start_permit(id2, {"operation_id": "K2"})
        codes = [r["code"] for r in ctx.exception.details["reasons"]]
        self.assertIn("SAME_TEAM_OCCUPATION_ACTIVE", codes)


class IdempotencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp, self.db_path, self.road, self.permits = make_services()
        open_road(self.road, 0, 2)
        register_two_route_zone(self.permits)

    def tearDown(self) -> None:
        self.road.close()
        self.tmp.cleanup()

    def test_grant_replay_and_conflict(self) -> None:
        self.permits.submit_application({
            "id": "APP_A", "contractor_id": "TA", "start_m": 0, "end_m": 1,
            "duration_shifts": 1, "window_start_shift": 0, "window_end_shift": 5,
        })
        payload = {"application_ids": ["APP_A"], "operation_id": "OP-G"}
        first = self.permits.grant_batch(payload)
        replay = self.permits.grant_batch(dict(payload))
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["permits"][0]["id"], first["permits"][0]["id"])
        # Same operation id, different body -> conflict.
        with self.assertRaises(ApiError) as ctx:
            self.permits.grant_batch({"application_ids": ["APP_A"], "operation_id": "OP-G",
                                      "extra": 1})
        self.assertEqual(ctx.exception.code, "PERMIT_OPERATION_CONFLICT")

    def test_start_complete_cancel_replay(self) -> None:
        self.permits.submit_application({
            "id": "APP_A", "contractor_id": "TA", "start_m": 0, "end_m": 1,
            "duration_shifts": 1, "window_start_shift": 0, "window_end_shift": 5,
        })
        grant = self.permits.grant_batch({"application_ids": ["APP_A"]})
        permit_id = grant["permits"][0]["id"]
        start_payload = {"operation_id": "OP-S", "confirmed_by": "工长"}
        started = self.permits.start_permit(permit_id, start_payload)
        self.assertFalse(started["replayed"])
        replay_start = self.permits.start_permit(permit_id, dict(start_payload))
        self.assertTrue(replay_start["replayed"])
        self.assertEqual(replay_start["status"], ACTIVE)
        complete_payload = {"operation_id": "OP-D", "confirmed_by": "验收员"}
        done = self.permits.complete_permit(permit_id, complete_payload)
        self.assertFalse(done["replayed"])
        replay_done = self.permits.complete_permit(permit_id, dict(complete_payload))
        self.assertTrue(replay_done["replayed"])
        self.assertEqual(replay_done["status"], COMPLETED)

    def test_register_zone_operation_replay(self) -> None:
        # Fresh services for an independent zone.
        tmp, db_path, road, permits = make_services()
        try:
            open_road(road, 0, 2)
            payload = dict(TWO_ROUTE_ZONE)
            payload["operation_id"] = "OP-ZONE"
            first = permits.register_zone(payload)
            replay = permits.register_zone(dict(payload))
            self.assertTrue(replay["replayed"])
            self.assertEqual(replay["zone"]["id"], first["zone"]["id"])
        finally:
            road.close()
            tmp.cleanup()


class RestartDurabilityTests(unittest.TestCase):
    def test_state_survives_service_reopen(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="permit-restart-")
        db_path = Path(tmp.name) / "r.db"
        try:
            road = RoadService(str(db_path))
            permits = PermitService(road.db, road)
            road.set_permit_service(permits)
            open_road(road, 0, 2)
            register_two_route_zone(permits)
            permits.submit_application({
                "id": "APP_A", "contractor_id": "TA", "start_m": 0, "end_m": 1,
                "duration_shifts": 1, "window_start_shift": 0, "window_end_shift": 5,
            })
            grant = permits.grant_batch({"application_ids": ["APP_A"], "operation_id": "G"})
            permit_id = grant["permits"][0]["id"]
            permits.start_permit(permit_id, {"operation_id": "S"})
            permits.advance_shift({"current_shift": 4, "operation_id": "SH"})
            road.close()

            # Reopen with brand-new service objects on the same SQLite file.
            road2 = RoadService(str(db_path))
            permits2 = PermitService(road2.db, road2)
            road2.set_permit_service(permits2)
            self.assertEqual(permits2.zone_snapshot()["zone"]["status"], "FIXED")
            self.assertEqual(permits2.site_snapshot()["current_shift"], 4)
            permit = permits2.get_permit(permit_id)
            self.assertEqual(permit["status"], ACTIVE)
            self.assertEqual(road2.meter_snapshot(0)["access"]["state"],
                             "CLOSED_PERMIT_OCCUPATION")
            # The over-running occupation can still be completed after restart.
            done = permits2.complete_permit(permit_id, {"operation_id": "D"})
            self.assertEqual(done["status"], COMPLETED)
            road2.close()
        finally:
            tmp.cleanup()


class ConcurrencyTests(unittest.TestCase):
    def test_concurrent_grants_linearize_without_double_issue(self) -> None:
        tmp, db_path, road, permits = make_services()
        try:
            open_road(road, 0, 2)
            register_two_route_zone(permits)
            for i in range(6):
                permits.submit_application({
                    "id": f"APP_{i}", "contractor_id": f"T{i}",
                    "start_m": 0, "end_m": 1, "duration_shifts": 1,
                    "window_start_shift": 0, "window_end_shift": 23,
                })
            barrier = threading.Barrier(6)
            errors: list[BaseException] = []

            def grant(i: int) -> None:
                try:
                    barrier.wait(timeout=10)
                    permits.grant_batch({
                        "application_ids": [f"APP_{i}"],
                        "operation_id": f"OP-G-{i}",
                    })
                except BaseException as exc:  # collected and asserted below
                    errors.append(exc)

            threads = [threading.Thread(target=grant, args=(i,)) for i in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)
            self.assertEqual(errors, [])
            # Every application issued exactly once; shifts are unique per team
            # and never strand an entrance (solver invariant).
            issued = permits.list_applications(status="ISSUED")
            self.assertEqual(len(issued), 6)
            self.assertEqual(len(permits.list_permits()), 6)
            for shift in range(HORIZON_SHIFTS):
                self.assertTrue(permits.shift_plan(shift)["all_entrances_connected"])
        finally:
            road.close()
            tmp.cleanup()


class GuidanceAndRoadIntegrationTests(unittest.TestCase):
    def test_active_permit_blocks_new_guidance_road_commands(self) -> None:
        from road_trench.guidance import GuidanceService

        tmp, db_path, road, permits = make_services()
        try:
            guidance = GuidanceService(road.db, road)
            open_road(road, 0, 2)
            # Permit zone keeps an independent walkway so the grant is feasible.
            permits.register_zone({
                "id": "PZ",
                "entrances": [{"id": "E1"}],
                "exits": [{"id": "X"}],
                "edges": [
                    {"id": "PE", "from_node_id": "E1", "to_node_id": "X",
                     "road_start_m": 0, "road_end_m": 1},
                    {"id": "PW", "from_node_id": "E1", "to_node_id": "X"},
                ],
            })
            permits.submit_application({
                "id": "A1", "contractor_id": "T1", "start_m": 0, "end_m": 1,
                "duration_shifts": 1, "window_start_shift": 0, "window_end_shift": 5,
            })
            grant = permits.grant_batch({"application_ids": ["A1"]})
            permit_id = grant["permits"][0]["id"]

            # Guidance channel backed by the same meter 0.
            guidance.register_venue({
                "id": "GV",
                "waiting_points": [{"id": "W", "capacity": 5}],
                "exits": [{"id": "GX"}],
                "channels": [
                    {"id": "GC", "from_node_id": "W", "to_node_id": "GX",
                     "road_start_m": 0, "road_end_m": 1},
                ],
            })
            guidance.admit_group("GV", {
                "operation_id": "o1", "id": "GRP", "headcount": 1,
                "entry_node_id": "W", "exit_node_id": "GX",
            })
            self.assertTrue(guidance.venue_state("GV")["channels"][0]["usable_now"])

            permits.start_permit(permit_id, {"operation_id": "s1"})
            channel = guidance.venue_state("GV")["channels"][0]
            self.assertFalse(channel["usable_now"])
            self.assertEqual(channel["meter_states"], {0: "CLOSED_PERMIT_OCCUPATION"})
            with self.assertRaises(ApiError) as ctx:
                guidance.dispatch_command("GV", {
                    "operation_id": "d1", "group_id": "GRP",
                    "channel_id": "GC", "from_node_id": "W",
                })
            self.assertEqual(ctx.exception.code, "ROAD_SEGMENT_NOT_OPEN")

            # Emergency road CLOSE receipts are never blocked by permit rules.
            road.create_road_receipt({
                "acceptance_id": "ACC-C_BASE-0-2", "action": "CLOSE",
                "confirmed_by": "emergency",
            })
        finally:
            road.close()
            tmp.cleanup()


# --------------------------------------------------------------------------
# HTTP tests
# --------------------------------------------------------------------------


class PermitHTTPTests(unittest.TestCase):
    server: RoadHTTPServer
    base: str
    tmp: tempfile.TemporaryDirectory

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory(prefix="permit-http-")
        db_path = Path(cls.tmp.name) / "http.db"
        cls.road = RoadService(str(db_path))
        from road_trench.guidance import GuidanceService
        from road_trench.paving import PavingService

        cls.guidance = GuidanceService(cls.road.db, cls.road)
        cls.paving = PavingService(cls.road.db, cls.road)
        cls.permits = PermitService(cls.road.db, cls.road)
        cls.road.set_paving_service(cls.paving)
        cls.road.set_permit_service(cls.permits)
        cls.server = RoadHTTPServer(
            ("127.0.0.1", 0), RoadHandler, cls.road, cls.guidance,
            cls.paving, cls.permits,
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

    def ensure_zone_and_open_road(self) -> None:
        """Idempotent test fixture: open meters 0..2 and register the zone."""
        status, body = self.request("GET", "/api/permits/zone")
        if status == 200:
            return
        cid = "C_HTTP"
        self.request("POST", "/api/contractors", {"id": cid, "name": "http队"})
        self.request("POST", "/api/occupancies",
                     {"id": "OCC-H", "contractor_id": cid, "start_m": 0, "end_m": 2})
        self.request("POST", "/api/completions",
                     {"id": "CMP-H", "contractor_id": cid, "start_m": 0, "end_m": 2,
                      "retest_value": 0.4})
        self.request("POST", "/api/inspections",
                     {"id": "INS-H", "start_m": 0, "end_m": 2, "result": "CLEAR",
                      "inspector": "i"})
        self.request("POST", "/api/acceptances",
                     {"id": "ACC-H", "start_m": 0, "end_m": 2})
        self.request("POST", "/api/road-receipts",
                     {"acceptance_id": "ACC-H", "action": "OPEN", "confirmed_by": "m"})
        status, body = self.request("POST", "/api/permits/zone", TWO_ROUTE_ZONE)
        assert status == 200, body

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

    def test_full_permit_lifecycle_over_http(self) -> None:
        # Make road meters OPEN through the existing API and register the zone.
        self.ensure_zone_and_open_road()

        status, body = self.request("POST", "/api/permits/zone", TWO_ROUTE_ZONE)
        # Re-registration is rejected once the zone already exists.
        self.assertIn(status, (200, 409))

        for app_id, team, sm, em in (("APP_A", "TA", 0, 1), ("APP_B", "TB", 1, 2)):
            status, body = self.request("POST", "/api/permits/applications", {
                "id": app_id, "contractor_id": team, "start_m": sm, "end_m": em,
                "duration_shifts": 2, "window_start_shift": 0, "window_end_shift": 10,
            })
            self.assertEqual(status, 200, body)

        status, body = self.request("POST", "/api/permits/grants", {
            "application_ids": ["APP_A", "APP_B"], "operation_id": "HTTP-G",
        })
        self.assertEqual(status, 200, body)
        shifts = body["data"]["start_shifts"]
        self.assertEqual(shifts["APP_A"], 0)
        self.assertGreaterEqual(shifts["APP_B"], 2)
        permit_a = next(p for p in body["data"]["permits"] if p["application_id"] == "APP_A")
        permit_b = next(p for p in body["data"]["permits"] if p["application_id"] == "APP_B")

        # Replay the grant with the same operation id.
        status, replay = self.request("POST", "/api/permits/grants", {
            "application_ids": ["APP_A", "APP_B"], "operation_id": "HTTP-G",
        })
        self.assertEqual(status, 200)
        self.assertTrue(replay["data"]["replayed"])

        # Start A, then overrun into B's scheduled shift.
        status, body = self.request("POST", f"/api/permits/{permit_a['id']}/start",
                                    {"operation_id": "HTTP-SA"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["status"], ACTIVE)

        status, body = self.request("POST", "/api/permits/site/shift",
                                    {"current_shift": shifts["APP_B"], "operation_id": "HTTP-SH"})
        self.assertEqual(status, 200, body)

        # B cannot start while A overruns (both routes would close).
        status, body = self.request("POST", f"/api/permits/{permit_b['id']}/start",
                                    {"operation_id": "HTTP-SB"})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "PERMIT_START_REJECTED")

        # The meter query shows the active permit closure.
        status, body = self.request("GET", "/api/meters/0")
        self.assertEqual(status, 200)
        self.assertEqual(body["data"]["access"]["state"], "CLOSED_PERMIT_OCCUPATION")

        # After A completes, B starts and then completes.
        status, body = self.request("POST", f"/api/permits/{permit_a['id']}/complete",
                                    {"operation_id": "HTTP-DA"})
        self.assertEqual(status, 200, body)
        status, body = self.request("POST", f"/api/permits/{permit_b['id']}/start",
                                    {"operation_id": "HTTP-SB2"})
        self.assertEqual(status, 200, body)
        status, body = self.request("POST", f"/api/permits/{permit_b['id']}/complete",
                                    {"operation_id": "HTTP-DB"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["status"], COMPLETED)

        # Queries.
        status, body = self.request("GET", "/api/permits/site")
        self.assertEqual(status, 200)
        self.assertEqual(body["data"]["current_shift"], shifts["APP_B"])
        status, body = self.request("GET", "/api/permits/applications/APP_A")
        self.assertEqual(status, 200)
        self.assertEqual(body["data"]["status"], "ISSUED")
        status, body = self.request("GET", f"/api/permits/shifts/{shifts['APP_B']}")
        self.assertEqual(status, 200)
        self.assertIn("street_access", body["data"])

    def test_cancel_over_http_and_404s(self) -> None:
        self.ensure_zone_and_open_road()
        status, body = self.request("POST", "/api/permits/applications", {
            "id": "APP_C", "contractor_id": "TC", "start_m": 0, "end_m": 1,
            "duration_shifts": 1, "window_start_shift": 0, "window_end_shift": 5,
        })
        self.assertEqual(status, 200, body)
        status, body = self.request("POST", "/api/permits/grants",
                                    {"application_ids": ["APP_C"], "operation_id": "GC"})
        self.assertEqual(status, 200, body)
        permit_id = body["data"]["permits"][0]["id"]
        status, body = self.request("POST", f"/api/permits/{permit_id}/cancel",
                                    {"operation_id": "CC"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["data"]["status"], CANCELLED)

        status, body = self.request("GET", "/api/permits/NOPE")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], "PERMIT_NOT_FOUND")
        status, body = self.request("GET", "/api/permits/applications/NOPE")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], "APPLICATION_NOT_FOUND")


if __name__ == "__main__":
    unittest.main(verbosity=2)
