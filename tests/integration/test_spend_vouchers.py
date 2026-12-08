"""Spend vouchers against real Postgres — spec 14, ADR-096, migration `0017`.

A compromised PEP that settles 1 % of what it spends was granted 18 times its share in one
window, because the share counts a closed lease at what the PEP settled. A witnessed budget
issues each lease a voucher; the **witness**, the service that moves the money, claims it,
reports what it redeemed, and finalizes it once the lease has closed. Until then the lease is
*held*: charged at `granted` and still `leased`.

Logins: `pep_a` and `pep_b` are PEPs; `rail` and `rail_b` are witnesses. Every call runs as the
login that would make it in a deployment, so a missing grant fails here, not in production.
Pools give a login a quarter of `total`, the schema default (spec 04 §18.3).
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from agentiam_controlplane.db.base import make_engine, make_session_factory
from agentiam_controlplane.db.ledger import acquire, ledger_commit_batch, reap, release
from agentiam_controlplane.db.models import BudgetRow, LeaseRow
from agentiam_controlplane.db.roles import provision_pep_login, provision_witness_login
from agentiam_controlplane.db.voucher import (
    ClaimStatus,
    Redemption,
    VoucherClaim,
    claim_voucher,
    report_redemptions,
)
from agentiam_controlplane.errors import LeaseCappedError
from tests.integration.conftest import make_budget

pytestmark = pytest.mark.integration

#: Throwaway credentials for a container that lives for one test module.
_PASSWORDS = {"pep_a": "pep-a-test", "pep_b": "pep-b-test", "rail": "rail-test", "rail_b": "rb"}
_TTL = timedelta(seconds=60)
_DENIED = "42501"
_TOTAL = Decimal(1000)
_SHARE = Decimal(250)


@dataclass(frozen=True)
class Logins:
    owner: AsyncEngine
    pep_a: AsyncEngine
    pep_b: AsyncEngine
    rail: AsyncEngine
    rail_b: AsyncEngine


@pytest.fixture
async def logins(migrated_engine: AsyncEngine, postgres_url: str) -> AsyncIterator[Logins]:
    """Two PEP logins and two witness logins, provisioned the way a deployment does."""
    factory = make_session_factory(migrated_engine)
    async with factory() as session:
        for name in ("pep_a", "pep_b"):
            await provision_pep_login(session, name=name, password=_PASSWORDS[name])
        for name in ("rail", "rail_b"):
            await provision_witness_login(session, name=name, password=_PASSWORDS[name])
    url = make_url(postgres_url)
    engines = {
        name: make_engine(url.set(username=name, password=password).render_as_string(False))
        for name, password in _PASSWORDS.items()
    }
    try:
        yield Logins(owner=migrated_engine, **engines)
    finally:
        for engine in engines.values():
            await engine.dispose()


def _sqlstate(exc: BaseException) -> str | None:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        for attribute in ("sqlstate", "pgcode"):
            value = getattr(current, attribute, None)
            if isinstance(value, str):
                return value
        current = getattr(current, "orig", None) or current.__cause__
    return None


async def _pool(logins: Logins, *, witnessed: bool = True) -> tuple[uuid.UUID, uuid.UUID]:
    mandate_id = uuid.uuid4()
    budget_id = await make_budget(
        logins.owner, mandate_id=mandate_id, total=_TOTAL, max_fraction=Decimal("0.25")
    )
    if witnessed:
        async with make_session_factory(logins.owner)() as s, s.begin():
            await s.execute(
                update(BudgetRow).where(BudgetRow.id == budget_id).values(witnessed=True)
            )
    return mandate_id, budget_id


async def _acquire(engine: AsyncEngine, mandate_id: uuid.UUID, requested: Decimal) -> LeaseRow:
    async with make_session_factory(engine)() as session:
        return await acquire(
            session,
            mandate_id=mandate_id,
            dimension="spend_bdt",
            requested=requested,
            pep_id="pep",
            ttl=_TTL,
            now=datetime.now(UTC),
        )


async def _settle(engine: AsyncEngine, lease_id: uuid.UUID, amount: Decimal) -> None:
    async with make_session_factory(engine)() as session:
        await ledger_commit_batch(
            session, lease_id=lease_id, items=[(uuid.uuid4(), amount, datetime.now(UTC))]
        )


async def _release(engine: AsyncEngine, lease_id: uuid.UUID) -> None:
    async with make_session_factory(engine)() as session:
        assert await release(session, lease_id=lease_id) is True


async def _claim(engine: AsyncEngine, voucher: str) -> VoucherClaim:
    async with make_session_factory(engine)() as session:
        return await claim_voucher(session, voucher)


async def _report(
    engine: AsyncEngine, lease_id: uuid.UUID, total: Decimal, *, final: bool = False
) -> bool:
    async with make_session_factory(engine)() as session:
        (closed,) = await report_redemptions(
            session, [Redemption(lease_id=lease_id, total=total, final=final)]
        )
        return closed


async def _budget(logins: Logins, budget_id: uuid.UUID) -> BudgetRow:
    async with make_session_factory(logins.owner)() as session:
        return (
            await session.execute(select(BudgetRow).where(BudgetRow.id == budget_id))
        ).scalar_one()


async def _lease(logins: Logins, lease_id: uuid.UUID) -> LeaseRow:
    async with make_session_factory(logins.owner)() as session:
        return (await session.execute(select(LeaseRow).where(LeaseRow.id == lease_id))).scalar_one()


async def _refused(engine: AsyncEngine, statement: str, **params: object) -> None:
    async with make_session_factory(engine)() as session:
        with pytest.raises(DBAPIError) as caught:
            async with session.begin():
                await session.execute(text(statement), params)
    assert _sqlstate(caught.value) == _DENIED, f"{statement!r} raised {caught.value!r}"


# ---------------------------------------------------------------------------
# Issuing
# ---------------------------------------------------------------------------


class TestAVoucherIsIssued:
    async def test_a_budget_that_is_not_witnessed_issues_none(self, logins: Logins) -> None:
        mandate_id, _ = await _pool(logins, witnessed=False)
        lease = await _acquire(logins.pep_a, mandate_id, Decimal(100))
        assert lease.voucher is None
        assert (await _lease(logins, lease.id)).voucher_hash is None

    async def test_a_witnessed_lease_gets_one_and_the_ledger_keeps_only_its_hash(
        self, logins: Logins
    ) -> None:
        mandate_id, _ = await _pool(logins)
        lease = await _acquire(logins.pep_a, mandate_id, Decimal(100))
        assert lease.voucher is not None
        assert len(lease.voucher) == 64
        int(lease.voucher, 16)  # hex
        stored = await _lease(logins, lease.id)
        assert stored.voucher_hash == hashlib.sha256(lease.voucher.encode()).digest()
        assert stored.redeemer is None
        assert stored.redeemed == Decimal(0)

    async def test_every_lease_gets_its_own(self, logins: Logins) -> None:
        mandate_id, _ = await _pool(logins)
        a = await _acquire(logins.pep_a, mandate_id, Decimal(10))
        b = await _acquire(logins.pep_a, mandate_id, Decimal(10))
        assert a.voucher != b.voucher


# ---------------------------------------------------------------------------
# Claiming
# ---------------------------------------------------------------------------


class TestTheWitnessClaims:
    async def test_a_claim_binds_the_lease_to_the_witness_and_returns_its_grant(
        self, logins: Logins
    ) -> None:
        mandate_id, _ = await _pool(logins)
        lease = await _acquire(logins.pep_a, mandate_id, Decimal(100))
        assert lease.voucher is not None

        claim = await _claim(logins.rail, lease.voucher)
        assert claim.status is ClaimStatus.CLAIMED
        assert claim.lease_id == lease.id
        assert claim.granted == Decimal(100)
        assert claim.redeemed == Decimal(0)
        assert (await _lease(logins, lease.id)).redeemer == "rail"

    async def test_claiming_again_is_idempotent_and_returns_what_was_reported(
        self, logins: Logins
    ) -> None:
        """A witness that restarted learns what the ledger already holds for the lease."""
        mandate_id, _ = await _pool(logins)
        lease = await _acquire(logins.pep_a, mandate_id, Decimal(100))
        assert lease.voucher is not None
        await _claim(logins.rail, lease.voucher)
        await _report(logins.rail, lease.id, Decimal(40))

        again = await _claim(logins.rail, lease.voucher)
        assert again.status is ClaimStatus.CLAIMED
        assert again.redeemed == Decimal(40)

    async def test_an_unknown_voucher_is_refused(self, logins: Logins) -> None:
        claim = await _claim(logins.rail, "0" * 64)
        assert claim.status is ClaimStatus.UNKNOWN
        assert claim.lease_id is None

    async def test_a_lease_that_has_closed_cannot_be_claimed(self, logins: Logins) -> None:
        mandate_id, _ = await _pool(logins)
        lease = await _acquire(logins.pep_a, mandate_id, Decimal(100))
        assert lease.voucher is not None
        await _release(logins.pep_a, lease.id)

        claim = await _claim(logins.rail, lease.voucher)
        assert claim.status is ClaimStatus.CLOSED

    async def test_a_lease_another_witness_claimed_is_refused(self, logins: Logins) -> None:
        mandate_id, _ = await _pool(logins)
        lease = await _acquire(logins.pep_a, mandate_id, Decimal(100))
        assert lease.voucher is not None
        await _claim(logins.rail, lease.voucher)

        claim = await _claim(logins.rail_b, lease.voucher)
        assert claim.status is ClaimStatus.TAKEN
        assert claim.lease_id is None
        assert (await _lease(logins, lease.id)).redeemer == "rail"


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


class TestTheWitnessReports:
    async def _claimed(self, logins: Logins, granted: Decimal = Decimal(100)) -> LeaseRow:
        mandate_id, _ = await _pool(logins)
        lease = await _acquire(logins.pep_a, mandate_id, granted)
        assert lease.voucher is not None
        await _claim(logins.rail, lease.voucher)
        return lease

    async def test_a_report_raises_redeemed_and_says_the_lease_is_open(
        self, logins: Logins
    ) -> None:
        lease = await self._claimed(logins)
        closed = await _report(logins.rail, lease.id, Decimal(30))
        assert closed is False
        assert (await _lease(logins, lease.id)).redeemed == Decimal(30)

    async def test_a_lower_total_never_lowers_it(self, logins: Logins) -> None:
        lease = await self._claimed(logins)
        await _report(logins.rail, lease.id, Decimal(30))
        await _report(logins.rail, lease.id, Decimal(10))
        assert (await _lease(logins, lease.id)).redeemed == Decimal(30)

    async def test_a_total_past_the_grant_is_refused(self, logins: Logins) -> None:
        lease = await self._claimed(logins)
        async with make_session_factory(logins.rail)() as session:
            with pytest.raises(DBAPIError):
                await report_redemptions(
                    session, [Redemption(lease_id=lease.id, total=Decimal(101), final=False)]
                )
        assert (await _lease(logins, lease.id)).redeemed == Decimal(0)

    async def test_only_the_witness_that_claimed_may_report(self, logins: Logins) -> None:
        lease = await self._claimed(logins)
        async with make_session_factory(logins.rail_b)() as session:
            with pytest.raises(DBAPIError) as caught:
                await report_redemptions(
                    session, [Redemption(lease_id=lease.id, total=Decimal(5), final=False)]
                )
        assert _sqlstate(caught.value) == _DENIED

    async def test_a_report_says_when_the_lease_has_closed(self, logins: Logins) -> None:
        lease = await self._claimed(logins)
        await _release(logins.pep_a, lease.id)
        assert await _report(logins.rail, lease.id, Decimal(30)) is True


# ---------------------------------------------------------------------------
# Holding and finalizing
# ---------------------------------------------------------------------------


class TestAClaimedLeaseIsHeldUntilFinalized:
    async def test_an_unclaimed_lease_is_released_as_before(self, logins: Logins) -> None:
        mandate_id, budget_id = await _pool(logins)
        lease = await _acquire(logins.pep_a, mandate_id, Decimal(100))
        await _settle(logins.pep_a, lease.id, Decimal(20))
        await _release(logins.pep_a, lease.id)

        budget = await _budget(logins, budget_id)
        assert (budget.committed, budget.leased) == (Decimal(20), Decimal(0))
        assert (await _lease(logins, lease.id)).finalized_at is not None

    async def test_a_claimed_lease_keeps_its_budget_after_release(self, logins: Logins) -> None:
        mandate_id, budget_id = await _pool(logins)
        lease = await _acquire(logins.pep_a, mandate_id, Decimal(100))
        assert lease.voucher is not None
        await _claim(logins.rail, lease.voucher)
        await _settle(logins.pep_a, lease.id, Decimal(20))
        await _release(logins.pep_a, lease.id)

        budget = await _budget(logins, budget_id)
        assert (budget.committed, budget.leased) == (Decimal(20), Decimal(80))
        stored = await _lease(logins, lease.id)
        assert stored.state == "released"
        assert stored.finalized_at is None

    async def test_finalizing_books_what_was_witnessed_and_returns_the_rest(
        self, logins: Logins
    ) -> None:
        """The PEP settled 20; the rail moved 70. The books record 70 and the pool gets 30."""
        mandate_id, budget_id = await _pool(logins)
        lease = await _acquire(logins.pep_a, mandate_id, Decimal(100))
        assert lease.voucher is not None
        await _claim(logins.rail, lease.voucher)
        await _settle(logins.pep_a, lease.id, Decimal(20))
        await _release(logins.pep_a, lease.id)

        assert await _report(logins.rail, lease.id, Decimal(70), final=True) is True
        budget = await _budget(logins, budget_id)
        assert (budget.committed, budget.leased) == (Decimal(70), Decimal(0))
        assert budget.available == _TOTAL - Decimal(70)
        stored = await _lease(logins, lease.id)
        assert stored.finalized_at is not None
        assert (stored.settled, stored.redeemed) == (Decimal(20), Decimal(70))

    async def test_a_settlement_the_rail_refused_stays_in_the_books(self, logins: Logins) -> None:
        """Settled 50, redeemed 30: the books over-state, never under-state."""
        mandate_id, budget_id = await _pool(logins)
        lease = await _acquire(logins.pep_a, mandate_id, Decimal(100))
        assert lease.voucher is not None
        await _claim(logins.rail, lease.voucher)
        await _settle(logins.pep_a, lease.id, Decimal(50))
        await _release(logins.pep_a, lease.id)
        await _report(logins.rail, lease.id, Decimal(30), final=True)

        budget = await _budget(logins, budget_id)
        assert (budget.committed, budget.leased) == (Decimal(50), Decimal(0))

    async def test_finalizing_twice_changes_nothing(self, logins: Logins) -> None:
        mandate_id, budget_id = await _pool(logins)
        lease = await _acquire(logins.pep_a, mandate_id, Decimal(100))
        assert lease.voucher is not None
        await _claim(logins.rail, lease.voucher)
        await _release(logins.pep_a, lease.id)
        await _report(logins.rail, lease.id, Decimal(70), final=True)
        await _report(logins.rail, lease.id, Decimal(90), final=True)

        budget = await _budget(logins, budget_id)
        assert (budget.committed, budget.leased) == (Decimal(70), Decimal(0))
        assert (await _lease(logins, lease.id)).redeemed == Decimal(70)

    async def test_a_final_report_on_an_active_lease_finalizes_nothing(
        self, logins: Logins
    ) -> None:
        mandate_id, budget_id = await _pool(logins)
        lease = await _acquire(logins.pep_a, mandate_id, Decimal(100))
        assert lease.voucher is not None
        await _claim(logins.rail, lease.voucher)

        assert await _report(logins.rail, lease.id, Decimal(10), final=True) is False
        stored = await _lease(logins, lease.id)
        assert (stored.state, stored.finalized_at, stored.redeemed) == ("active", None, Decimal(10))
        assert (await _budget(logins, budget_id)).leased == Decimal(100)

    async def test_the_reaper_closes_a_claimed_lease_but_holds_its_budget(
        self, logins: Logins
    ) -> None:
        mandate_id, budget_id = await _pool(logins)
        lease = await _acquire(logins.pep_a, mandate_id, Decimal(100))
        assert lease.voucher is not None
        await _claim(logins.rail, lease.voucher)
        async with make_session_factory(logins.owner)() as session:
            reaped = await reap(session, now=datetime.now(UTC) + timedelta(hours=2))
        assert lease.id in reaped

        assert (await _budget(logins, budget_id)).leased == Decimal(100)
        assert await _report(logins.rail, lease.id, Decimal(0), final=True) is True
        assert (await _budget(logins, budget_id)).leased == Decimal(0)


# ---------------------------------------------------------------------------
# The share charges what was witnessed
# ---------------------------------------------------------------------------


class TestTheShareChargesWhatWasWitnessed:
    async def _under_report(self, logins: Logins, mandate_id: uuid.UUID) -> LeaseRow:
        """Lease the share, spend all of it at the rail, settle 1 %, release."""
        lease = await _acquire(logins.pep_a, mandate_id, _TOTAL)
        assert lease.granted == _SHARE
        if lease.voucher is not None:
            await _claim(logins.rail, lease.voucher)
            await _report(logins.rail, lease.id, _SHARE)
        await _settle(logins.pep_a, lease.id, _SHARE / 100)
        await _release(logins.pep_a, lease.id)
        return lease

    async def test_unwitnessed_an_under_reporting_login_is_granted_its_share_again(
        self, logins: Logins
    ) -> None:
        """The hole this spec closes, kept as the baseline it is measured against."""
        mandate_id, _ = await _pool(logins, witnessed=False)
        await self._under_report(logins, mandate_id)
        again = await _acquire(logins.pep_a, mandate_id, _TOTAL)
        assert again.granted == _SHARE - _SHARE / 100

    async def test_witnessed_it_is_capped_while_the_lease_is_held(self, logins: Logins) -> None:
        mandate_id, _ = await _pool(logins)
        await self._under_report(logins, mandate_id)
        with pytest.raises(LeaseCappedError) as capped:
            await _acquire(logins.pep_a, mandate_id, _TOTAL)
        assert capped.value.drawn == _SHARE

    async def test_and_still_capped_once_the_rail_finalizes_what_it_moved(
        self, logins: Logins
    ) -> None:
        mandate_id, budget_id = await _pool(logins)
        lease = await self._under_report(logins, mandate_id)
        await _report(logins.rail, lease.id, _SHARE, final=True)

        with pytest.raises(LeaseCappedError) as capped:
            await _acquire(logins.pep_a, mandate_id, _TOTAL)
        assert capped.value.drawn == _SHARE
        budget = await _budget(logins, budget_id)
        assert (budget.committed, budget.leased) == (_SHARE, Decimal(0))

    async def test_the_unreported_spend_is_on_the_lease_and_names_its_holder(
        self, logins: Logins
    ) -> None:
        mandate_id, _ = await _pool(logins)
        lease = await self._under_report(logins, mandate_id)
        await _report(logins.rail, lease.id, _SHARE, final=True)

        stored = await _lease(logins, lease.id)
        assert stored.holder == "pep_a"
        assert stored.redeemed - stored.settled == _SHARE - _SHARE / 100

    async def test_an_honest_login_gets_back_what_it_did_not_spend(self, logins: Logins) -> None:
        mandate_id, _ = await _pool(logins)
        lease = await _acquire(logins.pep_a, mandate_id, _TOTAL)
        assert lease.voucher is not None
        await _claim(logins.rail, lease.voucher)
        await _settle(logins.pep_a, lease.id, Decimal(40))
        await _release(logins.pep_a, lease.id)
        await _report(logins.rail, lease.id, Decimal(40), final=True)

        again = await _acquire(logins.pep_a, mandate_id, _TOTAL)
        assert again.granted == _SHARE - Decimal(40)

    async def test_a_lease_never_used_at_the_rail_costs_an_honest_login_nothing(
        self, logins: Logins
    ) -> None:
        mandate_id, _ = await _pool(logins)
        lease = await _acquire(logins.pep_a, mandate_id, _TOTAL)
        await _release(logins.pep_a, lease.id)
        again = await _acquire(logins.pep_a, mandate_id, _TOTAL)
        assert again.granted == _SHARE

    async def test_a_neighbours_share_is_untouched(self, logins: Logins) -> None:
        mandate_id, _ = await _pool(logins)
        await self._under_report(logins, mandate_id)
        neighbour = await _acquire(logins.pep_b, mandate_id, _TOTAL)
        assert neighbour.granted == _SHARE


# ---------------------------------------------------------------------------
# The boundary between a PEP and a witness
# ---------------------------------------------------------------------------


class TestWhoMayCallWhat:
    @pytest.mark.parametrize(
        "statement",
        [
            "SELECT * FROM ledger_voucher_claim(CAST('00' AS text))",
            "SELECT * FROM ledger_witness_report(ARRAY[]::uuid[], ARRAY[]::numeric[], "
            "ARRAY[]::boolean[])",
        ],
    )
    async def test_a_pep_cannot_act_as_a_witness(self, logins: Logins, statement: str) -> None:
        await _refused(logins.pep_a, statement)

    @pytest.mark.parametrize(
        "statement",
        [
            "SELECT * FROM ledger_acquire(gen_random_uuid(), 'spend_bdt', 1, 'x', "
            "interval '1 minute', now())",
            "SELECT ledger_release(gen_random_uuid())",
            "SELECT * FROM ledger_commit_batch(gen_random_uuid(), ARRAY[]::uuid[], "
            "ARRAY[]::numeric[], ARRAY[]::timestamptz[])",
            "SELECT redeemed FROM leases",
            "UPDATE leases SET redeemed = 0",
            "UPDATE budgets SET committed = 0",
        ],
    )
    async def test_a_witness_can_do_nothing_else(self, logins: Logins, statement: str) -> None:
        await _refused(logins.rail, statement)

    async def test_a_pep_cannot_write_redeemed_or_unhold_a_lease(self, logins: Logins) -> None:
        await _refused(logins.pep_a, "UPDATE leases SET finalized_at = now()")

    async def test_a_login_cannot_be_both(self, logins: Logins) -> None:
        async with make_session_factory(logins.owner)() as session:
            with pytest.raises(ValueError, match="already a PEP"):
                await provision_witness_login(session, name="pep_a", password=_PASSWORDS["pep_a"])
        async with make_session_factory(logins.owner)() as session:
            with pytest.raises(ValueError, match="already a witness"):
                await provision_pep_login(session, name="rail", password=_PASSWORDS["rail"])


# ---------------------------------------------------------------------------
# The pool invariant
# ---------------------------------------------------------------------------


class TestThePoolInvariantHolds:
    async def test_every_step_keeps_committed_plus_leased_within_total(
        self, logins: Logins
    ) -> None:
        mandate_id, budget_id = await _pool(logins)

        async def within() -> None:
            budget = await _budget(logins, budget_id)
            assert budget.committed + budget.leased + budget.allocated <= budget.total

        a = await _acquire(logins.pep_a, mandate_id, _TOTAL)
        b = await _acquire(logins.pep_b, mandate_id, _TOTAL)
        assert a.voucher is not None and b.voucher is not None
        for lease in (a, b):
            await _claim(logins.rail, lease.voucher or "")
            await _report(logins.rail, lease.id, _SHARE)
            await within()
            await _settle(logins.pep_a if lease is a else logins.pep_b, lease.id, Decimal(1))
            await within()
            await _release(logins.pep_a if lease is a else logins.pep_b, lease.id)
            await within()
            await _report(logins.rail, lease.id, _SHARE, final=True)
            await within()
        budget = await _budget(logins, budget_id)
        assert (budget.committed, budget.leased) == (2 * _SHARE, Decimal(0))
