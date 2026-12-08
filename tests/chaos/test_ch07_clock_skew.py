"""CH-7 — clock skew of ±60 s on two of three PEPs (`PLAN.md` §13.2, GAP-C, spec 04 §9.4).

Three PEP logins spend from one pool through real lease pools and settlement queues. One
PEP's clock runs 60 s slow, one 60 s fast, one true, and the reaper sweeps every half second
on the ledger's clock. Leases last 12 s, so each PEP renews several times in the run.

**Run twice, on the old rule and the new.** At migration `0015` a lease was stamped on the
PEP's clock: the slow PEP's leases are past `expires_at + S` on the reaper's clock the moment
they are granted, so the reaper takes them back while the PEP still spends from them, and
those settlements are refused as reconciliation anomalies (spend the books do not hold); the
fast PEP is refused every lease. At head (`0016`) the ledger stamps a PEP login's lease on its
own clock and the PEP counts from when it asked: no anomalies, no refusals. `PLAN.md`'s
expectation, verbatim: "tolerance honoured; no spurious denials or expiries".
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest
from alembic import command
from sqlalchemy import func, select
from sqlalchemy.engine import make_url

from agentiam_controlplane.db.base import make_engine, make_session_factory
from agentiam_controlplane.db.ledger import reap
from agentiam_controlplane.db.models import BudgetRow, LeaseRow, ReconciliationAnomalyRow
from agentiam_controlplane.db.roles import provision_pep_login
from agentiam_controlplane.db.settlement_sink import LedgerSettlementSink
from agentiam_core.models import BudgetDimension
from agentiam_pep.errors import ReservationInsufficientError
from agentiam_pep.pool import LeasePool, PoolSettings
from agentiam_pep.settlement import SettlementQueue
from tests.chaos.conftest import alembic_config
from tests.chaos.harness import chaos_run
from tests.chaos.pepstack import PoolLedgerClient, make_pool_budget

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

pytestmark = pytest.mark.chaos

#: Each PEP's clock against true time. Not secrets: throwaway logins for one container.
PEPS: dict[str, tuple[timedelta, str]] = {
    "ch7_slow": (timedelta(seconds=-60), "ch7-slow-test"),
    "ch7_true": (timedelta(0), "ch7-true-test"),
    "ch7_fast": (timedelta(seconds=60), "ch7-fast-test"),
}
TTL = timedelta(seconds=12)
RUN = timedelta(seconds=25)
LEASE = Decimal(200)
SPEND = Decimal(1)
DIMENSION = BudgetDimension.SPEND_BDT


async def _logins(owner: AsyncEngine, postgres_url: str) -> dict[str, AsyncEngine]:
    async with make_session_factory(owner)() as session:
        for name, (_, password) in PEPS.items():
            await provision_pep_login(session, name=name, password=password)
    url = make_url(postgres_url)
    return {
        name: make_engine(url.set(username=name, password=password).render_as_string(False))
        for name, (_, password) in PEPS.items()
    }


async def _pep(
    name: str, engine: AsyncEngine, mandate_id: uuid.UUID, stop: asyncio.Event
) -> dict[str, Any]:
    """Spend ৳1 at a time until `stop`, on a clock `PEPS[name]` off true time."""
    offset = PEPS[name][0]

    def now() -> datetime:
        return datetime.now(UTC) + offset

    queue = SettlementQueue(LedgerSettlementSink(make_session_factory(engine)), now=now)
    await queue.start()
    client = PoolLedgerClient(engine)
    pool = LeasePool(
        client,
        PoolSettings(pep_id=name, lease_size=LEASE, ttl=TTL),
        mandate_id=mandate_id,
        now=now,
        before_release=queue.drain,
        owes=queue.owes,
    )
    await pool.prime(DIMENSION)
    await pool.start()
    spent, refused = Decimal(0), 0
    while not stop.is_set():
        try:
            reservation = pool.reserve(DIMENSION, SPEND)
        except ReservationInsufficientError:
            refused += 1
            await asyncio.sleep(0.05)
            continue
        queue.enqueue(pool.commit(DIMENSION, reservation, SPEND), now=now())
        spent += SPEND
        await asyncio.sleep(0.02)
    await pool.aclose()
    await queue.drain()
    await queue.aclose()
    return {
        "spent": spent,
        "refused_locally": refused,
        "acquire_failures": client.acquire_failures + pool.acquire_failures,
    }


async def _reaper(owner: AsyncEngine, stop: asyncio.Event, reclaimed: list[uuid.UUID]) -> None:
    """Sweep every half second on the ledger's clock, as the deployed reaper does."""
    factory = make_session_factory(owner)
    while not stop.is_set():
        async with factory() as session:
            reclaimed.extend(await reap(session))
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=0.5)


