"""Pure batch-assignment solver for precast paving slab work orders.

The on-site record only stores *physical* movements (how many slabs went from
one location to another) plus optional *evidence* stating how many slabs of a
given batch were part of a movement.  Two batches of slabs look identical, so
the exact batch of every slab is generally unknown.

This module enumerates every batch assignment that

* starts from the registered initial per-stack batch stock,
* reproduces every registered movement in chronological order, and
* satisfies every still-valid evidence row.

The work-order limits (at most two batches, four stacks, 16 slabs) keep the
state space small: a state only records, per location, how many slabs of each
batch are present, and memoization makes the depth-first enumeration exact
without tracking individual slab identities.  A slab that leaves a location
in one move can never split, so per-batch origin availability plus the
one-slab-per-meter rule fully captures "one slab goes to one place in one
move".

The module is deliberately free of SQLite/HTTP concerns so the rules can be
unit-tested directly and reused inside service transactions.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Mapping, Optional, Sequence, Set, Tuple

STACK = "STACK"
METER = "METER"

TRANSFER = "TRANSFER"  # stack -> stack
INSTALL = "INSTALL"  # stack -> empty meter, exactly one slab
REMOVE = "REMOVE"  # meter -> stack, exactly the slab previously installed there

Location = Tuple[str, str]  # (loc_type, loc_id); meters encode the integer as str


@dataclass(frozen=True)
class Move:
    """One registered physical movement with its still-valid evidence."""

    seq: int
    kind: str
    from_type: str
    from_loc: str
    to_type: str
    to_loc: str
    quantity: int
    evidence: Mapping[str, int] = field(default_factory=dict)

    @property
    def origin(self) -> Location:
        return (self.from_type, self.from_loc)

    @property
    def destination(self) -> Location:
        return (self.to_type, self.to_loc)


@dataclass(frozen=True)
class Analysis:
    feasible: bool
    # Distinct terminal states; each state maps a location to a per-batch tuple.
    terminal_states: Tuple[Dict[Location, Tuple[int, ...]], ...]
    possible_batches: Dict[str, Tuple[str, ...]]  # meter loc -> possible batch ids
    installed_meters: Tuple[str, ...]
    # Minimum/maximum number of unreleased slabs among currently installed meters.
    unreleased_min: int
    unreleased_max: int
    unreleased_per_meter: Dict[str, Dict[str, int]]
    physical_totals: Dict[Location, int]  # deterministic current physical counts
    batch_ids: Tuple[str, ...]
    meter_locations: Tuple[str, ...]
    released_batches: Tuple[str, ...]


def _empty_counts(batch_count: int) -> Tuple[int, ...]:
    return tuple(0 for _ in range(batch_count))


def physical_replay(
    initial_totals: Mapping[Location, int],
    locations: Sequence[Location],
    moves: Sequence[Move],
) -> Dict[Location, int]:
    """Replay movements batch-agnostically to get deterministic physical counts.

    Raises ``ValueError`` when a movement exceeds the origin's actual stock or
    installs into an occupied meter / removes from an empty meter; the service
    rejects such records before they are stored, so an exception here signals
    corrupted data.
    """
    totals: Dict[Location, int] = {loc: int(initial_totals.get(loc, 0)) for loc in locations}
    for move in moves:
        origin = move.origin
        destination = move.destination
        if origin not in totals or destination not in totals:
            raise ValueError(f"movement {move.seq} references an unregistered location")
        if totals[origin] < move.quantity:
            raise ValueError(
                f"movement {move.seq} needs {move.quantity} slabs but origin holds {totals[origin]}"
            )
        if move.kind == INSTALL:
            if totals[destination] != 0:
                raise ValueError(f"movement {move.seq} installs into an occupied meter {destination}")
        if move.kind == REMOVE and totals[origin] != 1:
            raise ValueError(f"movement {move.seq} removes from meter {origin} that does not hold one slab")
        totals[origin] -= move.quantity
        totals[destination] += move.quantity
    return totals


def _compositions(
    move: Move, batch_ids: Sequence[str], batch_index: Mapping[str, int]
) -> List[Tuple[int, ...]]:
    """All per-batch quantity tuples that satisfy this move and its evidence."""
    q = move.quantity
    fixed: Dict[int, int] = {}
    for batch_id, count in move.evidence.items():
        if count <= 0 or count > q:
            return []
        fixed[batch_index[batch_id]] = count
    fixed_total = sum(fixed.values())
    if fixed_total > q:
        return []

    free_indexes = [i for i in range(len(batch_ids)) if i not in fixed]
    results: List[Tuple[int, ...]] = []

    def fill(pos: int, remaining: int, current: List[int]) -> None:
        if pos == len(free_indexes):
            if remaining != 0:
                return
            row = list(current)
            for index, value in fixed.items():
                row[index] = value
            results.append(tuple(row))
            return
        index = free_indexes[pos]
        if pos == len(free_indexes) - 1:
            current[index] = remaining
            fill(pos + 1, 0, current)
            current[index] = 0
            return
        for take in range(remaining + 1):
            current[index] = take
            fill(pos + 1, remaining - take, current)
        current[free_indexes[pos]] = 0

    base = [0] * len(batch_ids)
    fill(0, q - fixed_total, base)
    return results


def analyze(
    initial: Mapping[Location, Mapping[str, int]],
    stack_locations: Sequence[Location],
    meter_locations: Sequence[str],
    moves: Sequence[Move],
    batch_ids: Sequence[str],
    released_batches: Set[str],
) -> Analysis:
    """Enumerate all feasible full-record batch assignments and aggregate.

    ``initial`` maps every pre-populated location to per-batch quantities;
    meters start empty and need not appear.  ``moves`` must be ordered by
    registration sequence and carry only still-valid evidence.
    """
    batch_tuple = tuple(batch_ids)
    batch_index = {batch_id: i for i, batch_id in enumerate(batch_tuple)}
    meter_locs: Tuple[Location, ...] = tuple((METER, m) for m in meter_locations)
    locations: List[Location] = list(stack_locations) + list(meter_locs)

    initial_state: Dict[Location, Tuple[int, ...]] = {}
    initial_totals: Dict[Location, int] = {}
    for loc in locations:
        per_batch = initial.get(loc, {})
        row = tuple(int(per_batch.get(batch_id, 0)) for batch_id in batch_tuple)
        initial_state[loc] = row
        initial_totals[loc] = sum(row)

    physical = physical_replay(initial_totals, locations, moves)
    installed_meters = tuple(m for m in meter_locations if physical[(METER, m)] > 0)

    # State encoding: one flattened tuple over ordered locations and batches.
    width = len(batch_tuple)

    def encode(state: Mapping[Location, Tuple[int, ...]]) -> Tuple[int, ...]:
        flat: List[int] = []
        for loc in locations:
            flat.extend(state[loc])
        return tuple(flat)

    def decode(flat: Tuple[int, ...]) -> Dict[Location, Tuple[int, ...]]:
        return {
            loc: tuple(flat[pos * width : (pos + 1) * width])
            for pos, loc in enumerate(locations)
        }

    start = encode(initial_state)
    visited: Set[Tuple[int, Tuple[int, ...]]] = set()
    terminals: Set[Tuple[int, ...]] = set()

    def dfs(index: int, flat: Tuple[int, ...]) -> None:
        if index == len(moves):
            terminals.add(flat)
            return
        key = (index, flat)
        if key in visited:
            return
        visited.add(key)

        move = moves[index]
        origin = move.origin
        destination = move.destination
        origin_pos = locations.index(origin)
        dest_pos = locations.index(destination)
        origin_slice = slice(origin_pos * width, (origin_pos + 1) * width)
        dest_slice = slice(dest_pos * width, (dest_pos + 1) * width)
        origin_row = flat[origin_slice]
        dest_row = flat[dest_slice]

        if move.kind == INSTALL and sum(dest_row) != 0:
            return
        if move.kind == REMOVE and sum(origin_row) != 1:
            return

        for composition in _compositions(move, batch_tuple, batch_index):
            if any(composition[b] > origin_row[b] for b in range(width)):
                continue
            nxt = list(flat)
            for b in range(width):
                nxt[origin_pos * width + b] = origin_row[b] - composition[b]
                nxt[dest_pos * width + b] = dest_row[b] + composition[b]
            dfs(index + 1, tuple(nxt))

    dfs(0, start)

    terminal_dicts = tuple(decode(flat) for flat in sorted(terminals))
    feasible = bool(terminal_dicts)

    possible_batches: Dict[str, Tuple[str, ...]] = {}
    unreleased_per_meter: Dict[str, Dict[str, int]] = {}
    unreleased_idx = [i for i, b in enumerate(batch_tuple) if b not in released_batches]

    overall_min: Optional[int] = None
    overall_max: Optional[int] = None

    for meter in installed_meters:
        loc = (METER, meter)
        possible: Set[str] = set()
        per_state_totals: List[int] = []
        for state in terminal_dicts:
            row = state[loc]
            unreleased_here = sum(row[i] for i in unreleased_idx)
            per_state_totals.append(unreleased_here)
            for i, count in enumerate(row):
                if count > 0:
                    possible.add(batch_tuple[i])
        possible_batches[meter] = tuple(sorted(possible))
        if per_state_totals:
            meter_min = min(per_state_totals)
            meter_max = max(per_state_totals)
        else:
            meter_min = 0
            meter_max = 0
        unreleased_per_meter[meter] = {"min": meter_min, "max": meter_max}

    if terminal_dicts:
        totals_per_state = [
            sum(
                state[(METER, meter)][i]
                for meter in installed_meters
                for i in unreleased_idx
            )
            for state in terminal_dicts
        ]
        overall_min = min(totals_per_state)
        overall_max = max(totals_per_state)
    else:
        overall_min = 0
        overall_max = 0

    return Analysis(
        feasible=feasible,
        terminal_states=terminal_dicts,
        possible_batches=possible_batches,
        installed_meters=installed_meters,
        unreleased_min=overall_min,
        unreleased_max=overall_max,
        unreleased_per_meter=unreleased_per_meter,
        physical_totals=physical,
        batch_ids=batch_tuple,
        meter_locations=tuple(meter_locations),
        released_batches=tuple(sorted(released_batches)),
    )
