"""The lease protocol as a state machine, for exhaustive and random exploration — GAP-B1, RD-1.

Spec 04 §15 reports a model run before the spec was written, and the script behind it was never
committed, so its table could not be reproduced (`research/lease-plan.md` GAP-B). This is that
model, written down. It is small on purpose: one budget row, a handful of leases, integer
amounts and integer time, every operation one atomic step. `run_lease_model_check.py` explores
it exhaustively within bounds and by random walk, once as built and once with each guard
removed; `tests/integration/test_lease_model.py` replays random traces through the real SQL
functions and checks the model and Postgres agree after every step.

**What is modelled.** `ACQUIRE`, a PEP's local `RESERVE` (the money leaves at this point),
`LEDGER_COMMIT` with the PEP's reported actual, a duplicated delivery of a commit, `RELEASE`,
`REAP`, and time. Each PEP has a clock offset from the ledger's. The two clock rules: `pep`,
migration `0015` (a lease stamped on the PEP's clock) and `ledger`, `0016` (stamped on the
ledger's, counted by the PEP from when it asked; spec 04 §9.4).

**Guards** (spec 04 §5), each removable: G1 the row lock (removed, `ACQUIRE` reads and writes in
two steps another can interleave with), G2 the clamp to `outstanding`, G3 refusing a commit to a
lease that is not active, G4 idempotency by reservation id, and the skew margin `S` (removed,
the PEP stops at `expires` and the reaper takes it at `expires`).

**Properties**, checked in every reachable state:

* `pool` — `committed + leased <= total`, `leased >= 0`.
* `money` — what PEPs spent (reserved) never exceeds `total` plus what could not be recorded:
  spend still unreported on a lease the ledger already took back, or refused for that reason.
  That margin is spec 04 §14 item 3, stated: a crashed or partitioned PEP's late report is
  dropped from the budget and flagged, and the pool stays correct.
* `books` — `committed` is exactly the sum of distinct reservations applied.
* `reclaim` — the ledger never reclaims a lease its PEP may still reserve from (CH-7's failure).
"""

from __future__ import annotations

import random
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from typing import Final, Literal

GUARDS: Final = frozenset({"G1", "G2", "G3", "G4", "margin"})
ClockRule = Literal["ledger", "pep"]


@dataclass(frozen=True)
class Config:
    """The bounds and the variant."""

    peps: int = 2
    total: int = 4
    lease: int = 2
    ttl: int = 4
    skew: int = 1
    #: Each PEP's clock minus the ledger's.
    offsets: tuple[int, ...] = (0, 0)
    max_time: int = 7
    #: Leases each PEP may take in a run, to keep the space finite.
    max_leases: int = 2
    guards: frozenset[str] = GUARDS
    clock: ClockRule = "ledger"
    #: A PEP may report this much more than it reserved (G2's case).
    over_report: int = 1

    def has(self, guard: str) -> bool:
        """Whether `guard` is in place."""
        return guard in self.guards


@dataclass(frozen=True)
class Lease:
    """One lease, as the ledger and its PEP see it."""

    id: int
    pep: int
    granted: int
    settled: int = 0
    #: `A`ctive, `R`eleased, `E`xpired.
    state: str = "A"
    #: When the reaper may consider it ended, on the ledger's clock.
    expires: int = 0
    #: When its PEP considers it ended, on the PEP's clock.
    local_expires: int = 0
    #: Reserved against it so far, by the PEP.
    reserved: int = 0
    #: The PEP has let it go. Its own view, independent of the ledger's `state`: a PEP does not
    #: learn that the reaper took its lease back.
    dropped: bool = False


@dataclass(frozen=True)
class State:
    """Everything, hashable, so a search can remember where it has been."""

    time: int = 0
    committed: int = 0
    leased: int = 0
    leases: tuple[Lease, ...] = ()
    #: `(reservation id, lease id, pep, amount)` reserved and not yet reported.
    pending: frozenset[tuple[int, int, int, int]] = frozenset()
    #: Reservation ids the ledger has applied (G4's record).
    applied: frozenset[int] = frozenset()
    #: Sum of distinct applied amounts: what `committed` should be.
    applied_total: int = 0
    #: `(lease id, reservation id, amount)` reported once, which the network may deliver again.
    delivered: frozenset[tuple[int, int, int]] = frozenset()
    spent: int = 0
    #: Reserved amounts whose report the ledger refused because the lease had left `active`.
    refused: int = 0
    next_id: int = 1
    #: G1 removed: an `ACQUIRE` that has read `available` and not yet written, by PEP.
    reads: frozenset[tuple[int, int]] = frozenset()
    #: The first property this state breaks, if any.
    broken: str | None = None


