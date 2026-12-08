"""Spend vouchers (spec 14) as a state machine, explored exhaustively: the theorem, checked.

Spec 14 §7 proves that what witnesses move against one login's leases granted in any window is
at most its share. This checks that claim mechanically within small bounds, the way
`lease_model.py` checks spec 04, and checks that each safeguard the proof leans on is needed:
remove it, and the explorer finds a trace that breaks the bound.

**What is modelled.** One witnessed budget and one login, **adversarial**: in any order it may
`ACQUIRE` any amount, settle any part of a lease (so under-report as much as it likes), release
a lease, and send the payee any payment against any of its vouchers, before or after the lease
closed. One **honest** witness (spec 14 W1): it claims a voucher on first sight, before it
checks the amount, counts every payment it accepts, refuses past `granted` and once it knows the
lease has closed, reports what it counted, and finalizes a closed lease. Its report and its
final report are separate steps, so payments can interleave between them. Every payment that
moves money passes the witness (W3). Time advances in whole steps; the share window is `window`
steps.

The witness's count (`counted`) and the money it let move (`moved`) are kept apart, because a
crash can separate them. As built, the witness journals each count before the money moves
(spec 14 §5.1, W2), so a crash changes none of its state and is no step at all; the
`no-journal` mutant makes it one.

**Safeguards, each removable** (`MUTANTS`):

* `settled-charge` — a closed lease is charged at `settled`, as spec 04 §18.3 did before spec 14.
* `no-hold` — retiring a claimed lease returns its budget at once and finalizes it at `settled`,
  as a design that trusted a clock to bound the witness's lateness would.
* `no-grant-check` — the witness does not refuse a payment past the lease's `granted`.
* `late-claim` — a voucher can still be claimed after its lease closed.
* `no-close` — the witness keeps honouring a voucher after it has reported it final.
* `no-journal` — the witness counts in memory: a `crash` step makes it forget every count since
  its last report, and it carries on from the ledger's `redeemed` (spec 14 §5.1).

**Properties**, in every reachable state:

* `money` — spec 14 §7: for every window of `window` steps, what the witness let move against the
  login's leases granted in it is at most `cap`; and in all, at most `total`.
* `pool` — `committed + leased <= total` and `leased >= 0`.
* `books` — a finalized lease is booked at least at what moved against it.
"""

from __future__ import annotations

import random
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Iterator

MUTANTS: Final = (
    "settled-charge",
    "no-hold",
    "no-grant-check",
    "late-claim",
    "no-close",
    "no-journal",
)


@dataclass(frozen=True)
class Config:
    """The bounds, and which safeguards are removed."""

    total: int = 4
    cap: int = 2
    window: int = 2
    max_time: int = 4
    #: Leases the login may take in a run, to keep the space finite.
    max_leases: int = 3
    mutants: frozenset[str] = field(default_factory=frozenset)

    def has(self, mutant: str) -> bool:
        """Whether `mutant`'s safeguard is removed."""
        return mutant in self.mutants


class Lease(NamedTuple):
    """One lease: the ledger's row and the witness's count for its voucher."""

    granted: int
    at: int
    settled: int = 0
    active: bool = True
    closed_at: int = -1
    #: The witness has claimed the voucher (`leases.redeemer`).
    claimed: bool = False
    #: The ledger's `redeemed`: the highest total the witness has reported.
    redeemed: int = 0
    finalized: bool = False
    #: What the witness has let move against this voucher: the money.
    moved: int = 0
    #: What the witness counts as redeemed: `moved`, unless a crash made it forget (`no-journal`).
    counted: int = 0
    #: The witness knows the lease has closed and honours the voucher no more.
    known_closed: bool = False


class State(NamedTuple):
    """The ledger's clock, its budget row, and every lease."""

    t: int
    committed: int
    leased: int
    leases: tuple[Lease, ...]


INITIAL: Final = State(0, 0, 0, ())


def _held(lease: Lease) -> bool:
    return lease.active or (lease.claimed and not lease.finalized)


def charge(lease: Lease, config: Config) -> int:
    """What `lease` costs its login's share now (spec 14 §6.3)."""
    if _held(lease):
        return lease.granted
    if config.has("settled-charge"):
        return lease.settled
    return max(lease.settled, lease.redeemed)


