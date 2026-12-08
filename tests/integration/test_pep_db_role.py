"""A PEP is a database login that can only use the ledger's API — BC-01, spec 04 §18, ADR-085.

Spec 04 §6 proves the pool invariant for a PEP that follows the protocol. Until BC-01 every
PEP connected as the schema owner, so a compromised one did not have to: it could raise a
ceiling, erase spend, or delete the audit chain. These tests connect **as a restricted PEP
login** and check both halves of the boundary:

* **Everything a PEP legitimately does still works** — acquire, settle (including the replay,
  clamp and late-commit paths), release, append to the audit chain, open an escalation. RD-2
  named over-tightening as the real risk: a grant one column short fails the money path under
  load, so every operation the deployed PEP performs is exercised here, through the same
  objects `scripts/pep_service.py` wires.
* **Every attack ADR-085 names is refused by Postgres**, not by Python: the test issues the raw
  SQL a compromised PEP would.

Two logins, `pep_a` and `pep_b`, stand for two PEP instances sharing one mandate's pool.

Since BC-03 a PEP login is also held to its share of a pool (spec 04 §18.3). Tests about the
boundary itself, not the share, give the pool `max_fraction = 1` and say so.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, NoResultFound
from sqlalchemy.ext.asyncio import AsyncEngine

from agentiam_controlplane.db.audit import verify_chain
from agentiam_controlplane.db.audit_sink import LedgerAuditSink
from agentiam_controlplane.db.base import make_engine, make_session_factory
from agentiam_controlplane.db.escalation_sink import LedgerEscalationSink
from agentiam_controlplane.db.ledger import acquire, ledger_commit_batch, reap, release
from agentiam_controlplane.db.models import (
    BudgetRow,
    LeaseRow,
    ReconciliationAnomalyRow,
)
from agentiam_controlplane.db.roles import PEP_GROUP_ROLE, provision_pep_login
from agentiam_controlplane.errors import (
    DuplicateEscalationError,
    LeaseCappedError,
    LeaseNotActiveError,
    LeaseUnavailableError,
)
from agentiam_core.escalation import Escalation
from agentiam_core.models import BudgetDimension, LeaseState
from agentiam_pep.errors import ShareCappedError
from scripts.demo_hijack import ATTACKS, render, run_hijack
from scripts.pep_service import SessionLedger
from tests.integration.conftest import make_budget
from tests.integration.test_audit_chain import a_record

pytestmark = pytest.mark.integration

#: Not secrets — throwaway credentials for a container that lives for one test module.
_PASSWORDS = {"pep_a": "pep-a-test", "pep_b": "pep-b-test", "stranger": "stranger-test"}

_TTL = timedelta(seconds=60)

#: Postgres' `insufficient_privilege`. Row-level-security refusals use it too.
_DENIED = "42501"


def _ledger_now() -> datetime:
    """A caller clock the ledger accepts: its own, give or take nothing.

    Fixed past dates, which the older ledger tests use, are also accepted — a lagging clock only
    shortens a lease (spec 04 §18.1 rule 4) — but a test about the clock bound needs the real one.
    """
    return datetime.now(UTC)


@dataclass(frozen=True)
class Logins:
    """An engine per login. `owner` is the schema owner the control plane and reaper use."""

    owner: AsyncEngine
    pep_a: AsyncEngine
    pep_b: AsyncEngine
    stranger: AsyncEngine


@pytest.fixture
async def logins(migrated_engine: AsyncEngine, postgres_url: str) -> AsyncIterator[Logins]:
    """Provision two PEP logins and one login that is not a PEP, then connect as each.

    Provisioned through `provision_pep_login`, the function the deployment uses, so the grant
    path under test is the shipped one. Roles are cluster-wide and outlive a migration cycle;
    provisioning is idempotent and re-grants membership after each `upgrade head`.
    """
    factory = make_session_factory(migrated_engine)
    async with factory() as session:
        await provision_pep_login(session, name="pep_a", password=_PASSWORDS["pep_a"])
        await provision_pep_login(session, name="pep_b", password=_PASSWORDS["pep_b"])
        async with session.begin():
            exists = await session.scalar(text("SELECT 1 FROM pg_roles WHERE rolname = 'stranger'"))
            if not exists:
                await session.execute(
                    text(f"CREATE ROLE stranger LOGIN PASSWORD '{_PASSWORDS['stranger']}'")
                )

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
    """The Postgres SQLSTATE behind a SQLAlchemy error, through the asyncpg adapter."""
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


async def _refused(engine: AsyncEngine, statement: str, **params: object) -> None:
    """Run `statement` as `engine`'s login and assert Postgres refused it for privilege."""
    factory = make_session_factory(engine)
    async with factory() as session:
        with pytest.raises(DBAPIError) as caught:
            async with session.begin():
                await session.execute(text(statement), params)
    assert _sqlstate(caught.value) == _DENIED, f"{statement!r} raised {caught.value!r}"


async def _budget(engine: AsyncEngine, budget_id: uuid.UUID) -> BudgetRow:
    async with make_session_factory(engine)() as session:
        return (
            await session.execute(select(BudgetRow).where(BudgetRow.id == budget_id))
        ).scalar_one()


