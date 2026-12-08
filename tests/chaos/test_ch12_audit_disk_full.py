"""CH-12 — the disk under the audit ledger is full (`PLAN.md` §13.2).

*Expected: requests denied; alert raised.*

`audit_records` is moved to its own tablespace on an 8 MB tmpfs and a filler table fills it, so
every audit insert fails with Postgres' `disk_full` while the rest of the database, and its WAL,
carry on. That is what a full audit volume looks like. The PEP must keep the records it cannot
write rather than drop them, stop deciding when its buffer is full (`CONTROL_PLANE_UNAVAILABLE_
FAIL_CLOSED`, 503, ADR-026) and say so: `failed_batches` counts every write that failed, and
nothing is counted as lost. When space comes back, every buffered record reaches the chain and
the chain verifies.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Generator
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import func, select, text
from testcontainers.community.postgres import PostgresContainer

from agentiam_controlplane.db.audit import verify_chain
from agentiam_controlplane.db.base import make_session_factory
from agentiam_controlplane.db.models import AuditRecordRow
from agentiam_core.errors import ReasonCode
from tests.chaos.conftest import _TEST_DB_PASSWORD, _free_port
from tests.chaos.harness import LoadReport, chaos_run
from tests.chaos.pepstack import a_mandate, available, build_stack, make_pool_budget

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

pytestmark = pytest.mark.chaos

#: `postgres:16-alpine` runs as uid 70; a tablespace directory must belong to it.
_AUDIT_VOLUME = "/mnt/audit"
POOL_TOTAL = Decimal("100000.0000")
LEASE_SIZE = Decimal("1000.0000")
PAYMENT = Decimal("10.0000")
AUDIT_CAPACITY = 32


@pytest.fixture(scope="module")
def pg_container() -> Generator[PostgresContainer]:
    """This module's Postgres, with a small tmpfs for the audit tablespace."""
    container = (
        PostgresContainer(
            image="postgres:16-alpine",
            driver="asyncpg",
            username="agentiam",
            password=_TEST_DB_PASSWORD,
            dbname="agentiam",
        )
        .with_bind_ports(5432, _free_port())
        .with_tmpfs_mount(_AUDIT_VOLUME, "size=8m,uid=70,gid=70,mode=0700")
    )
    with container:
        yield container


async def _sql(engine: AsyncEngine, statement: str) -> None:
    async with engine.connect() as conn:
        await conn.execute(text("COMMIT"))  # tablespace DDL cannot run in a transaction
        await conn.execute(text(statement))


async def _pay_n(stack: object, n: int, label: str) -> LoadReport:
    report = LoadReport(label=label)
    for _ in range(n):
        started = time.perf_counter()
        try:
            status, reason = await stack.pay(PAYMENT)  # type: ignore[attr-defined]
        except Exception as exc:
            report.record_error(exc)
        else:
            report.record(status, (time.perf_counter() - started) * 1000, reason)
        await asyncio.sleep(0.02)
    return report


async def test_ch12_audit_disk_full(migrated_engine: AsyncEngine, postgres_url: str) -> None:
    await _sql(migrated_engine, f"CREATE TABLESPACE audit_volume LOCATION '{_AUDIT_VOLUME}'")
    await _sql(migrated_engine, "ALTER TABLE audit_records SET TABLESPACE audit_volume")
    await _sql(
        migrated_engine,
        "ALTER TABLE audit_records ALTER COLUMN record SET STORAGE MAIN",
    )
    await _sql(migrated_engine, "CREATE TABLE audit_filler (pad text) TABLESPACE audit_volume")

    mandate = a_mandate(uuid.uuid4(), total=POOL_TOTAL)
    await make_pool_budget(migrated_engine, mandate_id=mandate.mandate_id, total=POOL_TOTAL)
    stack = await build_stack(
        ledger_url=postgres_url,
        mandate=mandate,
        pep_id="pep-ch12",
        lease_size=LEASE_SIZE,
        emitter_capacity=AUDIT_CAPACITY,
    )
    try:
        async with chaos_run(
            "CH-12",
            title="Disk full on the audit ledger",
            expected="requests denied; alert raised",
            engine=migrated_engine,
        ) as run:
            run.note(
                f"audit_records on its own tablespace, an 8 MB tmpfs at {_AUDIT_VOLUME}, filled "
                "by a filler table until Postgres answers disk_full. WAL and every other table "
                f"keep their space. Audit buffer of {AUDIT_CAPACITY}."
            )
            healthy = await _pay_n(stack, 10, "healthy")
            run.load(healthy)
            await stack.emitter.flush()

            run.event("filling the audit volume")
            filled = False
            for _ in range(400):
                try:
                    await _sql(
                        migrated_engine,
                        "INSERT INTO audit_filler SELECT repeat(md5(random()::text), 32) "
                        "FROM generate_series(1, 200)",
                    )
                except Exception as exc:
                    filled = "space" in str(exc) or "53100" in str(exc)
                    run.note(f"filler stopped: {type(exc).__name__}: {str(exc)[:160]}")
                    break
            run.measure("volume_filled", filled)
            failed_before = stack.emitter.failed_batches
            full = await _pay_n(stack, 80, "audit volume full")
            run.load(full)
            await asyncio.sleep(0.5)
            failed_writes = stack.emitter.failed_batches - failed_before
            scraped = (await stack.client.get("/metrics")).text
            alert = next(
                (
                    float(line.split()[-1])
                    for line in scraped.splitlines()
                    if line.startswith("agentiam_pep_audit_write_failures_total")
                ),
                0.0,
            )
            run.measure("metric_audit_write_failures_total", alert)

            run.event("freeing the audit volume")
            await _sql(migrated_engine, "DROP TABLE audit_filler")
            for _ in range(50):
                await stack.emitter.flush()
                if stack.emitter.backlog == 0:
                    break
                await asyncio.sleep(0.2)
            after = await _pay_n(stack, 10, "recovered")
            run.load(after)
            await stack.emitter.flush()
            await stack.settlement.drain()

            async with make_session_factory(migrated_engine)() as session:
                recorded = await session.scalar(select(func.count()).select_from(AuditRecordRow))
                chain = await verify_chain(session)
            committed, _, _ = await available(migrated_engine, mandate.mandate_id)
            served = healthy.ok + full.ok + after.ok
            failed_closed = full.by_reason.get(
                ReasonCode.CONTROL_PLANE_UNAVAILABLE_FAIL_CLOSED.value, 0
            )
            run.measure("served_while_full", full.ok)
            run.measure("refused_503_fail_closed", failed_closed)
            run.measure("statuses_while_full", dict(full.by_status))
            run.measure("audit_writes_failed", failed_writes)
            run.measure("audit_records_lost", stack.emitter.lost_records)
            run.measure("audit_records", recorded)
            run.measure("served_in_all", served)
            run.measure("audit_chain_ok", chain.ok)
            run.measure("paid", PAYMENT * served)
            run.measure("committed", committed)

        assert filled, "the audit volume never filled"
        assert full.dropped == 0, f"requests raised: {full.errors}"
        assert failed_closed > 0, "the PEP kept deciding with nowhere to record"
        assert failed_writes > 0, "a failing audit write was not counted"
        assert alert > 0, "/metrics said nothing about the failing audit store"
        assert stack.emitter.lost_records == 0, "records were dropped instead of kept"
        assert recorded == served, "a decision served is missing from the audit chain"
        assert chain.ok
        assert committed == PAYMENT * served
        assert run.sidecar.clean
    finally:
        await stack.aclose(graceful=True, timeout=20)
