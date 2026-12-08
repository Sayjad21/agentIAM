"""CH-5 — 500 ms of latency on the ledger (`PLAN.md` §13.2).

*Expected: top-ups slow, decisions unaffected.*

The PEP's ledger connection runs through the fault proxy in `LATENCY` mode, 250 ms each way,
so every `ACQUIRE`, settlement batch and audit write takes at least half a second more. Nothing
on the decision path may notice: `reserve()` touches memory only and a top-up is scheduled, not
awaited. What the latency does cost is refusals while a top-up is in flight, `LEASE_UNAVAILABLE`,
retryable and counted. Afterwards the books must hold exactly what was paid.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from decimal import Decimal
from typing import TYPE_CHECKING
from urllib.parse import urlparse

import pytest

from agentiam_core.errors import ReasonCode
from tests.chaos.faultproxy import FaultMode, FaultProxy
from tests.chaos.harness import LoadReport, chaos_run
from tests.chaos.pepstack import a_mandate, available, build_stack, make_pool_budget

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncEngine

pytestmark = pytest.mark.chaos

POOL_TOTAL = Decimal("100000.0000")
#: Fifty payments: 2.5 s of spend at 20 a second, so a top-up started at the low-water mark
#: has over half a second of lease left to land in.
LEASE_SIZE = Decimal("500.0000")
PAYMENT = Decimal("10.0000")
#: Ten seconds at 20 a second: several top-ups through the slow path.
REQUESTS = 200
INTERVAL_S = 0.05
#: As CH-4: generous for an in-process transport, there to catch an await on the network.
HOT_PATH_CEILING_MS = 100.0


async def paced(
    send: Callable[[], Awaitable[tuple[int, str | None]]], *, label: str, total: int
) -> LoadReport:
    """`total` requests, one every `INTERVAL_S`: a steady agent, not a burst."""
    report = LoadReport(label=label)
    for _ in range(total):
        started = time.perf_counter()
        try:
            status, reason = await send()
        except Exception as exc:  # recorded as dropped, as `drive_load` does
            report.record_error(exc)
        else:
            report.record(status, (time.perf_counter() - started) * 1000, reason)
        await asyncio.sleep(INTERVAL_S)
    return report


async def test_ch05_ledger_latency(migrated_engine: AsyncEngine, postgres_url: str) -> None:
    parsed = urlparse(postgres_url)
    assert parsed.hostname and parsed.port
    proxy = await FaultProxy(parsed.hostname, parsed.port).start()
    proxy.delay_s = 0.25
    mandate = a_mandate(uuid.uuid4(), total=POOL_TOTAL)
    await make_pool_budget(migrated_engine, mandate_id=mandate.mandate_id, total=POOL_TOTAL)
    stack = await build_stack(
        ledger_url=proxy.rewrite(postgres_url),
        mandate=mandate,
        pep_id="pep-ch05",
        lease_size=LEASE_SIZE,
    )
    try:
        async with chaos_run(
            "CH-05",
            title="500 ms latency on the ledger",
            expected="top-ups slow, decisions unaffected",
            engine=migrated_engine,
        ) as run:
            run.note(
                "The fault proxy's LATENCY mode, 250 ms each way on every chunk of the PEP's "
                "ledger connection (a TCP proxy, not netem: ADR-049). Payments of 10 at 20 a "
                "second against leases of 500, so a top-up is due every 2.5 s."
            )
            healthy = await paced(lambda: stack.pay(PAYMENT), label="healthy", total=60)
            run.load(healthy)
            run.event("latency on")
            proxy.cut(FaultMode.LATENCY)
            slow = await paced(lambda: stack.pay(PAYMENT), label="500 ms ledger", total=REQUESTS)
            run.load(slow)
            proxy.heal()
            run.event("latency off")
            await stack.settlement.drain()
            await stack.emitter.flush()

            committed, _, _ = await available(migrated_engine, mandate.mandate_id)
            paid = PAYMENT * (healthy.ok + slow.ok)
            refused = slow.by_reason.get(ReasonCode.LEASE_UNAVAILABLE.value, 0)
            run.measure("decision_p99_ms_healthy", healthy.percentile(99))
            run.measure("decision_p99_ms_slow_ledger", slow.percentile(99))
            run.measure("served_with_a_slow_ledger", slow.ok)
            run.measure("refused_waiting_for_a_top_up", refused)
            run.measure("chunks_delayed", proxy.chunks_delayed)
            run.measure("paid", paid)
            run.measure("committed", committed)

        assert proxy.chunks_delayed > 0, "the latency never reached the ledger path"
        assert slow.dropped == 0, f"requests dropped: {slow.errors}"
        assert slow.ok > 0
        assert slow.percentile(99) < HOT_PATH_CEILING_MS, "a decision waited for the ledger"
        assert set(slow.by_reason) <= {ReasonCode.LEASE_UNAVAILABLE.value}
        assert committed == paid, "the books do not hold what was paid"
        assert run.sidecar.clean
    finally:
        proxy.heal()
        await stack.aclose(graceful=True, timeout=20)
        await proxy.aclose()