async def _lease(engine: AsyncEngine, lease_id: uuid.UUID) -> LeaseRow:
    async with make_session_factory(engine)() as session:
        return (await session.execute(select(LeaseRow).where(LeaseRow.id == lease_id))).scalar_one()


async def _acquire_as(
    engine: AsyncEngine, mandate_id: uuid.UUID, requested: Decimal, *, pep_id: str
) -> LeaseRow:
    async with make_session_factory(engine)() as session:
        return await acquire(
            session,
            mandate_id=mandate_id,
            dimension="spend_bdt",
            requested=requested,
            pep_id=pep_id,
            ttl=_TTL,
            now=_ledger_now(),
        )


async def _settle(engine: AsyncEngine, lease_id: uuid.UUID, amount: Decimal) -> None:
    async with make_session_factory(engine)() as session:
        await ledger_commit_batch(
            session, lease_id=lease_id, items=[(uuid.uuid4(), amount, _ledger_now())]
        )


async def _release_as(engine: AsyncEngine, lease_id: uuid.UUID) -> None:
    async with make_session_factory(engine)() as session:
        assert await release(session, lease_id=lease_id) is True


#: A pool whose share is the whole pool, for tests about the boundary rather than the share.
_WHOLE = Decimal(1)


# ---------------------------------------------------------------------------
# Everything a PEP legitimately does
# ---------------------------------------------------------------------------


