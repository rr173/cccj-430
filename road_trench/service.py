"""Business logic and durable accounting for the shared trench backend."""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .errors import ApiError
from .storage import Database

DEFAULT_GUARANTEE_PER_METER = 100
MAX_INTERVAL_METERS = 10_000


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def require_int(payload: Dict[str, Any], name: str, *, default: Optional[int] = None) -> int:
    if name not in payload or payload[name] is None:
        if default is not None:
            return default
        raise ApiError(400, "VALIDATION_ERROR", f"missing integer field '{name}'")
    value = payload[name]
    if not _is_int(value):
        raise ApiError(400, "VALIDATION_ERROR", f"field '{name}' must be an integer")
    return int(value)


def optional_int(payload: Dict[str, Any], name: str) -> Optional[int]:
    if name not in payload or payload[name] is None:
        return None
    value = payload[name]
    if not _is_int(value):
        raise ApiError(400, "VALIDATION_ERROR", f"field '{name}' must be an integer")
    return int(value)


def require_string(payload: Dict[str, Any], name: str, *, default: Optional[str] = None) -> str:
    value = payload.get(name, default)
    if value is None or not isinstance(value, str) or not value.strip():
        raise ApiError(400, "VALIDATION_ERROR", f"missing non-empty string field '{name}'")
    return value.strip()


def optional_float(payload: Dict[str, Any], name: str) -> Optional[float]:
    if name not in payload or payload[name] is None:
        return None
    value = payload[name]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ApiError(400, "VALIDATION_ERROR", f"field '{name}' must be a number")
    result = float(value)
    if result < 0:
        raise ApiError(400, "VALIDATION_ERROR", f"field '{name}' must be non-negative")
    return result


def parse_interval(payload: Dict[str, Any]) -> tuple[int, int]:
    start = require_int(payload, "start_m") if "start_m" in payload else require_int(payload, "start")
    end = require_int(payload, "end_m") if "end_m" in payload else require_int(payload, "end")
    if start < 0:
        raise ApiError(400, "VALIDATION_ERROR", "start_m must be >= 0")
    if end <= start:
        raise ApiError(400, "VALIDATION_ERROR", "half-open interval requires end_m > start_m")
    if end - start > MAX_INTERVAL_METERS:
        raise ApiError(400, "VALIDATION_ERROR", f"interval is too long (max {MAX_INTERVAL_METERS}m)")
    return start, end


def normalize_inspection_result(value: str) -> str:
    token = str(value or "").strip().upper().replace("-", "_").replace(" ", "_")
    clear_values = {"CLEAR", "NO_SETTLEMENT", "NO_UNRESOLVED_SETTLEMENT", "PASS", "OK", "CLEARED"}
    unresolved_values = {
        "SETTLEMENT_UNRESOLVED",
        "UNRESOLVED_SETTLEMENT",
        "UNRESOLVED",
        "SETTLEMENT",
        "SETTLEMENT_FOUND",
        "FAIL",
        "FOUND",
    }
    if token in clear_values:
        return "CLEAR"
    if token in unresolved_values:
        return "SETTLEMENT_UNRESOLVED"
    raise ApiError(400, "VALIDATION_ERROR", f"unknown inspection result '{value}'")


def normalize_responsibility(value: Optional[str]) -> str:
    if value is None:
        return "UNCONFIRMED"
    token = str(value).strip().upper().replace("-", "_").replace(" ", "_")
    if token in {"CONTRACTOR", "TEAM", "CONTRACTOR_RESPONSIBILITY"}:
        return "CONTRACTOR"
    if token in {"PUBLIC_FOUNDATION", "PUBLIC", "PUBLIC_GROUND", "PUBLIC_FOUNDATION_SETTLEMENT"}:
        return "PUBLIC_FOUNDATION"
    if token in {"UNCONFIRMED", "NONE", "UNASSIGNED"}:
        return "UNCONFIRMED"
    raise ApiError(400, "VALIDATION_ERROR", f"unknown responsibility '{value}'")


def normalize_review_decision(target_type: str, value: str) -> str:
    token = str(value or "").strip().upper().replace("-", "_").replace(" ", "_")
    uphold = {"UPHOLD", "MAINTAIN", "CONFIRM", "KEEP"}
    if token in uphold:
        return "UPHOLD"
    if target_type == "INSPECTION":
        if token in {
            "OVERTURN_FALSE_ALARM",
            "FALSE_ALARM",
            "OVERTURN_INSPECTION",
            "OVERTURN",
            "REVERSE",
        }:
            return "OVERTURN_FALSE_ALARM"
    else:
        if token in {
            "OVERTURN_TO_PUBLIC",
            "REASSIGN_PUBLIC",
            "PUBLIC_FOUNDATION",
            "PUBLIC",
            "OVERTURN_CONTRACTOR_TO_PUBLIC",
        }:
            return "OVERTURN_TO_PUBLIC"
        if token in {
            "OVERTURN_INVALID",
            "OVERTURN_CONTRACTOR",
            "OVERTURN",
            "REVERSE",
            "INVALID",
        }:
            return "OVERTURN_INVALID"
    raise ApiError(400, "VALIDATION_ERROR", f"unknown review decision '{value}'")


