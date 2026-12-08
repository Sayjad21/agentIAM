"""`ACQUIRE`, `RELEASE`, `REAP`, `LEDGER_COMMIT` — spec 04 §4.1, §4.4, §4.5, §4.6.

`RESERVE` and `COMMIT` are PEP-side, local, no-network operations (spec 04 §4.2, §4.3) and
live in `agentiam_pep.lease` instead — this module only holds the operations that mutate the
database. Each operation here runs in its own serialized transaction on the rows it touches,
matching spec 04 §4's "everything inside BEGIN … COMMIT runs in one serialized transaction."
Callers pass a fresh `AsyncSession` per call (concurrent operations must not share a session
— SQLAlchemy sessions are not safe for concurrent use) and an explicit `now`, so every
operation is deterministic and testable without a real clock.

**No `max_fraction` clamp on `ACQUIRE`.** Spec 04 §4.1's pseudocode computes
`grant = min(requested, available, max_fraction * available)`, but that clamp belongs to
adaptive lease sizing (spec 04 §12, T-015 — deferred) rather than to a caller's explicit
`requested` amount. Applying it here is also mathematically incompatible with this
ticket's own acceptance test: it shrinks each subsequent grant by 25% of what remains
instead of ever reaching zero, so a fixed `requested` value never triggers `Insufficient`
in any finite number of calls. See ADR-015.

**`ledger_commit()` checks idempotency after locking the lease, not before.** Spec 04 §4.4's
own pseudocode writes the `reservation_id` dedup check *before* `SELECT lease FOR UPDATE`.
Taken literally that is a TOCTOU race: two concurrent commits carrying the same
`reservation_id` can both read "not yet settled" before either takes the lock, and both then
apply. Checking after the lock closes it — the postcondition (a duplicate is a no-op) is
identical, only the order of two independent reads changed. See ADR-016.

**The guards run inside Postgres** (BC-01, spec 04 §18, ADR-085). `ACQUIRE`, `RELEASE`,
`LEDGER_COMMIT` and the retire step shared with `REAP` are `SECURITY DEFINER` functions created
by migration `0011`; the functions below call them and keep their signatures, so every caller
and test exercises the SQL. A PEP connects as its own login with `EXECUTE` on three of them and
no write on the ledger tables, so it cannot skip a guard by issuing its own SQL. `split_budget`
stays here: it is a control-plane operation no PEP may perform.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.engine import Result
from sqlalchemy.exc import DBAPIError, NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession

from agentiam_controlplane.db.models import (
    BudgetRow,
    LeaseRow,
)
from agentiam_controlplane.errors import (
    AllocationError,
    LeaseCappedError,
    LeaseNotActiveError,
    LeaseUnavailableError,
)
from agentiam_core.models import LeaseState

#: Clock-skew allowance (spec 04 §9). A PEP must stop using a lease at `expires_at - S`;
#: the reaper must not reclaim before `expires_at + S`. The `2S` gap is what keeps the two
#: views from ever overlapping. Fixed here until a later ticket needs it to be configurable
#: per deployment (spec 04 §12 lists it as a tunable, with this value as the default).
SKEW_ALLOWANCE = timedelta(seconds=5)


async def split_budget(
    session: AsyncSession,
    *,
    parent_budget_id: uuid.UUID,
    dimension: str,
    allocations: Mapping[str, Decimal],
) -> dict[str, uuid.UUID]:
    """Carve a pool into per-child allocations — spec 04 §13, the static half of INV-5.

    The whole division happens under the parent's row lock, in one transaction: the sum is
    checked against what the parent actually has left, then every child row is created and
    the parent's `allocated` is raised by the same total. Splitting in two steps would let
    a concurrent `ACQUIRE` slip between the check and the writes and lease out budget this
    call has already promised away.

    Args:
        session: A fresh session.
        parent_budget_id: The pool row being divided.
        dimension: The dimension being divided. Recorded on each child row.
        allocations: `{agent_id: amount}`. Every amount must be positive.

    Returns:
        `{agent_id: budget_id}` for the rows created.

    Raises:
        ValueError: No allocations given, or one is not positive. Both are programming
            errors: a child with no budget is expressed by a `BudgetCeiling` caveat of
            zero, not by a ledger row of zero.
        AllocationError: The split exceeds what the parent can promise. Nothing is
            created — the check runs before any insert, inside the lock.
    """
    if not allocations:
        raise ValueError("split_budget() needs at least one allocation")
    for agent_id, amount in allocations.items():
        if amount <= 0:
            raise ValueError(f"allocation for {agent_id!r} must be positive, got {amount}")

    requested = sum(allocations.values(), Decimal(0))

    async with session.begin():
        parent = (
            await session.execute(
                select(BudgetRow).where(BudgetRow.id == parent_budget_id).with_for_update()
            )
        ).scalar_one()

        if requested > parent.available:
            raise AllocationError(
                f"cannot allocate {requested} from budget {parent_budget_id}: "
                f"only {parent.available} of {parent.total} is unspoken for "
                f"(committed {parent.committed}, leased {parent.leased}, "
                f"already allocated {parent.allocated})"
            )

        created: dict[str, uuid.UUID] = {}
        for agent_id, amount in allocations.items():
            child = BudgetRow(
                mandate_id=parent.mandate_id,
                dimension=dimension,
                total=amount,
                parent_budget_id=parent.id,
                agent_id=agent_id,
                # A child is held to its parent's share rule, of its own total (spec 04 §18.3).
                max_fraction=parent.max_fraction,
                share_window=parent.share_window,
            )
            session.add(child)
            await session.flush()
            created[agent_id] = child.id

        parent.allocated += requested

    return created


async def acquire(
    session: AsyncSession,
    *,
    mandate_id: uuid.UUID,
    dimension: str,
    requested: Decimal,
    pep_id: str,
    ttl: timedelta,
    now: datetime,
    agent_id: str | None = None,
) -> LeaseRow:
    """`ACQUIRE` — spec 04 §4.1, run by `ledger_acquire` (migrations `0011`…`0013`).

    Args:
        session: A fresh session; concurrent acquires must not share one.
        mandate_id: Which mandate's budget to draw from.
        dimension: Which budget dimension.
        requested: How much the caller wants. The grant is `min(requested, available)`,
            and for a PEP login also at most its remaining share (spec 04 §18.3).
        pep_id: Which PEP instance is asking — a label; the ledger records the login too.
        ttl: How long the lease lives. Must be in `(0, 1 hour]` (spec 04 §18.1 rule 4).
        now: The caller's instant. For a PEP login it is not used: the ledger stamps
            `granted_at` and `expires_at = granted_at + ttl` on its own clock (spec 04 §9.4,
            migration `0016`), and the PEP counts the lease from when it asked
            (`LeaseGrant.on_local_clock`). The schema owner's lease is stamped `now`, which
            is how tests place one in time.
        agent_id: Draw from this agent's **allocation** instead of the shared pool. `None`
            — the default and spec 04 §13's default mode — means the pool row itself, so
            every sibling competes for one balance.

    Returns:
        The new lease, as the ledger stored it. Not attached to `session`. For a witnessed
        budget its `voucher` is set: the plaintext the PEP sends to the witness (spec 14 §3),
        which the ledger returns this once and never stores.

    Raises:
        LeaseCappedError: The pool has budget, but this login has drawn its share for
            the window (spec 04 §18.3). A subclass of `LeaseUnavailableError`.
        LeaseUnavailableError: `grant <= 0` — nothing left to give — or the mandate has
            expired (spec 04 §18.5, migration `0013`).
        NoResultFound: No budget row for this mandate and dimension (or allocation).
        DBAPIError: The ledger refused the call — a `ttl` outside the bound, no clock, or a
            login that is not allowed to acquire.
    """
    async with session.begin():
        row = (
            await _call(
                session,
                "SELECT * FROM ledger_acquire(CAST(:mandate_id AS uuid), CAST(:dimension AS text), "
                "CAST(:requested AS numeric), CAST(:pep_id AS text), CAST(:ttl AS interval), "
                "CAST(:now AS timestamptz), CAST(:agent_id AS text))",
                mandate_id=mandate_id,
                dimension=dimension,
                requested=requested,
                pep_id=pep_id,
                ttl=ttl,
                now=now,
                agent_id=agent_id,
            )
        ).one()
    held_by = f" allocation {agent_id!r}" if agent_id is not None else " pool"
    if row.o_status == "unknown":
        raise NoResultFound(f"no budget{held_by} for mandate {mandate_id} dimension {dimension!r}")
    if row.o_status == "capped":
        raise LeaseCappedError(
            f"login has drawn {row.o_drawn} of its {row.o_cap} share of the{held_by} for "
            f"mandate {mandate_id} dimension {dimension!r}",
            cap=row.o_cap,
            drawn=row.o_drawn,
        )
    if row.o_status == "expired":
        # Spec 04 §18.5: answered as an empty pool, which it now is for anyone leasing.
        raise LeaseUnavailableError(f"mandate {mandate_id} has expired: nothing more is leased")
    if row.o_status != "granted":
        raise LeaseUnavailableError(
            f"no budget available in the{held_by} for mandate {mandate_id} dimension {dimension!r}"
        )
    return LeaseRow(
        id=row.o_lease_id,
        budget_id=row.o_budget_id,
        pep_id=pep_id,
        granted=row.o_granted,
        settled=Decimal("0"),
        granted_at=row.o_granted_at,
        expires_at=row.o_expires_at,
        state=LeaseState.ACTIVE.value,
        holder=row.o_holder,
        redeemed=Decimal("0"),
        # Spec 14 §3: returned once, for a witnessed budget; the ledger keeps only its hash.
        voucher=row.o_voucher,
    )


async def release(session: AsyncSession, *, lease_id: uuid.UUID) -> bool:
    """`RELEASE` — spec 04 §4.5.

    Returns:
        `True` if this call performed the decrement, `False` if the lease was already in a
        terminal state (idempotent no-op — spec 04 §3: each exit decrements `leased` by
        `outstanding` exactly once).

    Raises:
        NoResultFound: No such lease.
        DBAPIError: `insufficient_privilege` — another PEP login holds the lease (spec 04
            §18.1 rule 3).
    """
    async with session.begin():
        return bool(
            await _scalar(
                session, "SELECT ledger_release(CAST(:lease_id AS uuid))", lease_id=lease_id
            )
        )


async def reap(session: AsyncSession, *, now: datetime | None = None) -> list[uuid.UUID]:
    """`REAP` — spec 04 §4.6. One full pass; returns the ids of leases reclaimed.

    Only reclaims leases past `expires_at + S`, not bare `expires_at` — spec 04 §9's
    clock-skew margin. Reclaiming early can return budget to the pool and re-issue it
    while a lagging PEP still believes its lease is live (spec 04 §9, measured).

    Args:
        session: A session on the ledger's owner login.
        now: The instant to reap at. `None`, which the deployed reaper uses, is the ledger's
            own clock: the clock a PEP login's `expires_at` is stamped on (spec 04 §9.4). A
            test passes one to move time; the control plane's clock is a third clock and is
            not used.
    """
    cutoff = (func.clock_timestamp() if now is None else now) - SKEW_ALLOWANCE
    async with session.begin():
        result = await session.execute(
            select(LeaseRow.id).where(
                LeaseRow.state == LeaseState.ACTIVE.value,
                LeaseRow.expires_at < cutoff,
            )
        )
        candidate_ids = list(result.scalars().all())

    reclaimed: list[uuid.UUID] = []
    for lease_id in candidate_ids:
        async with session.begin():
            if await _retire(session, lease_id=lease_id, next_state=LeaseState.EXPIRED):
                reclaimed.append(lease_id)
    return reclaimed


async def ledger_commit(
    session: AsyncSession,
    *,
    lease_id: uuid.UUID,
    reservation_id: uuid.UUID,
    amount: Decimal,
    now: datetime,
) -> bool:
    """`LEDGER_COMMIT` — spec 04 §4.4.

    Idempotent by `reservation_id` (G4, spec 04 §10): a row in `reservations` carrying that
    id is the entire dedup mechanism, so a replay finds it already there and applies nothing.
    `amount` is clamped to `lease.outstanding` (G2) rather than trusted — a compromised or
    buggy PEP cannot drive `leased` negative by over-reporting.

    A batch of one, so every race and idempotency test written against this function is
    also a test of `ledger_commit_batch`, which is the only implementation.

    Returns:
        `True` if this call mutated the ledger, `False` if it was a no-op — either the
        `reservation_id` was already settled (idempotent replay) or the clamped amount was
        `<= 0` (the lease was already fully settled by a prior, different commit).

    Raises:
        LeaseNotActiveError: the lease is not `active` (G3, spec 04 §11 / ADR-009) — a late
            commit against a lease already released, reaped, or revoked. Rejected rather than
            applied, and recorded as a `ReconciliationAnomalyRow` so the divergence is
            surfaced instead of silently corrupting `leased` (TM-21).
    """
    applied = await ledger_commit_batch(
        session, lease_id=lease_id, items=((reservation_id, amount, now),)
    )
    return applied[0]


async def ledger_commit_batch(
    session: AsyncSession,
    *,
    lease_id: uuid.UUID,
    items: Sequence[tuple[uuid.UUID, Decimal, datetime]],
) -> list[bool]:
    """Settle several reservations against **one** lease in a single transaction — T-053.

    Semantically identical to calling `ledger_commit` once per item, and that is the bar:
    every guard keeps its meaning per item. G4 still dedups each `reservation_id`
    individually, G2 still clamps each amount, and G3 still refuses the whole batch if the
    lease has left `active`.

    **Why it exists.** `LEDGER_COMMIT` takes `FOR UPDATE` on the lease row and then on the
    budget row, and the budget row is *shared by every PEP leasing from that mandate*. One
    settlement per transaction therefore serialises every instance against every other, and
    T-052's CH-10 measured what that costs: with three instances under load the queue could
    not keep up, and because `LeasePool._release` drains before retiring a lease, a backlog
    larger than a lease's spending stalled the top-up behind it — 7,053 of 21,006 requests
    refused, all `LEASE_UNAVAILABLE`, the PEP failing closed correctly the whole time.
    ADR-049 deferred the fix to here.

    Batching turns N lock acquisitions into one. It does not make the lock shorter in
    absolute terms, but it removes the per-item transaction overhead and, more importantly,
    the N round trips between them.

    **The clamp is cumulative, and it has to be.** `outstanding` shrinks as items apply
    within the batch, so each item is clamped against what is left *after* its predecessors
    rather than against the value read at the top. Clamping every item against the opening
    `outstanding` would let a batch drive `leased` negative — exactly what G2 exists to
    prevent — and no single-item test would ever catch it.

    Args:
        session: A fresh session; the whole batch runs in one transaction.
        lease_id: The lease every item settles against. Callers group by lease.
        items: `(reservation_id, amount, now)` per settlement.

    Returns:
        One `True`/`False` per item, in order, meaning the same as `ledger_commit`'s.

    Raises:
        LeaseNotActiveError: The lease is not `active`. Every item is recorded as a
            reconciliation anomaly first, so a batch does not lose the divergence detail a
            sequence of single commits would have written (TM-21).
    """
    if not items:
        return []

    async with session.begin():
        row = (
            await _call(
                session,
                "SELECT * FROM ledger_commit_batch(CAST(:lease_id AS uuid), "
                "CAST(:reservation_ids AS uuid[]), CAST(:amounts AS numeric[]), "
                "CAST(:nows AS timestamptz[]))",
                lease_id=lease_id,
                reservation_ids=[reservation for reservation, _, _ in items],
                amounts=[amount for _, amount, _ in items],
                nows=[now for _, _, now in items],
            )
        ).one()

    # Raised after the transaction commits, so the anomalies it recorded are kept (TM-21).
    if row.o_rejected_state is not None:
        raise LeaseNotActiveError(
            f"lease {lease_id} is {row.o_rejected_state!r}, not active — commit rejected "
            "(spec 04 §11)"
        )
    return [bool(applied) for applied in row.o_applied]


async def _retire(session: AsyncSession, *, lease_id: uuid.UUID, next_state: LeaseState) -> bool:
    """Shared body of `RELEASE`, `REAP` and `REVOKE` — spec 04 §3, `ledger_retire` in SQL.

    Lock the lease, no-op if it already left `active`, otherwise return `outstanding` to the
    pool in the same transaction as the state transition. Must be called inside a
    caller-managed `session.begin()` block. Only the schema owner may run it: a PEP releases
    through `ledger_release`, which checks it holds the lease first.
    """
    return bool(
        await _scalar(
            session,
            "SELECT ledger_retire(CAST(:lease_id AS uuid), CAST(:next_state AS text))",
            lease_id=lease_id,
            next_state=next_state.value,
        )
    )


#: Postgres' SQLSTATE for `no_data_found`, raised by the ledger functions for a missing lease.
_NO_DATA_FOUND = "P0002"


async def _call(session: AsyncSession, statement: str, **params: object) -> Result[Any]:
    """Execute a ledger function, translating "no such row" into SQLAlchemy's own error.

    The functions raise `no_data_found` where the ORM code they replaced raised
    `NoResultFound` from `scalar_one()`, and callers (`SessionLedger` among them) depend on
    that type to tell an unfunded mandate or a missing lease from a dead database.
    """
    try:
        return await session.execute(text(statement), params)
    except DBAPIError as exc:
        if _sqlstate(exc) == _NO_DATA_FOUND:
            raise NoResultFound(str(exc.orig)) from exc
        raise


async def _scalar(session: AsyncSession, statement: str, **params: object) -> object:
    """`_call`, returning the single value of the single row."""
    return (await _call(session, statement, **params)).scalar_one()


def _sqlstate(exc: BaseException) -> str | None:
    """The SQLSTATE behind a driver error, read through SQLAlchemy's asyncpg adapter."""
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        for attribute in ("sqlstate", "pgcode"):
            value = getattr(current, attribute, None)
            if isinstance(value, str):
                return value
        current = getattr(current, "orig", None) or current.__cause__
    return None
