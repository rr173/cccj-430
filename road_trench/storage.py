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

-- ============================================================
-- On-site guidance (现场导行) at the rear of the trench works
-- ============================================================

-- A guidance venue is pre-registered with its layout.  One-shot registration
-- creates an ENABLED venue; incremental registration stays DRAFT until enable.
-- Once ENABLED the layout (nodes/channels) is frozen.
CREATE TABLE IF NOT EXISTS guidance_venues (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'DRAFT' CHECK (status IN ('DRAFT', 'ENABLED')),
    created_at TEXT NOT NULL,
    enabled_at TEXT
);

-- Nodes are either WAIT points (entrances / temporary waiting points, with a
-- person capacity) or EXITS (terminal, no capacity and never a transit node).
-- Node ids are unique within a venue (composite primary key).
CREATE TABLE IF NOT EXISTS guidance_nodes (
    venue_id TEXT NOT NULL REFERENCES guidance_venues(id),
    id TEXT NOT NULL,
    node_type TEXT NOT NULL CHECK (node_type IN ('WAIT', 'EXIT')),
    capacity INTEGER CHECK (
        (node_type = 'EXIT' AND capacity IS NULL)
        OR (node_type = 'WAIT' AND capacity IS NOT NULL AND capacity > 0)
    ),
    label TEXT,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    PRIMARY KEY (venue_id, id)
);

CREATE INDEX IF NOT EXISTS idx_guidance_nodes_venue ON guidance_nodes(venue_id);

-- Channels connect two registered nodes.  A channel is either independent of
-- the trench (road_start_m/road_end_m NULL) or corresponds to one non-empty
-- half-open road meter segment [road_start_m, road_end_m); such a channel may
-- only carry a command while every meter of the segment is in the existing
-- interface's OPEN state.
CREATE TABLE IF NOT EXISTS guidance_channels (
    venue_id TEXT NOT NULL REFERENCES guidance_venues(id),
    id TEXT NOT NULL,
    from_node_id TEXT NOT NULL,
    to_node_id TEXT NOT NULL,
    direction TEXT NOT NULL CHECK (direction IN ('ONE_WAY', 'BIDIRECTIONAL')),
    road_start_m INTEGER CHECK (road_start_m IS NULL OR road_start_m >= 0),
    road_end_m INTEGER CHECK (road_end_m IS NULL OR road_end_m > road_start_m),
    label TEXT,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    PRIMARY KEY (venue_id, id),
    CHECK (from_node_id <> to_node_id),
    CHECK (
        (road_start_m IS NULL AND road_end_m IS NULL)
        OR (road_start_m IS NOT NULL AND road_end_m IS NOT NULL)
    ),
    FOREIGN KEY (venue_id, from_node_id) REFERENCES guidance_nodes(venue_id, id),
    FOREIGN KEY (venue_id, to_node_id) REFERENCES guidance_nodes(venue_id, id)
);

CREATE INDEX IF NOT EXISTS idx_guidance_channels_venue ON guidance_channels(venue_id);

-- A group moves together: unique id within its venue, positive headcount,
-- registered entry and designated exit.  last_confirmed_node_id is the
-- position proven by the latest effective receipt (the entry at admission).
-- DELIVERED groups reached their designated exit and no longer count toward
-- the five active-group limit.
CREATE TABLE IF NOT EXISTS guidance_groups (
    venue_id TEXT NOT NULL REFERENCES guidance_venues(id),
    id TEXT NOT NULL,
    headcount INTEGER NOT NULL CHECK (headcount > 0),
    entry_node_id TEXT NOT NULL,
    exit_node_id TEXT NOT NULL,
    last_confirmed_node_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ADMITTED' CHECK (status IN ('ADMITTED', 'DELIVERED')),
    admitted_operation_id TEXT,
    created_at TEXT NOT NULL,
    delivered_at TEXT,
    PRIMARY KEY (venue_id, id),
    FOREIGN KEY (venue_id, entry_node_id) REFERENCES guidance_nodes(venue_id, id),
    FOREIGN KEY (venue_id, exit_node_id) REFERENCES guidance_nodes(venue_id, id),
    FOREIGN KEY (venue_id, last_confirmed_node_id) REFERENCES guidance_nodes(venue_id, id)
);