def row_to_dict(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    return dict(row) if row is not None else None


def rows_to_dicts(rows: List[sqlite3.Row]) -> List[Dict[str, Any]]:
    return [dict(row) for row in rows]


class RoadService:
    def __init__(self, db_path: str, rate_per_meter: int = DEFAULT_GUARANTEE_PER_METER):
        self.db = Database(db_path)
        self.rate = int(rate_per_meter)
        if self.rate <= 0:
            raise ValueError("rate_per_meter must be positive")
        self.db.init_schema()
        # Optional paving subsystem; attached after construction via set_paving_service.
        self.paving: Any = None

    def close(self) -> None:
        # Connections are short-lived; this hook exists for tests/processes.
        return None

    # ------------------------------------------------------------------ utils

    def _contractor(self, conn: sqlite3.Connection, contractor_id: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM contractors WHERE id = ?", (contractor_id,)
        ).fetchone()
        if row is None:
            raise ApiError(404, "CONTRACTOR_NOT_FOUND", f"contractor '{contractor_id}' does not exist")
        return row

    def _add_ledger(
        self,
        conn: sqlite3.Connection,
        contractor_id: str,
        meter: int,
        entry_type: str,
        amount: int,
        ref_type: Optional[str] = None,
        ref_id: Optional[str] = None,
        note: str = "",
    ) -> None:
        if amount < 0:
            raise RuntimeError("ledger amounts must be non-negative")
        conn.execute(
            """
            INSERT INTO ledger_entries
                (created_at, contractor_id, meter, entry_type, amount,
                 ref_type, ref_id, note)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (utc_now(), contractor_id, meter, entry_type, amount, ref_type, ref_id, note),
        )

    def _ensure_guarantee_account(
        self, conn: sqlite3.Connection, contractor_id: str, meter: int, ts: str
    ) -> sqlite3.Row:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO meter_guarantees
                (contractor_id, meter, rate_per_meter, original_amount,
                 held_amount, released_amount, frozen_amount,
                 created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 0, 0, ?, ?)
            """,
            (contractor_id, meter, self.rate, self.rate, self.rate, ts, ts),
        )
        if cur.rowcount and cur.rowcount > 0:
            self._add_ledger(
                conn,
                contractor_id,
                meter,
                "ORIGINAL_HOLD",
                self.rate,
                "OCCUPANCY",
                None,
                "Original per-meter performance guarantee withheld at occupation",
            )
        row = conn.execute(
            "SELECT * FROM meter_guarantees WHERE contractor_id = ? AND meter = ?",
            (contractor_id, meter),
        ).fetchone()
        if row is None:  # pragma: no cover - schema guarantees this
            raise RuntimeError("guarantee account was not created")
        return row

    def _active_reopenings(self, conn: sqlite3.Connection, start: int, end: int):
        return conn.execute(
            """
            SELECT * FROM reopenings
            WHERE status = 'OPEN' AND start_m < ? AND ? < end_m
            ORDER BY created_at, id
            """,
            (end, start),
        ).fetchall()

    # ---------------------------------------------------- paving material hooks

    def set_paving_service(self, paving: Any) -> None:
        """Wire the optional paving subsystem used for material conditions."""
        self.paving = paving

    def _paving(self) -> Optional[Any]:
        return getattr(self, "paving", None)

    def set_permit_service(self, permit: Any) -> None:
        """Wire the optional closure-permit subsystem used for active closures."""
        self.permit = permit

    def _permit(self) -> Optional[Any]:
        return getattr(self, "permit", None)

    def valid_acceptance_covers(self, conn: sqlite3.Connection, meter: int) -> bool:
        row = conn.execute(
            """
            SELECT 1 FROM acceptances
            WHERE status = 'VALID' AND start_m <= ? AND end_m > ?
            LIMIT 1
            """,
            (meter, meter),
        ).fetchone()
        return row is not None

    def invalidate_acceptances_for_meters(
        self,
        conn: sqlite3.Connection,
        meters: List[int],
        *,
        reason: str,
        source_type: str,
        source_id: str,
    ) -> List[str]:
        """Invalidate every VALID acceptance covering any of ``meters``.

        Runs inside the caller's write transaction (paving mutations call it
        within their own ``BEGIN IMMEDIATE`` block) and mirrors the inspection
        invalidation: the acceptance becomes INVALID and its opening plan is
        immediately invalidated, while historical road events and guarantee
        ledger entries are deliberately preserved.
        """
        if not meters:
            return []
        invalidated: List[str] = []
        ts = utc_now()
        acceptance_rows = conn.execute(
            f"""
            SELECT DISTINCT id FROM acceptances
            WHERE status = 'VALID'
              AND ({' OR '.join('(start_m <= ? AND end_m > ?)' for _ in meters)})
            ORDER BY created_at, id
            """,
            [value for meter in meters for value in (meter, meter)],
        ).fetchall()
        for row in acceptance_rows:
            acceptance_id = row["id"]
            conn.execute(
                """
                UPDATE acceptances
                SET status = 'INVALID', invalid_reason = ?, invalidated_at = ?
                WHERE id = ?
                """,
                (reason, ts, acceptance_id),
            )
            conn.execute(
                """
                UPDATE opening_plans
                SET status = 'INVALID', invalidated_at = ?, invalid_reason = ?
                WHERE acceptance_id = ?
                  AND status IN ('PLANNED', 'OPENED', 'CLOSED')
                """,
                (ts, reason, acceptance_id),
            )
            invalidated.append(acceptance_id)
        return invalidated

    # ------------------------------------------------------------ idempotency

    def idempotency_replay(
        self, key: str, request_hash: str
    ) -> Optional[Dict[str, Any]]:
        conn = self.db.connect()
        try:
            row = conn.execute(
                "SELECT status, response_body, request_hash FROM idempotency_records WHERE key = ?",
                (key,),
            ).fetchone()
            if row is None:
                return None
            if row["request_hash"] != request_hash:
                raise ApiError(
                    409,
                    "IDEMPOTENCY_CONFLICT",
                    "same Idempotency-Key was used with a different request body",
                )
            return {"status": row["status"], "body": json.loads(row["response_body"])}
        finally:
            conn.close()

    def store_idempotency(
        self, key: str, request_hash: str, status: int, body: Dict[str, Any]
    ) -> None:
        conn = self.db.connect()
        try:
            conn.execute(
                """
                INSERT OR REPLACE INTO idempotency_records
                    (key, request_hash, status, response_body, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (key, request_hash, status, json.dumps(body, ensure_ascii=False), utc_now()),
            )
            conn.commit()
        finally:
            conn.close()

    # ------------------------------------------------------------- contractors

    def create_contractor(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        cid = payload.get("id") or new_id("C")
        if not isinstance(cid, str) or not cid.strip():
            raise ApiError(400, "VALIDATION_ERROR", "contractor id must be a string")
        name = require_string(payload, "name")
        ts = utc_now()
        try:
            with self.db.transaction() as conn:
                conn.execute(
                    "INSERT INTO contractors(id, name, created_at) VALUES (?, ?, ?)",
                    (cid, name, ts),
                )
                row = conn.execute("SELECT * FROM contractors WHERE id = ?", (cid,)).fetchone()
                return {"contractor": row_to_dict(row)}
        except sqlite3.IntegrityError as exc:
            raise ApiError(409, "CONTRACTOR_EXISTS", f"contractor id '{cid}' already exists") from exc

    def list_contractors(self) -> List[Dict[str, Any]]:
        conn = self.db.connect()
        try:
            return rows_to_dicts(
                conn.execute("SELECT * FROM contractors ORDER BY created_at, id").fetchall()
            )
        finally:
            conn.close()

    # ------------------------------------------------------------ occupancies

    def create_occupancy(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        contractor_id = require_string(payload, "contractor_id")
        start, end = parse_interval(payload)
        oid = payload.get("id") or new_id("OCC")
        if not isinstance(oid, str) or not oid.strip():
            raise ApiError(400, "VALIDATION_ERROR", "occupancy id must be a string")
        idem_key = payload.get("idempotency_key")
        ts = utc_now()

        try:
            with self.db.transaction() as conn:
                self._contractor(conn, contractor_id)
                conn.execute(
                    """
                    INSERT INTO occupancies
                        (id, contractor_id, start_m, end_m, status,
                         idempotency_key, created_at)
                    VALUES (?, ?, ?, ?, 'GRANTED', ?, ?)
                    """,
                    (oid, contractor_id, start, end, idem_key, ts),
                )
                conn.executemany(
                    """
                    INSERT INTO occupancy_meters(occupancy_id, contractor_id, meter)
                    VALUES (?, ?, ?)
                    """,
                    [(oid, contractor_id, meter) for meter in range(start, end)],
                )

                accounts = []
                for meter in range(start, end):
                    account = self._ensure_guarantee_account(conn, contractor_id, meter, ts)
                    accounts.append(dict(account))

                occupancy = conn.execute(
                    "SELECT * FROM occupancies WHERE id = ?", (oid,)
                ).fetchone()
                return {
                    "occupancy": dict(occupancy),
                    "meters": list(range(start, end)),
                    "guarantee_accounts": accounts,
                    "guarantee_withheld": sum(a["held_amount"] for a in accounts),
                }
        except sqlite3.IntegrityError as exc:
            raise ApiError(
                409,
                "OCCUPANCY_DUPLICATE",
                "occupancy id or idempotency key already exists",
            ) from exc

    def list_occupancies(self, contractor_id: Optional[str] = None) -> List[Dict[str, Any]]:
        conn = self.db.connect()
        try:
            if contractor_id:
                rows = conn.execute(
                    """
                    SELECT o.*, c.name AS contractor_name
                    FROM occupancies o JOIN contractors c ON c.id = o.contractor_id
                    WHERE o.contractor_id = ?
                    ORDER BY o.created_at, o.id
                    """,
                    (contractor_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT o.*, c.name AS contractor_name
                    FROM occupancies o JOIN contractors c ON c.id = o.contractor_id
                    ORDER BY o.created_at, o.id
                    """
                ).fetchall()
            return rows_to_dicts(rows)
        finally:
            conn.close()

    # ------------------------------------------------------------ completions

    def create_completion(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        contractor_id = require_string(payload, "contractor_id")
        start, end = parse_interval(payload)
        retest = optional_float(payload, "retest_value")
        if retest is None:
            raise ApiError(400, "VALIDATION_ERROR", "retest_value is required")
        report_id = payload.get("id") or new_id("CMP")
        occupancy_id = payload.get("occupancy_id")
        note = payload.get("note")
        idem_key = payload.get("idempotency_key")
        ts = utc_now()

        try:
            with self.db.transaction() as conn:
                self._contractor(conn, contractor_id)
                if occupancy_id is not None:
                    occ = conn.execute(
                        "SELECT * FROM occupancies WHERE id = ?", (occupancy_id,)
                    ).fetchone()
                    if occ is None:
                        raise ApiError(404, "OCCUPANCY_NOT_FOUND", f"occupancy '{occupancy_id}' not found")
                    if occ["contractor_id"] != contractor_id:
                        raise ApiError(
                            400,
                            "VALIDATION_ERROR",
                            "occupancy_id belongs to another contractor",
                        )
                conn.execute(
                    """
                    INSERT INTO completion_reports
                        (id, contractor_id, occupancy_id, start_m, end_m,
                         retest_value, note, idempotency_key, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        report_id,
                        contractor_id,
                        occupancy_id,
                        start,
                        end,
                        retest,
                        note,
                        idem_key,
                        ts,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM completion_reports WHERE id = ?", (report_id,)
                ).fetchone()
                return {"completion": dict(row)}
        except sqlite3.IntegrityError as exc:
            raise ApiError(409, "COMPLETION_DUPLICATE", "completion id or idempotency key already exists") from exc

    def list_completions(self, contractor_id: Optional[str] = None) -> List[Dict[str, Any]]:
        conn = self.db.connect()
        try:
            if contractor_id:
                rows = conn.execute(
                    """
                    SELECT cr.*, c.name AS contractor_name
                    FROM completion_reports cr JOIN contractors c ON c.id = cr.contractor_id
                    WHERE cr.contractor_id = ?
                    ORDER BY cr.created_at, cr.id
                    """,
                    (contractor_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT cr.*, c.name AS contractor_name
                    FROM completion_reports cr JOIN contractors c ON c.id = cr.contractor_id
                    ORDER BY cr.created_at, cr.id
                    """
                ).fetchall()
            return rows_to_dicts(rows)
        finally:
            conn.close()

    # ------------------------------------------------------------- inspections

    def _invalidate_acceptances_for_inspection(
        self, conn: sqlite3.Connection, inspection: sqlite3.Row
    ) -> List[str]:
        overlapping = conn.execute(
            """
            SELECT id FROM acceptances
            WHERE status = 'VALID'
              AND start_m < ? AND ? < end_m
            ORDER BY created_at, id
            """,
            (inspection["end_m"], inspection["start_m"]),
        ).fetchall()
        ids = [row["id"] for row in overlapping]
        reason = "LATE_UNRESOLVED_SETTLEMENT_INSPECTION"
        for acceptance_id in ids:
            conn.execute(
                """
                UPDATE acceptances
                SET status = 'INVALID',
                    invalid_reason = ?,
                    invalidated_by_inspection_id = ?,
                    invalidated_inspection_seq = ?,
                    invalidated_at = ?
                WHERE id = ?
                """,
                (
                    reason,
                    inspection["id"],
                    inspection["seq"],
                    utc_now(),
                    acceptance_id,
                ),
            )
            conn.execute(
                """
                UPDATE opening_plans
                SET status = 'INVALID', invalidated_at = ?, invalid_reason = ?
                WHERE acceptance_id = ?
                  AND status IN ('PLANNED', 'OPENED', 'CLOSED')
                """,
                (utc_now(), reason, acceptance_id),
            )
        return ids

    def create_inspection(
        self, payload: Dict[str, Any], corrects_id: Optional[str] = None
    ) -> Dict[str, Any]:
        inspector = require_string(payload, "inspector")
        result = normalize_inspection_result(require_string(payload, "result"))
        settlement_mm = optional_float(payload, "settlement_mm")
        note = payload.get("note")
        inspection_id = payload.get("id") or new_id("INS")
        idem_key = payload.get("idempotency_key")
        ts = utc_now()

        with self.db.transaction() as conn:
            original = None
            if corrects_id is not None:
                original = conn.execute(
                    "SELECT * FROM inspections WHERE id = ?", (corrects_id,)
                ).fetchone()
                if original is None:
                    raise ApiError(404, "INSPECTION_NOT_FOUND", f"inspection '{corrects_id}' not found")

            if "start_m" in payload or "start" in payload or original is None:
                start, end = parse_interval(payload)
            else:
                start, end = original["start_m"], original["end_m"]

            cur = conn.execute(
                """
                INSERT INTO inspections
                    (id, start_m, end_m, result, settlement_mm, inspector,
                     note, status, corrects_id, idempotency_key, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'VALID', ?, ?, ?)
                """,
                (
                    inspection_id,
                    start,
                    end,
                    result,
                    settlement_mm,
                    inspector,
                    note,
                    corrects_id,
                    idem_key,
                    ts,
                ),
            )
            inspection_seq = int(cur.lastrowid)
            row = conn.execute(
                "SELECT * FROM inspections WHERE id = ?", (inspection_id,)
            ).fetchone()

            superseded_id = None
            if corrects_id is not None:
                conn.execute(
                    "UPDATE inspections SET status = 'SUPERSEDED' WHERE id = ? AND status = 'VALID'",
                    (corrects_id,),
                )
                superseded_id = corrects_id

            invalidated = []
            if result == "SETTLEMENT_UNRESOLVED":
                invalidated = self._invalidate_acceptances_for_inspection(conn, row)

            return {
                "inspection": dict(row),
                "superseded_inspection_id": superseded_id,
                "invalidated_acceptance_ids": invalidated,
                "revalidation_required": bool(invalidated),
            }

    def correct_inspection(self, inspection_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self.create_inspection(payload, corrects_id=inspection_id)

    def list_inspections(self) -> List[Dict[str, Any]]:
        conn = self.db.connect()
        try:
            return rows_to_dicts(
                conn.execute("SELECT * FROM inspections ORDER BY seq DESC").fetchall()
            )
        finally:
            conn.close()

    # -------------------------------------------------------------- acceptances

    def _acceptance_issues(
        self, conn: sqlite3.Connection, start: int, end: int
    ) -> List[Dict[str, Any]]:
        issues: List[Dict[str, Any]] = []

        occupant_rows = conn.execute(
            """
            SELECT DISTINCT om.contractor_id, c.name AS contractor_name
            FROM occupancy_meters om
            JOIN occupancies o ON o.id = om.occupancy_id
            JOIN contractors c ON c.id = om.contractor_id
            WHERE om.meter >= ? AND om.meter < ? AND o.status = 'GRANTED'
            ORDER BY om.contractor_id
            """,
            (start, end),
        ).fetchall()
        if not occupant_rows:
            issues.append(
                {"code": "NO_AUTHORIZED_OCCUPANTS", "message": "interval has no granted occupancy"}
            )

        for meter in range(start, end):
            team_rows = conn.execute(
                """
                SELECT DISTINCT om.contractor_id
                FROM occupancy_meters om
                JOIN occupancies o ON o.id = om.occupancy_id
                WHERE om.meter = ? AND o.status = 'GRANTED'
                ORDER BY om.contractor_id
                """,
                (meter,),
            ).fetchall()

            for team in team_rows:
                contractor_id = team["contractor_id"]
                completed = conn.execute(
                    """
                    SELECT 1 FROM completion_reports
                    WHERE contractor_id = ? AND start_m <= ? AND end_m > ?
                    LIMIT 1
                    """,
                    (contractor_id, meter, meter),
                ).fetchone()
                if completed is None:
                    issues.append(
                        {
                            "code": "MISSING_COMPLETION",
                            "meter": meter,
                            "contractor_id": contractor_id,
                            "message": f"contractor {contractor_id} has no completion covering meter {meter}",
                        }
                    )

            unresolved = conn.execute(
                """
                SELECT id, inspector, settlement_mm
                FROM inspections
                WHERE status = 'VALID'
                  AND result = 'SETTLEMENT_UNRESOLVED'
                  AND start_m <= ? AND end_m > ?
                ORDER BY seq DESC
                LIMIT 1
                """,
                (meter, meter),
            ).fetchone()
            if unresolved is not None:
                issues.append(
                    {
                        "code": "UNRESOLVED_SETTLEMENT",
                        "meter": meter,
                        "inspection_id": unresolved["id"],
                        "message": f"valid unresolved settlement inspection covers meter {meter}",
                    }
                )

            floor_row = conn.execute(
                """
                SELECT MAX(insp.seq) AS floor_seq
                FROM acceptances acc
                JOIN inspections insp ON insp.id = acc.invalidated_by_inspection_id
                WHERE acc.status = 'INVALID'
                  AND acc.invalidated_by_inspection_id IS NOT NULL
                  AND insp.start_m <= ? AND insp.end_m > ?
                """,
                (meter, meter),
            ).fetchone()
            floor_seq = int(floor_row["floor_seq"] or -1)
            clear = conn.execute(
                """
                SELECT id, inspector
                FROM inspections
                WHERE status = 'VALID'
                  AND result = 'CLEAR'
                  AND start_m <= ? AND end_m > ?
                  AND seq > ?
                ORDER BY seq DESC
                LIMIT 1
                """,
                (meter, meter, floor_seq),
            ).fetchone()
            if clear is None:
                issues.append(
                    {
                        "code": "MISSING_FRESH_CLEAR_INSPECTION",
                        "meter": meter,
                        "revalidation_floor_seq": floor_seq,
                        "message": (
                            f"meter {meter} needs a valid clear inspection "
                            "after the latest acceptance invalidation"
                            if floor_seq >= 0
                            else f"meter {meter} has no valid clear inspection"
                        ),
                    }
                )

            # Precast-slab material condition: a meter managed by a paving work
            # order is acceptable only when a slab is installed and every batch
            # that could plausibly be installed there has been released.
            paving = self._paving()
            if paving is not None:
                material = paving.material_condition(conn, meter)
                if material is not None and not material["satisfied"]:
                    issues.append(
                        {
                            "code": "PAVING_MATERIAL_NOT_READY",
                            "meter": meter,
                            "work_order_id": material["work_order_id"],
                            "installed": material["installed"],
                            "possible_batch_ids": material["possible_batch_ids"],
                            "blocking_batch_ids": material["blocking_batch_ids"],
                            "message": (
                                f"meter {meter} has no installed slab"
                                if not material["installed"]
                                else f"meter {meter} may hold an unreleased slab batch: "
                                f"{material['blocking_batch_ids']}"
                            ),
                        }
                    )

        reopenings = self._active_reopenings(conn, start, end)
        for reopening in reopenings:
            issues.append(
                {
                    "code": "ACTIVE_REOPENING",
                    "reopening_id": reopening["id"],
                    "defect_id": reopening["defect_id"],
                    "reason": reopening["reason"],
                    "message": f"confirmed reopening {reopening['id']} blocks acceptance",
                }
            )

        return issues

    def create_acceptance(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        start, end = parse_interval(payload)
        acceptance_id = payload.get("id") or new_id("ACC")
        approver = payload.get("approver") or "road-authority"
        idem_key = payload.get("idempotency_key")
        ts = utc_now()

        try:
            with self.db.transaction() as conn:
                issues = self._acceptance_issues(conn, start, end)
                if issues:
                    raise ApiError(
                        409,
                        "ACCEPTANCE_NOT_READY",
                        "acceptance prerequisites are not satisfied",
                        {"issues": issues},
                    )

                conn.execute(
                    """
                    INSERT INTO acceptances
                        (id, start_m, end_m, approver, status,
                         idempotency_key, created_at)
                    VALUES (?, ?, ?, ?, 'VALID', ?, ?)
                    """,
                    (acceptance_id, start, end, approver, idem_key, ts),
                )
                plan_id = f"PLAN-{acceptance_id}"
                conn.execute(
                    """
                    INSERT INTO opening_plans
                        (id, acceptance_id, start_m, end_m, status, created_at)
                    VALUES (?, ?, ?, ?, 'PLANNED', ?)
                    """,
                    (plan_id, acceptance_id, start, end, ts),
                )

                releases: List[Dict[str, Any]] = []
                meter_teams = conn.execute(
                    """
                    SELECT DISTINCT om.meter, om.contractor_id
                    FROM occupancy_meters om
                    JOIN occupancies o ON o.id = om.occupancy_id
                    WHERE om.meter >= ? AND om.meter < ? AND o.status = 'GRANTED'
                    ORDER BY om.meter, om.contractor_id
                    """,
                    (start, end),
                ).fetchall()

                for item in meter_teams:
                    meter = int(item["meter"])
                    contractor_id = item["contractor_id"]
                    already = conn.execute(
                        """
                        SELECT id, amount FROM release_allocations
                        WHERE contractor_id = ? AND meter = ?
                        """,
                        (contractor_id, meter),
                    ).fetchone()
                    if already is not None:
                        continue

                    account = self._ensure_guarantee_account(conn, contractor_id, meter, ts)
                    releasable = int(account["held_amount"]) - int(account["frozen_amount"])
                    if releasable <= 0:
                        # A confirmed contractor reopening has frozen the unreleased
                        # guarantee; it must not be released by this acceptance.
                        continue

                    amount = min(releasable, int(account["original_amount"]))
                    conn.execute(
                        """
                        UPDATE meter_guarantees
                        SET held_amount = held_amount - ?,
                            released_amount = released_amount + ?,
                            updated_at = ?
                        WHERE contractor_id = ? AND meter = ?
                        """,
                        (amount, amount, ts, contractor_id, meter),
                    )
                    conn.execute(
                        """
                        INSERT INTO release_allocations
                            (acceptance_id, contractor_id, meter, amount, created_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (acceptance_id, contractor_id, meter, amount, ts),
                    )
                    self._add_ledger(
                        conn,
                        contractor_id,
                        meter,
                        "ORIGINAL_RELEASE",
                        amount,
                        "ACCEPTANCE",
                        acceptance_id,
                        "Segment acceptance released the team-meter guarantee once",
                    )
                    releases.append(
                        {
                            "contractor_id": contractor_id,
                            "meter": meter,
                            "amount": amount,
                            "acceptance_id": acceptance_id,
                        }
                    )

                acceptance = conn.execute(
                    "SELECT * FROM acceptances WHERE id = ?", (acceptance_id,)
                ).fetchone()
                plan = conn.execute(
                    "SELECT * FROM opening_plans WHERE id = ?", (plan_id,)
                ).fetchone()
                return {
                    "acceptance": dict(acceptance),
                    "opening_plan": dict(plan),
                    "releases": releases,
                    "release_count": len(releases),
                }
        except sqlite3.IntegrityError as exc:
            raise ApiError(
                409,
                "ACCEPTANCE_DUPLICATE",
                "acceptance id or idempotency key already exists",
            ) from exc

    def list_acceptances(self) -> List[Dict[str, Any]]:
        conn = self.db.connect()
        try:
            return rows_to_dicts(
                conn.execute("SELECT * FROM acceptances ORDER BY created_at, id").fetchall()
            )
        finally:
            conn.close()

    # ------------------------------------------------------------- road receipts

    def create_road_receipt(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        action = require_string(payload, "action").strip().upper()
        if action not in {"OPEN", "CLOSE"}:
            raise ApiError(400, "VALIDATION_ERROR", "action must be OPEN or CLOSE")
        confirmed_by = require_string(payload, "confirmed_by")
        event_id = payload.get("id") or new_id("EVT")
        idem_key = payload.get("idempotency_key")
        occurred_at = payload.get("occurred_at") or utc_now()
        note = payload.get("note")
        ts = utc_now()

        with self.db.transaction() as conn:
            plan = None
            plan_id = payload.get("plan_id")
            acceptance_id = payload.get("acceptance_id")
            if plan_id:
                plan = conn.execute(
                    "SELECT * FROM opening_plans WHERE id = ?", (plan_id,)
                ).fetchone()
            elif acceptance_id:
                plan = conn.execute(
                    "SELECT * FROM opening_plans WHERE acceptance_id = ?",
                    (acceptance_id,),
                ).fetchone()
            else:
                raise ApiError(400, "VALIDATION_ERROR", "plan_id or acceptance_id is required")
            if plan is None:
                raise ApiError(404, "OPENING_PLAN_NOT_FOUND", "opening plan not found")

            acceptance = conn.execute(
                "SELECT * FROM acceptances WHERE id = ?", (plan["acceptance_id"],)
            ).fetchone()

            if action == "OPEN":
                if acceptance["status"] != "VALID":
                    raise ApiError(
                        409,
                        "ACCEPTANCE_INVALID",
                        "road may not be opened: the related acceptance is invalid",
                        {"acceptance_id": acceptance["id"], "reason": acceptance["invalid_reason"]},
                    )
                reopenings = self._active_reopenings(conn, plan["start_m"], plan["end_m"])
                if reopenings:
                    raise ApiError(
                        409,
                        "REOPEN_ACTIVE",
                        "road may not be opened while a confirmed reopening exists",
                        {"reopening_ids": [r["id"] for r in reopenings]},
                    )
                blocking = conn.execute(
                    """
                    SELECT id FROM inspections
                    WHERE status = 'VALID' AND result = 'SETTLEMENT_UNRESOLVED'
                      AND start_m < ? AND ? < end_m
                    LIMIT 1
                    """,
                    (plan["end_m"], plan["start_m"]),
                ).fetchone()
                if blocking is not None:
                    raise ApiError(
                        409,
                        "UNRESOLVED_SETTLEMENT",
                        "road may not be opened with a valid unresolved settlement inspection",
                        {"inspection_id": blocking["id"]},
                    )

            conn.execute(
                """
                INSERT INTO road_events
                    (id, plan_id, acceptance_id, start_m, end_m, action,
                     confirmed_by, occurred_at, note, idempotency_key, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    plan["id"],
                    plan["acceptance_id"],
                    plan["start_m"],
                    plan["end_m"],
                    action,
                    confirmed_by,
                    occurred_at,
                    note,
                    idem_key,
                    ts,
                ),
            )

            if action == "OPEN" and plan["status"] in {"PLANNED", "OPENED"}:
                conn.execute("UPDATE opening_plans SET status = 'OPENED' WHERE id = ?", (plan["id"],))
            elif action == "CLOSE" and plan["status"] == "OPENED":
                conn.execute("UPDATE opening_plans SET status = 'CLOSED' WHERE id = ?", (plan["id"],))

            event = conn.execute("SELECT * FROM road_events WHERE id = ?", (event_id,)).fetchone()
            updated_plan = conn.execute(
                "SELECT * FROM opening_plans WHERE id = ?", (plan["id"],)
            ).fetchone()
            return {"road_event": dict(event), "opening_plan": dict(updated_plan)}

    # ------------------------------------------------------------------ defects

    def _apply_contractor_responsibility(
        self, conn: sqlite3.Connection, defect: sqlite3.Row, ts: str
    ) -> Dict[str, Any]:
        contractor_id = defect["contractor_id"]
        if not contractor_id:
            raise ApiError(400, "VALIDATION_ERROR", "contractor responsibility requires contractor_id")
        self._contractor(conn, contractor_id)

        charge_rows: List[Dict[str, Any]] = []
        frozen_meters: List[int] = []
        for meter in range(int(defect["start_m"]), int(defect["end_m"])):
            presence = conn.execute(
                """
                SELECT 1 FROM occupancy_meters
                WHERE contractor_id = ? AND meter = ?
                LIMIT 1
                """,
                (contractor_id, meter),
            ).fetchone()
            if presence is None:
                raise ApiError(
                    400,
                    "CONTRACTOR_NOT_OCCUPANT",
                    f"contractor {contractor_id} has no authorized occupation at meter {meter}",
                    {"meter": meter},
                )

            account = self._ensure_guarantee_account(conn, contractor_id, meter, ts)

            # Freeze the unreleased original guarantee.  Frozen amount is a
            # restriction on held_amount, not separate cash.
            desired_frozen = int(account["held_amount"])
            current_frozen = int(account["frozen_amount"])
            if desired_frozen != current_frozen:
                conn.execute(
                    "UPDATE meter_guarantees SET frozen_amount = ?, updated_at = ? "
                    "WHERE contractor_id = ? AND meter = ?",
                    (desired_frozen, ts, contractor_id, meter),
                )
                delta = desired_frozen - current_frozen
                self._add_ledger(
                    conn,
                    contractor_id,
                    meter,
                    "GUARANTEE_FREEZE" if delta > 0 else "GUARANTEE_UNFREEZE",
                    abs(delta),
                    "DEFECT",
                    defect["id"],
                    "Contractor defect freezes unreleased guarantee",
                )
            if desired_frozen > 0:
                frozen_meters.append(meter)

            charge = conn.execute(
                """
                SELECT * FROM additional_charges
                WHERE contractor_id = ? AND meter = ? AND status = 'ACTIVE'
                """,
                (contractor_id, meter),
            ).fetchone()
            if charge is None:
                charge_id = new_id("AC")
                conn.execute(
                    """
                    INSERT INTO additional_charges
                        (id, contractor_id, meter, amount, status,
                         assessed_amount, paid_amount, outstanding_amount,
                         refundable_amount, created_at)
                    VALUES (?, ?, ?, ?, 'ACTIVE', ?, 0, ?, 0, ?)
                    """,
                    (
                        charge_id,
                        contractor_id,
                        meter,
                        self.rate,
                        self.rate,
                        self.rate,
                        ts,
                    ),
                )
                self._add_ledger(
                    conn,
                    contractor_id,
                    meter,
                    "ADDITIONAL_GUARANTEE_ASSESSMENT",
                    self.rate,
                    "ADDITIONAL_CHARGE",
                    charge_id,
                    "One original per-meter guarantee assessed once for valid contractor defects",
                )
                charge = conn.execute(
                    "SELECT * FROM additional_charges WHERE id = ?", (charge_id,)
                ).fetchone()
            else:
                charge_id = charge["id"]

            conn.execute(
                """
                INSERT OR IGNORE INTO additional_charge_links
                    (charge_id, defect_id, contractor_id, meter, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (charge_id, defect["id"], contractor_id, meter, ts),
            )
            charge_rows.append(dict(charge))

        return {
            "additional_charges": charge_rows,
            "frozen_meters": frozen_meters,
            "additional_amount_total": sum(int(c["amount"]) for c in charge_rows),
        }

    def _ensure_reopening(
        self, conn: sqlite3.Connection, defect: sqlite3.Row, ts: str
    ) -> sqlite3.Row:
        existing = conn.execute(
            "SELECT * FROM reopenings WHERE defect_id = ?", (defect["id"],)
        ).fetchone()
        if existing is not None:
            return existing
        reopening_id = f"REOP-{defect['id']}"
        conn.execute(
            """
            INSERT INTO reopenings
                (id, defect_id, start_m, end_m, reason, contractor_id,
                 status, created_at, confirmed_at)
            VALUES (?, ?, ?, ?, ?, ?, 'OPEN', ?, ?)
            """,
            (
                reopening_id,
                defect["id"],
                defect["start_m"],
                defect["end_m"],
                defect["responsibility"],
                defect["contractor_id"],
                ts,
                ts,
            ),
        )
        return conn.execute("SELECT * FROM reopenings WHERE id = ?", (reopening_id,)).fetchone()

    def create_defect(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        defect_id = payload.get("id") or new_id("DEF")
        start, end = parse_interval(payload)
        responsibility = normalize_responsibility(payload.get("responsibility"))
        contractor_id = payload.get("contractor_id")
        if responsibility == "CONTRACTOR":
            if not contractor_id or not isinstance(contractor_id, str):
                raise ApiError(400, "VALIDATION_ERROR", "contractor_id is required for CONTRACTOR responsibility")
        else:
            contractor_id = None
        title = payload.get("title")
        description = payload.get("description")
        confirmed_by = payload.get("confirmed_by") or "road-authority"
        idem_key = payload.get("idempotency_key")
        ts = utc_now()
        initial_status = "CONFIRMED" if responsibility != "UNCONFIRMED" else "REPORTED"

        try:
            with self.db.transaction() as conn:
                if contractor_id:
                    self._contractor(conn, contractor_id)
                conn.execute(
                    """
                    INSERT INTO defects
                        (id, start_m, end_m, responsibility, contractor_id,
                         title, description, status, confirmed_by,
                         confirmed_at, idempotency_key, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        defect_id,
                        start,
                        end,
                        responsibility,
                        contractor_id,
                        title,
                        description,
                        initial_status,
                        confirmed_by if initial_status == "CONFIRMED" else None,
                        ts if initial_status == "CONFIRMED" else None,
                        idem_key,
                        ts,
                    ),
                )
                defect = conn.execute("SELECT * FROM defects WHERE id = ?", (defect_id,)).fetchone()
                effects: Dict[str, Any] = {}
                if responsibility != "UNCONFIRMED":
                    reopening = self._ensure_reopening(conn, defect, ts)
                    effects["reopening"] = dict(reopening)
                    if responsibility == "CONTRACTOR":
                        effects.update(self._apply_contractor_responsibility(conn, defect, ts))
                return {"defect": dict(defect), **effects}
        except sqlite3.IntegrityError as exc:
            raise ApiError(409, "DEFECT_DUPLICATE", "defect id or idempotency key already exists") from exc

    def confirm_defect(self, defect_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        responsibility = normalize_responsibility(payload.get("responsibility"))
        contractor_id = payload.get("contractor_id")
        confirmed_by = require_string(payload, "confirmed_by", default="road-authority")
        ts = utc_now()

        with self.db.transaction() as conn:
            defect = conn.execute("SELECT * FROM defects WHERE id = ?", (defect_id,)).fetchone()
            if defect is None:
                raise ApiError(404, "DEFECT_NOT_FOUND", f"defect '{defect_id}' not found")
            if defect["status"] == "OVERTURNED":
                raise ApiError(409, "DEFECT_OVERTURNED", "an overturned defect cannot be confirmed again")

            if responsibility == "UNCONFIRMED":
                responsibility = defect["responsibility"]
                contractor_id = defect["contractor_id"]
            if responsibility == "UNCONFIRMED":
                raise ApiError(400, "VALIDATION_ERROR", "responsibility must be CONTRACTOR or PUBLIC_FOUNDATION")
            if responsibility == "CONTRACTOR":
                contractor_id = contractor_id or defect["contractor_id"]
                if not contractor_id:
                    raise ApiError(400, "VALIDATION_ERROR", "contractor_id is required")
            else:
                contractor_id = None

            conn.execute(
                """
                UPDATE defects
                SET responsibility = ?, contractor_id = ?, status = 'CONFIRMED',
                    confirmed_by = ?, confirmed_at = COALESCE(confirmed_at, ?)
                WHERE id = ?
                """,
                (responsibility, contractor_id, confirmed_by, ts, defect_id),
            )
            defect = conn.execute("SELECT * FROM defects WHERE id = ?", (defect_id,)).fetchone()
            reopening = self._ensure_reopening(conn, defect, ts)
            effects = {"reopening": dict(reopening)}
            if responsibility == "CONTRACTOR":
                effects.update(self._apply_contractor_responsibility(conn, defect, ts))
            return {"defect": dict(defect), **effects}

    def close_reopening(self, reopening_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        closed_by = require_string(payload, "confirmed_by", default="maintainer")
        note = payload.get("note")
        ts = utc_now()
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM reopenings WHERE id = ?", (reopening_id,)).fetchone()
            if row is None:
                raise ApiError(404, "REOPENING_NOT_FOUND", f"reopening '{reopening_id}' not found")
            if row["status"] != "OPEN":
                raise ApiError(409, "REOPENING_NOT_OPEN", f"reopening is already {row['status']}")
            conn.execute(
                """
                UPDATE reopenings SET status = 'CLOSED', closed_at = ?,
                    closed_by = ?, close_note = ? WHERE id = ?
                """,
                (ts, closed_by, note, reopening_id),
            )
            row = conn.execute("SELECT * FROM reopenings WHERE id = ?", (reopening_id,)).fetchone()
            return {"reopening": dict(row)}

    def list_defects(self) -> List[Dict[str, Any]]:
        conn = self.db.connect()
        try:
            return rows_to_dicts(
                conn.execute(
                    """
                    SELECT d.*, c.name AS contractor_name
                    FROM defects d LEFT JOIN contractors c ON c.id = d.contractor_id
                    ORDER BY d.created_at, d.id
                    """
                ).fetchall()
            )
        finally:
            conn.close()

    def list_reopenings(self) -> List[Dict[str, Any]]:
        conn = self.db.connect()
        try:
            return rows_to_dicts(
                conn.execute("SELECT * FROM reopenings ORDER BY created_at, id").fetchall()
            )
        finally:
            conn.close()

    # ----------------------------------------------------------------- reviews

    def _remove_defect_links_and_resolve(
        self, conn: sqlite3.Connection, defect_id: str, ts: str
    ) -> List[Dict[str, Any]]:
        links = conn.execute(
            """
            SELECT charge_id, contractor_id, meter
            FROM additional_charge_links WHERE defect_id = ?
            """,
            (defect_id,),
        ).fetchall()
        conn.execute("DELETE FROM additional_charge_links WHERE defect_id = ?", (defect_id,))

        resolved: List[Dict[str, Any]] = []
        affected_team_meters = {(row["contractor_id"], int(row["meter"])) for row in links}

        for link in links:
            charge_id = link["charge_id"]
            contractor_id = link["contractor_id"]
            meter = int(link["meter"])
            remaining = conn.execute(
                "SELECT COUNT(*) AS n FROM additional_charge_links WHERE charge_id = ?",
                (charge_id,),
            ).fetchone()["n"]

            if int(remaining) == 0:
                charge = conn.execute(
                    "SELECT * FROM additional_charges WHERE id = ?", (charge_id,)
                ).fetchone()
                if charge is not None and charge["status"] == "ACTIVE":
                    paid = int(charge["paid_amount"])
                    if paid > 0:
                        claim_id = new_id("RFC")
                        conn.execute(
                            """
                            INSERT INTO refund_claims
                                (id, charge_id, contractor_id, meter, amount,
                                 status, created_at)
                            VALUES (?, ?, ?, ?, ?, 'REFUNDABLE', ?)
                            """,
                            (claim_id, charge_id, contractor_id, meter, paid, ts),
                        )
                        conn.execute(
                            """
                            UPDATE additional_charges
                            SET status = 'REFUNDABLE', outstanding_amount = 0,
                                refundable_amount = paid_amount, closed_at = ?
                            WHERE id = ?
                            """,
                            (ts, charge_id),
                        )
                        self._add_ledger(
                            conn,
                            contractor_id,
                            meter,
                            "ADDITIONAL_PAID_BECOMES_REFUND_CLAIM",
                            paid,
                            "REFUND_CLAIM",
                            claim_id,
                            "Overturned last contractor defect; paid additional guarantee is a refundable claim",
                        )
                        claim = conn.execute(
                            "SELECT * FROM refund_claims WHERE id = ?", (claim_id,)
                        ).fetchone()
                        updated_charge = conn.execute(
                            "SELECT * FROM additional_charges WHERE id = ?", (charge_id,)
                        ).fetchone()
                        resolved.append(
                            {"charge": dict(updated_charge), "refund_claim": dict(claim)}
                        )
                    else:
                        outstanding = int(charge["outstanding_amount"])
                        conn.execute(
                            """
                            UPDATE additional_charges
                            SET status = 'CANCELLED', outstanding_amount = 0, closed_at = ?
                            WHERE id = ?
                            """,
                            (ts, charge_id),
                        )
                        if outstanding > 0:
                            self._add_ledger(
                                conn,
                                contractor_id,
                                meter,
                                "ADDITIONAL_GUARANTEE_CANCELLED",
                                outstanding,
                                "ADDITIONAL_CHARGE",
                                charge_id,
                                "Last valid contractor defect was overturned; uncollected additional removed",
                            )
                        updated_charge = conn.execute(
                            "SELECT * FROM additional_charges WHERE id = ?", (charge_id,)
                        ).fetchone()
                        resolved.append({"charge": dict(updated_charge), "refund_claim": None})

        # Recompute the original-guarantee freeze for every affected team-meter.
        for contractor_id, meter in affected_team_meters:
            account = conn.execute(
                "SELECT * FROM meter_guarantees WHERE contractor_id = ? AND meter = ?",
                (contractor_id, meter),
            ).fetchone()
            if account is None:
                continue
            effective_defects = conn.execute(
                """
                SELECT COUNT(*) AS n FROM defects
                WHERE status = 'CONFIRMED'
                  AND responsibility = 'CONTRACTOR'
                  AND contractor_id = ?
                  AND start_m <= ? AND end_m > ?
                """,
                (contractor_id, meter, meter),
            ).fetchone()["n"]
            desired_frozen = int(account["held_amount"]) if int(effective_defects) > 0 else 0
            current_frozen = int(account["frozen_amount"])
            if desired_frozen != current_frozen:
                conn.execute(
                    "UPDATE meter_guarantees SET frozen_amount = ?, updated_at = ? "
                    "WHERE contractor_id = ? AND meter = ?",
                    (desired_frozen, ts, contractor_id, meter),
                )
                delta = desired_frozen - current_frozen
                self._add_ledger(
                    conn,
                    contractor_id,
                    meter,
                    "GUARANTEE_FREEZE" if delta > 0 else "GUARANTEE_UNFREEZE",
                    abs(delta),
                    "REVIEW",
                    defect_id,
                    "Freeze recomputed after defect review",
                )

        return resolved

    def create_review(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        target_type = require_string(payload, "target_type").upper()
        if target_type not in {"DEFECT", "INSPECTION"}:
            raise ApiError(400, "VALIDATION_ERROR", "target_type must be DEFECT or INSPECTION")
        target_id = require_string(payload, "target_id")
        decision = normalize_review_decision(target_type, require_string(payload, "decision"))
        reviewer = require_string(payload, "reviewer")
        reason = payload.get("reason")
        review_id = payload.get("id") or new_id("REV")
        idem_key = payload.get("idempotency_key")
        ts = utc_now()

        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO reviews
                    (id, target_type, target_id, decision, reviewer, reason,
                     idempotency_key, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (review_id, target_type, target_id, decision, reviewer, reason, idem_key, ts),
            )
            review = conn.execute("SELECT * FROM reviews WHERE id = ?", (review_id,)).fetchone()

            if target_type == "INSPECTION":
                inspection = conn.execute(
                    "SELECT * FROM inspections WHERE id = ?", (target_id,)
                ).fetchone()
                if inspection is None:
                    raise ApiError(404, "INSPECTION_NOT_FOUND", f"inspection '{target_id}' not found")
                if decision == "OVERTURN_FALSE_ALARM":
                    conn.execute(
                        "UPDATE inspections SET status = 'OVERTURNED' WHERE id = ?",
                        (target_id,),
                    )
                    inspection = conn.execute(
                        "SELECT * FROM inspections WHERE id = ?", (target_id,)
                    ).fetchone()
                return {
                    "review": dict(review),
                    "inspection": dict(inspection),
                    "revalidation_required": decision == "OVERTURN_FALSE_ALARM",
                    "message": (
                        "Inspection overturned; prior acceptances remain invalid and a new "
                        "clear inspection plus acceptance is required before reopening."
                        if decision == "OVERTURN_FALSE_ALARM"
                        else "Review recorded without changing inspection state."
                    ),
                }

            defect = conn.execute("SELECT * FROM defects WHERE id = ?", (target_id,)).fetchone()
            if defect is None:
                raise ApiError(404, "DEFECT_NOT_FOUND", f"defect '{target_id}' not found")

            effects: Dict[str, Any] = {}
            if decision == "UPHOLD":
                effects["defect"] = dict(defect)
                effects["message"] = "Previous responsibility upheld."
            elif decision == "OVERTURN_TO_PUBLIC":
                conn.execute(
                    """
                    UPDATE defects
                    SET responsibility = 'PUBLIC_FOUNDATION', contractor_id = NULL,
                        status = 'CONFIRMED'
                    WHERE id = ?
                    """,
                    (target_id,),
                )
                conn.execute(
                    """
                    UPDATE reopenings
                    SET reason = 'PUBLIC_FOUNDATION', contractor_id = NULL, status = 'OPEN'
                    WHERE defect_id = ?
                    """,
                    (target_id,),
                )
                reopening = conn.execute(
                    "SELECT * FROM reopenings WHERE defect_id = ?", (target_id,)
                ).fetchone()
                resolved = self._remove_defect_links_and_resolve(conn, target_id, ts)
                defect = conn.execute("SELECT * FROM defects WHERE id = ?", (target_id,)).fetchone()
                effects = {
                    "defect": dict(defect),
                    "reopening": row_to_dict(reopening),
                    "resolved_additional_charges": resolved,
                    "message": (
                        "Responsibility changed to public foundation; public cause blocks "
                        "access and new acceptance but creates no team guarantee charge."
                    ),
                }
            elif decision == "OVERTURN_INVALID":
                conn.execute(
                    "UPDATE defects SET status = 'OVERTURNED' WHERE id = ?", (target_id,)
                )
                conn.execute(
                    """
                    UPDATE reopenings
                    SET status = 'CANCELLED', closed_at = ?, closed_by = ?, close_note = ?
                    WHERE defect_id = ? AND status = 'OPEN'
                    """,
                    (ts, reviewer, reason, target_id),
                )
                resolved = self._remove_defect_links_and_resolve(conn, target_id, ts)
                defect = conn.execute("SELECT * FROM defects WHERE id = ?", (target_id,)).fetchone()
                reopening = conn.execute(
                    "SELECT * FROM reopenings WHERE defect_id = ?", (target_id,)
                ).fetchone()
                effects = {
                    "defect": dict(defect),
                    "reopening": row_to_dict(reopening),
                    "resolved_additional_charges": resolved,
                    "message": (
                        "Previous contractor responsibility overturned; unsettled additional "
                        "charges removed and paid additions became refundable claims."
                    ),
                }

            return {"review": dict(review), **effects}

    def list_reviews(self) -> List[Dict[str, Any]]:
        conn = self.db.connect()
        try:
            return rows_to_dicts(
                conn.execute("SELECT * FROM reviews ORDER BY created_at, id").fetchall()
            )
        finally:
            conn.close()

    # ------------------------------------------------------------- guarantee data

    def record_guarantee_payment(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        amount = require_int(payload, "amount")
        if amount <= 0:
            raise ApiError(400, "VALIDATION_ERROR", "payment amount must be positive")
        paid_by = require_string(payload, "paid_by")
        payment_id = payload.get("id") or new_id("PAY")
        idem_key = payload.get("idempotency_key")
        charge_id = payload.get("charge_id")
        contractor_id = payload.get("contractor_id")
        meter = optional_int(payload, "meter")
        ts = utc_now()

        with self.db.transaction() as conn:
            if charge_id:
                charge = conn.execute(
                    "SELECT * FROM additional_charges WHERE id = ?", (charge_id,)
                ).fetchone()
            else:
                if not contractor_id or meter is None:
                    raise ApiError(400, "VALIDATION_ERROR", "charge_id or contractor_id+meter is required")
                charge = conn.execute(
                    """
                    SELECT * FROM additional_charges
                    WHERE contractor_id = ? AND meter = ? AND status = 'ACTIVE'
                    """,
                    (contractor_id, meter),
                ).fetchone()
            if charge is None:
                raise ApiError(404, "ADDITIONAL_CHARGE_NOT_FOUND", "active additional charge not found")
            if charge["status"] != "ACTIVE":
                raise ApiError(409, "ADDITIONAL_CHARGE_NOT_ACTIVE", f"charge is {charge['status']}")
            if amount > int(charge["outstanding_amount"]):
                raise ApiError(
                    409,
                    "PAYMENT_EXCEEDS_OUTSTANDING",
                    "payment exceeds the outstanding additional guarantee",
                    {"outstanding_amount": charge["outstanding_amount"]},
                )

            conn.execute(
                """
                INSERT INTO guarantee_payments
                    (id, charge_id, contractor_id, meter, amount, paid_by,
                     idempotency_key, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    payment_id,
                    charge["id"],
                    charge["contractor_id"],
                    charge["meter"],
                    amount,
                    paid_by,
                    idem_key,
                    ts,
                ),
            )
            conn.execute(
                """
                UPDATE additional_charges
                SET paid_amount = paid_amount + ?,
                    outstanding_amount = assessed_amount - (paid_amount + ?)
                WHERE id = ?
                """,
                (amount, amount, charge["id"]),
            )
            self._add_ledger(
                conn,
                charge["contractor_id"],
                int(charge["meter"]),
                "ADDITIONAL_GUARANTEE_PAYMENT",
                amount,
                "GUARANTEE_PAYMENT",
                payment_id,
                "Payment against additional guarantee",
            )
            payment = conn.execute(
                "SELECT * FROM guarantee_payments WHERE id = ?", (payment_id,)
            ).fetchone()
            updated = conn.execute(
                "SELECT * FROM additional_charges WHERE id = ?", (charge["id"],)
            ).fetchone()
            return {"payment": dict(payment), "additional_charge": dict(updated)}

    def settle_refund_claim(self, claim_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        paid_by = require_string(payload, "paid_by", default="road-authority")
        ts = utc_now()
        with self.db.transaction() as conn:
            claim = conn.execute("SELECT * FROM refund_claims WHERE id = ?", (claim_id,)).fetchone()
            if claim is None:
                raise ApiError(404, "REFUND_CLAIM_NOT_FOUND", f"refund claim '{claim_id}' not found")
            if claim["status"] == "PAID":
                raise ApiError(409, "REFUND_CLAIM_ALREADY_PAID", "refund claim has already been paid")
            conn.execute(
                "UPDATE refund_claims SET status='PAID', paid_at=?, paid_by=? WHERE id=?",
                (ts, paid_by, claim_id),
            )
            self._add_ledger(
                conn,
                claim["contractor_id"],
                int(claim["meter"]),
                "REFUND_CLAIM_PAID",
                int(claim["amount"]),
                "REFUND_CLAIM",
                claim_id,
                "Refundable additional guarantee returned",
            )
            updated = conn.execute("SELECT * FROM refund_claims WHERE id = ?", (claim_id,)).fetchone()
            return {"refund_claim": dict(updated)}

    def list_guarantee_accounts(self, contractor_id: Optional[str] = None) -> List[Dict[str, Any]]:
        conn = self.db.connect()
        try:
            if contractor_id:
                rows = conn.execute(
                    """
                    SELECT g.*, c.name AS contractor_name
                    FROM meter_guarantees g JOIN contractors c ON c.id = g.contractor_id
                    WHERE g.contractor_id = ?
                    ORDER BY g.meter
                    """,
                    (contractor_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT g.*, c.name AS contractor_name
                    FROM meter_guarantees g JOIN contractors c ON c.id = g.contractor_id
                    ORDER BY g.contractor_id, g.meter
                    """
                ).fetchall()
            return rows_to_dicts(rows)
        finally:
            conn.close()

    def list_ledger(
        self,
        contractor_id: Optional[str] = None,
        meter: Optional[int] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        limit = max(1, min(int(limit), 1000))
        clauses = []
        params: List[Any] = []
        if contractor_id:
            clauses.append("contractor_id = ?")
            params.append(contractor_id)
        if meter is not None:
            clauses.append("meter = ?")
            params.append(meter)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        conn = self.db.connect()
        try:
            rows = conn.execute(
                f"SELECT * FROM ledger_entries {where} ORDER BY id DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
            return rows_to_dicts(rows)
        finally:
            conn.close()

    def list_refund_claims(self) -> List[Dict[str, Any]]:
        conn = self.db.connect()
        try:
            return rows_to_dicts(
                conn.execute("SELECT * FROM refund_claims ORDER BY created_at, id").fetchall()
            )
        finally:
            conn.close()

    # ------------------------------------------------------------------ queries

    def road_rule_access_state(self, conn: sqlite3.Connection, meter: int) -> str:
        """Road openness from the existing rules only (inspection / acceptance /
        maintainer receipts / reopenings), ignoring closure-permit occupations.

        This is the base-map predicate used when scheduling permits and when
        evaluating road-backed permit connections; it also matches the state a
        freshly created database without the permit subsystem would compute.
        """
        if not _is_int(meter) or meter < 0:
            raise ApiError(400, "VALIDATION_ERROR", "meter must be a non-negative integer")

        active_reopening = conn.execute(
            """
            SELECT 1 FROM reopenings
            WHERE status = 'OPEN' AND start_m <= ? AND end_m > ?
            LIMIT 1
            """,
            (meter, meter),
        ).fetchone()
        if active_reopening is not None:
            return "BLOCKED_REOPEN"

        blocking_inspection = conn.execute(
            """
            SELECT 1 FROM inspections
            WHERE status = 'VALID' AND result = 'SETTLEMENT_UNRESOLVED'
              AND start_m <= ? AND end_m > ?
            LIMIT 1
            """,
            (meter, meter),
        ).fetchone()
        if blocking_inspection is not None:
            return "BLOCKED_SETTLEMENT"

        valid_acceptance = conn.execute(
            """
            SELECT 1 FROM acceptances
            WHERE status = 'VALID' AND start_m <= ? AND end_m > ?
            LIMIT 1
            """,
            (meter, meter),
        ).fetchone()
        if valid_acceptance is None:
            return "CLOSED_NO_VALID_ACCEPTANCE"

        # Mirror meter_snapshot's event aggregation: latest event per valid
        # plan decides OPEN/CLOSE; the newest OPEN across plans wins.
        event_rows = conn.execute(
            """
            SELECT e.plan_id AS plan_id, e.action AS action, e.rowid AS seq
            FROM road_events e
            JOIN opening_plans op ON op.id = e.plan_id
            JOIN acceptances a ON a.id = op.acceptance_id
            WHERE a.status = 'VALID'
              AND op.start_m <= ? AND op.end_m > ?
              AND e.start_m <= ? AND e.end_m > ?
            ORDER BY e.rowid
            """,
            (meter, meter, meter, meter),
        ).fetchall()
        latest_by_plan: Dict[str, tuple[str, int]] = {}
        for row in event_rows:
            latest_by_plan[row["plan_id"]] = (row["action"], int(row["seq"]))

        open_seq: Optional[int] = None
        latest_is_close = False
        for action, seq in latest_by_plan.values():
            if action == "OPEN":
                if open_seq is None or seq > open_seq:
                    open_seq = seq
            else:
                latest_is_close = True

        if open_seq is not None:
            return "OPEN"
        if latest_is_close:
            return "CLOSED"
        return "PLANNED_READY"

    def meter_access_state(self, conn: sqlite3.Connection, meter: int) -> str:
        """Return the effective ``access.state`` of one meter.

        Runs on a caller-owned connection so guidance/permit reads and writes
        can evaluate road openness inside the same transaction/snapshot as
        their own state.  When the closure-permit subsystem reports an active
        physical occupation of the meter, the effective state is
        ``CLOSED_PERMIT_OCCUPATION`` regardless of the underlying road rules;
        otherwise the existing road-rule state is returned unchanged.
        """
        rule_state = self.road_rule_access_state(conn, meter)
        permit_service = self._permit()
        if permit_service is not None:
            active = permit_service.meter_under_active_permit(conn, meter)
            if active:
                return "CLOSED_PERMIT_OCCUPATION"
        return rule_state

    def meter_snapshot(self, meter: int) -> Dict[str, Any]:
        if not _is_int(meter) or meter < 0:
            raise ApiError(400, "VALIDATION_ERROR", "meter must be a non-negative integer")
        conn = self.db.connect()
        try:
            occupancies = rows_to_dicts(
                conn.execute(
                    """
                    SELECT o.*, c.name AS contractor_name
                    FROM occupancy_meters om
                    JOIN occupancies o ON o.id = om.occupancy_id
                    JOIN contractors c ON c.id = om.contractor_id
                    WHERE om.meter = ?
                    ORDER BY o.created_at, o.id
                    """,
                    (meter,),
                ).fetchall()
            )
            completions = rows_to_dicts(
                conn.execute(
                    """
                    SELECT cr.*, c.name AS contractor_name
                    FROM completion_reports cr
                    JOIN contractors c ON c.id = cr.contractor_id
                    WHERE cr.start_m <= ? AND cr.end_m > ?
                    ORDER BY cr.created_at, cr.id
                    """,
                    (meter, meter),
                ).fetchall()
            )
            inspections = rows_to_dicts(
                conn.execute(
                    """
                    SELECT * FROM inspections
                    WHERE start_m <= ? AND end_m > ?
                    ORDER BY seq DESC
                    """,
                    (meter, meter),
                ).fetchall()
            )
            acceptances = rows_to_dicts(
                conn.execute(
                    "SELECT * FROM acceptances WHERE start_m <= ? AND end_m > ? "
                    "ORDER BY created_at, id",
                    (meter, meter),
                ).fetchall()
            )
            release_allocations = rows_to_dicts(
                conn.execute(
                    """
                    SELECT ra.*, c.name AS contractor_name,
                           a.status AS acceptance_status, a.created_at AS acceptance_created_at
                    FROM release_allocations ra
                    JOIN contractors c ON c.id = ra.contractor_id
                    JOIN acceptances a ON a.id = ra.acceptance_id
                    WHERE ra.meter = ?
                    ORDER BY ra.id
                    """,
                    (meter,),
                ).fetchall()
            )
            accounts = rows_to_dicts(
                conn.execute(
                    """
                    SELECT g.*, c.name AS contractor_name
                    FROM meter_guarantees g JOIN contractors c ON c.id = g.contractor_id
                    WHERE g.meter = ? ORDER BY g.contractor_id
                    """,
                    (meter,),
                ).fetchall()
            )
            defects = rows_to_dicts(
                conn.execute(
                    """
                    SELECT d.*, c.name AS contractor_name
                    FROM defects d LEFT JOIN contractors c ON c.id = d.contractor_id
                    WHERE d.start_m <= ? AND d.end_m > ?
                    ORDER BY d.created_at, d.id
                    """,
                    (meter, meter),
                ).fetchall()
            )
            reopenings = rows_to_dicts(
                conn.execute(
                    "SELECT * FROM reopenings WHERE start_m <= ? AND end_m > ? "
                    "ORDER BY created_at, id",
                    (meter, meter),
                ).fetchall()
            )
            plans = rows_to_dicts(
                conn.execute(
                    """
                    SELECT op.*, a.status AS acceptance_status,
                           a.invalid_reason AS acceptance_invalid_reason
                    FROM opening_plans op JOIN acceptances a ON a.id = op.acceptance_id
                    WHERE op.start_m <= ? AND op.end_m > ?
                    ORDER BY op.created_at, op.id
                    """,
                    (meter, meter),
                ).fetchall()
            )
            road_events = rows_to_dicts(
                conn.execute(
                    """
                    SELECT e.rowid AS event_seq, e.*
                    FROM road_events e
                    WHERE e.start_m <= ? AND e.end_m > ?
                    ORDER BY e.rowid
                    """,
                    (meter, meter),
                ).fetchall()
            )
            charges = rows_to_dicts(
                conn.execute(
                    """
                    SELECT ac.*, c.name AS contractor_name
                    FROM additional_charges ac JOIN contractors c ON c.id = ac.contractor_id
                    WHERE ac.meter = ? ORDER BY ac.created_at, ac.id
                    """,
                    (meter,),
                ).fetchall()
            )
            refund_claims = rows_to_dicts(
                conn.execute(
                    """
                    SELECT rc.*, c.name AS contractor_name
                    FROM refund_claims rc JOIN contractors c ON c.id = rc.contractor_id
                    WHERE rc.meter = ? ORDER BY rc.created_at, rc.id
                    """,
                    (meter,),
                ).fetchall()
            )
            ledger = rows_to_dicts(
                conn.execute(
                    "SELECT * FROM ledger_entries WHERE meter = ? ORDER BY id DESC LIMIT 100",
                    (meter,),
                ).fetchall()
            )

            # Precast paving material condition, when a paving work order manages
            # this meter.  Unmanaged meters simply have ``paving = None`` and keep
            # following the pre-existing rules.
            paving_info: Optional[Dict[str, Any]] = None
            paving_service = self._paving()
            if paving_service is not None:
                paving_info = paving_service.material_condition(conn, meter)

            # Closure-permit subsystem: an ACTIVE permit physically occupies the
            # meter until completion, independent of the road-rule state below.
            permit_service = self._permit()
            active_permits: List[Dict[str, Any]] = []
            if permit_service is not None:
                active_permits = permit_service.meter_under_active_permit(conn, meter)

            active_reopenings = [r for r in reopenings if r["status"] == "OPEN"]
            blocking_inspections = [
                i for i in inspections
                if i["status"] == "VALID" and i["result"] == "SETTLEMENT_UNRESOLVED"
            ]
            valid_acceptances = [a for a in acceptances if a["status"] == "VALID"]

            current_open_event = None
            current_closed_plan = False
            for plan in plans:
                if plan["acceptance_status"] != "VALID":
                    continue
                plan_events = [e for e in road_events if e["plan_id"] == plan["id"]]
                if not plan_events:
                    continue
                latest = plan_events[-1]
                if latest["action"] == "OPEN":
                    if current_open_event is None or latest["event_seq"] > current_open_event["event_seq"]:
                        current_open_event = latest
                elif latest["action"] == "CLOSE":
                    current_closed_plan = True

            if active_reopenings:
                state = "BLOCKED_REOPEN"
                reason = "confirmed reopening covers this meter"
                can_open = False
            elif blocking_inspections:
                state = "BLOCKED_SETTLEMENT"
                reason = "valid unresolved settlement inspection covers this meter"
                can_open = False
            elif not valid_acceptances:
                state = "CLOSED_NO_VALID_ACCEPTANCE"
                reason = "no valid acceptance covers this meter"
                can_open = False
            elif current_open_event is not None:
                state = "OPEN"
                reason = "maintainer confirmed the latest OPEN receipt for a valid plan"
                can_open = True
            elif current_closed_plan:
                state = "CLOSED"
                reason = "maintainer confirmed a CLOSE receipt for the current valid plan"
                can_open = False
            else:
                state = "PLANNED_READY"
                reason = "valid acceptance exists; waiting for maintainer OPEN receipt"
                can_open = True

            material_satisfied = None
            if paving_info is not None:
                material_satisfied = bool(paving_info["satisfied"])
                if not material_satisfied and not active_reopenings and not blocking_inspections:
                    # Surface the material failure explicitly while the ordinary
                    # acceptance-driven state still reflects that no valid
                    # acceptance can remain open for this meter.
                    reason = (
                        f"{reason}; paving material condition not satisfied"
                        if valid_acceptances
                        else "no valid acceptance covers this meter; paving material condition not satisfied"
                    )
                    can_open = False

            road_rule_state = state
            if active_permits:
                # Actual occupation by a still-open closure permit dominates the
                # road-rule state for every downstream consumer (meter query,
                # guidance road-linked channels, on-site start re-checks).
                state = "CLOSED_PERMIT_OCCUPATION"
                reason = (
                    "an active closure permit physically occupies this meter until "
                    "its completion is confirmed"
                )
                can_open = False

            return {
                "meter": meter,
                "rate_per_meter": self.rate,
                "access": {
                    "state": state,
                    "reason": reason,
                    "can_confirm_open": can_open,
                    "road_rule_state": road_rule_state,
                    "active_reopening_ids": [r["id"] for r in active_reopenings],
                    "blocking_inspection_ids": [i["id"] for i in blocking_inspections],
                    "valid_acceptance_ids": [a["id"] for a in valid_acceptances],
                    "current_open_event_id": current_open_event["id"] if current_open_event else None,
                    "historical_open_events_preserved": any(e["action"] == "OPEN" for e in road_events),
                    "paving_managed": paving_info is not None,
                    "paving_material_condition_satisfied": material_satisfied,
                },
                "paving": paving_info,
                "occupancies": occupancies,
                "completions": completions,
                "inspections": inspections,
                "acceptances": acceptances,
                "release_allocations": release_allocations,
                "guarantee_accounts": accounts,
                "defects": defects,
                "reopenings": reopenings,
                "opening_plans": plans,
                "road_events": road_events,
                "additional_charges": charges,
                "refund_claims": refund_claims,
                "ledger": ledger,
                "active_permit_occupations": active_permits,
            }
        finally:
            conn.close()

    def segment_snapshot(self, start: int, end: int) -> Dict[str, Any]:
        if not _is_int(start) or not _is_int(end) or start < 0 or end <= start:
            raise ApiError(400, "VALIDATION_ERROR", "invalid segment interval")
        if end - start > 1000:
            raise ApiError(400, "VALIDATION_ERROR", "segment query supports at most 1000 meters")
        meters = [self.meter_snapshot(meter) for meter in range(start, end)]
        return {
            "start_m": start,
            "end_m": end,
            "meter_count": end - start,
            "meters": meters,
            "summary": {
                "states": {m["meter"]: m["access"]["state"] for m in meters},
                "released_amount_total": sum(
                    a["amount"] for m in meters for a in m["release_allocations"]
                ),
                "active_additional_total": sum(
                    c["outstanding_amount"]
                    for m in meters for c in m["additional_charges"]
                    if c["status"] == "ACTIVE"
                ),
                "refundable_claim_total": sum(
                    c["refundable_amount"]
                    for m in meters for c in m["additional_charges"]
                    if c["status"] == "REFUNDABLE"
                ),
            },
        }
