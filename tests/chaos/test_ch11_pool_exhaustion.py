"""CH-11 — the PEP's database connection pool exhausted (`PLAN.md` §13.2).

*Expected: graceful 503; fail closed.*

The PEP's engine has two connections and a one-second checkout timeout, and both are taken by
statements that sleep, as a stuck query would. Nothing on the decision path needs the database,
so requests are decided as usual until something does: the lease runs out (top-ups cannot get a
connection, `LEASE_UNAVAILABLE`, 429) or the audit buffer fills (records cannot be written,
`CONTROL_PLANE_UNAVAILABLE_FAIL_CLOSED`, 503). No 500, nothing hangs, and nothing is decided
that is not recorded. When the connections come back the PEP recovers and the books hold exactly
what was paid.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import func, select, text

from agentiam_controlplane.db.base import make_session_factory
from agentiam_controlplane.db.models import AuditRecordRow
from agentiam_core.errors import ReasonCode
from tests.chaos.harness import LoadReport, chaos_run
from tests.chaos.pepstack import a_mandate, available, build_stack, make_pool_budget

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

pytestmark = pytest.mark.chaos

POOL_TOTAL = Decimal("100000.0000")
LEASE_SIZE = Decimal("200.0000")
PAYMENT = Decimal("10.0000")
AUDIT_CAPACITY = 16
#: Slow enough to see, fast enough that nothing about the outcome is a timeout of the test.
CEILING_MS = 1500.0


async def _pay_n(stack: object, n: int, label: str, interval_s: float = 0.02) -> LoadReport:
    report = LoadReport(label=label)
    for _ in range(n):
        started = time.perf_counter()
        try:
            status, reason = await stack.pay(PAYMENT)  # type: ignore[attr-defined]
        except Exception as exc:
            report.record_error(exc)
        else:
            report.record(status, (time.perf_counter() - started) * 1000, reason)
        await asyncio.sleep(interval_s)
    return report


async def test_ch11_pool_exhaustion(migrated_engine: AsyncEngine, postgres_url: str) -> None:
    mandate = a_mandate(uuid.uuid4(), total=POOL_TOTAL)
    await make_pool_budget(migrated_engine, mandate_id=mandate.mandate_id, total=POOL_TOTAL)
    stack = await build_stack(
        ledger_url=postgres_url,
        mandate=mandate,
        pep_id="pep-ch11",
        lease_size=LEASE_SIZE,
        emitter_capacity=AUDIT_CAPACITY,
        engine_kwargs={"pool_size": 2, "max_overflow": 0, "pool_timeout": 1},
    )
    held: list[asyncio.Task[None]] = []
    release = asyncio.Event()

    async def hold_a_connection() -> None:
        async with stack.engine.connect() as conn:
            # A stuck statement, cancelled when the scenario lets go.
            sleeper = asyncio.create_task(conn.execute(text("SELECT pg_sleep(60)")))
            await release.wait()
            sleeper.cancel()
            with contextlib.suppress(BaseException):
                await sleeper

    try:
        async with chaos_run(
            "CH-11",
            title="Postgres connection-pool exhaustion",
            expected="graceful 503; fail closed",
            engine=migrated_engine,
        ) as run:
            run.note(
                "The PEP's own SQLAlchemy pool: 2 connections, no overflow, 1 s checkout "
                f"timeout, both held by a sleeping statement. Audit buffer of {AUDIT_CAPACITY}."
            )
            healthy = await _pay_n(stack, 10, "healthy")
            run.load(healthy)
            await stack.settlement.drain()
            await stack.emitter.flush()

            held = [asyncio.create_task(hold_a_connection()) for _ in range(2)]
            await asyncio.sleep(0.5)
            run.event("pool exhausted")
            starved = await _pay_n(stack, 60, "pool exhausted")
            run.load(starved)
            release.set()
            for task in held:
                await task
            run.event("pool returned")
            await asyncio.sleep(1.5)
            await stack.settlement.drain()
            await stack.emitter.flush()
            after = await _pay_n(stack, 10, "recovered", interval_s=0.2)
            run.load(after)
            await stack.settlement.drain()
            await stack.emitter.flush()

            committed, _, _ = await available(migrated_engine, mandate.mandate_id)
            paid = PAYMENT * (healthy.ok + starved.ok + after.ok)
            async with make_session_factory(migrated_engine)() as session:
                recorded = await session.scalar(select(func.count()).select_from(AuditRecordRow))
            failed_closed = starved.by_reason.get(
                ReasonCode.CONTROL_PLANE_UNAVAILABLE_FAIL_CLOSED.value, 0
            )
            run.measure("served_while_exhausted", starved.ok)
            run.measure("refused_503_fail_closed", failed_closed)
            run.measure(
                "refused_429_lease", starved.by_reason.get(ReasonCode.LEASE_UNAVAILABLE.value, 0)
            )
            run.measure("statuses_while_exhausted", dict(starved.by_status))
            run.measure("p99_ms_while_exhausted", starved.percentile(99))
            run.measure("served_after_recovery", after.ok)
            run.measure("paid", paid)
            run.measure("committed", committed)
            run.measure("audit_records", recorded)
            run.measure("decisions_recorded_and_served", healthy.ok + starved.ok + after.ok)

        assert starved.dropped == 0, f"requests raised: {starved.errors}"
        assert "500" not in starved.by_status, "an unexpected server error"
        assert failed_closed > 0, "the PEP never refused for want of a database"
        assert starved.percentile(99) < CEILING_MS, "a request waited on the exhausted pool"
        assert after.ok > 0, "the PEP did not recover"
        assert committed == paid
        assert run.sidecar.clean
    finally:
        release.set()
        for task in held:
            with contextlib.suppress(BaseException):
                await task
        await stack.aclose(graceful=True, timeout=20)