CREATE INDEX IF NOT EXISTS idx_guidance_groups_venue_status
    ON guidance_groups(venue_id, status);

-- One command moves exactly one group along exactly one channel.  While
-- PENDING the group, the channel (both directions) and the destination
-- waiting capacity are reserved and the origin quota stays held.  A terminal
-- receipt is either ARRIVED (at to_node_id, possibly the designated exit) or
-- RETURNED (back at from_node_id).  The first effective receipt wins; a later
-- different outcome is rejected by the service.
CREATE TABLE IF NOT EXISTS guidance_commands (
    id TEXT PRIMARY KEY,
    venue_id TEXT NOT NULL REFERENCES guidance_venues(id),
    group_id TEXT NOT NULL,
    channel_id TEXT NOT NULL,
    from_node_id TEXT NOT NULL,
    to_node_id TEXT NOT NULL,
    headcount INTEGER NOT NULL CHECK (headcount > 0),
    status TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING', 'ARRIVED', 'RETURNED')),
    operation_id TEXT,
    created_at TEXT NOT NULL,
    settled_at TEXT,
    receipt_result TEXT CHECK (
        receipt_result IS NULL OR receipt_result IN ('ARRIVED', 'RETURNED')
    ),
    receipt_confirmed_by TEXT,
    receipt_note TEXT,
    receipt_at TEXT,
    FOREIGN KEY (venue_id, group_id) REFERENCES guidance_groups(venue_id, id),
    FOREIGN KEY (venue_id, channel_id) REFERENCES guidance_channels(venue_id, id),
    FOREIGN KEY (venue_id, from_node_id) REFERENCES guidance_nodes(venue_id, id),
    FOREIGN KEY (venue_id, to_node_id) REFERENCES guidance_nodes(venue_id, id)
);

CREATE INDEX IF NOT EXISTS idx_guidance_commands_venue ON guidance_commands(venue_id);
CREATE INDEX IF NOT EXISTS idx_guidance_commands_group ON guidance_commands(venue_id, group_id);

-- Hard resource guarantees at the database level: a group and a venue-scoped
-- channel can each have at most one live (PENDING) command.  Settling the
-- command removes the partial-index row and frees the resource.
CREATE UNIQUE INDEX IF NOT EXISTS idx_guidance_cmd_one_pending_group
    ON guidance_commands(venue_id, group_id) WHERE status = 'PENDING';
CREATE UNIQUE INDEX IF NOT EXISTS idx_guidance_cmd_one_pending_channel
    ON guidance_commands(venue_id, channel_id) WHERE status = 'PENDING';

-- Caller-supplied operation ids for admission and dispatch.  Same
-- (venue, operation_id) with the same canonical request hash replays the
-- stored success result; a changed body is a conflict.
CREATE TABLE IF NOT EXISTS guidance_operations (
    venue_id TEXT NOT NULL REFERENCES guidance_venues(id),
    operation_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('ADMIT_GROUP', 'DISPATCH_COMMAND')),
    request_hash TEXT NOT NULL,
    response_body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (venue_id, operation_id)
);

-- ============================================================
-- Precast paving slabs (预制铺面板) batch-tracking work orders
-- ============================================================

-- A work order registers the managed integer meters (one slab per meter),
-- the stacks in which slabs are stored, at most two slab batches and the
-- initial per-stack stock of each batch.  At most four stacks and 16 slabs
-- per work order.
CREATE TABLE IF NOT EXISTS paving_work_orders (
    id TEXT PRIMARY KEY,
    name TEXT,
    status TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'CLOSED')),
    max_stacks INTEGER NOT NULL,
    max_batches INTEGER NOT NULL,
    max_slabs INTEGER NOT NULL,
    idempotency_key TEXT UNIQUE,
    created_at TEXT NOT NULL
);