@dataclass(frozen=True)
class Step:
    """One transition: a label for traces and the state it leads to."""

    label: str
    state: State


def pep_clock(config: Config, state: State, pep: int) -> int:
    """PEP `pep`'s reading of the time."""
    return state.time + config.offsets[pep]


def held(state: State, pep: int) -> Lease | None:
    """The newest lease PEP `pep` has not let go, whatever the ledger did with it."""
    mine = [lease for lease in state.leases if lease.pep == pep and not lease.dropped]
    return mine[-1] if mine else None


def _unrecordable(state: State) -> int:
    inactive = {lease.id for lease in state.leases if lease.state != "A"}
    return state.refused + sum(p[3] for p in state.pending if p[1] in inactive)


def _replace_lease(state: State, lease: Lease) -> tuple[Lease, ...]:
    return tuple(lease if old.id == lease.id else old for old in state.leases)


def _check(config: Config, state: State) -> State:
    if state.broken is not None:
        return state
    broken = None
    if state.leased < 0 or state.committed + state.leased > config.total:
        broken = "pool"
    elif state.spent > config.total + _unrecordable(state):
        broken = "money"
    elif state.committed != state.applied_total:
        broken = "books"
    return replace(state, broken=broken) if broken else state


def _grant(config: Config, state: State, pep: int, available: int) -> State:
    grant = min(config.lease, available)
    if grant <= 0:
        return state
    sent = pep_clock(config, state, pep)
    if config.clock == "ledger":
        expires = state.time + config.ttl
    else:
        # Migration 0015: stamped `p_now + ttl` on the PEP's clock, read by the reaper as its own.
        expires = sent + config.ttl
    lease = Lease(
        id=state.next_id,
        pep=pep,
        granted=grant,
        expires=expires,
        local_expires=sent + config.ttl,
    )
    return replace(
        state,
        leased=state.leased + grant,
        leases=(*state.leases, lease),
        next_id=state.next_id + 1,
    )


def _ledger_commit(
    config: Config, state: State, lease_id: int, rid: int, amount: int, reserved: int
) -> State:
    lease = next(lease for lease in state.leases if lease.id == lease_id)
    if config.has("G4") and rid in state.applied:
        return state
    if lease.state != "A" and config.has("G3"):
        # Refused and recorded as an anomaly (spec 04 §11): the spend is not in the books.
        return replace(state, refused=state.refused + reserved)
    applied = min(amount, lease.granted - lease.settled) if config.has("G2") else amount
    if applied <= 0:
        return state
    first = rid not in state.applied
    return replace(
        state,
        committed=state.committed + applied,
        leased=state.leased - applied,
        leases=_replace_lease(state, replace(lease, settled=lease.settled + applied)),
        applied=state.applied | {rid},
        applied_total=state.applied_total + (applied if first else 0),
    )


