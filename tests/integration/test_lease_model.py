"""The lease model and the real ledger agree, step by step — GAP-B, `scripts/lease_model.py`.

A model checked exhaustively says something about the code only if the model *is* the code.
This walks random traces of the as-built model and sends every ledger operation to the real
SQL functions — `ACQUIRE`, `LEDGER_COMMIT` (honest, over-reported and replayed), `RELEASE` and
`REAP` — then compares the budget row and every lease with the model after each step. The
schema owner places leases in time with its own clock, so model ticks are seconds from a fixed
base, and `S` is the ledger's real 5 s.
"""

from __future__ import annotations

import random
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select

from agentiam_controlplane.db.base import make_session_factory
from agentiam_controlplane.db.ledger import (
    SKEW_ALLOWANCE,
    acquire,
    ledger_commit_batch,
    reap,
    release,
)
from agentiam_controlplane.db.models import BudgetRow, LeaseRow
from agentiam_controlplane.errors import LeaseNotActiveError, LeaseUnavailableError
from scripts.lease_model import Config, State, steps
from tests.integration.conftest import make_budget

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

pytestmark = pytest.mark.integration

BASE = datetime(2026, 1, 1, tzinfo=UTC)
CONFIG = Config(
    peps=2,
    total=10,
    lease=4,
    ttl=12,
    skew=int(SKEW_ALLOWANCE.total_seconds()),
    max_time=40,
    max_leases=4,
    offsets=(0, 0),
)
_STATES = {"A": "active", "R": "released", "E": "expired"}


class Ledger:
    """The real ledger for one mandate, addressed by the model's ids."""

    def __init__(self, engine: AsyncEngine, mandate_id: uuid.UUID, budget_id: uuid.UUID) -> None:
        """Bind to one funded pool."""
        self.factory = make_session_factory(engine)
        self.mandate_id = mandate_id
        self.budget_id = budget_id
        self.leases: dict[int, uuid.UUID] = {}
        self.reservations: dict[int, uuid.UUID] = {}

    def at(self, tick: int) -> datetime:
        return BASE + timedelta(seconds=tick)

    async def acquire(self, model_id: int, tick: int) -> None:
        async with self.factory() as session:
            try:
                lease = await acquire(
                    session,
                    mandate_id=self.mandate_id,
                    dimension="spend_bdt",
                    requested=Decimal(CONFIG.lease),
                    pep_id="model",
                    ttl=timedelta(seconds=CONFIG.ttl),
                    now=self.at(tick),
                )
            except LeaseUnavailableError:
                return
        self.leases[model_id] = lease.id

    async def commit(self, lease: int, rid: int, amount: int, tick: int) -> None:
        reservation = self.reservations.setdefault(rid, uuid.uuid4())
        async with self.factory() as session:
            try:
                await ledger_commit_batch(
                    session,
                    lease_id=self.leases[lease],
                    items=[(reservation, Decimal(amount), self.at(tick))],
                )
            except LeaseNotActiveError:
                pass  # G3: refused and recorded, as the model has it

    async def release(self, lease: int) -> None:
        async with self.factory() as session:
            await release(session, lease_id=self.leases[lease])

    async def reap(self, tick: int) -> None:
        async with self.factory() as session:
            await reap(session, now=self.at(tick))

    async def agrees(self, state: State) -> None:
        async with self.factory() as session:
            budget = (
                await session.execute(select(BudgetRow).where(BudgetRow.id == self.budget_id))
            ).scalar_one()
            rows = {
                row.id: row
                for row in (
                    await session.execute(
                        select(LeaseRow).where(LeaseRow.budget_id == self.budget_id)
                    )
                ).scalars()
            }
        assert (budget.committed, budget.leased) == (
            Decimal(state.committed),
            Decimal(state.leased),
        )
        assert len(rows) == len(state.leases)
        for lease in state.leases:
            row = rows[self.leases[lease.id]]
            assert (row.granted, row.settled, row.state) == (
                Decimal(lease.granted),
                Decimal(lease.settled),
                _STATES[lease.state],
            ), f"lease {lease.id}"


def _weight(label: str) -> float:
    """Favour time, delay reports and disfavour releases, so traces reach the reaper and G3.

    Uniform choice released nearly every lease before it expired: across twelve seeds it never
    reaped and never refused a commit, which left G3 and `REAP` unchecked against Postgres.
    """
    if label == "tick":
        return 4.0
    if " commits " in label:
        return 0.25  # some reports arrive after their lease was reaped: G3's case
    return 0.1 if " releases lease " in label else 1.0


async def _walk(engine: AsyncEngine, seed: int, length: int) -> int:
    mandate_id = uuid.uuid4()
    budget_id = await make_budget(engine, mandate_id=mandate_id, total=Decimal(CONFIG.total))
    ledger = Ledger(engine, mandate_id, budget_id)
    rng = random.Random(seed)  # noqa: S311 - a reproducible trace
    state = State()
    checked = 0
    for _ in range(length):
        options = list(steps(CONFIG, state))
        if not options:
            break
        step = rng.choices(options, weights=[_weight(o.label) for o in options])[0]
        before = state
        state = step.state
        label = step.label
        assert state.broken is None, f"the as-built model broke {state.broken} at {label!r}"
        if "acquire" in label and len(state.leases) > len(before.leases):
            await ledger.acquire(state.leases[-1].id, state.time)
        elif " commits " in label or label.startswith("replay"):
            rid = int(label.rsplit("r", 1)[1])
            (lease_id, amount) = next(
                (d[0], d[2]) for d in state.delivered | before.delivered if d[1] == rid
            )
            if label.startswith("replay"):
                amount = next(d[2] for d in before.delivered if d[1] == rid)
            await ledger.commit(lease_id, rid, amount, state.time)
        elif " releases lease " in label:
            lease_id = int(label.rsplit(" ", 1)[1])
            if next(lease for lease in before.leases if lease.id == lease_id).state == "A":
                await ledger.release(lease_id)
        elif label.startswith("reap"):
            # The real reaper takes every lease past `expires + S` in one pass; so does the model.
            while True:
                more = [s for s in steps(CONFIG, state) if s.label.startswith("reap")]
                if not more:
                    break
                state = more[0].state
            await ledger.reap(state.time)
        await ledger.agrees(state)
        checked += 1
    return checked


@pytest.mark.parametrize("seed", range(12))
async def test_the_model_and_the_ledger_agree_after_every_step(
    migrated_engine: AsyncEngine, seed: int
) -> None:
    assert await _walk(migrated_engine, seed, length=90) > 30


def test_the_traces_reach_every_guard() -> None:
    """The agreement above means something only if the traces reach each path.

    Counted on the model alone, over the same seeds and weights: reaps, late reports refused by
    G3, over-reports clamped by G2, and replays deduplicated by G4 all occur.
    """
    seen: set[str] = set()
    for seed in range(12):
        rng = random.Random(seed)  # noqa: S311 - the test's own traces
        state = State()
        for _ in range(90):
            options = list(steps(CONFIG, state))
            if not options:
                break
            step = rng.choices(options, weights=[_weight(o.label) for o in options])[0]
            before, state = state, step.state
            if step.label.startswith("reap"):
                seen.add("reap")
            if state.refused > before.refused:
                seen.add("G3")
            if " commits 2 " in step.label:
                seen.add("G2")
            if step.label.startswith("replay") and state.committed == before.committed:
                seen.add("G4")
    assert seen == {"reap", "G3", "G2", "G4"}
