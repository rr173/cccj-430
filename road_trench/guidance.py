"""On-site guidance (现场导行) for temporary waiting points behind the trench.

This module adds a venue-scoped routing layer on top of the shared SQLite
database and the existing road-state model:

* A venue pre-registers WAIT points (entrances / waiting points with a person
  capacity), EXIT nodes (terminal, unlimited, never transit) and directed /
  bidirectional channels.  A channel is either standalone or backed by one
  non-empty road meter segment that must be entirely in the existing API's
  ``OPEN`` state before a command may be dispatched.
* Groups are registered with a unique id, a positive headcount, an entry
  point and a designated exit; at most seven WAIT points, three exits and five
  not-yet-delivered admitted groups per venue.  Layout is frozen once enabled.
* A command moves one group over one channel.  While PENDING it reserves the
  group, the channel in both directions and the destination waiting capacity
  while the origin quota stays held.  A guide receipt settles it once with
  ARRIVED or RETURNED; duplicate identical receipts replay, a conflicting
  outcome is rejected.  Pending commands survive restart and road closure;
  receipts are accepted even when the backing road has since closed.
* The safety oracle ``evaluate_guarantee`` computes the number of groups that
  can be guaranteed to reach their *designated* exits: for every combination
  of settlement outcomes of the current pending commands, it imagines arbitrary
  legal sequential moves under the current road state (every later command
  arriving), computes the maximum deliverable count via an exact bounded
  state-space search, and takes the minimum over outcomes.
* Admission requires the post-admission guarantee to cover every active
  group; dispatch additionally requires the guarantee after adding the new
  pending command to be no lower than before.

All reads of guidance + road state for one query/dispatch run on a single
SQLite connection / transaction snapshot, so road changes and guidance
operations never observe contradictory states.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from .errors import ApiError
from .storage import Database

MAX_WAIT_NODES = 7
MAX_EXIT_NODES = 3
MAX_ACTIVE_GROUPS = 5
MAX_ROAD_SEGMENT_METERS = 1000

DELIVERED_SENTINEL = "__DELIVERED__"

WAIT = "WAIT"
EXIT = "EXIT"
ONE_WAY = "ONE_WAY"
BIDIRECTIONAL = "BIDIRECTIONAL"
PENDING = "PENDING"
ARRIVED = "ARRIVED"
RETURNED = "RETURNED"
GROUP_ADMITTED = "ADMITTED"
GROUP_DELIVERED = "DELIVERED"
VENUE_DRAFT = "DRAFT"
VENUE_ENABLED = "ENABLED"


def utc_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def new_guidance_id(prefix: str) -> str:
    import uuid

    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def require_positive_int(payload: Dict[str, Any], name: str) -> int:
    if name not in payload or payload[name] is None:
        raise ApiError(400, "VALIDATION_ERROR", f"missing integer field '{name}'")
    value = payload[name]
    if not _is_int(value) or value <= 0:
        raise ApiError(400, "VALIDATION_ERROR", f"field '{name}' must be a positive integer")
    return int(value)


def require_nonneg_int(payload: Dict[str, Any], name: str) -> Optional[int]:
    if name not in payload or payload[name] is None:
        return None
    value = payload[name]
    if not _is_int(value) or value < 0:
        raise ApiError(400, "VALIDATION_ERROR", f"field '{name}' must be a non-negative integer")
    return int(value)


def require_text(payload: Dict[str, Any], name: str, *, default: Optional[str] = None) -> str:
    value = payload.get(name, default)
    if value is None or not isinstance(value, str) or not value.strip():
        raise ApiError(400, "VALIDATION_ERROR", f"missing non-empty string field '{name}'")
    return value.strip()


def normalize_direction(value: Any) -> str:
    token = str(value or BIDIRECTIONAL).strip().upper().replace("-", "_").replace(" ", "_")
    if token in {"ONE_WAY", "ONEWAY", "UNIDIRECTIONAL", "FORWARD", "DIRECTED"}:
        return ONE_WAY
    if token in {"BIDIRECTIONAL", "BI_DIRECTIONAL", "BOTH", "TWO_WAY", "TWOWAY", "BIDI"}:
        return BIDIRECTIONAL
    raise ApiError(400, "VALIDATION_ERROR", f"unknown channel direction '{value}'")


def normalize_receipt_result(value: Any) -> str:
    token = str(value or "").strip().upper().replace("-", "_").replace(" ", "_")
    if token in {"ARRIVED", "ARRIVE", "ARRIVAL", "REACHED", "DELIVERED", "CONFIRMED_ARRIVAL"}:
        return ARRIVED
    if token in {"RETURNED", "RETURN", "RETURNED_TO_ORIGIN", "BACK", "REJECTED_MOVE"}:
        return RETURNED
    raise ApiError(400, "VALIDATION_ERROR", "receipt result must be ARRIVED or RETURNED")


def canonical_hash(payload: Dict[str, Any]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Pure routing oracle
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RNode:
    id: str
    kind: str  # WAIT or EXIT
    capacity: Optional[int]


@dataclass(frozen=True)
class RChannel:
    id: str
    a: str  # registered source endpoint
    b: str  # registered destination endpoint
    one_way: bool
    road_open: bool


@dataclass(frozen=True)
class RGroup:
    id: str
    headcount: int
    pos: str  # current confirmed node id, or DELIVERED_SENTINEL
    target: str


@dataclass(frozen=True)
class RPending:
    id: str
    group_id: str
    headcount: int
    frm: str
    to: str


def _usable_adjacency(nodes: Dict[str, RNode], channels: List[RChannel]) -> Dict[str, List[str]]:
    """Directed moves available under the current road state.

    Moves only originate at WAIT nodes: exits are terminals and never transit.
    Road-backed channels contribute no edge while their segment is not OPEN.
    """
    adj: Dict[str, List[str]] = {}
    for ch in channels:
        if not ch.road_open:
            continue
        if nodes[ch.a].kind == WAIT:
            adj.setdefault(ch.a, []).append(ch.b)
        if not ch.one_way and nodes[ch.b].kind == WAIT:
            adj.setdefault(ch.b, []).append(ch.a)
    for neighbours in adj.values():
        neighbours.sort()
    return adj


def _max_deliverable(
    nodes: Dict[str, RNode],
    channels: List[RChannel],
    groups: List[RGroup],
    initial_positions: Tuple[str, ...],
) -> int:
    """Max number of groups that can reach their own designated exits.

    Exact bounded search over capacity-valid configurations.  Each transition
    moves one group along one currently-usable directed channel; a move into a
    WAIT node is legal when the resulting person load respects its capacity;
    a move into the group's designated EXIT delivers it (absorbing).  The
    search explores the finite configuration graph (at most
    ``(wait_nodes + 2) ** group_count`` states; venue limits make this tiny).
    """
    adj = _usable_adjacency(nodes, channels)
    n = len(groups)
    heights = [g.headcount for g in groups]
    targets = [g.target for g in groups]
    start = tuple(initial_positions)

    seen = {start}
    stack: List[Tuple[str, ...]] = [start]
    best = sum(1 for pos in start if pos == DELIVERED_SENTINEL)

    while stack:
        state = stack.pop()
        delivered = sum(1 for pos in state if pos == DELIVERED_SENTINEL)
        if delivered > best:
            best = delivered
        if best == n:
            return best

        load: Dict[str, int] = {}
        for i, pos in enumerate(state):
            if pos != DELIVERED_SENTINEL and nodes[pos].kind == WAIT:
                load[pos] = load.get(pos, 0) + heights[i]

        for i in range(n):
            origin = state[i]
            if origin == DELIVERED_SENTINEL or nodes[origin].kind == EXIT:
                continue
            height = heights[i]
            for destination in adj.get(origin, ()):  # deterministic order
                dest_node = nodes[destination]
                if dest_node.kind == EXIT:
                    if destination != targets[i]:
                        continue  # wrong terminal: not a valid delivery
                    nxt = list(state)
                    nxt[i] = DELIVERED_SENTINEL
                    nxt_state = tuple(nxt)
                    if nxt_state not in seen:
                        seen.add(nxt_state)
                        stack.append(nxt_state)
                    continue

                if load.get(destination, 0) + height <= int(dest_node.capacity):
                    nxt = list(state)
                    nxt[i] = destination
                    nxt_state = tuple(nxt)
                    if nxt_state not in seen:
                        seen.add(nxt_state)
                        stack.append(nxt_state)

    return best


def evaluate_guarantee(
    nodes: Dict[str, RNode],
    channels: List[RChannel],
    groups: List[RGroup],
    pending: List[RPending],
) -> Dict[str, Any]:
    """Compute the guaranteed deliverable count (minimum over settle outcomes).

    Returns ``{"value": int, "scenarios": [...]}``.  With no pending commands
    there is a single scenario equal to the current stable configuration.
    """
    group_by_id = {g.id: g for g in groups}
    scenarios: List[Dict[str, Any]] = []
    worst: Optional[int] = None

    for mask in range(1 << len(pending)):
        positions: Dict[str, str] = {g.id: g.pos for g in groups}
        settlements: List[Dict[str, str]] = []
        immediate_delivered = 0

        for k, command in enumerate(pending):
            arrived = bool((mask >> k) & 1)
            result = ARRIVED if arrived else RETURNED
            settlements.append({"command_id": command.id, "result": result})
            group = group_by_id[command.group_id]
            if arrived:
                if nodes[command.to].kind == EXIT and command.to == group.target:
                    positions[group.id] = DELIVERED_SENTINEL
                    immediate_delivered += 1
                else:
                    positions[group.id] = command.to
            else:
                # RETURNED: the group is back at the command origin, which is
                # its last confirmed position.
                positions[group.id] = command.frm

        initial = tuple(positions[g.id] for g in groups)
        max_deliverable = _max_deliverable(nodes, channels, groups, initial)
        scenarios.append(
            {
                "index": mask,
                "settlements": settlements,
                "immediate_delivered": immediate_delivered,
                "max_deliverable": max_deliverable,
            }
        )
        worst = max_deliverable if worst is None else min(worst, max_deliverable)

    return {
        "value": worst if worst is not None else len(groups),
        "scenarios": scenarios,
    }


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class GuidanceService:
    def __init__(self, db: Database, road_service: Any):
        self.db = db
        self.road = road_service

    # ------------------------------------------------------------- helpers

    def _road_segment_state(
        self, conn: sqlite3.Connection, start_m: int, end_m: int
    ) -> Dict[str, Any]:
        meters = list(range(start_m, end_m))
        states = {m: self.road.meter_access_state(conn, m) for m in meters}
        all_open = all(state == "OPEN" for state in states.values())
        return {
            "road_linked": True,
            "road_start_m": start_m,
            "road_end_m": end_m,
            "all_open": all_open,
            "meter_states": states,
            "closed_meters": {m: s for m, s in states.items() if s != "OPEN"},
        }

    def _op_replay(
        self,
        conn: sqlite3.Connection,
        venue_id: str,
        operation_id: str,
        kind: str,
        request_hash: str,
    ) -> Optional[Dict[str, Any]]:
        row = conn.execute(
            """
            SELECT kind, request_hash, response_body FROM guidance_operations
            WHERE venue_id = ? AND operation_id = ?
            """,
            (venue_id, operation_id),
        ).fetchone()
        if row is None:
            return None
        if row["kind"] != kind or row["request_hash"] != request_hash:
            raise ApiError(
                409,
                "GUIDANCE_OPERATION_CONFLICT",
                "operation_id was already used with a different request body or kind",
                {"venue_id": venue_id, "operation_id": operation_id, "kind": kind},
            )
        return json.loads(row["response_body"])

    def _store_op(
        self,
        conn: sqlite3.Connection,
        venue_id: str,
        operation_id: str,
        kind: str,
        request_hash: str,
        response_data: Dict[str, Any],
    ) -> None:
        conn.execute(
            """
            INSERT INTO guidance_operations
                (venue_id, operation_id, kind, request_hash, response_body, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                venue_id,
                operation_id,
                kind,
                request_hash,
                json.dumps(response_data, ensure_ascii=False),
                utc_now(),
            ),
        )

    def _load_venue_row(self, conn: sqlite3.Connection, venue_id: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM guidance_venues WHERE id = ?", (venue_id,)
        ).fetchone()
        if row is None:
            raise ApiError(404, "GUIDANCE_VENUE_NOT_FOUND", f"guidance venue '{venue_id}' does not exist")
        return row

    def _load_node(
        self, conn: sqlite3.Connection, venue_id: str, node_id: str
    ) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM guidance_nodes WHERE id = ? AND venue_id = ?",
            (node_id, venue_id),
        ).fetchone()
        if row is None:
            raise ApiError(
                404,
                "GUIDANCE_NODE_NOT_FOUND",
                f"node '{node_id}' does not exist in venue '{venue_id}'",
            )
        return row

    def _layout_counts(self, conn: sqlite3.Connection, venue_id: str) -> Tuple[int, int]:
        wait = conn.execute(
            "SELECT COUNT(*) AS c FROM guidance_nodes WHERE venue_id=? AND node_type='WAIT'",
            (venue_id,),
        ).fetchone()["c"]
        exits = conn.execute(
            "SELECT COUNT(*) AS c FROM guidance_nodes WHERE venue_id=? AND node_type='EXIT'",
            (venue_id,),
        ).fetchone()["c"]
        return int(wait), int(exits)

    def _occupancy_maps(
        self, conn: sqlite3.Connection, venue_id: str
    ) -> Tuple[Dict[str, int], Dict[str, int]]:
        occupied: Dict[str, int] = {}
        for row in conn.execute(
            """
            SELECT last_confirmed_node_id AS node_id, SUM(headcount) AS total
            FROM guidance_groups
            WHERE venue_id = ? AND status = 'ADMITTED'
            GROUP BY last_confirmed_node_id
            """,
            (venue_id,),
        ).fetchall():
            occupied[row["node_id"]] = int(row["total"])
        reserved: Dict[str, int] = {}
        for row in conn.execute(
            """
            SELECT to_node_id AS node_id, SUM(headcount) AS total
            FROM guidance_commands
            WHERE venue_id = ? AND status = 'PENDING'
            GROUP BY to_node_id
            """,
            (venue_id,),
        ).fetchall():
            reserved[row["node_id"]] = int(row["total"])
        return occupied, reserved

    def _build_model(
        self,
        conn: sqlite3.Connection,
        venue_id: str,
        *,
        include_delivered_groups: bool = False,
    ) -> Tuple[
        Dict[str, RNode],
        List[RChannel],
        List[RGroup],
        List[RPending],
        Dict[str, Dict[str, Any]],
    ]:
        """Build the solver model plus per-channel road status DTO info."""
        node_rows = conn.execute(
            "SELECT * FROM guidance_nodes WHERE venue_id=? ORDER BY sort_order, id",
            (venue_id,),
        ).fetchall()
        nodes: Dict[str, RNode] = {}
        node_dto: Dict[str, Dict[str, Any]] = {}
        for row in node_rows:
            nodes[row["id"]] = RNode(
                id=row["id"],
                kind=row["node_type"],
                capacity=row["capacity"],
            )
            node_dto[row["id"]] = dict(row)

        channel_rows = conn.execute(
            "SELECT * FROM guidance_channels WHERE venue_id=? ORDER BY sort_order, id",
            (venue_id,),
        ).fetchall()
        channels: List[RChannel] = []
        road_info: Dict[str, Dict[str, Any]] = {}
        for row in channel_rows:
            if row["road_start_m"] is not None:
                info = self._road_segment_state(
                    conn, int(row["road_start_m"]), int(row["road_end_m"])
                )
                road_open = bool(info["all_open"])
                road_info[row["id"]] = info
            else:
                road_open = True
                road_info[row["id"]] = {"road_linked": False}
            channels.append(
                RChannel(
                    id=row["id"],
                    a=row["from_node_id"],
                    b=row["to_node_id"],
                    one_way=row["direction"] == ONE_WAY,
                    road_open=road_open,
                )
            )

        group_sql = (
            "SELECT * FROM guidance_groups WHERE venue_id=?"
            if include_delivered_groups
            else "SELECT * FROM guidance_groups WHERE venue_id=? AND status='ADMITTED'"
        )
        group_rows = conn.execute(group_sql + " ORDER BY created_at, id", (venue_id,)).fetchall()
        groups: List[RGroup] = [
            RGroup(
                id=row["id"],
                headcount=int(row["headcount"]),
                pos=row["last_confirmed_node_id"],
                target=row["exit_node_id"],
            )
            for row in group_rows
            if row["status"] == "ADMITTED"
        ]

        pending_rows = conn.execute(
            "SELECT * FROM guidance_commands WHERE venue_id=? AND status='PENDING' "
            "ORDER BY created_at, id",
            (venue_id,),
        ).fetchall()
        pending: List[RPending] = [
            RPending(
                id=row["id"],
                group_id=row["group_id"],
                headcount=int(row["headcount"]),
                frm=row["from_node_id"],
                to=row["to_node_id"],
            )
            for row in pending_rows
        ]
        return nodes, channels, groups, pending, road_info

    # ------------------------------------------------------------- registration

    def register_venue(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Register a complete venue layout and enable it in one transaction."""
        venue_id = payload.get("id") or new_guidance_id("VENUE")
        if not isinstance(venue_id, str) or not venue_id.strip():
            raise ApiError(400, "VALIDATION_ERROR", "venue id must be a non-empty string")
        venue_id = venue_id.strip()
        name = require_text(payload, "name", default=venue_id)

        waiting = payload.get("waiting_points") or payload.get("wait_nodes") or []
        exits = payload.get("exits") or payload.get("exit_nodes") or []
        channels = payload.get("channels") or []
        if not isinstance(waiting, list) or not isinstance(exits, list) or not isinstance(channels, list):
            raise ApiError(400, "VALIDATION_ERROR", "waiting_points, exits and channels must be lists")
        if not (1 <= len(waiting) <= MAX_WAIT_NODES):
            raise ApiError(
                400,
                "VENUE_LIMIT_EXCEEDED",
                f"a venue registers 1..{MAX_WAIT_NODES} waiting/entrance points",
                {"count": len(waiting), "max": MAX_WAIT_NODES},
            )
        if not (1 <= len(exits) <= MAX_EXIT_NODES):
            raise ApiError(
                400,
                "VENUE_LIMIT_EXCEEDED",
                f"a venue registers 1..{MAX_EXIT_NODES} exits",
                {"count": len(exits), "max": MAX_EXIT_NODES},
            )

        ts = utc_now()
        try:
            with self.db.transaction() as conn:
                exists = conn.execute(
                    "SELECT 1 FROM guidance_venues WHERE id=?", (venue_id,)
                ).fetchone()
                if exists is not None:
                    raise ApiError(
                        409, "GUIDANCE_VENUE_EXISTS", f"guidance venue '{venue_id}' already exists"
                    )
                conn.execute(
                    "INSERT INTO guidance_venues (id, name, status, created_at, enabled_at) "
                    "VALUES (?, ?, 'ENABLED', ?, ?)",
                    (venue_id, name, ts, ts),
                )

                node_ids: Dict[str, str] = {}
                for index, item in enumerate(waiting):
                    if not isinstance(item, dict):
                        raise ApiError(400, "VALIDATION_ERROR", "each waiting point must be an object")
                    nid = require_text(item, "id")
                    if nid in node_ids:
                        raise ApiError(400, "VALIDATION_ERROR", f"duplicate node id '{nid}'")
                    capacity = require_positive_int(item, "capacity")
                    if capacity > 1_000_000:
                        raise ApiError(400, "VALIDATION_ERROR", "capacity is unrealistically large")
                    label = item.get("label") if isinstance(item.get("label"), str) else None
                    conn.execute(
                        """
                        INSERT INTO guidance_nodes
                            (id, venue_id, node_type, capacity, label, sort_order, created_at)
                        VALUES (?, ?, 'WAIT', ?, ?, ?, ?)
                        """,
                        (nid, venue_id, capacity, label, index, ts),
                    )
                    node_ids[nid] = WAIT

                for index, item in enumerate(exits):
                    if not isinstance(item, dict):
                        raise ApiError(400, "VALIDATION_ERROR", "each exit must be an object")
                    nid = require_text(item, "id")
                    if nid in node_ids:
                        raise ApiError(400, "VALIDATION_ERROR", f"duplicate node id '{nid}'")
                    label = item.get("label") if isinstance(item.get("label"), str) else None
                    conn.execute(
                        """
                        INSERT INTO guidance_nodes
                            (id, venue_id, node_type, capacity, label, sort_order, created_at)
                        VALUES (?, ?, 'EXIT', NULL, ?, ?, ?)
                        """,
                        (nid, venue_id, label, len(waiting) + index, ts),
                    )
                    node_ids[nid] = EXIT

                for index, item in enumerate(channels):
                    self._insert_channel(conn, venue_id, item, node_ids, index, ts)
        except sqlite3.IntegrityError as exc:
            raise ApiError(409, "GUIDANCE_LAYOUT_CONFLICT", f"layout violates a uniqueness rule: {exc}") from exc

        return self.venue_state(venue_id)

    def _parse_road_ref(self, item: Dict[str, Any]) -> Tuple[Optional[int], Optional[int]]:
        start = require_nonneg_int(item, "road_start_m")
        end = require_nonneg_int(item, "road_end_m")
        if (start is None) != (end is None):
            raise ApiError(
                400,
                "VALIDATION_ERROR",
                "road_start_m and road_end_m must be provided together or both omitted",
            )
        if start is not None:
            assert end is not None
            if end <= start:
                raise ApiError(400, "VALIDATION_ERROR", "road segment must be a non-empty half-open interval")
            if end - start > MAX_ROAD_SEGMENT_METERS:
                raise ApiError(
                    400,
                    "VALIDATION_ERROR",
                    f"road channel segment is too long (max {MAX_ROAD_SEGMENT_METERS} meters)",
                )
        return start, end

    def _insert_channel(
        self,
        conn: sqlite3.Connection,
        venue_id: str,
        item: Dict[str, Any],
        known_nodes: Optional[Dict[str, str]] = None,
        sort_order: int = 0,
        ts: Optional[str] = None,
    ) -> sqlite3.Row:
        if not isinstance(item, dict):
            raise ApiError(400, "VALIDATION_ERROR", "each channel must be an object")
        cid = require_text(item, "id")
        frm = require_text(item, "from_node_id")
        to = require_text(item, "to_node_id")
        if frm == to:
            raise ApiError(400, "VALIDATION_ERROR", f"channel '{cid}' must connect two distinct nodes")
        direction = normalize_direction(item.get("direction"))
        road_start, road_end = self._parse_road_ref(item)
        label = item.get("label") if isinstance(item.get("label"), str) else None
        ts = ts or utc_now()

        if known_nodes is not None:
            kind_from = known_nodes.get(frm)
            kind_to = known_nodes.get(to)
            if kind_from is None or kind_to is None:
                raise ApiError(
                    400,
                    "VALIDATION_ERROR",
                    f"channel '{cid}' references an unregistered node ({frm}->{to})",
                )
        else:
            from_row = self._load_node(conn, venue_id, frm)
            to_row = self._load_node(conn, venue_id, to)
            kind_from = from_row["node_type"]
            kind_to = to_row["node_type"]

        if kind_from == EXIT:
            raise ApiError(
                400, "VALIDATION_ERROR", f"channel '{cid}' cannot depart exit '{frm}': exits are terminals"
            )
        if kind_to == EXIT and kind_from == EXIT:
            raise ApiError(400, "VALIDATION_ERROR", f"channel '{cid}' cannot connect two exits")
        if direction == ONE_WAY and kind_to == WAIT and kind_from == WAIT:
            # one-way wait->wait is fine; nothing extra
            pass

        conn.execute(
            """
            INSERT INTO guidance_channels
                (id, venue_id, from_node_id, to_node_id, direction,
                 road_start_m, road_end_m, label, sort_order, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (cid, venue_id, frm, to, direction, road_start, road_end, label, sort_order, ts),
        )
        return conn.execute("SELECT * FROM guidance_channels WHERE id=?", (cid,)).fetchone()

    # ------------------------------------------------------------- draft layout

    def create_venue_draft(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        venue_id = payload.get("id") or new_guidance_id("VENUE")
        if not isinstance(venue_id, str) or not venue_id.strip():
            raise ApiError(400, "VALIDATION_ERROR", "venue id must be a non-empty string")
        venue_id = venue_id.strip()
        name = require_text(payload, "name", default=venue_id)
        ts = utc_now()
        try:
            with self.db.transaction() as conn:
                conn.execute(
                    "INSERT INTO guidance_venues (id, name, status, created_at) VALUES (?, ?, 'DRAFT', ?)",
                    (venue_id, name, ts),
                )
        except sqlite3.IntegrityError as exc:
            raise ApiError(409, "GUIDANCE_VENUE_EXISTS", f"guidance venue '{venue_id}' already exists") from exc
        return self.venue_state(venue_id)

    def add_node(self, venue_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        ts = utc_now()
        with self.db.transaction() as conn:
            venue = self._load_venue_row(conn, venue_id)
            if venue["status"] == "ENABLED":
                raise ApiError(
                    409,
                    "VENUE_LAYOUT_FROZEN",
                    "venue is enabled; its layout is fixed and nodes cannot be added",
                )
            node_type = str(payload.get("node_type") or payload.get("type") or WAIT).strip().upper()
            if node_type in {"WAIT", "WAITING", "ENTRANCE"}:
                node_type = WAIT
            elif node_type in {"EXIT", "OUT"}:
                node_type = EXIT
            else:
                raise ApiError(400, "VALIDATION_ERROR", "node_type must be WAIT or EXIT")
            nid = require_text(payload, "id")
            count_wait, count_exit = self._layout_counts(conn, venue_id)
            if node_type == WAIT and count_wait >= MAX_WAIT_NODES:
                raise ApiError(409, "VENUE_LIMIT_EXCEEDED", f"max {MAX_WAIT_NODES} waiting points per venue")
            if node_type == EXIT and count_exit >= MAX_EXIT_NODES:
                raise ApiError(409, "VENUE_LIMIT_EXCEEDED", f"max {MAX_EXIT_NODES} exits per venue")
            capacity = None
            if node_type == WAIT:
                capacity = require_positive_int(payload, "capacity")
            label = payload.get("label") if isinstance(payload.get("label"), str) else None
            order = int(conn.execute(
                "SELECT COALESCE(MAX(sort_order), -1) + 1 AS n FROM guidance_nodes WHERE venue_id=?",
                (venue_id,),
            ).fetchone()["n"])
            try:
                conn.execute(
                    """
                    INSERT INTO guidance_nodes
                        (id, venue_id, node_type, capacity, label, sort_order, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (nid, venue_id, node_type, capacity, label, order, ts),
                )
            except sqlite3.IntegrityError as exc:
                raise ApiError(409, "GUIDANCE_NODE_EXISTS", f"node '{nid}' already exists") from exc
        return self.venue_state(venue_id)

    def add_channel(self, venue_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        ts = utc_now()
        with self.db.transaction() as conn:
            venue = self._load_venue_row(conn, venue_id)
            if venue["status"] == "ENABLED":
                raise ApiError(
                    409,
                    "VENUE_LAYOUT_FROZEN",
                    "venue is enabled; its layout is fixed and channels cannot be added",
                )
            order = int(conn.execute(
                "SELECT COALESCE(MAX(sort_order), -1) + 1 AS n FROM guidance_channels WHERE venue_id=?",
                (venue_id,),
            ).fetchone()["n"])
            try:
                self._insert_channel(conn, venue_id, payload, None, order, ts)
            except sqlite3.IntegrityError as exc:
                raise ApiError(409, "GUIDANCE_CHANNEL_EXISTS", "channel id already exists or constraint failed") from exc
        return self.venue_state(venue_id)

    def enable_venue(self, venue_id: str) -> Dict[str, Any]:
        ts = utc_now()
        with self.db.transaction() as conn:
            venue = self._load_venue_row(conn, venue_id)
            wait_count, exit_count = self._layout_counts(conn, venue_id)
            if wait_count < 1:
                raise ApiError(409, "VENUE_LAYOUT_INCOMPLETE", "venue needs at least one waiting/entrance point")
            if exit_count < 1:
                raise ApiError(409, "VENUE_LAYOUT_INCOMPLETE", "venue needs at least one exit")
            channel_count = conn.execute(
                "SELECT COUNT(*) AS c FROM guidance_channels WHERE venue_id=?", (venue_id,)
            ).fetchone()["c"]
            if channel_count == 0:
                raise ApiError(409, "VENUE_LAYOUT_INCOMPLETE", "venue needs at least one channel")
            if venue["status"] == "DRAFT":
                conn.execute(
                    "UPDATE guidance_venues SET status='ENABLED', enabled_at=? WHERE id=?",
                    (ts, venue_id),
                )
        return self.venue_state(venue_id)

    # ------------------------------------------------------------- queries

    def list_venues(self) -> List[Dict[str, Any]]:
        conn = self.db.connect()
        try:
            rows = conn.execute(
                """
                SELECT v.*,
                       (SELECT COUNT(*) FROM guidance_nodes n WHERE n.venue_id=v.id AND n.node_type='WAIT') AS wait_count,
                       (SELECT COUNT(*) FROM guidance_nodes n WHERE n.venue_id=v.id AND n.node_type='EXIT') AS exit_count,
                       (SELECT COUNT(*) FROM guidance_channels c WHERE c.venue_id=v.id) AS channel_count,
                       (SELECT COUNT(*) FROM guidance_groups g WHERE g.venue_id=v.id AND g.status='ADMITTED') AS active_group_count,
                       (SELECT COUNT(*) FROM guidance_commands c WHERE c.venue_id=v.id AND c.status='PENDING') AS pending_command_count
                FROM guidance_venues v ORDER BY v.created_at, v.id
                """,
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def venue_state(self, venue_id: str) -> Dict[str, Any]:
        """Unified consistent snapshot: positions, pending commands, occupancy,
        guaranteed count and currently dispatchable next actions."""
        conn = self.db.connect()
        try:
            conn.execute("BEGIN")
            venue = self._load_venue_row(conn, venue_id)
            nodes, channels, groups, pending, road_info = self._build_model(conn, venue_id)
            occupied, reserved = self._occupancy_maps(conn, venue_id)

            node_rows = conn.execute(
                "SELECT * FROM guidance_nodes WHERE venue_id=? ORDER BY sort_order, id",
                (venue_id,),
            ).fetchall()
            group_rows = conn.execute(
                "SELECT * FROM guidance_groups WHERE venue_id=? ORDER BY created_at, id",
                (venue_id,),
            ).fetchall()
            command_rows = conn.execute(
                "SELECT * FROM guidance_commands WHERE venue_id=? ORDER BY rowid",
                (venue_id,),
            ).fetchall()

            pending_by_group: Dict[str, str] = {}
            pending_by_channel: Dict[str, str] = {}
            for row in command_rows:
                if row["status"] == PENDING:
                    pending_by_group[row["group_id"]] = row["id"]
                    pending_by_channel[row["channel_id"]] = row["id"]

            nodes_out: List[Dict[str, Any]] = []
            for row in node_rows:
                nid = row["id"]
                occ = int(occupied.get(nid, 0))
                res = int(reserved.get(nid, 0))
                capacity = row["capacity"]
                here = [
                    {
                        "group_id": g["id"],
                        "headcount": int(g["headcount"]),
                        "status": g["status"],
                        "last_confirmed_node_id": g["last_confirmed_node_id"],
                    }
                    for g in group_rows
                    if g["last_confirmed_node_id"] == nid and g["status"] == "ADMITTED"
                ]
                delivered_here = [
                    {"group_id": g["id"], "headcount": int(g["headcount"])}
                    for g in group_rows
                    if g["exit_node_id"] == nid and g["status"] == "DELIVERED"
                ]
                nodes_out.append(
                    {
                        "id": nid,
                        "node_type": row["node_type"],
                        "capacity": capacity,
                        "label": row["label"],
                        "sort_order": row["sort_order"],
                        "occupied_headcount": occ if row["node_type"] == WAIT else 0,
                        "reserved_headcount": res if row["node_type"] == WAIT else 0,
                        "available_headcount": (
                            int(capacity) - occ - res if row["node_type"] == WAIT else None
                        ),
                        "groups_confirmed_here": here,
                        "delivered_groups": delivered_here,
                    }
                )

            channels_out: List[Dict[str, Any]] = []
            for row in (
                conn.execute(
                    "SELECT * FROM guidance_channels WHERE venue_id=? ORDER BY sort_order, id",
                    (venue_id,),
                ).fetchall()
            ):
                info = road_info.get(row["id"], {"road_linked": False})
                allowed_moves: List[Dict[str, str]] = [
                    {"from_node_id": row["from_node_id"], "to_node_id": row["to_node_id"]}
                ]
                if row["direction"] == BIDIRECTIONAL:
                    allowed_moves.append(
                        {"from_node_id": row["to_node_id"], "to_node_id": row["from_node_id"]}
                    )
                channels_out.append(
                    {
                        "id": row["id"],
                        "from_node_id": row["from_node_id"],
                        "to_node_id": row["to_node_id"],
                        "direction": row["direction"],
                        "label": row["label"],
                        "road_linked": info.get("road_linked", False),
                        "road_start_m": row["road_start_m"],
                        "road_end_m": row["road_end_m"],
                        "road_open": info.get("all_open") if info.get("road_linked") else None,
                        "meter_states": info.get("meter_states"),
                        "non_open_meters": info.get("closed_meters"),
                        "usable_now": bool(not info.get("road_linked") or info.get("all_open")),
                        "allowed_moves": allowed_moves,
                        "pending_command_id": pending_by_channel.get(row["id"]),
                    }
                )

            groups_out = [
                {
                    "id": g["id"],
                    "headcount": int(g["headcount"]),
                    "entry_node_id": g["entry_node_id"],
                    "exit_node_id": g["exit_node_id"],
                    "last_confirmed_node_id": g["last_confirmed_node_id"],
                    "status": g["status"],
                    "admitted_operation_id": g["admitted_operation_id"],
                    "created_at": g["created_at"],
                    "delivered_at": g["delivered_at"],
                    "pending_command_id": pending_by_group.get(g["id"]),
                }
                for g in group_rows
            ]
            commands_out = [self._command_dict(c) for c in command_rows]

            guarantee = evaluate_guarantee(nodes, channels, groups, pending)
            next_actions = self._compute_next_actions(
                conn, venue_id, nodes, channels, groups, pending, occupied, reserved,
                guarantee["value"],
            )

            conn.execute("COMMIT")
            return {
                "venue": dict(venue),
                "limits": {
                    "max_waiting_points": MAX_WAIT_NODES,
                    "max_exits": MAX_EXIT_NODES,
                    "max_active_groups": MAX_ACTIVE_GROUPS,
                },
                "nodes": nodes_out,
                "channels": channels_out,
                "groups": groups_out,
                "commands": commands_out,
                "pending_commands": [c for c in commands_out if c["status"] == PENDING],
                "occupancy": {
                    "by_node": {
                        nid: {"occupied_headcount": occupied.get(nid, 0),
                              "reserved_headcount": reserved.get(nid, 0)}
                        for nid in nodes
                    },
                    "active_group_count": len(groups),
                    "active_group_limit": MAX_ACTIVE_GROUPS,
                },
                "guarantee": guarantee,
                "guaranteed_deliverable": guarantee["value"],
                "next_actions": next_actions,
                "snapshot_at": utc_now(),
            }
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    @staticmethod
    def _command_dict(row: sqlite3.Row) -> Dict[str, Any]:
        return {
            "id": row["id"],
            "venue_id": row["venue_id"],
            "group_id": row["group_id"],
            "channel_id": row["channel_id"],
            "from_node_id": row["from_node_id"],
            "to_node_id": row["to_node_id"],
            "headcount": int(row["headcount"]),
            "status": row["status"],
            "operation_id": row["operation_id"],
            "created_at": row["created_at"],
            "settled_at": row["settled_at"],
            "receipt_result": row["receipt_result"],
            "receipt_confirmed_by": row["receipt_confirmed_by"],
            "receipt_note": row["receipt_note"],
            "receipt_at": row["receipt_at"],
        }

    def _compute_next_actions(
        self,
        conn: sqlite3.Connection,
        venue_id: str,
        nodes: Dict[str, RNode],
        channels: List[RChannel],
        groups: List[RGroup],
        pending: List[RPending],
        occupied: Dict[str, int],
        reserved: Dict[str, int],
        guarantee_now: int,
    ) -> List[Dict[str, Any]]:
        """Dry-run every candidate command and keep those passing all gates:

        group not already in transit, channel not reserved (both directions),
        current position matches the origin, direction allowed, road segment
        fully OPEN, destination capacity satisfied and the guarantee count
        does not decrease once the candidate is added as pending.
        """
        busy_groups = {p.group_id for p in pending}
        busy_channel_ids = {
            row["channel_id"]
            for row in conn.execute(
                "SELECT channel_id FROM guidance_commands WHERE venue_id=? AND status='PENDING'",
                (venue_id,),
            ).fetchall()
        }
        actions: List[Dict[str, Any]] = []
        for group in groups:
            if group.id in busy_groups:
                continue
            for ch in channels:
                if ch.id in busy_channel_ids or not ch.road_open:
                    continue
                moves: List[Tuple[str, str]] = [(ch.a, ch.b)]
                if not ch.one_way:
                    moves.append((ch.b, ch.a))
                for frm, to in moves:
                    if frm != group.pos:
                        continue
                    to_node = nodes[to]
                    if to_node.kind == EXIT and to != group.target:
                        continue
                    capacity_ok = True
                    if to_node.kind == WAIT:
                        used = occupied.get(to, 0) + reserved.get(to, 0)
                        capacity_ok = used + group.headcount <= int(to_node.capacity)
                    prospective = list(pending) + [
                        RPending("__candidate__", group.id, group.headcount, frm, to)
                    ]
                    after = evaluate_guarantee(nodes, channels, groups, prospective)
                    guarantee_ok = after["value"] >= guarantee_now
                    if not capacity_ok or not guarantee_ok:
                        continue
                    actions.append(
                        {
                            "action_id": f"{group.id}|{ch.id}|{frm}->{to}",
                            "group_id": group.id,
                            "channel_id": ch.id,
                            "from_node_id": frm,
                            "to_node_id": to,
                            "headcount": group.headcount,
                            "checks": {
                                "group_free": True,
                                "channel_free": True,
                                "position_confirmed": True,
                                "direction_allowed": True,
                                "road_open": True,
                                "destination_capacity": True,
                                "guarantee_non_decrease": True,
                            },
                            "guaranteed_before": guarantee_now,
                            "guaranteed_after": after["value"],
                        }
                    )
        actions.sort(key=lambda a: (a["group_id"], a["channel_id"], a["to_node_id"]))
        return actions

    # ------------------------------------------------------------- admission

    def admit_group(self, venue_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        operation_id = require_text(payload, "operation_id")
        request_hash = canonical_hash(payload)
        group_id = payload.get("id") or new_guidance_id("GRP")
        if not isinstance(group_id, str) or not group_id.strip():
            raise ApiError(400, "VALIDATION_ERROR", "group id must be a non-empty string")
        group_id = group_id.strip()
        headcount = require_positive_int(payload, "headcount")
        entry_id = require_text(payload, "entry_node_id")
        exit_id = require_text(payload, "exit_node_id")

        with self.db.transaction() as conn:
            venue = self._load_venue_row(conn, venue_id)
            if venue["status"] != "ENABLED":
                raise ApiError(
                    409, "VENUE_NOT_ENABLED", "venue layout is not enabled; register/enable it first"
                )

            replay = self._op_replay(conn, venue_id, operation_id, "ADMIT_GROUP", request_hash)
            if replay is not None:
                return replay

            entry = self._load_node(conn, venue_id, entry_id)
            exit_node = self._load_node(conn, venue_id, exit_id)
            if entry["node_type"] != WAIT:
                raise ApiError(400, "VALIDATION_ERROR", f"entry node '{entry_id}' must be a WAIT point")
            if exit_node["node_type"] != EXIT:
                raise ApiError(400, "VALIDATION_ERROR", f"exit node '{exit_id}' must be an EXIT")

            existing_group = conn.execute(
                "SELECT 1 FROM guidance_groups WHERE id=? AND venue_id=?",
                (group_id, venue_id),
            ).fetchone()
            if existing_group is not None:
                raise ApiError(
                    409, "GROUP_EXISTS",
                    f"group '{group_id}' is already registered in venue '{venue_id}'",
                )

            active_count = conn.execute(
                "SELECT COUNT(*) AS c FROM guidance_groups WHERE venue_id=? AND status='ADMITTED'",
                (venue_id,),
            ).fetchone()["c"]
            if int(active_count) >= MAX_ACTIVE_GROUPS:
                raise ApiError(
                    409,
                    "VENUE_GROUP_LIMIT",
                    f"venue already has {MAX_ACTIVE_GROUPS} admitted groups not at an exit",
                    {"active_group_count": int(active_count), "max": MAX_ACTIVE_GROUPS},
                )

            occupied, reserved = self._occupancy_maps(conn, venue_id)
            entry_used = int(occupied.get(entry_id, 0)) + int(reserved.get(entry_id, 0))
            if entry_used + headcount > int(entry["capacity"]):
                raise ApiError(
                    409,
                    "WAITPOINT_CAPACITY_EXCEEDED",
                    "entry waiting point has insufficient capacity for the group",
                    {
                        "node_id": entry_id,
                        "capacity": int(entry["capacity"]),
                        "occupied_headcount": int(occupied.get(entry_id, 0)),
                        "reserved_headcount": int(reserved.get(entry_id, 0)),
                        "required_headcount": headcount,
                    },
                )

            ts = utc_now()
            conn.execute(
                """
                INSERT INTO guidance_groups
                    (id, venue_id, headcount, entry_node_id, exit_node_id,
                     last_confirmed_node_id, status, admitted_operation_id,
                     created_at, delivered_at)
                VALUES (?, ?, ?, ?, ?, ?, 'ADMITTED', ?, ?, NULL)
                """,
                (group_id, venue_id, headcount, entry_id, exit_id, entry_id, operation_id, ts),
            )

            nodes, channels, groups, pending, _road = self._build_model(conn, venue_id)
            guarantee = evaluate_guarantee(nodes, channels, groups, pending)
            active_after = len(groups)
            if guarantee["value"] < active_after:
                # Roll back the admission: the venue cannot guarantee every
                # admitted group a route to its designated exit right now.
                raise ApiError(
                    409,
                    "ADMISSION_NOT_GUARANTEED",
                    "admission would leave some admitted group without a guaranteed route "
                    "to its designated exit under every pending-command outcome",
                    {
                        "guaranteed_deliverable": guarantee["value"],
                        "active_groups": active_after,
                        "scenarios": guarantee["scenarios"],
                        "reason": "road closure or capacity layout currently strands groups; "
                                  "pause admission until routing is restored",
                    },
                )

            group_row = conn.execute(
                "SELECT * FROM guidance_groups WHERE id=? AND venue_id=?",
                (group_id, venue_id),
            ).fetchone()
            response_data = {
                "group": dict(group_row),
                "guaranteed_deliverable": guarantee["value"],
                "guarantee": guarantee,
            }
            self._store_op(conn, venue_id, operation_id, "ADMIT_GROUP", request_hash, response_data)
            return response_data

    # ------------------------------------------------------------- dispatch

    def dispatch_command(self, venue_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        operation_id = require_text(payload, "operation_id")
        request_hash = canonical_hash(payload)
        group_id = require_text(payload, "group_id")
        channel_id = require_text(payload, "channel_id")
        from_id = require_text(payload, "from_node_id")
        to_id_payload = payload.get("to_node_id")

        with self.db.transaction() as conn:
            venue = self._load_venue_row(conn, venue_id)
            if venue["status"] != "ENABLED":
                raise ApiError(409, "VENUE_NOT_ENABLED", "venue layout is not enabled")

            replay = self._op_replay(conn, venue_id, operation_id, "DISPATCH_COMMAND", request_hash)
            if replay is not None:
                return replay

            group = conn.execute(
                "SELECT * FROM guidance_groups WHERE id=? AND venue_id=?",
                (group_id, venue_id),
            ).fetchone()
            if group is None:
                raise ApiError(404, "GROUP_NOT_FOUND", f"group '{group_id}' not in venue '{venue_id}'")
            if group["status"] != "ADMITTED":
                raise ApiError(
                    409,
                    "GROUP_ALREADY_DELIVERED",
                    f"group '{group_id}' has already reached its designated exit",
                )

            channel = conn.execute(
                "SELECT * FROM guidance_channels WHERE id=? AND venue_id=?",
                (channel_id, venue_id),
            ).fetchone()
            if channel is None:
                raise ApiError(404, "CHANNEL_NOT_FOUND", f"channel '{channel_id}' not in venue '{venue_id}'")

            # Resolve the directed move.
            endpoints = {channel["from_node_id"], channel["to_node_id"]}
            if from_id not in endpoints:
                raise ApiError(
                    400,
                    "CHANNEL_ENDPOINT_MISMATCH",
                    f"from_node_id '{from_id}' is not an endpoint of channel '{channel_id}'",
                    {"channel_endpoints": [channel["from_node_id"], channel["to_node_id"]]},
                )
            if channel["direction"] == ONE_WAY and from_id != channel["from_node_id"]:
                raise ApiError(
                    409,
                    "CHANNEL_DIRECTION_NOT_ALLOWED",
                    f"channel '{channel_id}' is ONE_WAY {channel['from_node_id']}->{channel['to_node_id']}",
                )
            to_id = channel["to_node_id"] if from_id == channel["from_node_id"] else channel["from_node_id"]
            if to_id_payload is not None and str(to_id_payload) != to_id:
                raise ApiError(
                    400,
                    "CHANNEL_ENDPOINT_MISMATCH",
                    f"to_node_id '{to_id_payload}' does not match the resolved direction '{to_id}'",
                )

            if group["last_confirmed_node_id"] != from_id:
                raise ApiError(
                    409,
                    "GROUP_POSITION_MISMATCH",
                    "command origin must equal the group's last confirmed position; "
                    "actual position is governed by receipts",
                    {
                        "group_id": group_id,
                        "last_confirmed_node_id": group["last_confirmed_node_id"],
                        "requested_from_node_id": from_id,
                    },
                )

            to_node = self._load_node(conn, venue_id, to_id)
            if to_node["node_type"] == EXIT and to_id != group["exit_node_id"]:
                raise ApiError(
                    409,
                    "EXIT_NOT_DESIGNATED",
                    f"group '{group_id}' is registered for exit '{group['exit_node_id']}', "
                    f"not '{to_id}'",
                )

            # Road gate: a road-backed channel is dispatchable only when the
            # whole referenced meter segment is currently OPEN.  This read is
            # in the same BEGIN IMMEDIATE transaction as the insert, so a road
            # CLOSE cannot linearize between the check and the command.
            road_info: Optional[Dict[str, Any]] = None
            if channel["road_start_m"] is not None:
                road_info = self._road_segment_state(
                    conn, int(channel["road_start_m"]), int(channel["road_end_m"])
                )
                if not road_info["all_open"]:
                    raise ApiError(
                        409,
                        "ROAD_SEGMENT_NOT_OPEN",
                        "channel is backed by a road meter segment that is not entirely OPEN",
                        {
                            "channel_id": channel_id,
                            "road_start_m": channel["road_start_m"],
                            "road_end_m": channel["road_end_m"],
                            "meter_states": road_info["meter_states"],
                            "non_open_meters": road_info["closed_meters"],
                        },
                    )

            # Resource exclusivity: one live command per group and per channel
            # (the channel is reserved including its reverse direction).  Group
            # and channel ids are scoped within a venue.
            group_busy = conn.execute(
                "SELECT id FROM guidance_commands "
                "WHERE venue_id=? AND group_id=? AND status='PENDING' LIMIT 1",
                (venue_id, group_id),
            ).fetchone()
            if group_busy is not None:
                raise ApiError(
                    409,
                    "GROUP_ALREADY_IN_TRANSIT",
                    f"group '{group_id}' already has pending command '{group_busy['id']}'",
                    {"pending_command_id": group_busy["id"]},
                )
            channel_busy = conn.execute(
                "SELECT id FROM guidance_commands "
                "WHERE venue_id=? AND channel_id=? AND status='PENDING' LIMIT 1",
                (venue_id, channel_id),
            ).fetchone()
            if channel_busy is not None:
                raise ApiError(
                    409,
                    "CHANNEL_BUSY",
                    f"channel '{channel_id}' (including its reverse direction) is reserved by "
                    f"pending command '{channel_busy['id']}'",
                    {"pending_command_id": channel_busy["id"]},
                )

            # Destination waiting capacity (origin quota is already held by the
            # group's confirmed occupancy and stays held until settlement).
            occupied, reserved = self._occupancy_maps(conn, venue_id)
            headcount = int(group["headcount"])
            if to_node["node_type"] == WAIT:
                dest_used = int(occupied.get(to_id, 0)) + int(reserved.get(to_id, 0))
                if dest_used + headcount > int(to_node["capacity"]):
                    raise ApiError(
                        409,
                        "WAITPOINT_CAPACITY_EXCEEDED",
                        "destination waiting point lacks capacity for the group",
                        {
                            "node_id": to_id,
                            "capacity": int(to_node["capacity"]),
                            "occupied_headcount": int(occupied.get(to_id, 0)),
                            "reserved_headcount": int(reserved.get(to_id, 0)),
                            "required_headcount": headcount,
                        },
                    )

            # Guarantee gate: adding this command as pending must not lower the
            # number of groups that can be guaranteed delivered.
            nodes, channels_model, groups_model, pending_model, _road = self._build_model(conn, venue_id)
            guarantee_before = evaluate_guarantee(nodes, channels_model, groups_model, pending_model)
            prospective = list(pending_model) + [
                RPending(
                    id="__prospective__",
                    group_id=group_id,
                    headcount=headcount,
                    frm=from_id,
                    to=to_id,
                )
            ]
            guarantee_after = evaluate_guarantee(nodes, channels_model, groups_model, prospective)
            if guarantee_after["value"] < guarantee_before["value"]:
                raise ApiError(
                    409,
                    "GUARANTEE_WOULD_DROP",
                    "dispatching this command would reduce the number of groups that can be "
                    "guaranteed to reach their designated exits; choose the safe ordering",
                    {
                        "guaranteed_before": guarantee_before["value"],
                        "guaranteed_after": guarantee_after["value"],
                        "guarantee_before_scenarios": guarantee_before["scenarios"],
                        "guarantee_after_scenarios": guarantee_after["scenarios"],
                        "blocking_command": {
                            "group_id": group_id,
                            "channel_id": channel_id,
                            "from_node_id": from_id,
                            "to_node_id": to_id,
                        },
                        "next_actions_hint": self._compute_next_actions(
                            conn, venue_id, nodes, channels_model, groups_model,
                            pending_model, occupied, reserved, guarantee_before["value"],
                        )[:10],
                    },
                )

            command_id = payload.get("id") or new_guidance_id("CMD")
            if not isinstance(command_id, str) or not command_id.strip():
                raise ApiError(400, "VALIDATION_ERROR", "command id must be a non-empty string")
            command_id = command_id.strip()
            ts = utc_now()
            try:
                conn.execute(
                    """
                    INSERT INTO guidance_commands
                        (id, venue_id, group_id, channel_id, from_node_id, to_node_id,
                         headcount, status, operation_id, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?)
                    """,
                    (command_id, venue_id, group_id, channel_id, from_id, to_id,
                     headcount, operation_id, ts),
                )
            except sqlite3.IntegrityError as exc:
                raise ApiError(
                    409,
                    "COMMAND_RESOURCE_CONFLICT",
                    "command conflicts with an existing pending command or id",
                ) from exc

            command_row = conn.execute(
                "SELECT * FROM guidance_commands WHERE id=?", (command_id,)
            ).fetchone()
            response_data = {
                "command": self._command_dict(command_row),
                "group": dict(group),
                "guaranteed_deliverable": guarantee_after["value"],
                "guarantee_before": guarantee_before["value"],
                "guarantee_after": guarantee_after,
            }
            self._store_op(
                conn, venue_id, operation_id, "DISPATCH_COMMAND", request_hash, response_data
            )
            return response_data

    # ------------------------------------------------------------- receipts

    def apply_receipt(self, command_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        result = normalize_receipt_result(payload.get("result"))
        confirmed_by = payload.get("confirmed_by") or "guide"
        if not isinstance(confirmed_by, str) or not confirmed_by.strip():
            confirmed_by = "guide"
        note = payload.get("note") if isinstance(payload.get("note"), str) else None
        ts = utc_now()

        with self.db.transaction() as conn:
            command = conn.execute(
                "SELECT * FROM guidance_commands WHERE id=?", (command_id,)
            ).fetchone()
            if command is None:
                raise ApiError(404, "COMMAND_NOT_FOUND", f"command '{command_id}' does not exist")

            if command["status"] != PENDING:
                if command["receipt_result"] == result:
                    group = conn.execute(
                        "SELECT * FROM guidance_groups WHERE id=? AND venue_id=?",
                        (command["group_id"], command["venue_id"]),
                    ).fetchone()
                    return {
                        "command": self._command_dict(command),
                        "group": dict(group),
                        "replayed": True,
                        "message": "identical receipt already applied; the result is returned once",
                    }
                raise ApiError(
                    409,
                    "RECEIPT_CONFLICT",
                    f"command '{command_id}' was already settled as {command['receipt_result']}; "
                    "a different receipt result cannot override it",
                    {
                        "command_id": command_id,
                        "existing_result": command["receipt_result"],
                        "requested_result": result,
                    },
                )

            if result == ARRIVED:
                conn.execute(
                    """
                    UPDATE guidance_commands
                    SET status='ARRIVED', settled_at=?, receipt_result='ARRIVED',
                        receipt_confirmed_by=?, receipt_note=?, receipt_at=?
                    WHERE id=?
                    """,
                    (ts, confirmed_by, note, ts, command_id),
                )
                to_node = self._load_node(conn, command["venue_id"], command["to_node_id"])
                if to_node["node_type"] == EXIT:
                    conn.execute(
                        """
                        UPDATE guidance_groups
                        SET last_confirmed_node_id=?, status='DELIVERED', delivered_at=?
                        WHERE id=? AND venue_id=?
                        """,
                        (command["to_node_id"], ts, command["group_id"], command["venue_id"]),
                    )
                else:
                    conn.execute(
                        "UPDATE guidance_groups SET last_confirmed_node_id=? "
                        "WHERE id=? AND venue_id=?",
                        (command["to_node_id"], command["group_id"], command["venue_id"]),
                    )
            else:  # RETURNED
                conn.execute(
                    """
                    UPDATE guidance_commands
                    SET status='RETURNED', settled_at=?, receipt_result='RETURNED',
                        receipt_confirmed_by=?, receipt_note=?, receipt_at=?
                    WHERE id=?
                    """,
                    (ts, confirmed_by, note, ts, command_id),
                )
                conn.execute(
                    "UPDATE guidance_groups SET last_confirmed_node_id=? WHERE id=? AND venue_id=?",
                    (command["from_node_id"], command["group_id"], command["venue_id"]),
                )

            updated_command = conn.execute(
                "SELECT * FROM guidance_commands WHERE id=?", (command_id,)
            ).fetchone()
            updated_group = conn.execute(
                "SELECT * FROM guidance_groups WHERE id=? AND venue_id=?",
                (command["group_id"], command["venue_id"]),
            ).fetchone()
            return {
                "command": self._command_dict(updated_command),
                "group": dict(updated_group),
                "replayed": False,
            }
