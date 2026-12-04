"""Precast paving slab (预制铺面板) batch-tracking service.

A paving work order extends the existing trench backend with material
traceability for two visually identical slab batches that get mixed across a
small number of stacks:

* Work-order creation registers managed integer meters (one slab per meter),
  stacks, batches (one or two) and the initial per-stack batch stock.
* The site records movements in actual chronological order: stack-to-stack
  transfers, installs of one slab from a stack into an empty meter, and
  removals of a meter's slab back into a stack.  A movement can never exceed
  the origin's actual stock.
* Verifiers attach evidence to a movement stating the exact count of one
  batch within it, and may revoke evidence.  After every change the complete
  record must still admit at least one full batch assignment (see
  :mod:`road_trench.paving_solver`); an evidence row that makes the record
  infeasible is rejected and leaves the prior state untouched.
* Batches start pending release and can be released or quarantined; a
  quarantined batch may be released again.
* The work-order query reports physical stack totals, the possible batch ids
  of every installed meter and the minimum/maximum number of unreleased
  slabs currently installed (the upper bound is how many replacement slabs
  must be prepared for in the worst case).

A managed meter satisfies the *material condition* only when it has a slab
installed and every batch that could plausibly be installed there is
released.  The road service consults this condition when creating
acceptances, and every paving mutation invalidates existing valid
acceptances (and their opening plans) whose covered meters lose the
material condition.  Historical road receipts and guarantee ledger entries
are preserved; re-acceptance is required after the condition recovers.

All state lives in the same SQLite file as the road service and every
mutation runs in a ``BEGIN IMMEDIATE`` transaction, so work orders and
movement records survive process restarts and concurrent writes are
serialized.  Work-order-scoped changes use caller operation ids: the same id
with the same body replays the stored result, while a changed body is a
conflict.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple
from uuid import uuid4

from .errors import ApiError
from .paving_solver import (
    INSTALL,
    METER,
    REMOVE,
    STACK,
    TRANSFER,
    Analysis,
    Move,
    analyze,
    physical_replay,
)

MAX_STACKS = 4
MAX_BATCHES = 2
MAX_SLABS = 16

PENDING = "PENDING"
RELEASED = "RELEASED"
QUARANTINED = "QUARANTINED"

VALID_EVIDENCE = "VALID"
REVOKED_EVIDENCE = "REVOKED"

# Operation kinds recorded in paving_operations.
OP_CREATE_MOVEMENT = "REGISTER_MOVEMENT"
OP_ADD_EVIDENCE = "ADD_EVIDENCE"
OP_REVOKE_EVIDENCE = "REVOKE_EVIDENCE"
OP_BATCH_STATUS = "SET_BATCH_STATUS"

INVALID_REASON = "PAVING_MATERIAL_CONDITION_LOST"


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def new_paving_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:16]}"


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def require_text(payload: Mapping[str, Any], name: str) -> str:
    value = payload.get(name)
    if not isinstance(value, str) or not value.strip():
        raise ApiError(400, "VALIDATION_ERROR", f"missing non-empty string field '{name}'")
    return value.strip()


def require_positive_int(payload: Mapping[str, Any], name: str) -> int:
    if name not in payload or payload[name] is None:
        raise ApiError(400, "VALIDATION_ERROR", f"missing integer field '{name}'")
    value = payload[name]
    if not _is_int(value) or value <= 0:
        raise ApiError(400, "VALIDATION_ERROR", f"field '{name}' must be a positive integer")
    return int(value)


def canonical_hash(payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def normalize_batch_status(value: Any) -> str:
    token = str(value or "").strip().upper().replace("-", "_").replace(" ", "_")
    if token in {"RELEASE", "RELEASED", "PASS", "CLEARED"}:
        return RELEASED
    if token in {"QUARANTINE", "QUARANTINED", "ISOLATE", "ISOLATED", "HOLD", "BLOCKED"}:
        return QUARANTINED
    raise ApiError(
        400,
        "VALIDATION_ERROR",
        f"batch status must be RELEASED or QUARANTINED (got '{value}')",
    )


class PavingService:
    def __init__(self, db: Any, road_service: Optional[Any] = None):
        self.db = db
        self.road = road_service

    # ------------------------------------------------------------- utilities

    def _load_work_order(self, conn: sqlite3.Connection, work_order_id: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM paving_work_orders WHERE id = ?", (work_order_id,)
        ).fetchone()
        if row is None:
            raise ApiError(
                404, "PAVING_WORK_ORDER_NOT_FOUND",
                f"paving work order '{work_order_id}' does not exist",
            )
        return row

    def _load_stack(self, conn: sqlite3.Connection, work_order_id: str, stack_id: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM paving_stacks WHERE work_order_id = ? AND stack_id = ?",
            (work_order_id, stack_id),
        ).fetchone()
        if row is None:
            raise ApiError(
                404,
                "PAVING_STACK_NOT_FOUND",
                f"stack '{stack_id}' is not registered in work order '{work_order_id}'",
            )
        return row

    def _load_batch(self, conn: sqlite3.Connection, work_order_id: str, batch_id: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM paving_batches WHERE work_order_id = ? AND batch_id = ?",
            (work_order_id, batch_id),
        ).fetchone()
        if row is None:
            raise ApiError(
                404,
                "PAVING_BATCH_NOT_FOUND",
                f"batch '{batch_id}' is not registered in work order '{work_order_id}'",
            )
        return row

    def _managed_meter_ids(self, conn: sqlite3.Connection, work_order_id: str) -> List[int]:
        rows = conn.execute(
            "SELECT meter FROM paving_meters WHERE work_order_id = ? ORDER BY sort_order, id",
            (work_order_id,),
        ).fetchall()
        return [int(r["meter"]) for r in rows]

    def _resolve_location(
        self, conn: sqlite3.Connection, work_order_id: str, kind: str, value: Any
    ) -> Tuple[str, str]:
        """Resolve a STACK/METER endpoint payload into a (loc_type, loc_id)."""
        if kind == "stack":
            stack_id = value if isinstance(value, str) else value.get("stack_id") if isinstance(value, dict) else None
            if not isinstance(stack_id, str) or not stack_id.strip():
                raise ApiError(400, "VALIDATION_ERROR", "a stack endpoint must carry a stack_id string")
            self._load_stack(conn, work_order_id, stack_id.strip())
            return STACK, stack_id.strip()
        if kind == "meter":
            if isinstance(value, dict):
                meter_value = value.get("meter")
            else:
                meter_value = value
            if not _is_int(meter_value) or meter_value < 0:
                raise ApiError(400, "VALIDATION_ERROR", "a meter endpoint must carry a non-negative integer meter")
            meter = int(meter_value)
            managed = conn.execute(
                "SELECT 1 FROM paving_meters WHERE work_order_id = ? AND meter = ?",
                (work_order_id, meter),
            ).fetchone()
            if managed is None:
                raise ApiError(
                    404,
                    "PAVING_METER_NOT_MANAGED",
                    f"meter {meter} is not managed by work order '{work_order_id}'",
                    {"meter": meter},
                )
            return METER, str(meter)
        raise ApiError(400, "VALIDATION_ERROR", f"unknown endpoint kind '{kind}'")

    def _op_replay(
        self,
        conn: sqlite3.Connection,
        work_order_id: str,
        operation_id: str,
        kind: str,
        request_hash: str,
    ) -> Optional[Dict[str, Any]]:
        row = conn.execute(
            "SELECT kind, request_hash, response_body FROM paving_operations "
            "WHERE work_order_id = ? AND operation_id = ?",
            (work_order_id, operation_id),
        ).fetchone()
        if row is None:
            return None
        if row["kind"] != kind or row["request_hash"] != request_hash:
            raise ApiError(
                409,
                "PAVING_OPERATION_CONFLICT",
                "operation_id was already used with a different request body or kind",
                {
                    "work_order_id": work_order_id,
                    "operation_id": operation_id,
                    "expected_kind": row["kind"],
                    "requested_kind": kind,
                },
            )
        return json.loads(row["response_body"])

    def _store_op(
        self,
        conn: sqlite3.Connection,
        work_order_id: str,
        operation_id: str,
        kind: str,
        request_hash: str,
        response_data: Mapping[str, Any],
    ) -> None:
        conn.execute(
            """
            INSERT INTO paving_operations
                (work_order_id, operation_id, kind, request_hash, response_body, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                work_order_id,
                operation_id,
                kind,
                request_hash,
                json.dumps(response_data, ensure_ascii=False),
                utc_now(),
            ),
        )

    # -------------------------------------------------------- model loading

    def _load_model(
        self, conn: sqlite3.Connection, work_order_id: str
    ) -> Dict[str, Any]:
        """Load the full work-order record into solver-ready structures."""
        stack_rows = conn.execute(
            "SELECT * FROM paving_stacks WHERE work_order_id = ? ORDER BY sort_order, stack_id",
            (work_order_id,),
        ).fetchall()
        stacks = [dict(r) for r in stack_rows]
        stack_locs = [(STACK, r["stack_id"]) for r in stack_rows]

        meter_ids = self._managed_meter_ids(conn, work_order_id)
        meter_locs = [str(m) for m in meter_ids]

        batch_rows = conn.execute(
            "SELECT * FROM paving_batches WHERE work_order_id = ? ORDER BY batch_id",
            (work_order_id,),
        ).fetchall()
        batches = [dict(r) for r in batch_rows]
        batch_ids = [r["batch_id"] for r in batch_rows]
        released = {r["batch_id"] for r in batch_rows if r["status"] == RELEASED}

        initial: Dict[Tuple[str, str], Dict[str, int]] = {}
        stock_rows = conn.execute(
            "SELECT * FROM paving_initial_stock WHERE work_order_id = ? ORDER BY id",
            (work_order_id,),
        ).fetchall()
        for row in stock_rows:
            initial.setdefault((STACK, row["stack_id"]), {})[row["batch_id"]] = int(row["quantity"])

        movement_rows = conn.execute(
            "SELECT * FROM paving_movements WHERE work_order_id = ? ORDER BY id",
            (work_order_id,),
        ).fetchall()
        evidence_rows = conn.execute(
            "SELECT * FROM paving_evidence WHERE work_order_id = ? AND status = 'VALID' ORDER BY id",
            (work_order_id,),
        ).fetchall()
        evidence_by_movement: Dict[int, Dict[str, int]] = {}
        for row in evidence_rows:
            evidence_by_movement.setdefault(int(row["movement_pk"]), {})[row["batch_id"]] = int(
                row["quantity"]
            )

        moves: List[Move] = []
        for row in movement_rows:
            moves.append(
                Move(
                    seq=int(row["id"]),
                    kind=row["kind"],
                    from_type=row["from_type"],
                    from_loc=row["from_loc"],
                    to_type=row["to_type"],
                    to_loc=row["to_loc"],
                    quantity=int(row["quantity"]),
                    evidence=dict(evidence_by_movement.get(int(row["id"]), {})),
                )
            )

        return {
            "stacks": stacks,
            "stack_locs": stack_locs,
            "meter_ids": meter_ids,
            "meter_locs": meter_locs,
            "batches": batches,
            "batch_ids": batch_ids,
            "released": released,
            "initial": initial,
            "moves": moves,
            "movement_rows": [dict(r) for r in movement_rows],
            "evidence_rows": [dict(r) for r in evidence_rows],
        }

    def _analyze(self, model: Mapping[str, Any]) -> Analysis:
        return analyze(
            initial=model["initial"],
            stack_locations=model["stack_locs"],
            meter_locations=model["meter_locs"],
            moves=model["moves"],
            batch_ids=model["batch_ids"],
            released_batches=set(model["released"]),
        )

    def _material_condition_map(
        self, conn: sqlite3.Connection, work_order_id: str, model: Mapping[str, Any], analysis: Analysis
    ) -> Dict[int, Dict[str, Any]]:
        """Per-meter material condition for every managed meter."""
        result: Dict[int, Dict[str, Any]] = {}
        for meter in model["meter_ids"]:
            key = str(meter)
            installed = key in analysis.installed_meters
            possible = list(analysis.possible_batches.get(key, ()))
            released = model["released"]
            if installed:
                unreleased_possible = [b for b in possible if b not in released]
                satisfied = not unreleased_possible
            else:
                satisfied = False
            result[meter] = {
                "meter": meter,
                "installed": installed,
                "possible_batch_ids": possible,
                "satisfied": satisfied,
                "blocking_batch_ids": [] if satisfied else (
                    [] if not installed else [b for b in possible if b not in released]
                ),
                "unreleased_min": analysis.unreleased_per_meter.get(key, {"min": 0})["min"],
                "unreleased_max": analysis.unreleased_per_meter.get(key, {"max": 0})["max"],
            }
        return result

    def _invalidate_acceptances_lost_material(
        self, conn: sqlite3.Connection, work_order_id: str, material: Mapping[int, Mapping[str, Any]]
    ) -> List[str]:
        """Invalidate VALID acceptances covering a managed meter that now fails.

        Delegates the acceptance/opening-plan update to the road service so the
        existing road interfaces reflect the change immediately.  Returns the
        invalidated acceptance ids.
        """
        if self.road is None or not hasattr(self.road, "invalidate_acceptances_for_meters"):
            return []
        failed_meters = sorted(m for m, info in material.items() if not info["satisfied"])
        if not failed_meters:
            return []
        return list(
            self.road.invalidate_acceptances_for_meters(
                conn,
                failed_meters,
                reason=INVALID_REASON,
                source_type="PAVING_WORK_ORDER",
                source_id=work_order_id,
            )
        )

    # ----------------------------------------------------------- creation

    def create_work_order(self, payload: Mapping[str, Any]) -> Dict[str, Any]:
        work_order_id = payload.get("id") or new_paving_id("PWO")
        if not isinstance(work_order_id, str) or not work_order_id.strip():
            raise ApiError(400, "VALIDATION_ERROR", "work order id must be a non-empty string")
        work_order_id = work_order_id.strip()
        name = payload.get("name")
        if name is not None and not isinstance(name, str):
            raise ApiError(400, "VALIDATION_ERROR", "name must be a string")
        idem_key = payload.get("idempotency_key")

        meters_raw = payload.get("meters")
        stacks_raw = payload.get("stacks")
        batches_raw = payload.get("batches")
        initial_raw = payload.get("initial_stock") or payload.get("stock") or []

        if not isinstance(meters_raw, list) or not meters_raw:
            raise ApiError(400, "VALIDATION_ERROR", "meters must be a non-empty list of non-negative integers")
        if not isinstance(stacks_raw, list) or not stacks_raw:
            raise ApiError(400, "VALIDATION_ERROR", "stacks must be a non-empty list")
        if not isinstance(batches_raw, list) or not batches_raw:
            raise ApiError(400, "VALIDATION_ERROR", "batches must be a non-empty list of 1 or 2 batches")
        if not isinstance(initial_raw, list) or not initial_raw:
            raise ApiError(400, "VALIDATION_ERROR", "initial_stock must be a non-empty list")

        meters: List[int] = []
        for item in meters_raw:
            if isinstance(item, dict):
                meter_value = item.get("meter")
            else:
                meter_value = item
            if not _is_int(meter_value) or meter_value < 0:
                raise ApiError(400, "VALIDATION_ERROR", "every meter must be a non-negative integer")
            meter_value = int(meter_value)
            if meter_value in meters:
                raise ApiError(400, "VALIDATION_ERROR", f"duplicate meter {meter_value} in work order")
            meters.append(meter_value)
        if len(meters) > MAX_SLABS:
            raise ApiError(
                400, "PAVING_LIMIT_EXCEEDED",
                f"a work order manages at most {MAX_SLABS} meters",
                {"meters": len(meters), "max": MAX_SLABS},
            )

        stack_entries: List[Tuple[str, Optional[str]]] = []
        stack_ids: List[str] = []
        for item in stacks_raw:
            if isinstance(item, str):
                sid = item.strip()
                label = None
            elif isinstance(item, dict):
                sid = require_text(item, "stack_id")
                label = item.get("label") if isinstance(item.get("label"), str) else None
            else:
                raise ApiError(400, "VALIDATION_ERROR", "each stack must be a string id or an object")
            if sid in stack_ids:
                raise ApiError(400, "VALIDATION_ERROR", f"duplicate stack id '{sid}'")
            stack_entries.append((sid, label))
            stack_ids.append(sid)
        if len(stack_ids) > MAX_STACKS:
            raise ApiError(
                400, "PAVING_LIMIT_EXCEEDED",
                f"a work order has at most {MAX_STACKS} stacks",
                {"stacks": len(stack_ids), "max": MAX_STACKS},
            )

        batch_entries: List[Tuple[str, Optional[str]]] = []
        batch_id_set: List[str] = []
        for item in batches_raw:
            if isinstance(item, str):
                bid = item.strip()
                label = None
            elif isinstance(item, dict):
                bid = require_text(item, "batch_id")
                label = item.get("label") if isinstance(item.get("label"), str) else None
            else:
                raise ApiError(400, "VALIDATION_ERROR", "each batch must be a string id or an object")
            if bid in batch_id_set:
                raise ApiError(400, "VALIDATION_ERROR", f"duplicate batch id '{bid}'")
            batch_entries.append((bid, label))
            batch_id_set.append(bid)
        if not (1 <= len(batch_id_set) <= MAX_BATCHES):
            raise ApiError(
                400, "PAVING_LIMIT_EXCEEDED",
                f"a work order has 1..{MAX_BATCHES} batches",
                {"batches": len(batch_id_set), "max": MAX_BATCHES},
            )

        stock_rows: List[Tuple[str, str, int]] = []
        total_slabs = 0
        batch_totals: Dict[str, int] = {bid: 0 for bid in batch_id_set}
        for item in initial_raw:
            if not isinstance(item, dict):
                raise ApiError(400, "VALIDATION_ERROR", "each initial_stock entry must be an object")
            bid = require_text(item, "batch_id")
            sid = require_text(item, "stack_id")
            quantity = require_positive_int(item, "quantity")
            if bid not in batch_id_set:
                raise ApiError(
                    400, "VALIDATION_ERROR",
                    f"initial_stock references undeclared batch '{bid}'",
                )
            if sid not in stack_ids:
                raise ApiError(
                    400, "VALIDATION_ERROR",
                    f"initial_stock references undeclared stack '{sid}'",
                )
            stock_rows.append((bid, sid, quantity))
            total_slabs += quantity
            batch_totals[bid] += quantity
        if not (1 <= total_slabs <= MAX_SLABS):
            raise ApiError(
                400, "PAVING_LIMIT_EXCEEDED",
                f"a work order holds 1..{MAX_SLABS} slabs in total",
                {"slabs": total_slabs, "max": MAX_SLABS},
            )
        if any(total <= 0 for total in batch_totals.values()):
            raise ApiError(400, "VALIDATION_ERROR", "every declared batch must have at least one slab")

        ts = utc_now()
        try:
            with self.db.transaction() as conn:
                existing = conn.execute(
                    "SELECT 1 FROM paving_work_orders WHERE id = ?", (work_order_id,)
                ).fetchone()
                if existing is not None:
                    raise ApiError(
                        409, "PAVING_WORK_ORDER_EXISTS",
                        f"paving work order '{work_order_id}' already exists",
                    )

                # A meter already managed by another (any) work order cannot join.
                placeholders = ",".join("?" for _ in meters)
                already_managed = conn.execute(
                    f"SELECT meter, work_order_id FROM paving_meters WHERE meter IN ({placeholders})",
                    meters,
                ).fetchall()
                if already_managed:
                    blocked = [
                        {"meter": int(r["meter"]), "work_order_id": r["work_order_id"]}
                        for r in already_managed
                    ]
                    raise ApiError(
                        409, "PAVING_METER_ALREADY_MANAGED",
                        "one or more meters are already managed by another paving work order",
                        {"meters": blocked},
                    )

                # A meter with a still-valid acceptance cannot join a new work order.
                if self.road is not None and hasattr(self.road, "valid_acceptance_covers"):
                    covered = [m for m in meters if self.road.valid_acceptance_covers(conn, m)]
                    if covered:
                        raise ApiError(
                            409,
                            "PAVING_METER_HAS_VALID_ACCEPTANCE",
                            "meters with an effective acceptance cannot be added to a new work order",
                            {"meters": covered},
                        )

                conn.execute(
                    """
                    INSERT INTO paving_work_orders
                        (id, name, status, max_stacks, max_batches, max_slabs,
                         idempotency_key, created_at)
                    VALUES (?, ?, 'OPEN', ?, ?, ?, ?, ?)
                    """,
                    (work_order_id, name, MAX_STACKS, MAX_BATCHES, MAX_SLABS, idem_key, ts),
                )
                for order, (sid, label) in enumerate(stack_entries):
                    conn.execute(
                        "INSERT INTO paving_stacks(work_order_id, stack_id, label, sort_order, created_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (work_order_id, sid, label, order, ts),
                    )
                for order, meter in enumerate(meters):
                    conn.execute(
                        "INSERT INTO paving_meters(work_order_id, meter, sort_order, created_at) "
                        "VALUES (?, ?, ?, ?)",
                        (work_order_id, meter, order, ts),
                    )
                for bid, label in batch_entries:
                    conn.execute(
                        "INSERT INTO paving_batches(work_order_id, batch_id, label, status, created_at, updated_at) "
                        "VALUES (?, ?, ?, 'PENDING', ?, ?)",
                        (work_order_id, bid, label, ts, ts),
                    )
                for bid, sid, quantity in stock_rows:
                    conn.execute(
                        "INSERT INTO paving_initial_stock(work_order_id, batch_id, stack_id, quantity, created_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (work_order_id, bid, sid, quantity, ts),
                    )
        except sqlite3.IntegrityError as exc:
            raise ApiError(
                409, "PAVING_WORK_ORDER_CONFLICT",
                f"work order violates a uniqueness rule: {exc}",
            ) from exc

        return self.get_work_order(work_order_id)

    # ----------------------------------------------------------- movements

    def _resolve_endpoint(
        self,
        conn: sqlite3.Connection,
        work_order_id: str,
        payload: Mapping[str, Any],
        prefix: str,
    ) -> Tuple[str, str]:
        """Resolve a movement endpoint from flat fields or a nested object.

        Flat forms: ``from_stack``/``to_stack`` (string) or
        ``from_meter``/``to_meter`` (integer), optionally disambiguated by
        ``from_type``/``to_type``.  Nested form:
        ``{"from": {"type": "STACK", "stack_id": "S1"}}`` or
        ``{"to": {"type": "METER", "meter": 10}}``.
        """
        nested = payload.get(prefix)
        if isinstance(nested, dict):
            raw_type = str(nested.get("type") or nested.get("loc_type") or "stack").strip().lower()
            kind = "meter" if raw_type in {"meter", "m"} else "stack"
            value = nested.get("meter") if kind == "meter" else nested.get("stack_id")
            return self._resolve_location(conn, work_order_id, kind, value)

        type_field = payload.get(f"{prefix}_type")
        raw_type = str(type_field).strip().lower() if isinstance(type_field, str) and type_field.strip() else ""
        stack_value = payload.get(f"{prefix}_stack")
        meter_value = payload.get(f"{prefix}_meter")
        if raw_type:
            kind = "meter" if raw_type in {"meter", "m"} else "stack"
        elif meter_value is not None:
            kind = "meter"
        elif stack_value is not None:
            kind = "stack"
        else:
            raise ApiError(
                400, "VALIDATION_ERROR",
                f"missing endpoint '{prefix}'; use {prefix}_stack/{prefix}_meter fields "
                f"or a nested {prefix} object",
            )
        value = meter_value if kind == "meter" else stack_value
        return self._resolve_location(conn, work_order_id, kind, value)

    def register_movement(self, work_order_id: str, payload: Mapping[str, Any]) -> Dict[str, Any]:
        operation_id = require_text(payload, "operation_id")
        request_hash = canonical_hash(payload)
        movement_id = payload.get("id") or new_paving_id("MV")
        if not isinstance(movement_id, str) or not movement_id.strip():
            raise ApiError(400, "VALIDATION_ERROR", "movement id must be a non-empty string")
        movement_id = movement_id.strip()
        note = payload.get("note") if isinstance(payload.get("note"), str) else None

        with self.db.transaction() as conn:
            self._load_work_order(conn, work_order_id)
            replay = self._op_replay(conn, work_order_id, operation_id, OP_CREATE_MOVEMENT, request_hash)
            if replay is not None:
                return replay

            duplicate = conn.execute(
                "SELECT 1 FROM paving_movements WHERE movement_id = ?", (movement_id,)
            ).fetchone()
            if duplicate is not None:
                raise ApiError(
                    409, "PAVING_MOVEMENT_EXISTS",
                    f"movement '{movement_id}' already exists",
                )

            origin = self._resolve_endpoint(conn, work_order_id, payload, "from")
            destination = self._resolve_endpoint(conn, work_order_id, payload, "to")

            if origin == destination:
                raise ApiError(400, "VALIDATION_ERROR", "movement origin and destination must differ")

            model_before = self._load_model(conn, work_order_id)
            analysis_before = self._analyze(model_before)
            current_totals = analysis_before.physical_totals

            if origin[0] == STACK and destination[0] == STACK:
                kind = TRANSFER
                quantity = require_positive_int(payload, "quantity")
            elif origin[0] == STACK and destination[0] == METER:
                kind = INSTALL
                quantity = 1
                provided = payload.get("quantity")
                if provided is not None and int(provided) != 1:
                    raise ApiError(400, "VALIDATION_ERROR", "an INSTALL movement always moves exactly one slab")
                if current_totals.get(destination, 0) != 0:
                    raise ApiError(
                        409, "PAVING_METER_OCCUPIED",
                        f"meter {destination[1]} already holds a slab; remove it first",
                        {"meter": int(destination[1])},
                    )
            elif origin[0] == METER and destination[0] == STACK:
                kind = REMOVE
                quantity = 1
                provided = payload.get("quantity")
                if provided is not None and int(provided) != 1:
                    raise ApiError(400, "VALIDATION_ERROR", "a REMOVE movement always moves exactly one slab")
                if current_totals.get(origin, 0) != 1:
                    raise ApiError(
                        409, "PAVING_METER_EMPTY",
                        f"meter {origin[1]} has no installed slab to remove",
                        {"meter": int(origin[1])},
                    )
            else:
                raise ApiError(
                    400,
                    "VALIDATION_ERROR",
                    "meter-to-meter movements are not allowed; slabs must return through a stack",
                )

            if current_totals.get(origin, 0) < quantity:
                raise ApiError(
                    409,
                    "PAVING_STOCK_INSUFFICIENT",
                    "movement exceeds the origin location's actual stock",
                    {
                        "origin_type": origin[0],
                        "origin": origin[1],
                        "available": current_totals.get(origin, 0),
                        "requested": quantity,
                    },
                )

            ts = utc_now()
            cur = conn.execute(
                """
                INSERT INTO paving_movements
                    (work_order_id, movement_id, kind, from_type, from_loc,
                     to_type, to_loc, quantity, note, operation_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    work_order_id, movement_id, kind, origin[0], origin[1],
                    destination[0], destination[1], quantity, note, operation_id, ts,
                ),
            )
            movement_pk = int(cur.lastrowid)

            model_after = self._load_model(conn, work_order_id)
            analysis_after = self._analyze(model_after)
            if not analysis_after.feasible:
                # Defensive: physical validation above should prevent this.
                raise ApiError(
                    409, "PAVING_RECORD_INFEASIBLE",
                    "the movement would leave no consistent batch assignment",
                )
            material = self._material_condition_map(conn, work_order_id, model_after, analysis_after)
            invalidated = self._invalidate_acceptances_lost_material(conn, work_order_id, material)

            movement_row = conn.execute(
                "SELECT * FROM paving_movements WHERE id = ?", (movement_pk,)
            ).fetchone()
            response_data = {
                "movement": dict(movement_row),
                "invalidated_acceptance_ids": invalidated,
                "work_order": self._snapshot(conn, work_order_id, model_after, analysis_after, material),
            }
            self._store_op(conn, work_order_id, operation_id, OP_CREATE_MOVEMENT, request_hash, response_data)
            return response_data

    # ------------------------------------------------------------- evidence

    def add_evidence(self, work_order_id: str, payload: Mapping[str, Any]) -> Dict[str, Any]:
        operation_id = require_text(payload, "operation_id")
        request_hash = canonical_hash(payload)
        movement_id = require_text(payload, "movement_id")
        batch_id = require_text(payload, "batch_id")
        quantity = require_positive_int(payload, "quantity")
        note = payload.get("note") if isinstance(payload.get("note"), str) else None

        with self.db.transaction() as conn:
            self._load_work_order(conn, work_order_id)
            replay = self._op_replay(conn, work_order_id, operation_id, OP_ADD_EVIDENCE, request_hash)
            if replay is not None:
                return replay

            movement = conn.execute(
                "SELECT * FROM paving_movements WHERE work_order_id = ? AND movement_id = ?",
                (work_order_id, movement_id),
            ).fetchone()
            if movement is None:
                raise ApiError(
                    404, "PAVING_MOVEMENT_NOT_FOUND",
                    f"movement '{movement_id}' is not registered in work order '{work_order_id}'",
                )
            self._load_batch(conn, work_order_id, batch_id)

            if quantity > int(movement["quantity"]):
                raise ApiError(
                    400,
                    "PAVING_EVIDENCE_QUANTITY_INVALID",
                    "evidence quantity cannot exceed the movement quantity",
                    {"movement_quantity": movement["quantity"], "evidence_quantity": quantity},
                )

            existing = conn.execute(
                "SELECT * FROM paving_evidence WHERE movement_pk = ? AND batch_id = ? AND status = 'VALID'",
                (int(movement["id"]), batch_id),
            ).fetchone()
            if existing is not None:
                raise ApiError(
                    409,
                    "PAVING_EVIDENCE_EXISTS",
                    f"valid evidence for batch '{batch_id}' already exists on movement '{movement_id}'; "
                    "revoke it before filing a new one",
                    {"evidence_id": existing["id"], "quantity": existing["quantity"]},
                )

            other_sum = conn.execute(
                "SELECT COALESCE(SUM(quantity), 0) AS total FROM paving_evidence "
                "WHERE movement_pk = ? AND status = 'VALID' AND batch_id <> ?",
                (int(movement["id"]), batch_id),
            ).fetchone()["total"]
            if int(other_sum) + quantity > int(movement["quantity"]):
                raise ApiError(
                    400,
                    "PAVING_EVIDENCE_QUANTITY_INVALID",
                    "the sum of evidence quantities would exceed the movement quantity",
                    {
                        "movement_quantity": movement["quantity"],
                        "other_evidence_total": int(other_sum),
                        "evidence_quantity": quantity,
                    },
                )

            ts = utc_now()
            cur = conn.execute(
                """
                INSERT INTO paving_evidence
                    (work_order_id, movement_pk, movement_id, batch_id, quantity,
                     status, note, operation_id, created_at)
                VALUES (?, ?, ?, ?, ?, 'VALID', ?, ?, ?)
                """,
                (work_order_id, int(movement["id"]), movement_id, batch_id, quantity, note, operation_id, ts),
            )
            evidence_pk = int(cur.lastrowid)

            model_after = self._load_model(conn, work_order_id)
            analysis_after = self._analyze(model_after)
            if not analysis_after.feasible:
                # The new evidence contradicts the physical record; reject and
                # roll back so the prior state (including this absent row) survives.
                raise ApiError(
                    409,
                    "PAVING_EVIDENCE_INFEASIBLE",
                    "the evidence would leave no batch assignment consistent with the full record; "
                    "the request is rejected and the prior state is retained",
                    {
                        "movement_id": movement_id,
                        "batch_id": batch_id,
                        "quantity": quantity,
                    },
                )

            material = self._material_condition_map(conn, work_order_id, model_after, analysis_after)
            invalidated = self._invalidate_acceptances_lost_material(conn, work_order_id, material)
            evidence_row = conn.execute(
                "SELECT * FROM paving_evidence WHERE id = ?", (evidence_pk,)
            ).fetchone()
            response_data = {
                "evidence": dict(evidence_row),
                "invalidated_acceptance_ids": invalidated,
                "work_order": self._snapshot(conn, work_order_id, model_after, analysis_after, material),
            }
            self._store_op(conn, work_order_id, operation_id, OP_ADD_EVIDENCE, request_hash, response_data)
            return response_data

    def revoke_evidence(self, work_order_id: str, evidence_id: str, payload: Mapping[str, Any]) -> Dict[str, Any]:
        operation_id = require_text(payload, "operation_id")
        request_hash = canonical_hash(payload)
        note = payload.get("note") if isinstance(payload.get("note"), str) else None

        with self.db.transaction() as conn:
            self._load_work_order(conn, work_order_id)
            replay = self._op_replay(conn, work_order_id, operation_id, OP_REVOKE_EVIDENCE, request_hash)
            if replay is not None:
                return replay

            row = conn.execute(
                "SELECT * FROM paving_evidence WHERE id = ? AND work_order_id = ?",
                (evidence_id, work_order_id),
            ).fetchone()
            if row is None:
                raise ApiError(404, "PAVING_EVIDENCE_NOT_FOUND", f"evidence '{evidence_id}' does not exist")
            if row["status"] == REVOKED_EVIDENCE:
                raise ApiError(
                    409, "PAVING_EVIDENCE_ALREADY_REVOKED",
                    f"evidence '{evidence_id}' is already revoked",
                )

            ts = utc_now()
            conn.execute(
                """
                UPDATE paving_evidence
                SET status = 'REVOKED', revoked_at = ?, revoke_operation_id = ?
                WHERE id = ?
                """,
                (ts, operation_id, evidence_id),
            )
            # Removing a constraint can never make the record infeasible.
            model_after = self._load_model(conn, work_order_id)
            analysis_after = self._analyze(model_after)
            material = self._material_condition_map(conn, work_order_id, model_after, analysis_after)
            invalidated = self._invalidate_acceptances_lost_material(conn, work_order_id, material)
            updated = conn.execute("SELECT * FROM paving_evidence WHERE id = ?", (evidence_id,)).fetchone()
            response_data = {
                "evidence": dict(updated),
                "invalidated_acceptance_ids": invalidated,
                "work_order": self._snapshot(conn, work_order_id, model_after, analysis_after, material),
            }
            self._store_op(conn, work_order_id, operation_id, OP_REVOKE_EVIDENCE, request_hash, response_data)
            return response_data

    # ------------------------------------------------------------ batches

    def set_batch_status(self, work_order_id: str, batch_id: str, payload: Mapping[str, Any]) -> Dict[str, Any]:
        operation_id = require_text(payload, "operation_id")
        request_hash = canonical_hash(payload)
        new_status = normalize_batch_status(payload.get("status"))

        with self.db.transaction() as conn:
            self._load_work_order(conn, work_order_id)
            replay = self._op_replay(conn, work_order_id, operation_id, OP_BATCH_STATUS, request_hash)
            if replay is not None:
                return replay

            batch = self._load_batch(conn, work_order_id, batch_id)
            previous_status = batch["status"]
            ts = utc_now()
            if previous_status != new_status:
                conn.execute(
                    "UPDATE paving_batches SET status = ?, updated_at = ? "
                    "WHERE work_order_id = ? AND batch_id = ?",
                    (new_status, ts, work_order_id, batch_id),
                )

            model_after = self._load_model(conn, work_order_id)
            analysis_after = self._analyze(model_after)
            material = self._material_condition_map(conn, work_order_id, model_after, analysis_after)
            invalidated = self._invalidate_acceptances_lost_material(conn, work_order_id, material)
            updated_batch = conn.execute(
                "SELECT * FROM paving_batches WHERE work_order_id = ? AND batch_id = ?",
                (work_order_id, batch_id),
            ).fetchone()
            response_data = {
                "batch": dict(updated_batch),
                "previous_status": previous_status,
                "invalidated_acceptance_ids": invalidated,
                "work_order": self._snapshot(conn, work_order_id, model_after, analysis_after, material),
            }
            self._store_op(conn, work_order_id, operation_id, OP_BATCH_STATUS, request_hash, response_data)
            return response_data

    # ------------------------------------------------------------- queries

    def list_work_orders(self) -> List[Dict[str, Any]]:
        conn = self.db.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM paving_work_orders ORDER BY created_at, id"
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def _snapshot(
        self,
        conn: sqlite3.Connection,
        work_order_id: str,
        model: Mapping[str, Any],
        analysis: Analysis,
        material: Mapping[int, Mapping[str, Any]],
    ) -> Dict[str, Any]:
        work_order = conn.execute(
            "SELECT * FROM paving_work_orders WHERE id = ?", (work_order_id,)
        ).fetchone()

        stack_totals: Dict[str, int] = {}
        for loc in model["stack_locs"]:
            stack_totals[loc[1]] = int(analysis.physical_totals.get(loc, 0))

        meters_out = [material[m] for m in model["meter_ids"]]

        # All evidence rows (including revoked) for the audit trail.
        all_evidence_rows = conn.execute(
            "SELECT * FROM paving_evidence WHERE work_order_id = ? ORDER BY id",
            (work_order_id,),
        ).fetchall()

        initial_stock = [
            {
                "batch_id": row["batch_id"],
                "stack_id": row["stack_id"],
                "quantity": int(row["quantity"]),
            }
            for row in conn.execute(
                "SELECT * FROM paving_initial_stock WHERE work_order_id = ? ORDER BY id",
                (work_order_id,),
            ).fetchall()
        ]

        return {
            "work_order": dict(work_order),
            "limits": {
                "max_stacks": MAX_STACKS,
                "max_batches": MAX_BATCHES,
                "max_slabs": MAX_SLABS,
            },
            "stacks": [
                {
                    "stack_id": row["stack_id"],
                    "label": row["label"],
                    "physical_total": stack_totals.get(row["stack_id"], 0),
                }
                for row in model["stacks"]
            ],
            "meters": meters_out,
            "batches": [
                {
                    "batch_id": row["batch_id"],
                    "label": row["label"],
                    "status": row["status"],
                    "released": row["status"] == RELEASED,
                }
                for row in model["batches"]
            ],
            "initial_stock": initial_stock,
            "movements": model["movement_rows"],
            "evidence": [dict(r) for r in all_evidence_rows],
            "installed_meters": [
                {
                    "meter": int(m),
                    "possible_batch_ids": list(analysis.possible_batches.get(m, ())),
                    "unreleased_min": analysis.unreleased_per_meter.get(m, {"min": 0})["min"],
                    "unreleased_max": analysis.unreleased_per_meter.get(m, {"max": 0})["max"],
                }
                for m in analysis.installed_meters
            ],
            "unreleased_installed": {
                "min": analysis.unreleased_min,
                "max": analysis.unreleased_max,
            },
            # Worst-case number of replacement slabs the authority must prepare.
            "max_replacement_slabs": analysis.unreleased_max,
            "feasible": analysis.feasible,
            "released_batch_ids": list(model["released"]),
            "snapshot_at": utc_now(),
        }

    def get_work_order(self, work_order_id: str) -> Dict[str, Any]:
        conn = self.db.connect()
        try:
            conn.execute("BEGIN")
            try:
                self._load_work_order(conn, work_order_id)
                model = self._load_model(conn, work_order_id)
                analysis = self._analyze(model)
                material = self._material_condition_map(conn, work_order_id, model, analysis)
                snapshot = self._snapshot(conn, work_order_id, model, analysis, material)
                conn.execute("COMMIT")
                return snapshot
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        finally:
            conn.close()

    # ------------------------------------------- material condition provider

    def work_order_managing_meter(self, conn: sqlite3.Connection, meter: int) -> Optional[str]:
        row = conn.execute(
            "SELECT work_order_id FROM paving_meters WHERE meter = ?", (meter,)
        ).fetchone()
        return None if row is None else row["work_order_id"]

    def material_condition(self, conn: sqlite3.Connection, meter: int) -> Optional[Dict[str, Any]]:
        """Return material-condition info for a managed meter, else ``None``.

        Runs on a caller-owned connection so the road service can evaluate it
        inside its own acceptance/snapshot transactions.
        """
        work_order_id = self.work_order_managing_meter(conn, meter)
        if work_order_id is None:
            return None
        model = self._load_model(conn, work_order_id)
        analysis = self._analyze(model)
        material = self._material_condition_map(conn, work_order_id, model, analysis)
        info = dict(material[meter])
        info["work_order_id"] = work_order_id
        return info
