"""The experiment's model against Postgres — BC-05, ADR-089.

`docs/benchmarks/exposure.md` compares seven designs in a model. Its AgentIAM and B3 rows rest on
`ModelLedger` being `ledger_acquire`, `ledger_commit_batch` and `ledger_release` as two PEP
logins see them. This replays one trace through the model's own `LeasePep` twice, once on
`ModelLedger` and once on the real functions, and requires the same answer to every request,
the same size for every grant, the same take for the attacker, and the same books.

The replay runs inside one `share_window`: there the ledger's clock cannot change a decision,
so the comparison is exact. Ageing out of the window is BC-03's own tests' job
(`test_pep_db_role.py`).
"""

from __future__ import annotations

import random
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine

from agentiam_controlplane.db.base import make_engine, make_session_factory
from agentiam_controlplane.db.ledger import acquire, ledger_commit_batch, release
from agentiam_controlplane.db.mandates import ensure_row
from agentiam_controlplane.db.models import BudgetRow
from agentiam_controlplane.db.roles import provision_pep_login
from agentiam_controlplane.errors import LeaseUnavailableError
from scripts.compromised_pep_model import (
    AMOUNTS,
    Lease,
    LeaseLedger,
    LeasePep,
    ModelLedger,
    drain,
)

pytestmark = pytest.mark.integration

_PASSWORDS = {"pep_m1": "pep-m1-model", "pep_m2": "pep-m2-model"}
TOTAL = Decimal("10000.0000")
LEASE = Decimal(500)


@pytest.fixture
async def logins(
    migrated_engine: AsyncEngine, postgres_url: str
) -> AsyncIterator[dict[str, AsyncEngine]]:
    async with make_session_factory(migrated_engine)() as session:
        for name, password in _PASSWORDS.items():
            await provision_pep_login(session, name=name, password=password)
    url = make_url(postgres_url)
    engines = {
        name: make_engine(url.set(username=name, password=pw).render_as_string(False))
        for name, pw in _PASSWORDS.items()
    }
    try:
        yield engines
    finally:
        for engine in engines.values():
            await engine.dispose()


@dataclass
class RealLedger:
    """`LeaseLedger` on the deployed functions, each login on its own connection."""

    engines: dict[str, AsyncEngine]
    mandate_id: uuid.UUID
    trips: int = field(default=0)

    async def acquire(self, holder: str, requested: Decimal, t: float) -> Lease | None:
        async with make_session_factory(self.engines[holder])() as session:
            try:
                row = await acquire(
                    session,
                    mandate_id=self.mandate_id,
                    dimension="spend_bdt",
                    requested=requested,
                    pep_id=holder,
                    ttl=timedelta(hours=1),
                    now=datetime.now(UTC),
                )
            except LeaseUnavailableError:  # `capped` is a subclass
                return None
        return Lease(holder, row.granted, ref=row.id)

    async def settle(self, lease: Lease, amount: Decimal, t: float) -> None:
        assert lease.ref is not None
        async with make_session_factory(self.engines[lease.holder])() as session:
            await ledger_commit_batch(
                session, lease_id=lease.ref, items=[(uuid.uuid4(), amount, datetime.now(UTC))]
            )
        lease.settled += min(amount, lease.outstanding)

    async def release(self, lease: Lease, t: float) -> None:
        assert lease.ref is not None
        async with make_session_factory(self.engines[lease.holder])() as session:
            await release(session, lease_id=lease.ref)
        lease.closed_at = t


@dataclass(frozen=True)
class Replay:
    decisions: list[bool]
    grants: list[Decimal]
    taken: Decimal


def _trace(seed: int, n: int) -> list[tuple[str, Decimal]]:
    rng = random.Random(seed)  # noqa: S311 - a reproducible trace, not a secret
    return [(rng.choice(list(_PASSWORDS)), rng.choice(AMOUNTS[:4])) for _ in range(n)]


async def _replay(ledger: LeaseLedger, trace: list[tuple[str, Decimal]]) -> Replay:
    """Both PEPs pay through the trace; then `pep_m1` is hijacked and drained."""
    peps = {name: LeasePep(name, ledger, LEASE, ttl_s=1e9) for name in _PASSWORDS}
    decisions: list[bool] = []
    grants: list[Decimal] = []
    for t, (name, amount) in enumerate(trace):
        before = peps[name].lease
        decisions.append(await peps[name].pay(amount, float(t)))
        after = peps[name].lease
        if after is not before and after is not None:
            grants.append(after.granted)
    taken = await drain(peps["pep_m1"], float(len(trace)), ask=TOTAL)
    return Replay(decisions, grants, taken)


async def _pool(owner: AsyncEngine, max_fraction: Decimal) -> uuid.UUID:
    mandate_id = uuid.uuid4()
    async with make_session_factory(owner)() as s, s.begin():
        await ensure_row(s, mandate_id, now=datetime.now(UTC))
        s.add(
            BudgetRow(
                mandate_id=mandate_id,
                dimension="spend_bdt",
                total=TOTAL,
                max_fraction=max_fraction,
            )
        )
    return mandate_id


async def _books(owner: AsyncEngine, mandate_id: uuid.UUID) -> tuple[Decimal, Decimal]:
    async with make_session_factory(owner)() as s:
        row = (
            await s.execute(select(BudgetRow).where(BudgetRow.mandate_id == mandate_id))
        ).scalar_one()
    return row.committed, row.leased


class TestTheModelIsTheLedger:
    @pytest.mark.parametrize(
        ("max_fraction", "seed"),
        [(Decimal("0.25"), 1), (Decimal("0.1"), 2), (Decimal(1), 3)],
        ids=["share 25%", "share 10%", "no share (B3)"],
    )
    async def test_every_decision_grant_and_take_is_the_same(
        self,
        migrated_engine: AsyncEngine,
        logins: dict[str, AsyncEngine],
        max_fraction: Decimal,
        seed: int,
    ) -> None:
        # ~90 payments averaging ~200 against two shares of 2,500 or 1,000: both caps bind.
        trace = _trace(seed, 90)
        model = ModelLedger(TOTAL, max_fraction=max_fraction, window_s=3600)
        mandate_id = await _pool(migrated_engine, max_fraction)

        expected = await _replay(model, trace)
        actual = await _replay(RealLedger(logins, mandate_id), trace)

        assert actual.decisions == expected.decisions
        assert actual.grants == expected.grants
        assert actual.taken == expected.taken
        assert await _books(migrated_engine, mandate_id) == (model.committed, model.leased)
        if max_fraction < 1:
            assert False in expected.decisions, "the share never bound: the trace tests nothing"
            assert expected.taken <= max_fraction * TOTAL
