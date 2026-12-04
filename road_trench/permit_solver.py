"""Pure connectivity and scheduling logic for closure permits (封道许可).

This module holds no database or HTTP state; it works on plain dataclasses so
the rules can be unit-tested directly and reused by the service layer.

Two problems live here:

* :func:`every_street_node_reaches_exit` — given a walking graph, the set of
  currently closed meters and a predicate deciding whether a road-backed edge
  is open, decide whether every street-facing entrance can still walk to at
  least one external exit.  Connections are bidirectional.
* :func:`find_lexicographically_minimal_schedule` — given a batch of
  applications (ordered by application id), the already-reserved shifts of
  earlier non-cancelled permits and a per-shift connectivity oracle, find a
  feasible assignment of start shifts whose ordered tuple is
  lexicographically minimal, or report that the batch is infeasible.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

STREET = "STREET"
EXIT = "EXIT"


@dataclass(frozen=True)
class PNode:
    id: str
    kind: str  # STREET or EXIT


@dataclass(frozen=True)
class PEdge:
    id: str
    a: str
    b: str
    road_start_m: Optional[int]
    road_end_m: Optional[int]

    @property
    def road_linked(self) -> bool:
        return self.road_start_m is not None

    def covers_meter(self, meter: int) -> bool:
        return (
            self.road_start_m is not None
            and self.road_end_m is not None
            and self.road_start_m <= meter < self.road_end_m
        )


@dataclass(frozen=True)
class PApplication:
    id: str
    contractor_id: str
    start_m: int
    end_m: int
    duration_shifts: int
    window_start_shift: int
    window_end_shift: int


@dataclass(frozen=True)
class ReservedOccupation:
    """A shift already reserved by an earlier non-cancelled permit."""

    permit_id: str
    contractor_id: str
    start_m: int
    end_m: int


def _field(record: Any, name: str) -> Any:
    """Read a field from either a dataclass/Row object or a dict."""
    if isinstance(record, dict):
        return record[name]
    return getattr(record, name)


# A feasibility oracle for one shift: given the set of meters closed on that
# shift, return True when every street entrance still reaches some exit.
ShiftFeasible = Callable[[Set[int]], bool]


def build_adjacency(
    nodes: Dict[str, PNode], edges: Sequence[PEdge]
) -> Dict[str, List[PEdge]]:
    """Undirected adjacency keyed by node id; edges are bidirectional."""
    adjacency: Dict[str, List[PEdge]] = {node_id: [] for node_id in nodes}
    for edge in edges:
        adjacency.setdefault(edge.a, []).append(edge)
        adjacency.setdefault(edge.b, []).append(edge)
    for edge_list in adjacency.values():
        edge_list.sort(key=lambda e: e.id)
    return adjacency


def reachable_exits(
    nodes: Dict[str, PNode],
    edges: Sequence[PEdge],
    closed_meters: Set[int],
    *,
    road_open: Optional[Callable[[PEdge], bool]] = None,
) -> Dict[str, Set[str]]:
    """Map every street node to the exits reachable under the closure.

    A standalone edge is always traversable.  A road-backed edge is dropped
    when any meter of its segment is in ``closed_meters`` or, when supplied,
    when ``road_open(edge)`` is False (the current-road OPEN predicate).
    """
    adjacency = build_adjacency(nodes, edges)
    street_ids = [nid for nid, node in nodes.items() if node.kind == STREET]

    def edge_blocked(edge: PEdge) -> bool:
        if not edge.road_linked:
            return False
        if any(edge.covers_meter(meter) for meter in closed_meters):
            return True
        if road_open is not None and not road_open(edge):
            return True
        return False

    result: Dict[str, Set[str]] = {}
    for street_id in street_ids:
        seen: Set[str] = {street_id}
        stack: List[str] = [street_id]
        exits: Set[str] = set()
        while stack:
            current = stack.pop()
            current_node = nodes.get(current)
            if current_node is not None and current_node.kind == EXIT:
                exits.add(current)
                # Exits are terminal: do not walk back out through them.
                continue
            for edge in adjacency.get(current, ()):
                if edge_blocked(edge):
                    continue
                neighbour = edge.b if edge.a == current else edge.a
                if neighbour not in seen:
                    seen.add(neighbour)
                    stack.append(neighbour)
        result[street_id] = exits
    return result


def every_street_node_reaches_exit(
    nodes: Dict[str, PNode],
    edges: Sequence[PEdge],
    closed_meters: Set[int],
    *,
    road_open: Optional[Callable[[PEdge], bool]] = None,
) -> bool:
    """True when every registered street entrance reaches >= 1 external exit."""
    reachable = reachable_exits(nodes, edges, closed_meters, road_open=road_open)
    return all(bool(exits) for exits in reachable.values())


def _shift_closed_meters(
    shift: int,
    reservations: Dict[int, List[ReservedOccupation]],
    tentative: Dict[int, List[Tuple[int, int]]],
) -> Set[int]:
    closed: Set[int] = set()
    for occupation in reservations.get(shift, ()):
        closed.update(range(_field(occupation, "start_m"), _field(occupation, "end_m")))
    for start_m, end_m in tentative.get(shift, ()):
        closed.update(range(start_m, end_m))
    return closed


def find_lexicographically_minimal_schedule(
    applications: Sequence[PApplication],
    reservations: Dict[int, List[ReservedOccupation]],
    shift_feasible: ShiftFeasible,
    horizon_end_shift: int,
    *,
    node_limit: int = 200_000,
) -> Optional[Dict[str, int]]:
    """Find the lexicographically minimal feasible start-shift assignment.

    ``applications`` must already be sorted by application id (the order that
    defines the lexicographic sequence).  ``reservations`` maps a shift to the
    occupations already fixed by earlier, non-cancelled permits; the same team
    may not occupy two permits on one shift, so team conflicts are checked
    against both reservations and the tentative batch assignment.

    Every new permit must lie fully inside ``[0, horizon_end_shift)``.  The
    search tries start shifts in ascending order for each application and
    returns the first complete assignment found, which is exactly the
    lexicographically minimal feasible sequence.  ``None`` means the batch has
    no feasible solution.
    """
    ordered = list(applications)
    # Candidate start shifts per application, clipped to the 24-shift horizon.
    candidates: List[List[int]] = []
    for app in ordered:
        earliest = max(0, app.window_start_shift)
        latest = min(app.window_end_shift, horizon_end_shift - app.duration_shifts)
        if latest < earliest:
            return None
        candidates.append(list(range(earliest, latest + 1)))

    # Tentative planned closures and team occupancy for the partial assignment.
    tentative_meters: Dict[int, List[Tuple[int, int]]] = {}
    tentative_teams: Dict[int, Set[str]] = {}
    assignment: Dict[str, int] = {}
    visited_nodes = 0

    def conflicts(app: PApplication, start_shift: int) -> bool:
        shifts = range(start_shift, start_shift + app.duration_shifts)
        for shift in shifts:
            # Same team cannot hold two occupations on one shift.
            for existing in reservations.get(shift, ()):
                if _field(existing, "contractor_id") == app.contractor_id:
                    return True
            if app.contractor_id in tentative_teams.get(shift, set()):
                return True
        return False

    def check_feasibility(app: PApplication, start_shift: int) -> bool:
        affected = range(start_shift, start_shift + app.duration_shifts)
        for shift in affected:
            closed = _shift_closed_meters(shift, reservations, tentative_meters)
            if not shift_feasible(closed):
                return False
        return True

    def search(index: int) -> bool:
        nonlocal visited_nodes
        if index == len(ordered):
            return True
        visited_nodes += 1
        if visited_nodes > node_limit:
            raise ScheduleSearchLimit(
                f"scheduling search exceeded {node_limit} partial assignments"
            )
        app = ordered[index]
        for start_shift in candidates[index]:
            if conflicts(app, start_shift):
                continue
            # Apply tentatively.
            for shift in range(start_shift, start_shift + app.duration_shifts):
                tentative_meters.setdefault(shift, []).append((app.start_m, app.end_m))
                tentative_teams.setdefault(shift, set()).add(app.contractor_id)
            if check_feasibility(app, start_shift) and search(index + 1):
                assignment[app.id] = start_shift
                return True
            # Roll back this application's tentative contribution.
            for shift in range(start_shift, start_shift + app.duration_shifts):
                meter_list = tentative_meters.get(shift)
                if meter_list is not None and (app.start_m, app.end_m) in meter_list:
                    meter_list.remove((app.start_m, app.end_m))
                team_set = tentative_teams.get(shift)
                if team_set is not None:
                    team_set.discard(app.contractor_id)
        return False

    if search(0):
        return dict(assignment)
    return None


class ScheduleSearchLimit(RuntimeError):
    """Raised when the bounded scheduling search explores too many states."""