-- Stacks registered for a work order.  Stacks hold an unordered pile of
-- physical slabs; only the total count is observable on site.
CREATE TABLE IF NOT EXISTS paving_stacks (
    work_order_id TEXT NOT NULL REFERENCES paving_work_orders(id) ON DELETE CASCADE,
    stack_id TEXT NOT NULL,
    label TEXT,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    PRIMARY KEY (work_order_id, stack_id)
);

-- Managed integer meters of a work order, in registration order.  A meter may
-- belong to at most one work order (partial unique index) and cannot be added
-- while a still-VALID acceptance already covers it.
CREATE TABLE IF NOT EXISTS paving_meters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_order_id TEXT NOT NULL REFERENCES paving_work_orders(id) ON DELETE CASCADE,
    meter INTEGER NOT NULL CHECK (meter >= 0),
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE (work_order_id, meter)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_paving_meter_single_work_order
    ON paving_meters(meter);

-- A slab batch starts PENDING (待放行).  The authority may RELEASE it or
-- QUARANTINE it (隔离); a quarantined batch may be released again later.
CREATE TABLE IF NOT EXISTS paving_batches (
    work_order_id TEXT NOT NULL REFERENCES paving_work_orders(id) ON DELETE CASCADE,
    batch_id TEXT NOT NULL,
    label TEXT,
    status TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING', 'RELEASED', 'QUARANTINED')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (work_order_id, batch_id)
);

-- Initial stock: how many slabs of a batch were placed in which stack when
-- the work order was opened.  Batch totals and the work-order slab count are
-- derived from these rows and never change afterwards.
CREATE TABLE IF NOT EXISTS paving_initial_stock (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_order_id TEXT NOT NULL REFERENCES paving_work_orders(id) ON DELETE CASCADE,
    batch_id TEXT NOT NULL,
    stack_id TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    created_at TEXT NOT NULL,
    FOREIGN KEY (work_order_id, batch_id) REFERENCES paving_batches(work_order_id, batch_id),
    FOREIGN KEY (work_order_id, stack_id) REFERENCES paving_stacks(work_order_id, stack_id)
);

-- Registered physical movements, in actual chronological order.
--   kind = TRANSFER: stack -> stack (quantity may be > 1)
--   kind = INSTALL : stack -> meter (always exactly one slab into an empty meter)
--   kind = REMOVE  : meter -> stack (always exactly one slab, the slab that
--                    had been installed at that meter)
-- Locations: a stack uses loc_type 'STACK' + loc_id = stack id; a managed
-- meter uses loc_type 'METER' + loc_id = the integer meter as text.
CREATE TABLE IF NOT EXISTS paving_movements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_order_id TEXT NOT NULL REFERENCES paving_work_orders(id) ON DELETE CASCADE,
    movement_id TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK (kind IN ('TRANSFER', 'INSTALL', 'REMOVE')),
    from_type TEXT NOT NULL CHECK (from_type IN ('STACK', 'METER')),
    from_loc TEXT NOT NULL,
    to_type TEXT NOT NULL CHECK (to_type IN ('STACK', 'METER')),
    to_loc TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    note TEXT,
    operation_id TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_paving_movements_order
    ON paving_movements(work_order_id, id);