def drawn(state: State, config: Config) -> int:
    """The login's draw: held leases, and those closed inside the window."""
    since = state.t - config.window
    return sum(
        charge(lease, config) for lease in state.leases if _held(lease) or lease.closed_at > since
    )


def _replace(state: State, index: int, lease: Lease, **budget: int) -> State:
    leases = (*state.leases[:index], lease, *state.leases[index + 1 :])
    return state._replace(leases=leases, **budget)


def successors(state: State, config: Config) -> Iterator[tuple[str, State]]:
    """Every step the login, the witness or the clock can take from `state`."""
    yield from _login_steps(state, config)
    yield from _witness_steps(state, config)
    if state.t < config.max_time:
        yield "tick", state._replace(t=state.t + 1)


def _login_steps(state: State, config: Config) -> Iterator[tuple[str, State]]:
    if len(state.leases) < config.max_leases:
        room = min(config.total - state.committed - state.leased, config.cap - drawn(state, config))
        for requested in range(1, config.cap + 1):
            grant = min(requested, room)
            if grant > 0:
                lease = Lease(granted=grant, at=state.t)
                yield (
                    f"acquire {requested} -> {grant}",
                    state._replace(leases=(*state.leases, lease), leased=state.leased + grant),
                )
    for i, lease in enumerate(state.leases):
        if lease.active:
            for amount in range(1, lease.granted - lease.settled + 1):
                settled = lease._replace(settled=lease.settled + amount)
                yield (
                    f"settle {i} {amount}",
                    _replace(
                        state,
                        i,
                        settled,
                        committed=state.committed + amount,
                        leased=state.leased - amount,
                    ),
                )
            yield f"release {i}", _retire(state, i, config)
        # Any amount up to the largest grant, so past this lease's too: the witness claims the
        # voucher before it checks the amount, so even a refused payment claims. Beyond
        # `total + 1` moved, every property that can break has broken: stop there, so a
        # witness that ignores `granted` still leaves a finite space.
        headroom = config.total + 1 - sum(other.moved for other in state.leases)
        for amount in range(1, min(config.cap, headroom) + 1):
            paid = _pay(state, i, amount, config)
            if paid is not None:
                yield f"pay {i} {amount}", paid


def _retire(state: State, index: int, config: Config) -> State:
    """RELEASE (spec 14 §6.2): an unclaimed lease returns its budget; a claimed one is held."""
    lease = state.leases[index]
    closed = lease._replace(active=False, closed_at=state.t)
    if lease.claimed and not config.has("no-hold"):
        return _replace(state, index, closed)
    outstanding = lease.granted - lease.settled
    return _replace(
        state, index, closed._replace(finalized=True), leased=state.leased - outstanding
    )


def _pay(state: State, index: int, amount: int, config: Config) -> State | None:
    """The login sends a payment to the payee; `None` if the witness changes nothing."""
    lease = state.leases[index]
    if not lease.claimed:
        if not lease.active and not config.has("late-claim"):
            return None  # spec 14 §5 step 2: a closed lease's voucher cannot be claimed
        lease = lease._replace(claimed=True, counted=lease.redeemed)
    refused = (lease.known_closed and not config.has("no-close")) or (
        lease.counted + amount > lease.granted and not config.has("no-grant-check")
    )
    if not refused:
        lease = lease._replace(counted=lease.counted + amount, moved=lease.moved + amount)
    if lease == state.leases[index]:
        return None
    return _replace(state, index, lease)


def _witness_steps(state: State, config: Config) -> Iterator[tuple[str, State]]:
    reported = state
    for i, lease in enumerate(state.leases):
        if lease.claimed and not lease.finalized:
            update = lease._replace(redeemed=max(lease.redeemed, lease.counted))
            if not lease.active and not config.has("no-close"):
                update = update._replace(known_closed=True)
            reported = _replace(reported, i, update)
    if reported != state:
        yield "report", reported
    for i, lease in enumerate(state.leases):
        final = lease.known_closed or config.has("no-close")
        if lease.claimed and not lease.finalized and not lease.active and final:
            spent = max(lease.settled, lease.redeemed, lease.counted)
            yield (
                f"finalize {i}",
                _replace(
                    state,
                    i,
                    lease._replace(redeemed=max(lease.redeemed, lease.counted), finalized=True),
                    committed=state.committed + spent - lease.settled,
                    leased=state.leased - (lease.granted - lease.settled),
                ),
            )
    if config.has("no-journal"):
        yield from _crash(state)