@pytest.mark.parametrize(
    ("revision", "scenario"),
    [("0015", "CH-07-before"), ("head", "CH-07")],
    ids=["old-rule", "new-rule"],
)
async def test_ch07_clock_skew(
    migrated_engine: AsyncEngine, postgres_url: str, revision: str, scenario: str
) -> None:
    if revision != "head":
        await asyncio.to_thread(command.downgrade, alembic_config(postgres_url), revision)
    engines = await _logins(migrated_engine, postgres_url)
    mandate_id = uuid.uuid4()
    budget_id = await make_pool_budget(
        migrated_engine, mandate_id=mandate_id, total=Decimal(1_000_000)
    )

    title = "Clock skew +60 s on one PEP" + (" — before 0016" if revision != "head" else "")
    async with chaos_run(
        scenario,
        title=title,
        expected="tolerance honoured; no spurious denials or expiries",
        engine=migrated_engine,
    ) as run:
        run.note(
            "Three PEP logins with clocks -60 s, 0 and +60 s off true time; 12 s leases; the "
            "reaper sweeps every 0.5 s on the ledger's clock. "
            + (
                "Run at migration 0015, the old rule: a lease stamped on the PEP's clock."
                if revision != "head"
                else "Run at head: a PEP login's lease stamped on the ledger's clock (0016)."
            )
        )
        stop = asyncio.Event()
        reclaimed: list[uuid.UUID] = []
        reaper = asyncio.create_task(_reaper(migrated_engine, stop, reclaimed))
        peps = {
            name: asyncio.create_task(_pep(name, engine, mandate_id, stop))
            for name, engine in engines.items()
        }
        run.event("traffic started")
        await asyncio.sleep(RUN.total_seconds())
        stop.set()
        results = {name: await task for name, task in peps.items()}
        await reaper
        run.event("traffic stopped")

        async with make_session_factory(migrated_engine)() as session:
            anomalies = await session.scalar(
                select(func.count())
                .select_from(ReconciliationAnomalyRow)
                .join(LeaseRow, LeaseRow.id == ReconciliationAnomalyRow.lease_id)
                .where(LeaseRow.budget_id == budget_id)
            )
            committed = await session.scalar(
                select(BudgetRow.committed).where(BudgetRow.id == budget_id)
            )
        assert anomalies is not None and committed is not None
        spent = sum((r["spent"] for r in results.values()), Decimal(0))
        for name, result in results.items():
            for key, value in result.items():
                run.measure(f"{name}.{key}", value)
        run.measure("leases_reaped", len(reclaimed))
        run.measure("settlements_refused_as_anomalies", anomalies)
        run.measure("spent_by_the_peps", spent)
        run.measure("committed_in_the_books", committed)

    for engine in engines.values():
        await engine.dispose()
    if revision != "head":
        await asyncio.to_thread(command.upgrade, alembic_config(postgres_url), "head")

    if revision == "head":
        # Tolerance honoured: every PEP leased, and nothing it spent was refused.
        assert anomalies == 0
        assert all(r["acquire_failures"] == 0 for r in results.values())
        assert all(r["spent"] > 0 for r in results.values())
        assert committed == spent
    else:
        # The old rule, measured: the slow PEP's settlements refused, the fast PEP refused.
        assert anomalies > 0
        assert results["ch7_fast"]["acquire_failures"] > 0
        assert committed < spent
    assert run.sidecar.clean