-- Supplementary evidence (凭据) attached to a registered movement.  Each row
-- states that exactly ``quantity`` slabs of one batch were part of that
-- movement.  Only one VALID evidence row per (movement, batch); revoking it
-- keeps the row (REVOKED) so a new evidence for the same pair can be filed.
CREATE TABLE IF NOT EXISTS paving_evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_order_id TEXT NOT NULL REFERENCES paving_work_orders(id) ON DELETE CASCADE,
    movement_pk INTEGER NOT NULL REFERENCES paving_movements(id),
    movement_id TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    status TEXT NOT NULL DEFAULT 'VALID' CHECK (status IN ('VALID', 'REVOKED')),
    note TEXT,
    operation_id TEXT,
    created_at TEXT NOT NULL,
    revoked_at TEXT,
    revoke_operation_id TEXT,
    FOREIGN KEY (work_order_id, batch_id) REFERENCES paving_batches(work_order_id, batch_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_paving_evidence_one_valid
    ON paving_evidence(movement_pk, batch_id) WHERE status = 'VALID';

-- Caller-supplied operation ids for every work-order-scoped change.  Same
-- (work_order, operation_id) with the same canonical request hash replays
-- the stored result; a changed body or kind is rejected as a conflict.
CREATE TABLE IF NOT EXISTS paving_operations (
    work_order_id TEXT NOT NULL REFERENCES paving_work_orders(id) ON DELETE CASCADE,
    operation_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    response_body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (work_order_id, operation_id)
);

-- ============================================================
-- Closure permits (封道许可) for staggered temporary occupation
-- ============================================================

-- A single construction zone is supported.  Its row is created as DRAFT while
-- the walking graph is registered; the first permit grant flips it to FIXED,
-- after which the layout (nodes/edges) can never change again.
CREATE TABLE IF NOT EXISTS permit_zones (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'DRAFT' CHECK (status IN ('DRAFT', 'FIXED')),
    created_at TEXT NOT NULL,
    fixed_at TEXT
);

-- Graph nodes.  STREET nodes are the street-facing entrances that must keep a
-- route to an external exit; EXIT nodes are the external exits.  Node ids are
-- unique within the single zone.
CREATE TABLE IF NOT EXISTS permit_nodes (
    zone_id TEXT NOT NULL REFERENCES permit_zones(id),
    id TEXT NOT NULL,
    node_type TEXT NOT NULL CHECK (node_type IN ('STREET', 'EXIT')),
    label TEXT,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    PRIMARY KEY (zone_id, id)
);

-- Bidirectional walking connections.  An edge is either standalone
-- (road_start_m/road_end_m NULL, an independent temporary walkway) or backed
-- by one non-empty half-open road meter segment [road_start_m, road_end_m).
-- A road-backed edge is only passable while every meter of the segment is
-- OPEN under the existing road rules; one closed meter blocks every edge that
-- references it (the same meter may back several edges).
CREATE TABLE IF NOT EXISTS permit_edges (
    zone_id TEXT NOT NULL REFERENCES permit_zones(id),
    id TEXT NOT NULL,
    from_node_id TEXT NOT NULL,
    to_node_id TEXT NOT NULL,
    road_start_m INTEGER CHECK (road_start_m IS NULL OR road_start_m >= 0),
    road_end_m INTEGER CHECK (road_end_m IS NULL OR road_end_m > road_start_m),
    label TEXT,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    PRIMARY KEY (zone_id, id),
    CHECK (from_node_id <> to_node_id),
    CHECK (
        (road_start_m IS NULL AND road_end_m IS NULL)
        OR (road_start_m IS NOT NULL AND road_end_m IS NOT NULL)
    ),
    FOREIGN KEY (zone_id, from_node_id) REFERENCES permit_nodes(zone_id, id),
    FOREIGN KEY (zone_id, to_node_id) REFERENCES permit_nodes(zone_id, id)
);

CREATE INDEX IF NOT EXISTS idx_permit_edges_zone ON permit_edges(zone_id);

-- Authority-registered current site shift.  A single-row table (id = 1); the
-- shift only ever moves forward.
CREATE TABLE IF NOT EXISTS permit_site_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    current_shift INTEGER NOT NULL CHECK (current_shift >= 0),
    updated_at TEXT NOT NULL
);

