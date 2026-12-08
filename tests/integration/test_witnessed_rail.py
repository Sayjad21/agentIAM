"""The witnessed rail as `scripts/serve_tools.py` serves it, against real Postgres — spec 14.

A PEP login leases from a witnessed pool and hands the voucher to the rail with a payment; the
rail's witness, on its own witness login, claims it, counts the payment, and refuses what the
voucher does not cover. Once the PEP releases, the witness reports the lease final and the
ledger books what the witness counted, whatever the PEP settled.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from sqlalchemy import update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine

from agentiam_controlplane.db.base import make_engine, make_session_factory
from agentiam_controlplane.db.ledger import acquire, ledger_commit_batch, release
from agentiam_controlplane.db.models import BudgetRow, LeaseRow
from agentiam_controlplane.db.roles import provision_pep_login, provision_witness_login
from agentiam_core.voucher import VOUCHER_HEADER
from scripts.serve_tools import create_witnessed_app
from tests.integration.conftest import make_budget

pytestmark = pytest.mark.integration

#: Throwaway credentials for a container that lives for one test module.
_PEP, _PEP_PASSWORD = "pep_rail_e2e", "pep-rail-e2e"
_WITNESS, _WITNESS_PASSWORD = "witness_rail_e2e", "witness-rail-e2e"
_FINALIZE_TIMEOUT_S = 10.0


@dataclass(frozen=True)
class Rail:
    owner: AsyncEngine
    pep: AsyncEngine
    witness_url: str


@pytest.fixture
async def rail(migrated_engine: AsyncEngine, postgres_url: str) -> AsyncIterator[Rail]:
    """A PEP login and a witness login, provisioned the way a deployment does."""
    async with make_session_factory(migrated_engine)() as session:
        await provision_pep_login(session, name=_PEP, password=_PEP_PASSWORD)
        await provision_witness_login(session, name=_WITNESS, password=_WITNESS_PASSWORD)
    url = make_url(postgres_url)
    pep = make_engine(url.set(username=_PEP, password=_PEP_PASSWORD).render_as_string(False))
    witness_url = url.set(username=_WITNESS, password=_WITNESS_PASSWORD).render_as_string(False)
    try:
        yield Rail(owner=migrated_engine, pep=pep, witness_url=witness_url)
    finally:
        await pep.dispose()


def _payment(amount: str) -> dict[str, object]:
    return {"amount": amount, "recipient": {"account_id": "acct_1"}}


async def test_the_rail_pays_what_the_voucher_covers_and_the_ledger_books_it(
    rail: Rail, tmp_path: Path
) -> None:
    mandate_id = uuid.uuid4()
    budget_id = await make_budget(
        rail.owner, mandate_id=mandate_id, total=Decimal(1000), max_fraction=Decimal("0.25")
    )
    async with make_session_factory(rail.owner)() as s, s.begin():
        await s.execute(update(BudgetRow).where(BudgetRow.id == budget_id).values(witnessed=True))
    async with make_session_factory(rail.pep)() as session:
        lease = await acquire(
            session,
            mandate_id=mandate_id,
            dimension="spend_bdt",
            requested=Decimal(250),
            pep_id="pep",
            ttl=timedelta(seconds=60),
            now=datetime.now(UTC),
        )
    assert lease.voucher is not None
    voucher = {VOUCHER_HEADER: lease.voucher}

    app = create_witnessed_app(rail.witness_url, tmp_path / "witness.journal")
    witness = app.state.witness
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://tools") as client,
    ):
        paid = await client.post("/payments", json=_payment("200"), headers=voucher)
        past_grant = await client.post("/payments", json=_payment("100"), headers=voucher)
        unvouchered = await client.post("/payments", json=_payment("1"))

        # The PEP reports 10 of the 200 and releases; the witness finalizes on its own cycle.
        async with make_session_factory(rail.pep)() as session:
            await ledger_commit_batch(
                session,
                lease_id=lease.id,
                items=[(uuid.uuid4(), Decimal(10), datetime.now(UTC))],
            )
        async with make_session_factory(rail.pep)() as session:
            await release(session, lease_id=lease.id)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _FINALIZE_TIMEOUT_S
        while witness.held and loop.time() < deadline:
            await asyncio.sleep(0.05)
        after_release = await client.post("/payments", json=_payment("1"), headers=voucher)

    assert paid.status_code == 200
    assert past_grant.status_code == 402
    assert past_grant.json()["detail"]["reason"] == "voucher_exhausted"
    assert unvouchered.json()["detail"]["reason"] == "voucher_required"
    assert after_release.json()["detail"]["reason"] == "voucher_closed"

    async with make_session_factory(rail.owner)() as session:
        row = await session.get_one(LeaseRow, lease.id)
        budget = await session.get_one(BudgetRow, budget_id)
    assert row.redeemer == _WITNESS
    assert row.redeemed == Decimal(200)
    assert row.settled == Decimal(10)
    assert row.finalized_at is not None
    assert budget.committed == Decimal(200)
    assert budget.leased == 0