def steps(config: Config, state: State) -> Iterator[Step]:
    """Every transition enabled in `state`."""
    if state.broken is not None:
        return
    margin = config.skew if config.has("margin") else 0
    for pep in range(config.peps):
        now = pep_clock(config, state, pep)
        lease = held(state, pep)
        taken = sum(1 for one in state.leases if one.pep == pep)
        live = lease is not None and now < lease.local_expires - margin
        # ACQUIRE: when it holds nothing it may still use.
        if not live and taken < config.max_leases:
            reading = dict(state.reads).get(pep)
            if config.has("G1"):
                available = config.total - state.committed - state.leased
                yield Step(f"p{pep} acquire", _check(config, _grant(config, state, pep, available)))
            elif reading is None:
                available = config.total - state.committed - state.leased
                yield Step(
                    f"p{pep} reads available={available}",
                    replace(state, reads=state.reads | {(pep, available)}),
                )
            else:
                unread = frozenset(r for r in state.reads if r[0] != pep)
                after = _grant(config, replace(state, reads=unread), pep, reading)
                yield Step(f"p{pep} acquire on a stale read", _check(config, after))
        # RESERVE: locally, while the lease is live and has room. The money leaves here.
        if lease is not None and live and lease.reserved < lease.granted:
            rid = state.next_id
            after = replace(
                state,
                leases=_replace_lease(state, replace(lease, reserved=lease.reserved + 1)),
                pending=state.pending | {(rid, lease.id, pep, 1)},
                spent=state.spent + 1,
                next_id=rid + 1,
            )
            yield Step(f"p{pep} reserves 1 on lease {lease.id}", _check(config, after))
        # RELEASE: once nothing reserved on it is still unreported (G5, always on). A lease the
        # reaper already took is only let go: the ledger refuses a second return.
        if lease is not None and not any(p[1] == lease.id for p in state.pending):
            if lease.state == "A":
                after = replace(
                    state,
                    leased=state.leased - (lease.granted - lease.settled),
                    leases=_replace_lease(state, replace(lease, state="R", dropped=True)),
                )
            else:
                after = replace(state, leases=_replace_lease(state, replace(lease, dropped=True)))
            yield Step(f"p{pep} releases lease {lease.id}", _check(config, after))
    # LEDGER_COMMIT: report a pending reservation, honestly or over-reported.
    for rid, lease_id, pep, amount in sorted(state.pending):
        unsent = state.pending - {(rid, lease_id, pep, amount)}
        for actual in {amount, amount + config.over_report}:
            after = _ledger_commit(
                config, replace(state, pending=unsent), lease_id, rid, actual, amount
            )
            after = replace(after, delivered=after.delivered | {(lease_id, rid, actual)})
            yield Step(f"p{pep} commits {actual} for r{rid}", _check(config, after))
    # A duplicated delivery of a commit already sent.
    for lease_id, rid, actual in sorted(state.delivered):
        undelivered = state.delivered - {(lease_id, rid, actual)}
        replayed = _ledger_commit(config, state, lease_id, rid, actual, 0)
        after = replace(replayed, delivered=undelivered)
        yield Step(f"replay r{rid}", _check(config, after))
    # REAP: on the ledger's clock.
    for lease in state.leases:
        if lease.state == "A" and state.time > lease.expires + margin:
            pep_now = pep_clock(config, state, lease.pep)
            after = replace(
                state,
                leased=state.leased - (lease.granted - lease.settled),
                leases=_replace_lease(state, replace(lease, state="E")),
            )
            if pep_now < lease.local_expires - margin and lease.reserved < lease.granted:
                after = replace(after, broken="reclaim")
            yield Step(f"reap lease {lease.id}", _check(config, after))
    if state.time < config.max_time:
        yield Step("tick", replace(state, time=state.time + 1))


@dataclass
class Result:
    """What an exploration found."""

    states: int = 0
    violations: dict[str, int] = field(default_factory=dict)
    #: The shortest trace to each property's first violation.
    traces: dict[str, list[str]] = field(default_factory=dict)


def explore(config: Config, *, limit: int = 2_000_000) -> Result:
    """Every reachable state, breadth first, so each counterexample found is a shortest one."""
    start = State()
    seen: dict[State, tuple[State | None, str]] = {start: (None, "")}
    frontier = [start]
    result = Result()
    while frontier and len(seen) < limit:
        following: list[State] = []
        for state in frontier:
            for step in steps(config, state):
                if step.state in seen:
                    continue
                seen[step.state] = (state, step.label)
                broken = step.state.broken
                if broken is not None:
                    result.violations[broken] = result.violations.get(broken, 0) + 1
                    if broken not in result.traces:
                        result.traces[broken] = _trace(seen, step.state)
                else:
                    following.append(step.state)
        frontier = following
    result.states = len(seen)
    if frontier:
        result.violations["search-limit"] = len(frontier)
    return result


def _trace(seen: dict[State, tuple[State | None, str]], state: State) -> list[str]:
    labels = []
    current: State | None = state
    while current is not None:
        parent, label = seen[current]
        if label:
            labels.append(label)
        current = parent
    return list(reversed(labels))


def walk(config: Config, rng: random.Random, length: int) -> str | None:
    """One random interleaving; the property it broke, if any."""
    state = State()
    for _ in range(length):
        options = list(steps(config, state))
        if not options:
            return None
        state = rng.choice(options).state
        if state.broken is not None:
            return state.broken
    return None


__all__ = ["GUARDS", "Config", "Lease", "Result", "State", "Step", "explore", "steps", "walk"]