-- Occupation applications submitted by the teams.  Each application is granted
-- at most once: status moves SUBMITTED -> ISSUED.
CREATE TABLE IF NOT EXISTS permit_applications (
    id TEXT PRIMARY KEY,
    contractor_id TEXT NOT NULL,
    start_m INTEGER NOT NULL CHECK (start_m >= 0),
    end_m INTEGER NOT NULL CHECK (end_m > start_m),
    duration_shifts INTEGER NOT NULL CHECK (duration_shifts > 0),
    window_start_shift INTEGER NOT NULL CHECK (window_start_shift >= 0),
    window_end_shift INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'SUBMITTED'
        CHECK (status IN ('SUBMITTED', 'ISSUED')),
    note TEXT,
    created_at TEXT NOT NULL,
    CHECK (window_end_shift >= window_start_shift)
);

CREATE INDEX IF NOT EXISTS idx_permit_applications_status
    ON permit_applications(status);

-- Granted permits.  Scheduled shifts are the fixed planned occupation
-- [scheduled_start_shift, scheduled_start_shift + duration_shifts).  A permit
-- is SCHEDULED until a successful START makes it ACTIVE; COMPLETED ends the
-- actual occupation; CANCELLED releases the scheduled shifts before start.
CREATE TABLE IF NOT EXISTS permits (
    id TEXT PRIMARY KEY,
    application_id TEXT NOT NULL UNIQUE REFERENCES permit_applications(id),
    contractor_id TEXT NOT NULL,
    start_m INTEGER NOT NULL CHECK (start_m >= 0),
    end_m INTEGER NOT NULL CHECK (end_m > start_m),
    duration_shifts INTEGER NOT NULL CHECK (duration_shifts > 0),
    scheduled_start_shift INTEGER NOT NULL CHECK (scheduled_start_shift >= 0),
    window_start_shift INTEGER NOT NULL,
    window_end_shift INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'SCHEDULED'
        CHECK (status IN ('SCHEDULED', 'ACTIVE', 'COMPLETED', 'CANCELLED')),
    grant_operation_id TEXT,
    created_at TEXT NOT NULL,
    started_at_shift INTEGER,
    started_at TEXT,
    completed_at_shift INTEGER,
    completed_at TEXT,
    cancelled_at_shift INTEGER,
    cancelled_at TEXT,
    cancel_operation_id TEXT
);

CREATE INDEX IF NOT EXISTS idx_permits_status ON permits(status);
CREATE INDEX IF NOT EXISTS idx_permits_contractor ON permits(contractor_id);

-- One row per scheduled shift of each non-cancelled permit, so the planned
-- closures can be queried by shift/team/meter without re-deriving intervals.
CREATE TABLE IF NOT EXISTS permit_scheduled_shifts (
    permit_id TEXT NOT NULL REFERENCES permits(id),
    shift INTEGER NOT NULL CHECK (shift >= 0),
    contractor_id TEXT NOT NULL,
    start_m INTEGER NOT NULL,
    end_m INTEGER NOT NULL,
    PRIMARY KEY (permit_id, shift)
);

CREATE INDEX IF NOT EXISTS idx_permit_scheduled_shift
    ON permit_scheduled_shifts(shift);

-- Durable lifecycle events for permits (START / COMPLETE / CANCEL), keeping the
-- cancellation and on-site history even after the occupation is released.
CREATE TABLE IF NOT EXISTS permit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    permit_id TEXT NOT NULL REFERENCES permits(id),
    event_type TEXT NOT NULL CHECK (event_type IN ('START', 'COMPLETE', 'CANCEL')),
    shift INTEGER NOT NULL,
    confirmed_by TEXT,
    note TEXT,
    operation_id TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_permit_events_permit ON permit_events(permit_id);

-- Caller-supplied operation ids for grant / start / complete / cancel /
-- shift advance.  Same operation_id with the same canonical request hash
-- replays the stored result; a changed body or kind is a conflict.
CREATE TABLE IF NOT EXISTS permit_operations (
    operation_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    response_body TEXT NOT NULL,
    created_at TEXT NOT NULL
);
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
