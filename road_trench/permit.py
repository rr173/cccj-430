"""Closure permit (封道许可) service for staggered temporary road occupation.

This subsystem lets several teams sharing one construction zone reserve
half-open road meter segments for whole shifts while guaranteeing that no
street-facing entrance is ever fully cut off from every external exit.

Domain rules (see PERMITS.md for the full HTTP contract):

* The single construction zone is registered once with a bidirectional
  walking graph of STREET entrances, EXIT nodes and connections.  A connection
  is either an independent walkway or backed by a non-empty road meter
  segment that is passable only while the whole segment is OPEN under the
  existing road rules.  The layout freezes when the first permit is granted.
* Teams submit applications with a unique id, a half-open meter segment, a
  consecutive shift duration and an allowed start-shift window.
* The authority grants a batch at once.  Scheduling counts the reserved
  shifts of every live (SCHEDULED/ACTIVE, i.e. not finished or cancelled)
  permit; existing permits keep their fixed shifts; one team cannot hold two
  occupations on one shift.  Applications are processed in id order and the
  feasible start-shift tuple that is lexicographically smallest is chosen.
  The whole batch is granted atomically, or nothing is granted.
* New permits must fit inside the 24 shifts starting at the current site
  shift, and live permits intersecting that horizon plus the new batch may
  number at most 12.  An application is granted at most once.
* A permit not yet started may be cancelled; the record is kept and its
  reserved shifts are released.
* A team starts only within its permit window (current shift >= scheduled
  start).  Start re-checks same-team occupation and street access against the
  live road state and every still-active occupation; failure leaves the
  permit SCHEDULED so it can be retried later.
* Actual occupation runs from a successful start until completion is
  confirmed, continuing past the scheduled window and across restarts.
  Overlapping closures leave the road judgement only after the last one
  completes.
* The existing meter query and the guidance subsystem observe active permit
  closures as a closed meter; already-issued guidance commands still accept
  receipts under the old rules and emergency road shutdowns are never blocked
  by the scheduling/access conditions.

All state lives in the same SQLite file and every mutation runs inside a
``BEGIN IMMEDIATE`` transaction, so concurrent grants, starts and road-state
changes take effect in one linear order.  Mutations use caller operation ids:
the same id with the same body replays the stored result, a changed body is a
409 conflict.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple
from uuid import uuid4

from .errors import ApiError
from .permit_solver import (
    EXIT,
    STREET,
    PApplication,
    PEdge,
    PNode,
    ScheduleSearchLimit,
    every_street_node_reaches_exit,
    find_lexicographically_minimal_schedule,
)

HORIZON_SHIFTS = 24
MAX_LIVE_PERMITS_IN_HORIZON = 12

# Permit lifecycle statuses.
SCHEDULED = "SCHEDULED"
ACTIVE = "ACTIVE"
COMPLETED = "COMPLETED"
CANCELLED = "CANCELLED"

# Application statuses.
APP_SUBMITTED = "SUBMITTED"
APP_ISSUED = "ISSUED"

# Operation kinds persisted in permit_operations.
OP_REGISTER_ZONE = "REGISTER_ZONE"
OP_GRANT_BATCH = "GRANT_BATCH"
OP_CANCEL_PERMIT = "CANCEL_PERMIT"
OP_START_PERMIT = "START_PERMIT"
OP_COMPLETE_PERMIT = "COMPLETE_PERMIT"
OP_ADVANCE_SHIFT = "ADVANCE_SHIFT"

# Effective meter state surfaced by the road query while an active permit
# physically occupies the meter.
STATE_PERMIT_OCCUPATION = "CLOSED_PERMIT_OCCUPATION"


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def new_permit_id() -> str:
    return f"PERMIT_{uuid4().hex[:16]}"


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def require_int(payload: Mapping[str, Any], name: str) -> int:
    if name not in payload or payload[name] is None:
        raise ApiError(400, "VALIDATION_ERROR", f"missing integer field '{name}'")
    value = payload[name]
    if not _is_int(value):
        raise ApiError(400, "VALIDATION_ERROR", f"field '{name}' must be an integer")
    return int(value)


def optional_int(payload: Mapping[str, Any], name: str) -> Optional[int]:
    if name not in payload or payload[name] is None:
        return None
    value = payload[name]
    if not _is_int(value):
        raise ApiError(400, "VALIDATION_ERROR", f"field '{name}' must be an integer")
    return int(value)


def require_text(payload: Mapping[str, Any], name: str) -> str:
    value = payload.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ApiError(400, "VALIDATION_ERROR", f"missing non-empty string field '{name}'")
    return value.strip()


def canonical_hash(payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class PermitService:
    def __init__(self, db: Any, road_service: Any):
        self.db = db
        self.road = road_service

    # ------------------------------------------------------------ utilities

    def _op_replay(
        self,
        conn: sqlite3.Connection,
        operation_id: str,
        kind: str,
        request_hash: str,
    ) -> Optional[Dict[str, Any]]:
        row = conn.execute(
            "SELECT kind, request_hash, response_body FROM permit_operations WHERE operation_id = ?",
            (operation_id,),
        ).fetchone()
        if row is None:
            return None
        if row["kind"] != kind or row["request_hash"] != request_hash:
            raise ApiError(
                409,
                "PERMIT_OPERATION_CONFLICT",
                "operation_id was already used with a different request body or kind",
                {"operation_id": operation_id, "kind": kind},
            )
        data = json.loads(row["response_body"])
        data["replayed"] = True
        return data

    def _store_op(
        self,
        conn: sqlite3.Connection,
        operation_id: str,
        kind: str,
        request_hash: str,
        response_data: Dict[str, Any],
    ) -> None:
        # Persist a serializable copy; mark the live response object too so the
        # caller of the first execution also observes ``replayed = False``.
        stored = dict(response_data)
        stored["replayed"] = False
        response_data["replayed"] = False
        conn.execute(
            """
            INSERT INTO permit_operations
                (operation_id, kind, request_hash, response_body, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                operation_id,
                kind,
                request_hash,
                json.dumps(stored, ensure_ascii=False),
                utc_now(),
            ),
        )

    def _ensure_site_state(self, conn: sqlite3.Connection) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM permit_site_state WHERE id = 1").fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO permit_site_state (id, current_shift, updated_at) VALUES (1, 0, ?)",
                (utc_now(),),
            )
            row = conn.execute("SELECT * FROM permit_site_state WHERE id = 1").fetchone()
        return row

    def current_shift(self, conn: sqlite3.Connection) -> int:
        return int(self._ensure_site_state(conn)["current_shift"])

    def _load_zone(self, conn: sqlite3.Connection) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM permit_zones LIMIT 1").fetchone()
        if row is None:
            raise ApiError(
                404,
                "PERMIT_ZONE_NOT_FOUND",
                "no construction zone has been registered yet",
            )
        return row

    def _load_graph(
        self, conn: sqlite3.Connection
    ) -> Tuple[sqlite3.Row, Dict[str, PNode], List[PEdge], List[sqlite3.Row], List[sqlite3.Row]]:
        zone = self._load_zone(conn)
        node_rows = conn.execute(
            "SELECT * FROM permit_nodes ORDER BY sort_order, id"
        ).fetchall()
        edge_rows = conn.execute(
            "SELECT * FROM permit_edges ORDER BY sort_order, id"
        ).fetchall()
        nodes = {
            row["id"]: PNode(id=row["id"], kind=row["node_type"]) for row in node_rows
        }
        edges = [
            PEdge(
                id=row["id"],
                a=row["from_node_id"],
                b=row["to_node_id"],
                road_start_m=row["road_start_m"],
                road_end_m=row["road_end_m"],
            )
            for row in edge_rows
        ]
        return zone, nodes, edges, node_rows, edge_rows

    # -------------------------------------------------------- zone registration

    def register_zone(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        zone_id = payload.get("id") or f"ZONE_{uuid4().hex[:12]}"
        if not isinstance(zone_id, str) or not zone_id.strip():
            raise ApiError(400, "VALIDATION_ERROR", "zone id must be a non-empty string")
        zone_id = zone_id.strip()
        name = require_text(payload, "name") if payload.get("name") else zone_id

        street_payload = (
            payload.get("entrances")
            or payload.get("street_nodes")
            or payload.get("streets")
            or []
        )
        exit_payload = (
            payload.get("exits") or payload.get("exit_nodes") or []
        )
        edge_payload = payload.get("edges") or payload.get("connections") or []
        if not isinstance(street_payload, list) or not isinstance(exit_payload, list):
            raise ApiError(400, "VALIDATION_ERROR", "entrances and exits must be lists")
        if not isinstance(edge_payload, list):
            raise ApiError(400, "VALIDATION_ERROR", "edges must be a list")
        if not street_payload:
            raise ApiError(400, "VALIDATION_ERROR", "at least one street entrance is required")
        if not exit_payload:
            raise ApiError(400, "VALIDATION_ERROR", "at least one external exit is required")
        if not edge_payload:
            raise ApiError(400, "VALIDATION_ERROR", "at least one walking connection is required")

        nodes: Dict[str, PNode] = {}
        node_dto: List[Dict[str, Any]] = []
        for index, item in enumerate(street_payload):
            self._collect_node(item, STREET, index, nodes, node_dto)
        for index, item in enumerate(exit_payload):
            self._collect_node(item, EXIT, 10_000 + index, nodes, node_dto)

        edges: List[PEdge] = []
        edge_dto: List[Dict[str, Any]] = []
        seen_edge_ids: Set[str] = set()
        for index, item in enumerate(edge_payload):
            if not isinstance(item, Mapping):
                raise ApiError(400, "VALIDATION_ERROR", "each edge must be an object")
            edge_id = require_text(item, "id")
            if edge_id in seen_edge_ids:
                raise ApiError(400, "VALIDATION_ERROR", f"duplicate edge id '{edge_id}'")
            seen_edge_ids.add(edge_id)
            a = require_text(item, "from_node_id")
            b = require_text(item, "to_node_id")
            if a == b:
                raise ApiError(400, "VALIDATION_ERROR", f"edge '{edge_id}' cannot be a self loop")
            if a not in nodes or b not in nodes:
                raise ApiError(
                    400,
                    "VALIDATION_ERROR",
                    f"edge '{edge_id}' references unregistered node(s)",
                    {"from_node_id": a, "to_node_id": b},
                )
            road_start = optional_int(item, "road_start_m")
            road_end = optional_int(item, "road_end_m")
            if (road_start is None) != (road_end is None):
                raise ApiError(
                    400,
                    "VALIDATION_ERROR",
                    f"edge '{edge_id}' road segment needs both road_start_m and road_end_m",
                )
            if road_start is not None:
                if road_start < 0 or road_end <= road_start:
                    raise ApiError(
                        400,
                        "VALIDATION_ERROR",
                        f"edge '{edge_id}' road segment must be a non-empty half-open interval",
                    )
            edges.append(PEdge(edge_id, a, b, road_start, road_end))
            dto = {
                "id": edge_id,
                "from_node_id": a,
                "to_node_id": b,
                "road_start_m": road_start,
                "road_end_m": road_end,
                "label": item.get("label"),
                "sort_order": index,
            }
            edge_dto.append(dto)

        # Static topology check: with no closure every street entrance must
        # already have a route to some exit (the graph is not hopeless).
        if not every_street_node_reaches_exit(nodes, edges, set()):
            raise ApiError(
                400,
                "PERMIT_GRAPH_DISCONNECTED",
                "at least one street entrance cannot reach any exit even with no closure",
            )

        operation_id = payload.get("operation_id")
        request_hash = canonical_hash(payload)
        ts = utc_now()
        with self.db.transaction() as conn:
            if operation_id is not None:
                replay = self._op_replay(conn, str(operation_id), OP_REGISTER_ZONE, request_hash)
                if replay is not None:
                    return replay
            existing = conn.execute("SELECT id FROM permit_zones LIMIT 1").fetchone()
            if existing is not None:
                raise ApiError(
                    409,
                    "PERMIT_ZONE_ALREADY_REGISTERED",
                    "this backend supports a single construction zone and it is already registered",
                )
            conn.execute(
                "INSERT INTO permit_zones (id, name, status, created_at) VALUES (?, ?, 'DRAFT', ?)",
                (zone_id, name, ts),
            )
            for dto in node_dto:
                conn.execute(
                    """
                    INSERT INTO permit_nodes
                        (zone_id, id, node_type, label, sort_order, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (zone_id, dto["id"], dto["node_type"], dto.get("label"), dto["sort_order"], ts),
                )
            for dto in edge_dto:
                conn.execute(
                    """
                    INSERT INTO permit_edges
                        (zone_id, id, from_node_id, to_node_id, road_start_m, road_end_m,
                         label, sort_order, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        zone_id, dto["id"], dto["from_node_id"], dto["to_node_id"],
                        dto["road_start_m"], dto["road_end_m"], dto.get("label"),
                        dto["sort_order"], ts,
                    ),
                )
            self._ensure_site_state(conn)
            data = self.zone_snapshot(conn)
            if operation_id is not None:
                self._store_op(conn, str(operation_id), OP_REGISTER_ZONE, request_hash, data)
            return data

    @staticmethod
    def _collect_node(
        item: Any,
        kind: str,
        sort_order: int,
        nodes: Dict[str, PNode],
        dto: List[Dict[str, Any]],
    ) -> None:
        if not isinstance(item, Mapping):
            raise ApiError(400, "VALIDATION_ERROR", "each node must be an object")
        node_id = require_text(item, "id")
        if node_id in nodes:
            raise ApiError(400, "VALIDATION_ERROR", f"duplicate node id '{node_id}'")
        nodes[node_id] = PNode(node_id, kind)
        dto.append(
            {
                "id": node_id,
                "node_type": kind,
                "label": item.get("label"),
                "sort_order": sort_order,
            }
        )

    # ------------------------------------------------------------- site shift

    def advance_shift(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        target = require_int(payload, "current_shift")
        if target < 0:
            raise ApiError(400, "VALIDATION_ERROR", "current_shift must be >= 0")
        operation_id = payload.get("operation_id")
        request_hash = canonical_hash(payload)
        with self.db.transaction() as conn:
            current_row = self._ensure_site_state(conn)
            current = int(current_row["current_shift"])
            if target == current:
                # Idempotent no-op: moving to the already-current shift.
                return self.site_snapshot(conn, replayed=False)
            if target < current:
                raise ApiError(
                    409,
                    "SHIFT_CANNOT_MOVE_BACK",
                    "the registered site shift can only move forward",
                    {"current_shift": current, "requested_shift": target},
                )
            if operation_id is not None:
                replay = self._op_replay(conn, str(operation_id), OP_ADVANCE_SHIFT, request_hash)
                if replay is not None:
                    return replay
            conn.execute(
                "UPDATE permit_site_state SET current_shift = ?, updated_at = ? WHERE id = 1",
                (target, utc_now()),
            )
            data = self.site_snapshot(conn, replayed=False)
            if operation_id is not None:
                self._store_op(conn, str(operation_id), OP_ADVANCE_SHIFT, request_hash, data)
            return data

    # ------------------------------------------------------------ applications

    def submit_application(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        app_id = require_text(payload, "id")
        contractor_id = require_text(payload, "contractor_id")
        start_m = require_int(payload, "start_m")
        end_m = require_int(payload, "end_m")
        if start_m < 0 or end_m <= start_m:
            raise ApiError(
                400,
                "VALIDATION_ERROR",
                "application segment must be a non-empty half-open interval [start_m, end_m)",
            )
        duration = require_int(payload, "duration_shifts")
        if duration <= 0:
            raise ApiError(400, "VALIDATION_ERROR", "duration_shifts must be positive")
        window_start = require_int(payload, "window_start_shift")
        window_end = require_int(payload, "window_end_shift")
        if window_start < 0 or window_end < window_start:
            raise ApiError(
                400,
                "VALIDATION_ERROR",
                "window shifts must satisfy 0 <= window_start_shift <= window_end_shift",
            )
        if duration > (window_end - window_start + 1):
            raise ApiError(
                400,
                "VALIDATION_ERROR",
                "the occupation duration cannot fit inside the allowed window",
            )
        note = payload.get("note")
        ts = utc_now()
        with self.db.transaction() as conn:
            # The zone must exist (its graph freezes only at first grant, but
            # applications are meaningless before the layout is registered).
            self._load_zone(conn)
            existing = conn.execute(
                "SELECT id FROM permit_applications WHERE id = ?", (app_id,)
            ).fetchone()
            if existing is not None:
                raise ApiError(
                    409,
                    "APPLICATION_ID_CONFLICT",
                    f"application '{app_id}' already exists",
                )
            conn.execute(
                """
                INSERT INTO permit_applications
                    (id, contractor_id, start_m, end_m, duration_shifts,
                     window_start_shift, window_end_shift, status, note, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'SUBMITTED', ?, ?)
                """,
                (
                    app_id, contractor_id, start_m, end_m, duration,
                    window_start, window_end, note, ts,
                ),
            )
            row = conn.execute(
                "SELECT * FROM permit_applications WHERE id = ?", (app_id,)
            ).fetchone()
            return self._application_dto(conn, row)

    def _application_dto(self, conn: sqlite3.Connection, row: sqlite3.Row) -> Dict[str, Any]:
        data = dict(row)
        permit = conn.execute(
            "SELECT id FROM permits WHERE application_id = ?", (row["id"],)
        ).fetchone()
        data["permit_id"] = permit["id"] if permit is not None else None
        return data

    # ------------------------------------------------------------------ grants

    def _load_live_reservations(
        self, conn: sqlite3.Connection
    ) -> Dict[int, List[Dict[str, Any]]]:
        """Reserved occupations per shift from SCHEDULED/ACTIVE permits."""
        reservations: Dict[int, List[Dict[str, Any]]] = {}
        rows = conn.execute(
            """
            SELECT s.shift AS shift, s.permit_id AS permit_id, s.contractor_id AS contractor_id,
                   s.start_m AS start_m, s.end_m AS end_m
            FROM permit_scheduled_shifts s
            JOIN permits p ON p.id = s.permit_id
            WHERE p.status IN ('SCHEDULED', 'ACTIVE')
            ORDER BY s.shift, s.permit_id
            """
        ).fetchall()
        for row in rows:
            reservations.setdefault(int(row["shift"]), []).append(dict(row))
        return reservations

    def _road_open_predicate(
        self, conn: sqlite3.Connection, edges: Sequence[PEdge]
    ) -> Dict[str, bool]:
        """Current road-rules openness of every road-backed edge (grant base map)."""
        result: Dict[str, bool] = {}
        for edge in edges:
            if not edge.road_linked:
                result[edge.id] = True
                continue
            assert edge.road_start_m is not None and edge.road_end_m is not None
            open_over_segment = all(
                self.road.road_rule_access_state(conn, meter) == "OPEN"
                for meter in range(edge.road_start_m, edge.road_end_m)
            )
            result[edge.id] = open_over_segment
        return result

    def grant_batch(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        raw_ids = payload.get("application_ids")
        operation_id = payload.get("operation_id")
        if not isinstance(raw_ids, list) or not raw_ids:
            raise ApiError(
                400, "VALIDATION_ERROR", "application_ids must be a non-empty list"
            )
        if not all(isinstance(value, str) and value.strip() for value in raw_ids):
            raise ApiError(400, "VALIDATION_ERROR", "application ids must be non-empty strings")
        request_hash = canonical_hash(payload)

        with self.db.transaction() as conn:
            if operation_id is not None:
                replay = self._op_replay(conn, str(operation_id), OP_GRANT_BATCH, request_hash)
                if replay is not None:
                    return replay

            zone, nodes, edges, _, _ = self._load_graph(conn)
            current = self.current_shift(conn)
            horizon_end = current + HORIZON_SHIFTS

            # Application conflicts: unknown, already issued or duplicated in
            # this batch reject the whole batch and grant nothing.
            app_ids = list(raw_ids)
            if len(set(app_ids)) != len(app_ids):
                raise ApiError(
                    409,
                    "PERMIT_BATCH_CONFLICT",
                    "an application id appears more than once in the batch",
                    {"application_ids": app_ids},
                )
            app_rows: List[sqlite3.Row] = []
            for app_id in app_ids:
                row = conn.execute(
                    "SELECT * FROM permit_applications WHERE id = ?", (app_id,)
                ).fetchone()
                if row is None:
                    raise ApiError(
                        409,
                        "PERMIT_BATCH_CONFLICT",
                        f"application '{app_id}' does not exist",
                        {"application_id": app_id},
                    )
                if row["status"] != APP_SUBMITTED:
                    raise ApiError(
                        409,
                        "APPLICATION_ALREADY_ISSUED",
                        f"application '{app_id}' has already been granted once",
                        {"application_id": app_id, "status": row["status"]},
                    )
                app_rows.append(row)

            # The 12-item cap: live permits intersecting the horizon plus this
            # batch may total at most 12.
            intersecting_permits = conn.execute(
                """
                SELECT COUNT(DISTINCT p.id) AS c
                FROM permits p
                WHERE p.status IN ('SCHEDULED', 'ACTIVE')
                  AND p.scheduled_start_shift < ?
                  AND p.scheduled_start_shift + p.duration_shifts > ?
                """,
                (horizon_end, current),
            ).fetchone()["c"]
            if int(intersecting_permits) + len(app_rows) > MAX_LIVE_PERMITS_IN_HORIZON:
                raise ApiError(
                    409,
                    "PERMIT_GRANT_LIMIT_EXCEEDED",
                    "live permits intersecting the 24-shift horizon plus this batch would exceed 12",
                    {
                        "live_intersecting_permits": int(intersecting_permits),
                        "batch_size": len(app_rows),
                        "limit": MAX_LIVE_PERMITS_IN_HORIZON,
                    },
                )

            # Ordered by application id; this order defines the lexicographic
            # sequence of start shifts.
            app_rows.sort(key=lambda row: row["id"])
            applications = [
                PApplication(
                    id=row["id"],
                    contractor_id=row["contractor_id"],
                    start_m=int(row["start_m"]),
                    end_m=int(row["end_m"]),
                    duration_shifts=int(row["duration_shifts"]),
                    window_start_shift=int(row["window_start_shift"]),
                    window_end_shift=int(row["window_end_shift"]),
                )
                for row in app_rows
            ]

            reservations = self._load_live_reservations(conn)
            road_open_map = self._road_open_predicate(conn, edges)

            def shift_feasible(closed_meters: Set[int]) -> bool:
                return every_street_node_reaches_exit(
                    nodes,
                    edges,
                    closed_meters,
                    road_open=lambda edge: road_open_map[edge.id],
                )

            try:
                assignment = find_lexicographically_minimal_schedule(
                    applications,
                    reservations,
                    shift_feasible,
                    horizon_end_shift=horizon_end,
                )
            except ScheduleSearchLimit as exc:
                raise ApiError(
                    409,
                    "PERMIT_BATCH_INFEASIBLE",
                    f"the scheduling search could not settle the batch in bounded time: {exc}",
                ) from exc
            if assignment is None:
                infeasible_ids = [app.id for app in applications]
                raise ApiError(
                    409,
                    "PERMIT_BATCH_INFEASIBLE",
                    "no feasible staggered schedule keeps every street entrance connected "
                    "to an exit while respecting teams, windows and existing permits",
                    {"application_ids": infeasible_ids, "current_shift": current},
                )

            ts = utc_now()
            granted: List[Dict[str, Any]] = []
            row_by_id = {row["id"]: row for row in app_rows}
            for app in applications:
                start_shift = int(assignment[app.id])
                row = row_by_id[app.id]
                permit_id = new_permit_id()
                conn.execute(
                    """
                    INSERT INTO permits
                        (id, application_id, contractor_id, start_m, end_m, duration_shifts,
                         scheduled_start_shift, window_start_shift, window_end_shift, status,
                         grant_operation_id, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'SCHEDULED', ?, ?)
                    """,
                    (
                        permit_id, app.id, app.contractor_id, app.start_m, app.end_m,
                        app.duration_shifts, start_shift, app.window_start_shift,
                        app.window_end_shift, operation_id, ts,
                    ),
                )
                for shift in range(start_shift, start_shift + app.duration_shifts):
                    conn.execute(
                        """
                        INSERT INTO permit_scheduled_shifts
                            (permit_id, shift, contractor_id, start_m, end_m)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (permit_id, shift, app.contractor_id, app.start_m, app.end_m),
                    )
                conn.execute(
                    "UPDATE permit_applications SET status = 'ISSUED' WHERE id = ?",
                    (app.id,),
                )
                permit_row = conn.execute(
                    "SELECT * FROM permits WHERE id = ?", (permit_id,)
                ).fetchone()
                granted.append(self._permit_dto(conn, permit_row))

            # The first grant freezes the zone layout.
            if zone["status"] == "DRAFT":
                conn.execute(
                    "UPDATE permit_zones SET status = 'FIXED', fixed_at = ? WHERE id = ?",
                    (ts, zone["id"]),
                )

            data = {
                "granted_count": len(granted),
                "current_shift": current,
                "horizon_end_shift": horizon_end,
                "start_shifts": {item["application_id"]: item["scheduled_start_shift"] for item in granted},
                "permits": granted,
                "replayed": False,
            }
            if operation_id is not None:
                self._store_op(conn, str(operation_id), OP_GRANT_BATCH, request_hash, data)
            return data

    # -------------------------------------------------------------- cancelling

    def cancel_permit(self, permit_id: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        payload = payload or {}
        operation_id = payload.get("operation_id")
        request_hash = canonical_hash(payload)
        with self.db.transaction() as conn:
            if operation_id is not None:
                replay = self._op_replay(conn, str(operation_id), OP_CANCEL_PERMIT, request_hash)
                if replay is not None:
                    return replay
            row = conn.execute("SELECT * FROM permits WHERE id = ?", (permit_id,)).fetchone()
            if row is None:
                raise ApiError(404, "PERMIT_NOT_FOUND", f"permit '{permit_id}' does not exist")
            if row["status"] == CANCELLED:
                raise ApiError(
                    409, "PERMIT_ALREADY_CANCELLED", f"permit '{permit_id}' is already cancelled"
                )
            if row["status"] != SCHEDULED:
                raise ApiError(
                    409,
                    "PERMIT_NOT_CANCELLABLE",
                    "only permits that have not started can be cancelled",
                    {"permit_id": permit_id, "status": row["status"]},
                )
            current = self.current_shift(conn)
            ts = utc_now()
            conn.execute(
                """
                UPDATE permits
                SET status = 'CANCELLED', cancelled_at_shift = ?, cancelled_at = ?,
                    cancel_operation_id = ?
                WHERE id = ?
                """,
                (current, ts, operation_id, permit_id),
            )
            # Release the reserved shifts; the permit row and event keep the record.
            conn.execute("DELETE FROM permit_scheduled_shifts WHERE permit_id = ?", (permit_id,))
            conn.execute(
                """
                INSERT INTO permit_events
                    (permit_id, event_type, shift, confirmed_by, note, operation_id, created_at)
                VALUES (?, 'CANCEL', ?, ?, ?, ?, ?)
                """,
                (
                    permit_id, current, payload.get("confirmed_by"),
                    payload.get("note"), operation_id, ts,
                ),
            )
            updated = conn.execute("SELECT * FROM permits WHERE id = ?", (permit_id,)).fetchone()
            data = self._permit_dto(conn, updated)
            data["replayed"] = False
            if operation_id is not None:
                self._store_op(conn, str(operation_id), OP_CANCEL_PERMIT, request_hash, data)
            return data

    # ------------------------------------------------------- on-site start/end

    def _active_permits(self, conn: sqlite3.Connection) -> List[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM permits WHERE status = 'ACTIVE' ORDER BY started_at_shift, id"
        ).fetchall()

    def _active_closed_meters(self, conn: sqlite3.Connection) -> Set[int]:
        closed: Set[int] = set()
        for row in self._active_permits(conn):
            closed.update(range(int(row["start_m"]), int(row["end_m"])))
        return closed

    def start_permit(self, permit_id: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        payload = payload or {}
        operation_id = payload.get("operation_id")
        request_hash = canonical_hash(payload)
        with self.db.transaction() as conn:
            if operation_id is not None:
                replay = self._op_replay(conn, str(operation_id), OP_START_PERMIT, request_hash)
                if replay is not None:
                    return replay
            _, nodes, edges, _, _ = self._load_graph(conn)
            permit = conn.execute(
                "SELECT * FROM permits WHERE id = ?", (permit_id,)
            ).fetchone()
            if permit is None:
                raise ApiError(404, "PERMIT_NOT_FOUND", f"permit '{permit_id}' does not exist")

            current = self.current_shift(conn)
            reasons: List[Dict[str, Any]] = []
            if permit["status"] == ACTIVE:
                raise ApiError(
                    409,
                    "PERMIT_ALREADY_ACTIVE",
                    f"permit '{permit_id}' has already started",
                    {"permit_id": permit_id, "started_at_shift": permit["started_at_shift"]},
                )
            if permit["status"] == CANCELLED:
                raise ApiError(
                    409,
                    "PERMIT_ALREADY_CANCELLED",
                    f"permit '{permit_id}' was cancelled and cannot start",
                )
            if permit["status"] == COMPLETED:
                raise ApiError(
                    409,
                    "PERMIT_ALREADY_COMPLETED",
                    f"permit '{permit_id}' is already completed",
                )
            if current < int(permit["scheduled_start_shift"]):
                reasons.append(
                    {
                        "code": "BEFORE_SCHEDULED_SHIFT",
                        "current_shift": current,
                        "scheduled_start_shift": permit["scheduled_start_shift"],
                    }
                )

            # Same-team check against every still-active occupation.
            same_team_active = conn.execute(
                "SELECT id FROM permits WHERE status = 'ACTIVE' AND contractor_id = ? AND id <> ?",
                (permit["contractor_id"], permit_id),
            ).fetchall()
            if same_team_active:
                reasons.append(
                    {
                        "code": "SAME_TEAM_OCCUPATION_ACTIVE",
                        "active_permit_ids": [row["id"] for row in same_team_active],
                    }
                )

            # Street access with the live road state and all active closures,
            # including the segment this permit is about to close.
            closed_meters = self._active_closed_meters(conn)
            closed_meters.update(range(int(permit["start_m"]), int(permit["end_m"])))
            access_ok = every_street_node_reaches_exit(
                nodes,
                edges,
                closed_meters,
                road_open=lambda edge: self._edge_open_now(conn, edge),
            )
            if not access_ok:
                stranded = self._stranded_streets(conn, nodes, edges, closed_meters)
                reasons.append(
                    {
                        "code": "STREET_ACCESS_LOST",
                        "closed_meters": sorted(closed_meters),
                        "stranded_entrances": stranded,
                    }
                )

            if reasons:
                # The permit stays SCHEDULED; the team can retry after the
                # blocking condition clears.
                raise ApiError(
                    409,
                    "PERMIT_START_REJECTED",
                    "the permit cannot start on the current shift",
                    {"permit_id": permit_id, "reasons": reasons},
                )

            ts = utc_now()
            conn.execute(
                """
                UPDATE permits
                SET status = 'ACTIVE', started_at_shift = ?, started_at = ?
                WHERE id = ?
                """,
                (current, ts, permit_id),
            )
            conn.execute(
                """
                INSERT INTO permit_events
                    (permit_id, event_type, shift, confirmed_by, note, operation_id, created_at)
                VALUES (?, 'START', ?, ?, ?, ?, ?)
                """,
                (permit_id, current, payload.get("confirmed_by"), payload.get("note"),
                 operation_id, ts),
            )
            updated = conn.execute("SELECT * FROM permits WHERE id = ?", (permit_id,)).fetchone()
            data = self._permit_dto(conn, updated)
            data["replayed"] = False
            if operation_id is not None:
                self._store_op(conn, str(operation_id), OP_START_PERMIT, request_hash, data)
            return data

    def complete_permit(self, permit_id: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        payload = payload or {}
        operation_id = payload.get("operation_id")
        request_hash = canonical_hash(payload)
        with self.db.transaction() as conn:
            if operation_id is not None:
                replay = self._op_replay(
                    conn, str(operation_id), OP_COMPLETE_PERMIT, request_hash
                )
                if replay is not None:
                    return replay
            permit = conn.execute(
                "SELECT * FROM permits WHERE id = ?", (permit_id,)
            ).fetchone()
            if permit is None:
                raise ApiError(404, "PERMIT_NOT_FOUND", f"permit '{permit_id}' does not exist")
            if permit["status"] != ACTIVE:
                raise ApiError(
                    409,
                    "PERMIT_NOT_ACTIVE",
                    "only an ACTIVE permit can be completed",
                    {"permit_id": permit_id, "status": permit["status"]},
                )
            current = self.current_shift(conn)
            ts = utc_now()
            conn.execute(
                """
                UPDATE permits
                SET status = 'COMPLETED', completed_at_shift = ?, completed_at = ?
                WHERE id = ?
                """,
                (current, ts, permit_id),
            )
            conn.execute(
                """
                INSERT INTO permit_events
                    (permit_id, event_type, shift, confirmed_by, note, operation_id, created_at)
                VALUES (?, 'COMPLETE', ?, ?, ?, ?, ?)
                """,
                (permit_id, current, payload.get("confirmed_by"), payload.get("note"),
                 operation_id, ts),
            )
            updated = conn.execute("SELECT * FROM permits WHERE id = ?", (permit_id,)).fetchone()
            data = self._permit_dto(conn, updated)
            data["replayed"] = False
            if operation_id is not None:
                self._store_op(conn, str(operation_id), OP_COMPLETE_PERMIT, request_hash, data)
            return data

    def _edge_open_now(self, conn: sqlite3.Connection, edge: PEdge) -> bool:
        if not edge.road_linked:
            return True
        assert edge.road_start_m is not None and edge.road_end_m is not None
        return all(
            self.road.road_rule_access_state(conn, meter) == "OPEN"
            for meter in range(edge.road_start_m, edge.road_end_m)
        )

    def _stranded_streets(
        self,
        conn: sqlite3.Connection,
        nodes: Dict[str, PNode],
        edges: Sequence[PEdge],
        closed_meters: Set[int],
    ) -> List[str]:
        from .permit_solver import reachable_exits

        reachable = reachable_exits(
            nodes,
            edges,
            closed_meters,
            road_open=lambda edge: self._edge_open_now(conn, edge),
        )
        return sorted(node_id for node_id, exits in reachable.items() if not exits)

    # ------------------------------------------------------------- road hook

    def meter_under_active_permit(self, conn: sqlite3.Connection, meter: int) -> List[Dict[str, Any]]:
        """Active permits physically covering ``meter`` right now."""
        rows = conn.execute(
            """
            SELECT id, application_id, contractor_id, start_m, end_m,
                   scheduled_start_shift, started_at_shift, status
            FROM permits
            WHERE status = 'ACTIVE' AND start_m <= ? AND end_m > ?
            ORDER BY id
            """,
            (meter, meter),
        ).fetchall()
        return [dict(row) for row in rows]

    def active_meter_set(self, conn: sqlite3.Connection) -> Set[int]:
        closed: Set[int] = set()
        for row in conn.execute(
            "SELECT start_m, end_m FROM permits WHERE status = 'ACTIVE'"
        ).fetchall():
            closed.update(range(int(row["start_m"]), int(row["end_m"])))
        return closed

    # ---------------------------------------------------------------- queries

    def _permit_dto(self, conn: sqlite3.Connection, row: sqlite3.Row) -> Dict[str, Any]:
        data = dict(row)
        shifts = [
            int(r["shift"])
            for r in conn.execute(
                "SELECT shift FROM permit_scheduled_shifts WHERE permit_id = ? ORDER BY shift",
                (row["id"],),
            ).fetchall()
        ]
        events = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM permit_events WHERE permit_id = ? ORDER BY id", (row["id"],)
            ).fetchall()
        ]
        data["scheduled_shifts"] = shifts
        data["events"] = events
        data["actually_occupying"] = row["status"] == ACTIVE
        return data

    def zone_snapshot(self, conn: Optional[sqlite3.Connection] = None) -> Dict[str, Any]:
        own_conn = conn is None
        if own_conn:
            connection = self.db.connect()
        else:
            connection = conn
        try:
            zone = self._load_zone(connection)
            node_rows = connection.execute(
                "SELECT * FROM permit_nodes ORDER BY sort_order, id"
            ).fetchall()
            edge_rows = connection.execute(
                "SELECT * FROM permit_edges ORDER BY sort_order, id"
            ).fetchall()
            current = self.current_shift(connection)
            active_closed = self._active_closed_meters(connection)
            edges_out: List[Dict[str, Any]] = []
            for row in edge_rows:
                item = dict(row)
                if row["road_start_m"] is not None:
                    seg_start, seg_end = int(row["road_start_m"]), int(row["road_end_m"])
                    meter_states = {
                        meter: self.road.road_rule_access_state(connection, meter)
                        for meter in range(seg_start, seg_end)
                    }
                    blocked_by_permit = any(
                        seg_start <= meter < seg_end for meter in active_closed
                    )
                    item["meter_states"] = meter_states
                    item["road_open_now"] = all(state == "OPEN" for state in meter_states.values())
                    item["blocked_by_active_permit"] = blocked_by_permit
                    item["usable_now"] = item["road_open_now"] and not blocked_by_permit
                else:
                    item["road_open_now"] = True
                    item["blocked_by_active_permit"] = False
                    item["usable_now"] = True
                edges_out.append(item)
            return {
                "zone": dict(zone),
                "current_shift": current,
                "nodes": [dict(row) for row in node_rows],
                "edges": edges_out,
                "active_closed_meters": sorted(active_closed),
            }
        finally:
            if own_conn:
                connection.close()

    def site_snapshot(
        self, conn: Optional[sqlite3.Connection] = None, *, replayed: bool = False
    ) -> Dict[str, Any]:
        own_conn = conn is None
        if own_conn:
            connection = self.db.connect()
        else:
            connection = conn
        try:
            current = self.current_shift(connection)
            counts = {
                status: int(
                    connection.execute(
                        "SELECT COUNT(*) AS c FROM permits WHERE status = ?", (status,)
                    ).fetchone()["c"]
                )
                for status in (SCHEDULED, ACTIVE, COMPLETED, CANCELLED)
            }
            app_counts = {
                status: int(
                    connection.execute(
                        "SELECT COUNT(*) AS c FROM permit_applications WHERE status = ?",
                        (status,),
                    ).fetchone()["c"]
                )
                for status in (APP_SUBMITTED, APP_ISSUED)
            }
            active = [
                dict(row)
                for row in connection.execute(
                    "SELECT id, contractor_id, start_m, end_m, started_at_shift "
                    "FROM permits WHERE status = 'ACTIVE' ORDER BY id"
                ).fetchall()
            ]
            return {
                "current_shift": current,
                "permit_counts": counts,
                "application_counts": app_counts,
                "active_permits": active,
                "replayed": replayed,
            }
        finally:
            if own_conn:
                connection.close()

    def list_applications(self, status: Optional[str] = None) -> List[Dict[str, Any]]:
        conn = self.db.connect()
        try:
            if status is not None and status not in (APP_SUBMITTED, APP_ISSUED):
                raise ApiError(
                    400, "VALIDATION_ERROR", "status filter must be SUBMITTED or ISSUED"
                )
            sql = "SELECT * FROM permit_applications"
            params: Tuple[Any, ...] = ()
            if status is not None:
                sql += " WHERE status = ?"
                params = (status,)
            sql += " ORDER BY id"
            rows = conn.execute(sql, params).fetchall()
            return [self._application_dto(conn, row) for row in rows]
        finally:
            conn.close()

    def get_application(self, application_id: str) -> Dict[str, Any]:
        conn = self.db.connect()
        try:
            row = conn.execute(
                "SELECT * FROM permit_applications WHERE id = ?", (application_id,)
            ).fetchone()
            if row is None:
                raise ApiError(
                    404, "APPLICATION_NOT_FOUND",
                    f"application '{application_id}' does not exist",
                )
            return self._application_dto(conn, row)
        finally:
            conn.close()

    def list_permits(self, status: Optional[str] = None, contractor_id: Optional[str] = None) -> List[Dict[str, Any]]:
        conn = self.db.connect()
        try:
            if status is not None and status not in (SCHEDULED, ACTIVE, COMPLETED, CANCELLED):
                raise ApiError(
                    400,
                    "VALIDATION_ERROR",
                    "status filter must be SCHEDULED, ACTIVE, COMPLETED or CANCELLED",
                )
            sql = "SELECT * FROM permits WHERE 1 = 1"
            params: List[Any] = []
            if status is not None:
                sql += " AND status = ?"
                params.append(status)
            if contractor_id is not None:
                sql += " AND contractor_id = ?"
                params.append(contractor_id)
            sql += " ORDER BY scheduled_start_shift, id"
            rows = conn.execute(sql, tuple(params)).fetchall()
            return [self._permit_dto(conn, row) for row in rows]
        finally:
            conn.close()

    def get_permit(self, permit_id: str) -> Dict[str, Any]:
        conn = self.db.connect()
        try:
            row = conn.execute("SELECT * FROM permits WHERE id = ?", (permit_id,)).fetchone()
            if row is None:
                raise ApiError(404, "PERMIT_NOT_FOUND", f"permit '{permit_id}' does not exist")
            return self._permit_dto(conn, row)
        finally:
            conn.close()

    def shift_plan(self, shift: int) -> Dict[str, Any]:
        """Planning/debug view for one shift: closures and street access."""
        if not _is_int(shift) or shift < 0:
            raise ApiError(400, "VALIDATION_ERROR", "shift must be a non-negative integer")
        conn = self.db.connect()
        try:
            _, nodes, edges, _, _ = self._load_graph(conn)
            reserved_rows = conn.execute(
                """
                SELECT s.*, p.status AS permit_status
                FROM permit_scheduled_shifts s
                JOIN permits p ON p.id = s.permit_id
                WHERE s.shift = ? AND p.status IN ('SCHEDULED', 'ACTIVE')
                ORDER BY s.permit_id
                """,
                (shift,),
            ).fetchall()
            scheduled_closed: Set[int] = set()
            for row in reserved_rows:
                scheduled_closed.update(range(int(row["start_m"]), int(row["end_m"])))
            active_closed = self._active_closed_meters(conn)
            all_closed = scheduled_closed | active_closed
            from .permit_solver import reachable_exits

            reachable = reachable_exits(
                nodes,
                edges,
                all_closed,
                road_open=lambda edge: self._edge_open_now(conn, edge),
            )
            return {
                "shift": shift,
                "current_shift": self.current_shift(conn),
                "reservations": [dict(row) for row in reserved_rows],
                "scheduled_closed_meters": sorted(scheduled_closed),
                "active_closed_meters": sorted(active_closed),
                "closed_meters": sorted(all_closed),
                "street_access": {
                    street: sorted(exits) for street, exits in reachable.items()
                },
                "all_entrances_connected": all(bool(exits) for exits in reachable.values()),
            }
        finally:
            conn.close()
