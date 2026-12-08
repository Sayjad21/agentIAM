"""CH-6 — packet loss of 10 % on the ledger path (`PLAN.md` §13.2).

*Expected: retries with backoff; no double-spend.*

TCP hides a lost packet from its client until the loss is bad enough to stall or reset the
connection, so what a client can see of loss is a reset. The proxy's `LOSSY` mode resets the
connection instead of delivering one response in ten, from a seeded generator, **after** the
request reached Postgres. That is the loss that can cost money: an `ACQUIRE` that granted a
lease the PEP never heard about, a settlement batch that applied and was never acknowledged so
it is sent again, an audit batch that was written and is written again. Afterwards the books
must hold exactly what was paid (G4 deduplicates the resent settlements), every decision must be
in the audit chain once, and the chain must verify.

**Run twice, without the fix and with it.** The first run found the pool releasing a lease with
settlements against it still queued, so the ledger refused them under spec 04 §11 and the books
fell short of what was paid. `CH-06-before` runs the pool as it was (`owes=None`) and records
what it loses; `CH-06` runs it as built (ADR-094) and asserts it loses nothing. Which response
is dropped depends on how the PEP's traffic interleaves, so the before run's loss varies from
run to run and is recorded, not asserted.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from decimal import Decimal
from typing import TYPE_CHECKING
from urllib.parse import urlparse

import pytest
from sqlalchemy import func, select

from agentiam_controlplane.db.audit import verify_chain
from agentiam_controlplane.db.base import make_session_factory
from agentiam_controlplane.db.models import AuditRecordRow, ReconciliationAnomalyRow
from tests.chaos.faultproxy import FaultMode, FaultProxy
from tests.chaos.harness import LoadReport, chaos_run
from tests.chaos.pepstack import a_mandate, available, build_stack, make_pool_budget

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

pytestmark = pytest.mark.chaos

POOL_TOTAL = Decimal("100000.0000")
LEASE_SIZE = Decimal("500.0000")
PAYMENT = Decimal("10.0000")
REQUESTS = 300
INTERVAL_S = 0.03


@pytest.mark.parametrize(
    ("settle_owed", "scenario"),
    [(False, "CH-06-before"), (True, "CH-06")],
    ids=["before-adr-094", "as-built"],
)
async def test_ch06_lossy_ledger(
    migrated_engine: AsyncEngine, postgres_url: str, settle_owed: bool, scenario: str
) -> None:
    parsed = urlparse(postgres_url)
    assert parsed.hostname and parsed.port
    proxy = await FaultProxy(parsed.hostname, parsed.port).start()
    proxy.loss = 0.10
    mandate = a_mandate(uuid.uuid4(), total=POOL_TOTAL)
    await make_pool_budget(migrated_engine, mandate_id=mandate.mandate_id, total=POOL_TOTAL)
    stack = await build_stack(
        ledger_url=proxy.rewrite(postgres_url),
        mandate=mandate,
        pep_id="pep-ch06",
        lease_size=LEASE_SIZE,
        settle_owed=settle_owed,
    )
    title = "Packet loss 10%" + ("" if settle_owed else " — before ADR-094")
    try:
        async with chaos_run(
            scenario,
            title=title,
            expected="retries with backoff; no double-spend",
            engine=migrated_engine,
        ) as run:
            run.note(
                "TCP shows a client packet loss as stalls and resets, not missing bytes. The "
                "fault proxy's LOSSY mode resets the connection in place of one response in ten "
                "(seeded), after the request reached Postgres: the commit or grant applied, the "
                "acknowledgement lost. A TCP proxy, not netem (ADR-049)."
            )
            if not settle_owed:
                run.note(
                    "Run without ADR-094: the pool releases a lease after one drain even if "
                    "settlements against it are still queued. What that loses is recorded, "
                    "not asserted; it varies with which responses the proxy drops."
                )
            proxy.cut(FaultMode.LOSSY)
            run.event("10% of ledger responses dropped")
            report = LoadReport(label="lossy ledger")
            for _ in range(REQUESTS):
                started = time.perf_counter()
                try:
                    status, reason = await stack.pay(PAYMENT)
                except Exception as exc:
                    report.record_error(exc)
                else:
                    report.record(status, (time.perf_counter() - started) * 1000, reason)
                await asyncio.sleep(INTERVAL_S)
            run.load(report)
            proxy.heal()
            run.event("loss off")
            await stack.settlement.drain()
            await stack.emitter.flush()

            committed, _, _ = await available(migrated_engine, mandate.mandate_id)
            paid = PAYMENT * report.ok
            async with make_session_factory(migrated_engine)() as session:
                records = await session.scalar(select(func.count()).select_from(AuditRecordRow))
                distinct = await session.scalar(
                    select(func.count(func.distinct(AuditRecordRow.decision_id)))
                )
                chain = await verify_chain(session)
            async with make_session_factory(migrated_engine)() as session:
                anomalies = await session.scalar(
                    select(func.count()).select_from(ReconciliationAnomalyRow)
                )
                anomaly_amount = await session.scalar(
                    select(func.coalesce(func.sum(ReconciliationAnomalyRow.reported_amount), 0))
                )
            run.measure("reconciliation_anomalies", anomalies)
            run.measure("anomaly_amount", anomaly_amount)
            run.measure("settlements_applied", stack.settlement.applied)
            run.measure("settlements_declined", stack.settlement.declined)
            run.measure("settlements_dropped", stack.settlement.dropped)
            run.measure("released_with_open_reservations", stack.pool.released_unsettled)
            run.measure("owed_at_release", stack.pool.owed_at_release)
            run.measure("leases_kept_owing", stack.pool.kept_owing)
            run.measure("paid_but_not_in_the_books", paid - committed)
            run.measure("responses_dropped", proxy.responses_dropped)
            run.measure("settlement_attempts_failed", stack.settlement.failed_attempts)
            run.measure("audit_batches_failed", stack.emitter.failed_batches)
            run.measure("served", report.ok)
            run.measure("refused", sum(report.by_reason.values()))
            run.measure("paid", paid)
            run.measure("committed", committed)
            run.measure("audit_records", records)
            run.measure("audit_records_distinct", distinct)
            run.measure("audit_chain_ok", chain.ok)

        assert proxy.responses_dropped > 0, "the loss never reached the ledger path"
        assert report.dropped == 0, f"requests dropped: {report.errors}"
        assert committed <= paid, f"double-spend: {committed} committed, {paid} paid"
        if settle_owed:
            assert committed == paid, f"lost settlement: {committed} vs {paid}"
        assert records == distinct, "a resent audit batch wrote a record twice"
        assert chain.ok
        assert run.sidecar.clean
    finally:
        proxy.heal()
        await stack.aclose(graceful=True, timeout=20)
        await proxy.aclose()