def _crash(state: State) -> Iterator[tuple[str, State]]:
    """An in-memory witness restarts: it carries on from the ledger (spec 14 §5.1).

    Its next claim of each voucher returns the ledger's `redeemed` and whether the lease is
    still active, so its count falls back to the last report and it knows what has closed.
    """
    crashed = state
    for i, lease in enumerate(state.leases):
        if lease.claimed and not lease.finalized:
            forgot = lease._replace(counted=lease.redeemed, known_closed=not lease.active)
            crashed = _replace(crashed, i, forgot)
    if crashed != state:
        yield "crash", crashed


def violations(state: State, config: Config) -> list[str]:
    """Which properties `state` breaks."""
    out: list[str] = []
    if sum(lease.moved for lease in state.leases) > config.total or any(
        sum(lease.moved for lease in state.leases if start <= lease.at < start + config.window)
        > config.cap
        for start in range(state.t + 1)
    ):
        out.append("money")
    if state.committed + state.leased > config.total or state.leased < 0:
        out.append("pool")
    if any(
        lease.finalized and lease.moved > max(lease.settled, lease.redeemed)
        for lease in state.leases
    ):
        out.append("books")
    return out


@dataclass(frozen=True)
class Outcome:
    """What one exploration found."""

    #: States visited (exhaustive) or steps taken (random walks).
    states: int
    #: Per property broken, the shortest trace found to a state that breaks it.
    found: dict[str, tuple[str, ...]] = field(default_factory=dict)

    @property
    def violated(self) -> tuple[str, ...]:
        """The properties broken, in a fixed order."""
        return tuple(name for name in ("money", "pool", "books") if name in self.found)


def explore(config: Config, *, stop_at: str | None = None) -> Outcome:
    """Breadth first over every reachable state, recording the shortest trace per violation.

    With `stop_at`, stop as soon as that property breaks: breadth first, the trace found is
    already a shortest one, and a mutant's space can be far larger than the protocol's.
    `Outcome.states` is then the states seen until that point.
    """
    parent: dict[State, tuple[State, str] | None] = {INITIAL: None}
    queue: deque[State] = deque([INITIAL])
    found: dict[str, tuple[str, ...]] = {}
    while queue:
        state = queue.popleft()
        for name in violations(state, config):
            if name not in found:
                found[name] = _trace(parent, state)
        if stop_at is not None and stop_at in found:
            break
        for label, successor in successors(state, config):
            if successor not in parent:
                parent[successor] = (state, label)
                queue.append(successor)
    return Outcome(len(parent), found)


def walk(config: Config, *, walks: int, length: int, seed: int) -> Outcome:
    """Random walks of up to `length` steps from the start, for bounds too large to exhaust."""
    rng = random.Random(seed)  # noqa: S311 - a reproducible search, not a secret
    found: dict[str, tuple[str, ...]] = {}
    steps = 0
    for _ in range(walks):
        state, trace = INITIAL, []
        for _ in range(length):
            options = list(successors(state, config))
            if not options:
                break
            label, state = rng.choice(options)
            trace.append(label)
            steps += 1
            for name in violations(state, config):
                if name not in found or len(trace) < len(found[name]):
                    found[name] = tuple(trace)
    return Outcome(steps, found)


def _trace(parent: dict[State, tuple[State, str] | None], state: State) -> tuple[str, ...]:
    steps: list[str] = []
    link = parent[state]
    while link is not None:
        state, label = link
        steps.append(label)
        link = parent[state]
    return tuple(reversed(steps))


def replay(config: Config, labels: tuple[str, ...] | list[str]) -> State:
    """The state a trace of step labels reaches; raises if a step is not possible."""
    state = INITIAL
    for label in labels:
        for candidate, successor in successors(state, config):
            if candidate == label:
                state = successor
                break
        else:
            raise ValueError(f"{label!r} is not a step from {state}")
    return state