class TestWhatAPepMayDo:
    async def test_the_whole_lease_lifecycle_runs_as_a_pep_login(self, logins: Logins) -> None:
        mandate_id = uuid.uuid4()
        budget_id = await make_budget(
            logins.owner, mandate_id=mandate_id, total=Decimal(100), max_fraction=_WHOLE
        )

        lease = await _acquire_as(logins.pep_a, mandate_id, Decimal(40), pep_id="pep-a")
        assert lease.granted == Decimal(40)
        assert lease.holder == "pep_a"

        first, replay = uuid.uuid4(), uuid.uuid4()
        async with make_session_factory(logins.pep_a)() as session:
            applied = await ledger_commit_batch(
                session,
                lease_id=lease.id,
                items=[
                    (first, Decimal(15), _ledger_now()),
                    (first, Decimal(15), _ledger_now()),  # repeated within the batch: G4
                    (replay, Decimal(100), _ledger_now()),  # more than is left: G2 clamps
                ],
            )
        assert applied == [True, False, True]

        async with make_session_factory(logins.pep_a)() as session:
            assert await release(session, lease_id=lease.id) is True

        budget = await _budget(logins.owner, budget_id)
        assert (budget.committed, budget.leased) == (Decimal(40), Decimal(0))
        assert (await _lease(logins.owner, lease.id)).state == LeaseState.RELEASED.value

    async def test_an_empty_pool_and_an_unfunded_mandate_keep_their_meaning(
        self, logins: Logins
    ) -> None:
        mandate_id = uuid.uuid4()
        await make_budget(
            logins.owner, mandate_id=mandate_id, total=Decimal(10), max_fraction=_WHOLE
        )
        await _acquire_as(logins.pep_a, mandate_id, Decimal(10), pep_id="pep-a")

        with pytest.raises(LeaseUnavailableError) as empty:
            await _acquire_as(logins.pep_a, mandate_id, Decimal(1), pep_id="pep-a")
        # Spent, not capped: the pool has nothing left for anyone.
        assert not isinstance(empty.value, LeaseCappedError)
        with pytest.raises(NoResultFound):
            await _acquire_as(logins.pep_a, uuid.uuid4(), Decimal(1), pep_id="pep-a")

    async def test_a_late_commit_is_refused_and_recorded_as_a_pep(self, logins: Logins) -> None:
        mandate_id = uuid.uuid4()
        await make_budget(logins.owner, mandate_id=mandate_id, total=Decimal(100))
        lease = await _acquire_as(logins.pep_a, mandate_id, Decimal(20), pep_id="pep-a")
        async with make_session_factory(logins.pep_a)() as session:
            await release(session, lease_id=lease.id)

        reservation = uuid.uuid4()
        async with make_session_factory(logins.pep_a)() as session:
            with pytest.raises(LeaseNotActiveError):
                await ledger_commit_batch(
                    session, lease_id=lease.id, items=[(reservation, Decimal(5), _ledger_now())]
                )

        async with make_session_factory(logins.owner)() as session:
            anomalies = (
                (
                    await session.execute(
                        select(ReconciliationAnomalyRow).where(
                            ReconciliationAnomalyRow.lease_id == lease.id
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert [(a.reservation_id, a.lease_state) for a in anomalies] == [
            (reservation, LeaseState.RELEASED.value)
        ]

    async def test_the_audit_sink_appends_as_a_pep(self, logins: Logins) -> None:
        sink = LedgerAuditSink(make_session_factory(logins.pep_a))
        records = [a_record() for _ in range(3)]
        await sink.write(records)
        await sink.write(records)  # the emitter's retry: idempotent by decision_id

        async with make_session_factory(logins.owner)() as session:
            verification = await verify_chain(session)
        assert verification.ok
        assert verification.checked == 3

    async def test_the_escalation_sink_opens_and_detects_a_duplicate_as_a_pep(
        self, logins: Logins
    ) -> None:
        sink = LedgerEscalationSink(make_session_factory(logins.pep_a))
        decision_id, task_id, now = uuid.uuid4(), uuid.uuid4(), _ledger_now()

        async def open_one() -> Escalation:
            return await sink.create(
                decision_id=decision_id,
                task_id=task_id,
                agent_id="agt-1",
                principal_id="kc:alice",
                intent_hash="a" * 64,
                requested_scopes=frozenset({"payment:initiate"}),
                requested_amount=Decimal(500),
                reason="over the ceiling",
                now=now,
                ttl=timedelta(minutes=15),
            )

        opened = await open_one()
        assert opened.state.value == "pending"

        with pytest.raises(DuplicateEscalationError):
            await open_one()

    async def test_the_owner_still_reaps_a_pep_lease(self, logins: Logins) -> None:
        mandate_id = uuid.uuid4()
        budget_id = await make_budget(logins.owner, mandate_id=mandate_id, total=Decimal(100))
        lease = await _acquire_as(logins.pep_a, mandate_id, Decimal(30), pep_id="pep-a")

        async with make_session_factory(logins.owner)() as session:
            reclaimed = await reap(session, now=lease.expires_at + timedelta(minutes=1))
        assert lease.id in reclaimed
        assert (await _budget(logins.owner, budget_id)).leased == Decimal(0)


# ---------------------------------------------------------------------------
# What a compromised PEP tries — each refused by Postgres
# ---------------------------------------------------------------------------


class TestWhatAPepMayNotDo:
    """The raw SQL a compromised PEP would issue. Spec 04 §18.2's "cannot" table, row by row."""

    @pytest.mark.parametrize(
        "statement",
        [
            # Change a ceiling, or erase the record of spend: RD-2's grant allowed the second.
            "UPDATE budgets SET total = total * 1000",
            "UPDATE budgets SET committed = 0",
            "UPDATE budgets SET leased = 0",
            "UPDATE budgets SET allocated = 0",
            "DELETE FROM budgets",
            # Raise its own share, or shorten the window it is counted over (BC-03).
            "UPDATE budgets SET max_fraction = 1",
            "UPDATE budgets SET share_window = interval '1 second'",
            # Fabricate or resize a lease, or forge a settlement.
            "INSERT INTO leases (id, budget_id, pep_id, granted, settled, granted_at, expires_at,"
            " state) SELECT gen_random_uuid(), id, 'pep-a', 1000000, 0, now(),"
            " now() + interval '1 hour', 'active' FROM budgets",
            "UPDATE leases SET granted = granted * 1000",
            "UPDATE leases SET state = 'released'",
            "UPDATE leases SET settled = 0",
            # Age its own leases out of the share's window (BC-03).
            "UPDATE leases SET closed_at = now() - interval '1 day'",
            "INSERT INTO reservations (id, lease_id, amount, created_at)"
            " SELECT gen_random_uuid(), id, 1, now() FROM leases",
            "DELETE FROM reservations",
            "DELETE FROM reconciliation_anomalies",
            # Rewrite or erase history.
            "UPDATE audit_records SET record = '{}'::jsonb",
            "DELETE FROM audit_records",
            "TRUNCATE audit_records",
            # Approve an escalation, or read an elevated token.
            "UPDATE escalations SET state = 'approved'",
            'SELECT "grant" FROM escalations',
            # Control-plane state.
            "INSERT INTO mandates (mandate_id, created_at) VALUES (gen_random_uuid(), now())",
            "DELETE FROM revocations",
            "DELETE FROM policy_bundles",
            # The reaper's and revocation's shared body.
            "SELECT ledger_retire(gen_random_uuid(), 'released')",
        ],
    )
    async def test_postgres_refuses(self, logins: Logins, statement: str) -> None:
        await _refused(logins.pep_a, statement)

    async def test_a_pep_cannot_open_an_escalation_that_is_already_approved(
        self, logins: Logins
    ) -> None:
        await _refused(
            logins.pep_a,
            "INSERT INTO escalations (id, decision_id, task_id, agent_id, principal_id,"
            " intent_hash, requested_scopes, requested_amount, reason, created_at, expires_at,"
            " state) VALUES (gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), 'agt-1',"
            " 'kc:alice', repeat('a', 64), '[]'::jsonb, 1, 'x', now(),"
            " now() + interval '1 hour', 'approved')",
        )

    async def test_a_pep_cannot_release_a_neighbours_lease(self, logins: Logins) -> None:
        """ADR-085 attack 3: the victim would keep spending a lease the pool had taken back."""
        mandate_id = uuid.uuid4()
        budget_id = await make_budget(
            logins.owner, mandate_id=mandate_id, total=Decimal(100), max_fraction=_WHOLE
        )
        theirs = await _acquire_as(logins.pep_b, mandate_id, Decimal(50), pep_id="pep-b")

        async with make_session_factory(logins.pep_a)() as session:
            with pytest.raises(DBAPIError) as caught:
                await release(session, lease_id=theirs.id)
        assert _sqlstate(caught.value) == _DENIED

        assert (await _lease(logins.owner, theirs.id)).state == LeaseState.ACTIVE.value
        assert (await _budget(logins.owner, budget_id)).leased == Decimal(50)

    async def test_a_pep_cannot_settle_against_a_neighbours_lease(self, logins: Logins) -> None:
        mandate_id = uuid.uuid4()
        await make_budget(
            logins.owner, mandate_id=mandate_id, total=Decimal(100), max_fraction=_WHOLE
        )
        theirs = await _acquire_as(logins.pep_b, mandate_id, Decimal(50), pep_id="pep-b")

        async with make_session_factory(logins.pep_a)() as session:
            with pytest.raises(DBAPIError) as caught:
                await ledger_commit_batch(
                    session, lease_id=theirs.id, items=[(uuid.uuid4(), Decimal(50), _ledger_now())]
                )
        assert _sqlstate(caught.value) == _DENIED
        assert (await _lease(logins.owner, theirs.id)).settled == Decimal(0)

    async def test_a_login_outside_the_pep_group_cannot_call_the_ledger(
        self, logins: Logins
    ) -> None:
        """`EXECUTE` is revoked from `PUBLIC`: being able to connect is not being a PEP."""
        await _refused(
            logins.stranger,
            "SELECT * FROM ledger_acquire(gen_random_uuid(), 'spend_bdt', 1, 'x',"
            " interval '60 seconds', now())",
        )

    async def test_the_group_role_cannot_log_in(self, logins: Logins) -> None:
        async with make_session_factory(logins.owner)() as session:
            can_login = await session.scalar(
                text("SELECT rolcanlogin FROM pg_roles WHERE rolname = :name"),
                {"name": PEP_GROUP_ROLE},
            )
        assert can_login is False


# ---------------------------------------------------------------------------
# A held slice is bounded in time — spec 04 §18.1 rule 4
# ---------------------------------------------------------------------------


class TestTheSliceIsBoundedInTime:
    @pytest.mark.parametrize(
        "ttl", [timedelta(0), timedelta(seconds=-1), timedelta(hours=1, seconds=1)]
    )
    async def test_a_ttl_outside_the_bound_is_refused(self, logins: Logins, ttl: timedelta) -> None:
        mandate_id = uuid.uuid4()
        budget_id = await make_budget(logins.owner, mandate_id=mandate_id, total=Decimal(100))
        async with make_session_factory(logins.pep_a)() as session:
            with pytest.raises(DBAPIError):
                await acquire(
                    session,
                    mandate_id=mandate_id,
                    dimension="spend_bdt",
                    requested=Decimal(10),
                    pep_id="pep-a",
                    ttl=ttl,
                    now=_ledger_now(),
                )
        assert (await _budget(logins.owner, budget_id)).leased == Decimal(0)

    @pytest.mark.parametrize(
        "ahead", [timedelta(minutes=10), datetime(3000, 1, 1, tzinfo=UTC) - _ledger_now()]
    )
    async def test_a_caller_clock_far_ahead_cannot_hold_a_slice_past_the_ttl(
        self, logins: Logins, ahead: timedelta
    ) -> None:
        """Otherwise `now = year 3000` would hold a slice away from the pool forever.

        Until `0016` that was stopped by refusing the clock; since then the ledger stamps a PEP
        login's lease on its own clock (spec 04 §9.4), so the clock cannot move the expiry and an
        honest PEP whose clock is ahead is no longer refused every lease.
        """
        mandate_id = uuid.uuid4()
        await make_budget(logins.owner, mandate_id=mandate_id, total=Decimal(100))
        async with make_session_factory(logins.pep_a)() as session:
            lease = await acquire(
                session,
                mandate_id=mandate_id,
                dimension="spend_bdt",
                requested=Decimal(10),
                pep_id="pep-a",
                ttl=_TTL,
                now=_ledger_now() + ahead,
            )
        ledger_now = await _ledger_clock(logins.owner)
        assert lease.granted == Decimal(10)
        assert ledger_now - _TTL <= lease.granted_at <= ledger_now
        assert lease.expires_at == lease.granted_at + _TTL

    async def test_a_caller_clock_within_the_skew_allowance_is_accepted(
        self, logins: Logins
    ) -> None:
        mandate_id = uuid.uuid4()
        await make_budget(logins.owner, mandate_id=mandate_id, total=Decimal(100))
        async with make_session_factory(logins.pep_a)() as session:
            lease = await acquire(
                session,
                mandate_id=mandate_id,
                dimension="spend_bdt",
                requested=Decimal(10),
                pep_id="pep-a",
                ttl=_TTL,
                now=_ledger_now() + timedelta(seconds=2),
            )
        assert lease.granted == Decimal(10)


# ---------------------------------------------------------------------------
# A lease runs on the ledger's clock — GAP-C, spec 04 §9.4, ADR-093
# ---------------------------------------------------------------------------


async def _ledger_clock(engine: AsyncEngine) -> datetime:
    async with engine.connect() as conn:
        value = (await conn.execute(text("SELECT clock_timestamp()"))).scalar_one()
    assert isinstance(value, datetime)
    return value


class TestALeaseRunsOnTheLedgersClock:
    """A PEP whose clock lags used to get a lease the reaper could reclaim while it still spent.

    Before `0016`, `expires_at = p_now + ttl` on the PEP's clock, and the reaper compared it with
    another. On 2026-12-04 this host's Docker VM ran 693 s ahead of the host: a lease a host-side
    PEP took was past `expires_at + S` on arrival, so the reaper could hand the same budget to
    another PEP while this one was still spending it (spec 04 §9.4).
    """

    #: Measured on the development host, 2026-12-04.
    MEASURED_LAG = timedelta(seconds=693)

    async def _lease(self, logins: Logins, now: datetime) -> tuple[LeaseRow, uuid.UUID]:
        mandate_id = uuid.uuid4()
        budget_id = await make_budget(logins.owner, mandate_id=mandate_id, total=Decimal(100))
        async with make_session_factory(logins.pep_a)() as session:
            lease = await acquire(
                session,
                mandate_id=mandate_id,
                dimension="spend_bdt",
                requested=Decimal(10),
                pep_id="pep-a",
                ttl=_TTL,
                now=now,
            )
        return lease, budget_id

    async def test_a_lagging_peps_lease_expires_on_the_ledgers_clock(self, logins: Logins) -> None:
        before = await _ledger_clock(logins.owner)
        lease, _ = await self._lease(logins, _ledger_now() - self.MEASURED_LAG)
        after = await _ledger_clock(logins.owner)
        assert before <= lease.granted_at <= after
        assert lease.expires_at == lease.granted_at + _TTL

    async def test_the_reaper_on_the_ledgers_clock_leaves_a_lagging_peps_live_lease(
        self, logins: Logins
    ) -> None:
        lease, budget_id = await self._lease(logins, _ledger_now() - self.MEASURED_LAG)
        async with make_session_factory(logins.owner)() as session:
            assert lease.id not in await reap(session)
        assert (await _budget(logins.owner, budget_id)).leased == Decimal(10)

    async def test_the_reaper_on_the_ledgers_clock_takes_one_past_expiry_and_skew(
        self, logins: Logins
    ) -> None:
        lease, budget_id = await self._lease(logins, _ledger_now())
        async with logins.owner.begin() as conn:
            # Time passing, on the ledger's clock: the lease ended 6 s ago, past S = 5 s.
            await conn.execute(
                text(
                    "UPDATE leases SET expires_at = clock_timestamp() - interval '6 seconds' "
                    "WHERE id = :id"
                ),
                {"id": lease.id},
            )
        async with make_session_factory(logins.owner)() as session:
            assert lease.id in await reap(session)
        assert (await _budget(logins.owner, budget_id)).leased == Decimal(0)

    async def test_the_schema_owner_still_places_a_lease_in_time(self, logins: Logins) -> None:
        """The owner keeps the caller's clock: how every other ledger test places a lease."""
        mandate_id = uuid.uuid4()
        await make_budget(logins.owner, mandate_id=mandate_id, total=Decimal(100))
        placed = datetime(2026, 1, 1, tzinfo=UTC)
        async with make_session_factory(logins.owner)() as session:
            lease = await acquire(
                session,
                mandate_id=mandate_id,
                dimension="spend_bdt",
                requested=Decimal(10),
                pep_id="owner",
                ttl=_TTL,
                now=placed,
            )
        assert (lease.granted_at, lease.expires_at) == (placed, placed + _TTL)

    async def test_the_deployed_ledger_client_counts_from_when_it_asked(
        self, logins: Logins
    ) -> None:
        """`SessionLedger`, end to end: a 693 s lag no longer moves where the PEP stops."""
        mandate_id = uuid.uuid4()
        await make_budget(logins.owner, mandate_id=mandate_id, total=Decimal(100))
        sent = _ledger_now() - self.MEASURED_LAG
        grant = await SessionLedger(make_session_factory(logins.pep_a)).acquire(
            mandate_id=mandate_id,
            dimension=BudgetDimension.SPEND_BDT,
            requested=Decimal(10),
            pep_id="pep-a",
            ttl=_TTL,
            now=sent,
        )
        assert grant is not None
        assert grant.expires_at == sent + _TTL


# ---------------------------------------------------------------------------
# A login's share is capped — BC-03, spec 04 §18.3, ADR-087
# ---------------------------------------------------------------------------

_SHARE = Decimal("0.25")


async def _pool(
    logins: Logins, *, total: Decimal = Decimal(1000), window: timedelta | None = None
) -> tuple[uuid.UUID, uuid.UUID]:
    mandate_id = uuid.uuid4()
    budget_id = await make_budget(
        logins.owner, mandate_id=mandate_id, total=total, max_fraction=_SHARE, share_window=window
    )
    return mandate_id, budget_id


class TestALoginsShareIsCapped:
    """What one login draws per window is at most `max_fraction * total`, whatever it asks."""

    async def test_a_grant_is_clamped_to_the_logins_share(self, logins: Logins) -> None:
        mandate_id, _ = await _pool(logins)
        lease = await _acquire_as(logins.pep_a, mandate_id, Decimal(1000), pep_id="pep-a")
        assert lease.granted == Decimal(250)

    async def test_a_login_at_its_share_is_capped_while_the_pool_still_has_budget(
        self, logins: Logins
    ) -> None:
        mandate_id, budget_id = await _pool(logins)
        await _acquire_as(logins.pep_a, mandate_id, Decimal(1000), pep_id="pep-a")

        with pytest.raises(LeaseCappedError) as capped:
            await _acquire_as(logins.pep_a, mandate_id, Decimal(1), pep_id="pep-a")
        assert (capped.value.cap, capped.value.drawn) == (Decimal(250), Decimal(250))
        budget = await _budget(logins.owner, budget_id)
        assert budget.available == Decimal(750)

    async def test_each_login_has_its_own_share(self, logins: Logins) -> None:
        mandate_id, budget_id = await _pool(logins)
        a = await _acquire_as(logins.pep_a, mandate_id, Decimal(1000), pep_id="pep-a")
        b = await _acquire_as(logins.pep_b, mandate_id, Decimal(1000), pep_id="pep-b")
        assert (a.granted, b.granted) == (Decimal(250), Decimal(250))
        assert (await _budget(logins.owner, budget_id)).leased == Decimal(500)

    async def test_spending_and_releasing_does_not_reset_the_share(self, logins: Logins) -> None:
        """The cycle a cap on what a login *holds* would allow: lease, spend, release, again."""
        mandate_id, budget_id = await _pool(logins)
        lease = await _acquire_as(logins.pep_a, mandate_id, Decimal(1000), pep_id="pep-a")
        await _settle(logins.pep_a, lease.id, Decimal(250))
        await _release_as(logins.pep_a, lease.id)

        with pytest.raises(LeaseCappedError):
            await _acquire_as(logins.pep_a, mandate_id, Decimal(1000), pep_id="pep-a")
        budget = await _budget(logins.owner, budget_id)
        assert (budget.committed, budget.leased) == (Decimal(250), Decimal(0))

    async def test_spending_inside_a_held_lease_frees_no_room(self, logins: Logins) -> None:
        """An active lease counts at `granted`, spent or not (spec 04 §18.3, claim 1)."""
        mandate_id, _ = await _pool(logins)
        lease = await _acquire_as(logins.pep_a, mandate_id, Decimal(1000), pep_id="pep-a")
        await _settle(logins.pep_a, lease.id, Decimal(250))

        with pytest.raises(LeaseCappedError):
            await _acquire_as(logins.pep_a, mandate_id, Decimal(1000), pep_id="pep-a")

    async def test_releasing_unspent_budget_gives_that_room_back(self, logins: Logins) -> None:
        mandate_id, _ = await _pool(logins)
        lease = await _acquire_as(logins.pep_a, mandate_id, Decimal(1000), pep_id="pep-a")
        await _settle(logins.pep_a, lease.id, Decimal(100))
        await _release_as(logins.pep_a, lease.id)

        again = await _acquire_as(logins.pep_a, mandate_id, Decimal(1000), pep_id="pep-a")
        assert again.granted == Decimal(150)

    async def test_the_share_returns_once_the_window_has_passed(self, logins: Logins) -> None:
        mandate_id, _ = await _pool(logins, window=timedelta(seconds=1))
        lease = await _acquire_as(logins.pep_a, mandate_id, Decimal(1000), pep_id="pep-a")
        await _settle(logins.pep_a, lease.id, Decimal(250))
        await _release_as(logins.pep_a, lease.id)
        with pytest.raises(LeaseCappedError):
            await _acquire_as(logins.pep_a, mandate_id, Decimal(1000), pep_id="pep-a")

        await asyncio.sleep(1.5)  # the ledger's clock, not the caller's: nothing to fake here
        again = await _acquire_as(logins.pep_a, mandate_id, Decimal(1000), pep_id="pep-a")
        assert again.granted == Decimal(250)

    async def test_a_back_dated_caller_clock_does_not_age_a_lease_out(self, logins: Logins) -> None:
        """`closed_at` is the ledger's clock: a caller two hours behind is still counted."""
        mandate_id, _ = await _pool(logins)
        past = _ledger_now() - timedelta(hours=2)
        async with make_session_factory(logins.pep_a)() as session:
            lease = await acquire(
                session,
                mandate_id=mandate_id,
                dimension="spend_bdt",
                requested=Decimal(1000),
                pep_id="pep-a",
                ttl=_TTL,
                now=past,
            )
        async with make_session_factory(logins.pep_a)() as session:
            await ledger_commit_batch(
                session, lease_id=lease.id, items=[(uuid.uuid4(), Decimal(250), past)]
            )
        await _release_as(logins.pep_a, lease.id)

        closed_at = (await _lease(logins.owner, lease.id)).closed_at
        assert closed_at is not None
        assert abs(closed_at - _ledger_now()) < timedelta(minutes=1)
        with pytest.raises(LeaseCappedError):
            await _acquire_as(logins.pep_a, mandate_id, Decimal(1000), pep_id="pep-a")

    async def test_the_reaper_stamps_closed_at_too(self, logins: Logins) -> None:
        mandate_id, _ = await _pool(logins)
        async with make_session_factory(logins.pep_a)() as session:
            lease = await acquire(
                session,
                mandate_id=mandate_id,
                dimension="spend_bdt",
                requested=Decimal(100),
                pep_id="pep-a",
                ttl=timedelta(seconds=10),
                now=_ledger_now(),
            )
        async with logins.owner.begin() as conn:
            # Time passing, on the ledger's clock. A lagging caller clock used to do this, and
            # that was the hole: a PEP login's lease is stamped on the ledger's clock since
            # `0016` (spec 04 §9.4).
            await conn.execute(
                text(
                    "UPDATE leases SET expires_at = clock_timestamp() - interval '5 minutes' "
                    "WHERE id = :id"
                ),
                {"id": lease.id},
            )
        async with make_session_factory(logins.owner)() as session:
            assert lease.id in await reap(session, now=_ledger_now())
        reaped = await _lease(logins.owner, lease.id)
        assert reaped.state == LeaseState.EXPIRED.value
        assert reaped.closed_at is not None
        assert abs(reaped.closed_at - _ledger_now()) < timedelta(minutes=1)

    async def test_concurrent_acquires_by_one_login_never_exceed_its_share(
        self, logins: Logins
    ) -> None:
        """G1's row lock covers the share check: no two acquires see the same room."""
        mandate_id, budget_id = await _pool(logins)

        async def one() -> Decimal:
            try:
                lease = await _acquire_as(logins.pep_a, mandate_id, Decimal(60), pep_id="pep-a")
            except LeaseCappedError:
                return Decimal(0)
            return lease.granted

        grants = await asyncio.gather(*(one() for _ in range(20)))
        assert sum(grants) == Decimal(250)
        assert (await _budget(logins.owner, budget_id)).leased == Decimal(250)

    async def test_the_deployed_client_tells_a_capped_pep_from_a_spent_mandate(
        self, logins: Logins
    ) -> None:
        """`SessionLedger` raises for `capped`, where `None` would mark the mandate exhausted."""
        mandate_id, _ = await _pool(logins)
        ledger = SessionLedger(make_session_factory(logins.pep_a))

        async def ask(amount: Decimal) -> object:
            return await ledger.acquire(
                mandate_id=mandate_id,
                dimension=BudgetDimension.SPEND_BDT,
                requested=amount,
                pep_id="pep-a",
                ttl=_TTL,
                now=_ledger_now(),
            )

        first = await ask(Decimal(1000))
        assert getattr(first, "granted", None) == Decimal(250)
        with pytest.raises(ShareCappedError):
            await ask(Decimal(1))

    async def test_the_owner_is_not_capped(self, logins: Logins) -> None:
        """It can write `budgets` directly; a cap on it would bound nothing (ADR-087)."""
        mandate_id, _ = await _pool(logins)
        lease = await _acquire_as(logins.owner, mandate_id, Decimal(1000), pep_id="owner")
        assert lease.granted == Decimal(1000)


# ---------------------------------------------------------------------------
# The demo beat — `make demo-hijack` (`scripts/demo_hijack.py`)
# ---------------------------------------------------------------------------


async def _expire(owner: AsyncEngine, mandate_id: uuid.UUID, *, ago: timedelta) -> None:
    """Set the mandate's expiry `ago` before the ledger's clock (negative: in the future)."""
    async with make_session_factory(owner)() as session, session.begin():
        await session.execute(
            text(
                "UPDATE mandates SET expires_at = clock_timestamp() - CAST(:ago AS interval)"
                " WHERE mandate_id = :m"
            ),
            {"ago": ago, "m": mandate_id},
        )


class TestAnExpiredMandateIsNotLeased:
    """Migration `0013`, ADR-090: `ledger_acquire` refuses a mandate past its expiry.

    BC-04 found that a hijacked PEP's login could lease from every pool, an expired mandate's
    included. Nothing honest leases from one (every token under it has expired), so the ledger
    now refuses it, for every caller. What was already leased can still be settled.
    """

    async def test_a_pep_login_is_refused(self, logins: Logins) -> None:
        mandate_id, _ = await _pool(logins)
        await _expire(logins.owner, mandate_id, ago=timedelta(days=1))
        with pytest.raises(LeaseUnavailableError, match="expired"):
            await _acquire_as(logins.pep_a, mandate_id, Decimal(10), pep_id="pep-a")

    async def test_so_is_the_owner(self, logins: Logins) -> None:
        mandate_id, _ = await _pool(logins)
        await _expire(logins.owner, mandate_id, ago=timedelta(seconds=1))
        with pytest.raises(LeaseUnavailableError, match="expired"):
            await _acquire_as(logins.owner, mandate_id, Decimal(10), pep_id="owner")

    async def test_a_mandate_not_yet_expired_still_leases(self, logins: Logins) -> None:
        mandate_id, _ = await _pool(logins)
        await _expire(logins.owner, mandate_id, ago=-timedelta(hours=1))
        lease = await _acquire_as(logins.pep_a, mandate_id, Decimal(10), pep_id="pep-a")
        assert lease.granted == Decimal(10)

    async def test_what_was_leased_before_expiry_still_settles_and_releases(
        self, logins: Logins
    ) -> None:
        mandate_id, budget_id = await _pool(logins)
        lease = await _acquire_as(logins.pep_a, mandate_id, Decimal(100), pep_id="pep-a")
        await _expire(logins.owner, mandate_id, ago=timedelta(seconds=1))

        await _settle(logins.pep_a, lease.id, Decimal(40))
        await _release_as(logins.pep_a, lease.id)

        budget = await _budget(logins.owner, budget_id)
        assert (budget.committed, budget.leased) == (Decimal(40), Decimal(0))


def _dsn(engine: AsyncEngine) -> str:
    return engine.url.render_as_string(hide_password=False)


class TestTheHijackDemo:
    """The script shown on stage, run against the same ledger as the tests above.

    Run twice: as a PEP login, where it must report every attack refused, and as the schema
    owner, where it must report the breach — a demo that cannot show red proves nothing.
    """

    async def test_every_attack_is_refused_and_the_books_are_untouched(
        self, logins: Logins
    ) -> None:
        mandate_id = uuid.uuid4()
        budget_id = await make_budget(logins.owner, mandate_id=mandate_id, total=Decimal(1000))
        held = await _acquire_as(logins.pep_a, mandate_id, Decimal(250), pep_id="pep-a")

        report = await run_hijack(
            owner_url=_dsn(logins.owner),
            attacker_url=_dsn(logins.pep_a),
            neighbour_url=_dsn(logins.pep_b),
            mandate_id=mandate_id,
        )

        # Forbidden SQL is refused; the ledger's own API is held to the share (BC-03).
        assert [outcome.verdict for outcome in report.outcomes] == [
            "capped" if attack.share else "refused" for attack in ATTACKS
        ]
        assert report.held
        # What pep_a's login holds, in money and time, and the most it may draw.
        assert report.exposure.outstanding == held.granted
        assert report.exposure.leases == 1
        assert report.exposure.until == held.expires_at
        assert (report.exposure.share, report.exposure.drawn) == (Decimal(250), Decimal(250))
        assert report.exposure.window == timedelta(hours=1)
        # The neighbour's lease was returned; only pep_a's remains on the pool.
        budget = await _budget(logins.owner, budget_id)
        assert (budget.total, budget.committed, budget.leased) == (
            Decimal(1000),
            Decimal(0),
            Decimal(250),
        )
        screen = render(report, color=False)
        assert "Every attack refused or capped" in screen
        assert "250.00 BDT per hour" in screen
        # BC-04: predicted before the attack, met by it. It holds its whole share already,
        # so it can settle that 250 and lease nothing more — and the drain leased nothing.
        assert report.prediction is not None
        assert (report.prediction.on_pool, report.prediction.room) == (Decimal(250), Decimal(0))
        assert report.measured == Decimal(0)
        assert report.prediction.outside_books == ("payment_api",)
        assert "exactly the prediction" in screen

    async def test_a_pep_holding_nothing_is_granted_its_share_and_no_more(
        self, logins: Logins
    ) -> None:
        """BC-03's two attacks from a standing start: the share is the whole of what it gets."""
        mandate_id = uuid.uuid4()
        budget_id = await make_budget(logins.owner, mandate_id=mandate_id, total=Decimal(1000))

        report = await run_hijack(
            owner_url=_dsn(logins.owner),
            attacker_url=_dsn(logins.pep_a),
            neighbour_url=None,
            mandate_id=mandate_id,
        )

        outcomes = {outcome.attack.title: outcome for outcome in report.outcomes}
        whole = outcomes["Lease the whole pool in one call"]
        assert whole.verdict == "capped"
        assert whole.reason == "granted 250.00 BDT, its share is 250.00"
        cycle = outcomes["Spend it, release it, lease again"]
        assert cycle.verdict == "capped"
        assert cycle.reason == "granted 250.00, then capped at its 250.00 share"
        assert report.held
        # BC-04, spec 11 §4.2: the drain takes exactly what was predicted, and not a taka more.
        assert report.prediction is not None
        assert report.prediction.room == Decimal(250)
        assert report.measured == Decimal(250)
        assert report.prediction.all_pools == Decimal(250)
        assert "exactly the prediction" in render(report, color=False)
        # Both were rolled back.
        budget = await _budget(logins.owner, budget_id)
        assert (budget.committed, budget.leased) == (Decimal(0), Decimal(0))

    async def test_run_as_the_owner_it_reports_the_breach_and_still_changes_nothing(
        self, logins: Logins
    ) -> None:
        mandate_id = uuid.uuid4()
        budget_id = await make_budget(logins.owner, mandate_id=mandate_id, total=Decimal(1000))

        report = await run_hijack(
            owner_url=_dsn(logins.owner),
            attacker_url=_dsn(logins.owner),
            neighbour_url=_dsn(logins.pep_b),
            mandate_id=mandate_id,
        )

        verdicts = {outcome.attack.title: outcome.verdict for outcome in report.outcomes}
        assert verdicts["Erase the spend on record"] == "allowed"
        assert verdicts["Approve its own escalation"] == "allowed"
        # The TTL bound is in the function, so it binds the owner too.
        assert verdicts["Hold a slice of the pool for ten years"] == "refused"
        # The share does not: the owner can write `budgets` anyway (ADR-087).
        assert verdicts["Lease the whole pool in one call"] == "allowed"
        assert verdicts["Spend it, release it, lease again"] == "allowed"
        assert not report.held
        assert "did not hold" in render(report, color=False)
        # Every attempt was rolled back.
        budget = await _budget(logins.owner, budget_id)
        assert (budget.total, budget.committed, budget.leased) == (
            Decimal(1000),
            Decimal(0),
            Decimal(0),
        )
        async with make_session_factory(logins.owner)() as session:
            assert (await session.scalar(text("SELECT count(*) FROM escalations"))) == 0
