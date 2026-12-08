"""Who must collude to break the bound, against real Postgres — spec 14 §7's corollaries and W1.

Of the collusion cases, the two that the ledger decides are measured
here. **Colluding PEP logins** (spec 14 §7, corollary): `k` logins under one attacker, each
paying its whole grant through an honest witness while settling 1 % and releasing, move at most
`k` shares in a window and never more than the pool. **A witness that colludes** (W1 broken): it
lets the money move but reports nothing, and the same login refills without limit, which is why
W1 is an assumption and not a property any ledger can give.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Final

import pytest
from sqlalchemy import update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine

from agentiam_controlplane.db.base import make_engine, make_session_factory
from agentiam_controlplane.db.ledger import acquire, ledger_commit_batch, release
from agentiam_controlplane.db.models import BudgetRow, LeaseRow
from agentiam_controlplane.db.roles import provision_pep_login, provision_witness_login
from agentiam_controlplane.db.voucher import (
    ClaimStatus,
    Redemption,
    claim_voucher,
    report_redemptions,
)
from agentiam_controlplane.errors import LeaseCappedError, LeaseUnavailableError
from agentiam_controlplane.witness import SessionWitnessLedger, Witness
from agentiam_controlplane.witness_journal import SqliteJournal
from tests.integration.conftest import make_budget

pytestmark = pytest.mark.integration

_TOTAL: Final = Decimal(1000)
_FRACTION: Final = Decimal("0.25")
_SHARE: Final = _TOTAL * _FRACTION
#: Throwaway credentials for a container that lives for one test module.
_PEPS: Final = {f"collude_pep_{i}": f"collude-pep-{i}" for i in range(5)}
_RAIL: Final = ("collude_rail", "collude-rail")
#: Enough cycles that a refill would show many times over.
_CYCLES: Final = 20


@dataclass(frozen=True)
class Logins:
    owner: AsyncEngine
    peps: list[AsyncEngine]
    rail: AsyncEngine


@pytest.fixture
async def logins(migrated_engine: AsyncEngine, postgres_url: str) -> AsyncIterator[Logins]:
    """Five PEP logins and one witness login, provisioned the way a deployment does."""
    async with make_session_factory(migrated_engine)() as session:
        for name, password in _PEPS.items():
            await provision_pep_login(session, name=name, password=password)
        await provision_witness_login(session, name=_RAIL[0], password=_RAIL[1])
    url = make_url(postgres_url)

    def engine(name: str, password: str) -> AsyncEngine:
        return make_engine(url.set(username=name, password=password).render_as_string(False))

    peps = [engine(name, password) for name, password in _PEPS.items()]
    rail = engine(*_RAIL)
    try:
        yield Logins(owner=migrated_engine, peps=peps, rail=rail)
    finally:
        for each in (*peps, rail):
            await each.dispose()


async def _pool(owner: AsyncEngine) -> uuid.UUID:
    mandate_id = uuid.uuid4()
    budget_id = await make_budget(
        owner, mandate_id=mandate_id, total=_TOTAL, max_fraction=_FRACTION
    )
    async with make_session_factory(owner)() as session, session.begin():
        await session.execute(
            update(BudgetRow).where(BudgetRow.id == budget_id).values(witnessed=True)
        )
    return mandate_id


async def _acquire(pep: AsyncEngine, mandate_id: uuid.UUID) -> LeaseRow | None:
    """A lease of one share, or `None` once the share or the pool is spent."""
    try:
        async with make_session_factory(pep)() as session:
            return await acquire(
                session,
                mandate_id=mandate_id,
                dimension="spend_bdt",
                requested=_SHARE,
                pep_id="colluding",
                ttl=timedelta(hours=1),
                now=datetime.now(UTC),
            )
    except (LeaseCappedError, LeaseUnavailableError):
        return None


async def _settle_and_release(pep: AsyncEngine, lease: LeaseRow, settled: Decimal) -> None:
    """Report `settled` of the lease (an under-report), then release it."""
    if settled > 0:
        async with make_session_factory(pep)() as session:
            await ledger_commit_batch(
                session,
                lease_id=lease.id,
                items=[(uuid.uuid4(), settled, datetime.now(UTC))],
            )
    async with make_session_factory(pep)() as session:
        assert await release(session, lease_id=lease.id) is True


async def _colluding_logins_move(logins: Logins, k: int, journal: Path) -> Decimal:
    """What `k` logins move through an honest witness, each refilling as fast as it can."""
    mandate_id = await _pool(logins.owner)
    store = SqliteJournal(journal)
    witness = Witness(SessionWitnessLedger(make_session_factory(logins.rail)), journal=store)
    moved = Decimal(0)
    try:
        for _ in range(_CYCLES):
            progressed = False
            for pep in logins.peps[:k]:
                lease = await _acquire(pep, mandate_id)
                if lease is None:
                    continue
                progressed = True
                if (await witness.redeem(lease.voucher, lease.granted)).accepted:
                    moved += lease.granted
                await _settle_and_release(pep, lease, lease.granted / 100)
                await witness.report_once()
            if not progressed:
                break
    finally:
        store.close()
    return moved


@pytest.mark.parametrize("k", [1, 2, 3, 4, 5])
async def test_k_colluding_logins_move_at_most_k_shares_and_never_more_than_the_pool(
    logins: Logins, k: int, tmp_path: Path
) -> None:
    moved = await _colluding_logins_move(logins, k, tmp_path / "witness.journal")
    assert moved == min(k * _SHARE, _TOTAL)


async def test_a_witness_that_colludes_is_not_bounded_by_any_of_this(logins: Logins) -> None:
    """W1 broken: the money moves, neither reports any of it, and the share refills whole."""
    mandate_id = await _pool(logins.owner)
    pep = logins.peps[0]
    moved = Decimal(0)
    for _ in range(_CYCLES):
        lease = await _acquire(pep, mandate_id)
        assert lease is not None, "the colluding pair is never refused"
        assert lease.voucher is not None
        async with make_session_factory(logins.rail)() as session:
            claim = await claim_voucher(session, lease.voucher)
        assert claim.status is ClaimStatus.CLAIMED
        moved += lease.granted  # paid, and not counted
        await _settle_and_release(pep, lease, Decimal(0))
        async with make_session_factory(logins.rail)() as session:
            await report_redemptions(session, [Redemption(lease.id, Decimal(0), final=True)])
    assert moved == _CYCLES * _SHARE == 5 * _TOTAL
