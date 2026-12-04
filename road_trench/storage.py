"""SQLite persistence for the road-trench backend.

The database is the source of truth.  Every mutating operation runs in a
``BEGIN IMMEDIATE`` transaction so concurrent HTTP requests are serialized at
the write level while SQLite's WAL mode keeps reads available.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


SCHEMA = r"""
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS idempotency_records (
    key TEXT PRIMARY KEY,
    request_hash TEXT NOT NULL,
    status INTEGER NOT NULL,
    response_body TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS contractors (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS occupancies (
    id TEXT PRIMARY KEY,
    contractor_id TEXT NOT NULL REFERENCES contractors(id),
    start_m INTEGER NOT NULL CHECK (start_m >= 0),
    end_m INTEGER NOT NULL CHECK (end_m > start_m),
    status TEXT NOT NULL DEFAULT 'GRANTED'
        CHECK (status IN ('GRANTED', 'REVOKED')),
    idempotency_key TEXT UNIQUE,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_occupancies_contractor
    ON occupancies(contractor_id);
CREATE INDEX IF NOT EXISTS idx_occupancies_interval
    ON occupancies(start_m, end_m);

-- One row per integer meter actually covered by an occupancy grant.
CREATE TABLE IF NOT EXISTS occupancy_meters (
    occupancy_id TEXT NOT NULL REFERENCES occupancies(id) ON DELETE CASCADE,
    contractor_id TEXT NOT NULL REFERENCES contractors(id),
    meter INTEGER NOT NULL CHECK (meter >= 0),
    PRIMARY KEY (occupancy_id, meter)
);

CREATE INDEX IF NOT EXISTS idx_occupancy_meters_meter
    ON occupancy_meters(meter, contractor_id);

CREATE TABLE IF NOT EXISTS completion_reports (
    id TEXT PRIMARY KEY,
    contractor_id TEXT NOT NULL REFERENCES contractors(id),
    occupancy_id TEXT REFERENCES occupancies(id),
    start_m INTEGER NOT NULL CHECK (start_m >= 0),
    end_m INTEGER NOT NULL CHECK (end_m > start_m),
    retest_value REAL NOT NULL CHECK (retest_value >= 0),
    note TEXT,
    idempotency_key TEXT UNIQUE,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_completions_contractor
    ON completion_reports(contractor_id);
CREATE INDEX IF NOT EXISTS idx_completions_interval
    ON completion_reports(start_m, end_m);

CREATE TABLE IF NOT EXISTS inspections (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    start_m INTEGER NOT NULL CHECK (start_m >= 0),
    end_m INTEGER NOT NULL CHECK (end_m > start_m),
    result TEXT NOT NULL
        CHECK (result IN ('CLEAR', 'SETTLEMENT_UNRESOLVED')),
    settlement_mm REAL CHECK (settlement_mm IS NULL OR settlement_mm >= 0),
    inspector TEXT NOT NULL,
    note TEXT,
    status TEXT NOT NULL DEFAULT 'VALID'
        CHECK (status IN ('VALID', 'SUPERSEDED', 'OVERTURNED')),
    corrects_id TEXT REFERENCES inspections(id),
    idempotency_key TEXT UNIQUE,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_inspections_interval
    ON inspections(start_m, end_m);
CREATE INDEX IF NOT EXISTS idx_inspections_status_result
    ON inspections(status, result);

CREATE TABLE IF NOT EXISTS acceptances (
    id TEXT PRIMARY KEY,
    start_m INTEGER NOT NULL CHECK (start_m >= 0),
    end_m INTEGER NOT NULL CHECK (end_m > start_m),
    approver TEXT NOT NULL DEFAULT 'road-authority',
    status TEXT NOT NULL DEFAULT 'VALID'
        CHECK (status IN ('VALID', 'INVALID')),
    invalid_reason TEXT,
    invalidated_by_inspection_id TEXT REFERENCES inspections(id),
    invalidated_inspection_seq INTEGER,
    idempotency_key TEXT UNIQUE,
    created_at TEXT NOT NULL,
    invalidated_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_acceptances_interval
    ON acceptances(start_m, end_m);
CREATE INDEX IF NOT EXISTS idx_acceptances_status
    ON acceptances(status);

-- A release is unique per contractor and integer meter.  Overlapping or
-- repeated acceptances can create acceptance records but never a second
-- original-guarantee release for the same team-meter.
CREATE TABLE IF NOT EXISTS release_allocations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    acceptance_id TEXT NOT NULL REFERENCES acceptances(id),
    contractor_id TEXT NOT NULL REFERENCES contractors(id),
    meter INTEGER NOT NULL CHECK (meter >= 0),
    amount INTEGER NOT NULL CHECK (amount > 0),
    created_at TEXT NOT NULL,
    UNIQUE (contractor_id, meter)
);

CREATE INDEX IF NOT EXISTS idx_release_acceptance
    ON release_allocations(acceptance_id);

CREATE TABLE IF NOT EXISTS opening_plans (
    id TEXT PRIMARY KEY,
    acceptance_id TEXT NOT NULL UNIQUE REFERENCES acceptances(id),
    start_m INTEGER NOT NULL,
    end_m INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'PLANNED'
        CHECK (status IN ('PLANNED', 'OPENED', 'CLOSED', 'INVALID')),
    created_at TEXT NOT NULL,
    invalidated_at TEXT,
    invalid_reason TEXT
);

CREATE TABLE IF NOT EXISTS road_events (
    id TEXT PRIMARY KEY,
    plan_id TEXT REFERENCES opening_plans(id),
    acceptance_id TEXT NOT NULL REFERENCES acceptances(id),
    start_m INTEGER NOT NULL,
    end_m INTEGER NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('OPEN', 'CLOSE')),
    confirmed_by TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    note TEXT,
    idempotency_key TEXT UNIQUE,
    recorded_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_road_events_plan ON road_events(plan_id);
CREATE INDEX IF NOT EXISTS idx_road_events_interval
    ON road_events(start_m, end_m);

CREATE TABLE IF NOT EXISTS defects (
    id TEXT PRIMARY KEY,
    start_m INTEGER NOT NULL CHECK (start_m >= 0),
    end_m INTEGER NOT NULL CHECK (end_m > start_m),
    responsibility TEXT NOT NULL DEFAULT 'UNCONFIRMED'
        CHECK (responsibility IN
               ('UNCONFIRMED', 'CONTRACTOR', 'PUBLIC_FOUNDATION')),
    contractor_id TEXT REFERENCES contractors(id),
    title TEXT,
    description TEXT,
    status TEXT NOT NULL DEFAULT 'REPORTED'
        CHECK (status IN ('REPORTED', 'CONFIRMED', 'OVERTURNED')),
    confirmed_by TEXT,
    confirmed_at TEXT,
    idempotency_key TEXT UNIQUE,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_defects_interval
    ON defects(start_m, end_m);
CREATE INDEX IF NOT EXISTS idx_defects_contractor
    ON defects(contractor_id);

CREATE TABLE IF NOT EXISTS reopenings (
    id TEXT PRIMARY KEY,
    defect_id TEXT NOT NULL UNIQUE REFERENCES defects(id),
    start_m INTEGER NOT NULL,
    end_m INTEGER NOT NULL,
    reason TEXT NOT NULL CHECK (reason IN ('CONTRACTOR', 'PUBLIC_FOUNDATION')),
    contractor_id TEXT REFERENCES contractors(id),
    status TEXT NOT NULL DEFAULT 'OPEN'
        CHECK (status IN ('OPEN', 'CLOSED', 'CANCELLED')),
    created_at TEXT NOT NULL,
    confirmed_at TEXT,
    closed_at TEXT,
    closed_by TEXT,
    close_note TEXT
);

CREATE INDEX IF NOT EXISTS idx_reopenings_interval
    ON reopenings(start_m, end_m);
CREATE INDEX IF NOT EXISTS idx_reopenings_status ON reopenings(status);

-- Original performance guarantee is accounted at team-meter granularity.
CREATE TABLE IF NOT EXISTS meter_guarantees (
    contractor_id TEXT NOT NULL REFERENCES contractors(id),
    meter INTEGER NOT NULL CHECK (meter >= 0),
    rate_per_meter INTEGER NOT NULL CHECK (rate_per_meter > 0),
    original_amount INTEGER NOT NULL CHECK (original_amount > 0),
    held_amount INTEGER NOT NULL DEFAULT 0 CHECK (held_amount >= 0),
    released_amount INTEGER NOT NULL DEFAULT 0 CHECK (released_amount >= 0),
    frozen_amount INTEGER NOT NULL DEFAULT 0 CHECK (frozen_amount >= 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (contractor_id, meter),
    CHECK (held_amount + released_amount = original_amount)
);

CREATE TABLE IF NOT EXISTS ledger_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    contractor_id TEXT NOT NULL REFERENCES contractors(id),
    meter INTEGER NOT NULL CHECK (meter >= 0),
    entry_type TEXT NOT NULL,
    amount INTEGER NOT NULL CHECK (amount >= 0),
    ref_type TEXT,
    ref_id TEXT,
    note TEXT
);

CREATE INDEX IF NOT EXISTS idx_ledger_team_meter
    ON ledger_entries(contractor_id, meter);
CREATE INDEX IF NOT EXISTS idx_ledger_ref ON ledger_entries(ref_type, ref_id);

-- One active additional-guarantee assessment per team-meter.  History rows
-- are retained when an overturned assessment becomes cancellable or refundable.
CREATE TABLE IF NOT EXISTS additional_charges (
    id TEXT PRIMARY KEY,
    contractor_id TEXT NOT NULL REFERENCES contractors(id),
    meter INTEGER NOT NULL CHECK (meter >= 0),
    amount INTEGER NOT NULL CHECK (amount > 0),
    status TEXT NOT NULL DEFAULT 'ACTIVE'
        CHECK (status IN ('ACTIVE', 'CANCELLED', 'REFUNDABLE')),
    assessed_amount INTEGER NOT NULL CHECK (assessed_amount > 0),
    paid_amount INTEGER NOT NULL DEFAULT 0 CHECK (paid_amount >= 0),
    outstanding_amount INTEGER NOT NULL DEFAULT 0 CHECK (outstanding_amount >= 0),
    refundable_amount INTEGER NOT NULL DEFAULT 0 CHECK (refundable_amount >= 0),
    created_at TEXT NOT NULL,
    closed_at TEXT,
    CHECK (paid_amount <= assessed_amount)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_one_active_additional_per_team_meter
    ON additional_charges(contractor_id, meter) WHERE status = 'ACTIVE';

CREATE TABLE IF NOT EXISTS additional_charge_links (
    charge_id TEXT NOT NULL REFERENCES additional_charges(id),
    defect_id TEXT NOT NULL REFERENCES defects(id),
    contractor_id TEXT NOT NULL REFERENCES contractors(id),
    meter INTEGER NOT NULL CHECK (meter >= 0),
    created_at TEXT NOT NULL,
    PRIMARY KEY (charge_id, defect_id)
);

CREATE INDEX IF NOT EXISTS idx_charge_links_defect
    ON additional_charge_links(defect_id);
CREATE INDEX IF NOT EXISTS idx_charge_links_charge
    ON additional_charge_links(charge_id);

CREATE TABLE IF NOT EXISTS guarantee_payments (
    id TEXT PRIMARY KEY,
    charge_id TEXT NOT NULL REFERENCES additional_charges(id),
    contractor_id TEXT NOT NULL REFERENCES contractors(id),
    meter INTEGER NOT NULL,
    amount INTEGER NOT NULL CHECK (amount > 0),
    paid_by TEXT NOT NULL,
    idempotency_key TEXT UNIQUE,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_payments_charge ON guarantee_payments(charge_id);

CREATE TABLE IF NOT EXISTS refund_claims (
    id TEXT PRIMARY KEY,
    charge_id TEXT NOT NULL REFERENCES additional_charges(id),
    contractor_id TEXT NOT NULL REFERENCES contractors(id),
    meter INTEGER NOT NULL,
    amount INTEGER NOT NULL CHECK (amount > 0),
    status TEXT NOT NULL DEFAULT 'REFUNDABLE'
        CHECK (status IN ('REFUNDABLE', 'PAID')),
    created_at TEXT NOT NULL,
    paid_at TEXT,
    paid_by TEXT
);

CREATE INDEX IF NOT EXISTS idx_refund_claims_status ON refund_claims(status);

CREATE TABLE IF NOT EXISTS reviews (
    id TEXT PRIMARY KEY,
    target_type TEXT NOT NULL CHECK (target_type IN ('DEFECT', 'INSPECTION')),
    target_id TEXT NOT NULL,
    decision TEXT NOT NULL,
    reviewer TEXT NOT NULL,
    reason TEXT,
    idempotency_key TEXT UNIQUE,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reviews_target
    ON reviews(target_type, target_id);
"""


class Database:
    """Small connection factory; each request/operation gets its own connection."""

    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.path,
            timeout=30.0,
            isolation_level=None,  # explicit BEGIN IMMEDIATE below
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Context manager for a committed immediate-write transaction."""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def init_schema(self) -> None:
        conn = self.connect()
        try:
            conn.executescript(SCHEMA)
            conn.execute(
                "INSERT OR IGNORE INTO schema_meta(key, value) VALUES ('schema_version', '1')"
            )
        finally:
            conn.close()
