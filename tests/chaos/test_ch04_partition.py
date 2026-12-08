"""CH-4 — the PEP is partitioned from the ledger (T-052, `PLAN.md` §13.2).

*Expected: bounded spend, then fail closed.*

`PLAN.md` names toxiproxy. This uses `tests/chaos/faultproxy.py` instead, for the reasons
recorded there and in ADR-049, and it uses the **black hole** mode rather than the reset
mode on purpose. A partition does not send a FIN. If the ledger merely refused connections,
every doomed call would fail in a millisecond, and the single most valuable thing this
scenario can check — *does anything on the hot path wait for the ledger?* — would be
unobservable, because there would be nothing to wait for.

So the ledger here is infinitely slow rather than absent, and the assertion is that request
latency does not notice. That is the design claim `pool.py` opens with: `reserve()` is
synchronous and touches nothing but memory, and a top-up is *scheduled, never awaited*. A
black hole is what turns that sentence into a measurement.

The invariant sidecar keeps a **direct** engine while the PEP gets the proxied one, so the
checker can still watch the ledger the PEP has lost. CH-1 could not do that — there the
database really was gone — and the contrast is why both scenarios exist.

One thing this scenario found rather than confirmed, that a partitioned PEP could not shut
down, is closed by ADR-095 and now asserted the other way in
`test_a_partitioned_pep_shuts_down_within_a_bound`.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from decimal import Decimal
from typing import TYPE_CHECKING
from urllib.parse import urlparse

import pytest

from agentiam_core.errors import ReasonCode
from tests.chaos.faultproxy import FaultMode, FaultProxy
from tests.chaos.harness import chaos_run, drive_load
from tests.chaos.pepstack import PepStack, a_mandate, available, build_stack, make_pool_budget

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from sqlalchemy.ext.asyncio import AsyncEngine

pytestmark = pytest.mark.chaos

POOL_TOTAL = Decimal("2000.0000")
LEASE_SIZE = Decimal("200.0000")
#: How long a partitioned PEP's graceful shutdown may take (gap 21, ADR-095). Measured at
#: 35.1 s: ADR-094's 30 s `retire_wait` for an owed settlement plus 5 s statement and connect
#: bounds. The margin is for a slow host, not for a missing bound.
SHUTDOWN_BOUND_S = 60.0
PAYMENT = Decimal("20.0000")

#: The hot path must stay this fast with an infinitely slow ledger behind it. Generous
#: against an in-process ASGI transport that answers in single-digit milliseconds — the
#: bound is here to catch an *await on the network*, which would cost seconds, not to
#: police jitter.
HOT_PATH_CEILING_MS = 100.0


@pytest.fixture
async def partitioned(
    migrated_engine: AsyncEngine, postgres_url: str
) -> AsyncIterator[tuple[PepStack, FaultProxy]]:
    """A PEP whose ledger connection runs through a proxy this test can cut."""
    parsed = urlparse(postgres_url)
    assert parsed.hostname and parsed.port
    proxy = await FaultProxy(parsed.hostname, parsed.port).start()

    mandate = a_mandate(uuid.uuid4(), total=POOL_TOTAL)
    await make_pool_budget(migrated_engine, mandate_id=mandate.mandate_id, total=POOL_TOTAL)
    stack = await build_stack(
        ledger_url=proxy.rewrite(postgres_url),
        mandate=mandate,
        pep_id="pep-ch04",
        lease_size=LEASE_SIZE,
    )
    try:
        yield stack, proxy
    finally:
        # Heal first, so a pool still waiting on a top-up gets an answer rather than
        # nothing; `PepStack.aclose` bounds every step regardless, because a partitioned
        # pool's close takes about 35 s (`test_a_partitioned_pep_shuts_down_within_a_bound`)
        # and a hung teardown would discard a result that was already produced.
        proxy.heal()
        await stack.aclose(graceful=True, timeout=10)
        await proxy.aclose()


class TestPartition:
    async def test_spend_is_bounded_by_the_held_lease_then_fails_closed(
        self, partitioned: tuple[PepStack, FaultProxy], migrated_engine: AsyncEngine
    ) -> None:
        stack, proxy = partitioned

        async with chaos_run(
            "CH-04",
            title="Partition PEP <-> ledger",
            expected="bounded spend, then fail closed",
            engine=migrated_engine,
        ) as run:
            healthy = await drive_load(
                lambda _i: stack.pay(PAYMENT), label="healthy", total=4, concurrency=2
            )
            run.load(healthy)
            assert healthy.ok == 4

            # The healthy phase's settlements reach the ledger *before* the reading the
            # partition is judged against. Without this the settlement queue's 50 ms tick could
            # fire while the reading below was awaiting Postgres: the batch committed through
            # the still-open proxy after the SELECT had read, so "before" was stale and the
            # healthy spend appeared to land during the partition. Seen once in CI (run
            # 39051345773); reproduced deterministically by delaying this reading's return.
            await stack.settlement.drain()
            assert stack.settlement.pending == 0, "the healthy phase did not settle"

            committed_before, leased_before, _ = await available(
                migrated_engine, stack.mandate.mandate_id
            )
            held_at_cut = stack.remaining()
            run.measure("leased_at_cut", leased_before)
            run.measure("committed_at_cut", committed_before)
            run.measure("local_remaining_at_cut", held_at_cut)

            # --- the partition ---------------------------------------------------------
            run.event("cutting PEP -> ledger (blackhole)")
            proxy.cut(FaultMode.BLACKHOLE)

            attempts = int(held_at_cut / PAYMENT) + 5
            during = await drive_load(
                lambda _i: stack.pay(PAYMENT),
                label="during partition",
                total=attempts,
                concurrency=1,
            )
            run.load(during)

            spent = PAYMENT * during.ok
            run.measure("served_during_partition", during.ok)
            run.measure("spent_during_partition", spent)
            run.measure("hot_path_p99_ms_partitioned", during.percentile(99))
            run.measure("hot_path_p99_ms_healthy", healthy.percentile(99))

            assert during.ok > 0, "nothing was served during the partition"
            assert during.dropped == 0, f"requests were dropped: {during.errors}"
            assert spent <= held_at_cut, (
                f"spent {spent} against {held_at_cut} held: the bound is this PEP's lease"
            )
            assert during.by_reason.get(ReasonCode.LEASE_UNAVAILABLE.value, 0) > 0, (
                f"it never failed closed: {during.by_reason}"
            )

            # The claim `pool.py` is built around, measured against an infinitely slow ledger.
            assert during.percentile(99) < HOT_PATH_CEILING_MS, (
                f"p99 was {during.percentile(99)} ms while the ledger was black-holed — "
                f"something on the hot path is awaiting the network, which is exactly what "
                f"`reserve()` promises not to do"
            )

            # --- the ledger did not move -----------------------------------------------
            committed_during, leased_during, _ = await available(
                migrated_engine, stack.mandate.mandate_id
            )
            run.measure("committed_during_partition", committed_during)
            assert (committed_during, leased_during) == (committed_before, leased_before), (
                "the ledger moved while the PEP could not reach it — a partitioned PEP must "
                "not be able to change the books"
            )

            held = await run.sidecar.sweep()
            run.measure("invariant_held_during_partition", held)
            assert held, "the invariant must hold while a PEP is partitioned"

            # --- heal ------------------------------------------------------------------
            run.event("healing the partition")
            proxy.heal()
            # `heal()` drops the connections the black hole accepted, so the top-up that
            # hung during the partition fails rather than waiting forever — which is what
            # clears `LeasePool`'s single-flight flag and lets the next one be scheduled.
            # Every drain here is bounded: an unbounded one turned the first run of this
            # scenario into a hang instead of a failure.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stack.pool.drain(), timeout=30)
            await stack.pay(PAYMENT)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stack.pool.drain(), timeout=30)

            after = await drive_load(
                lambda _i: stack.pay(PAYMENT), label="after heal", total=4, concurrency=1
            )
            run.load(after)
            run.measure("blackholed_connections", proxy.connections_blackholed)
            run.measure("frozen_chunks", proxy.chunks_frozen)
            # The cut must have held real ledger traffic: a new connection it refused to answer,
            # or bytes an established one sent into the freeze. Either counts. Asserting only on
            # new connections was flaky (3 of 8 local runs, and CI run 39053914031): once the
            # healthy phase is drained before the snapshot, the partition's one ledger call can
            # reuse a pooled connection, which the cut freezes rather than refuses. The failure
            # this guards against — a proxy that *closes* connections, so the client errors in
            # a millisecond and nothing ever waits — produces neither.
            assert proxy.connections_blackholed + proxy.chunks_frozen > 0, (
                "the cut held no ledger traffic, so the partition was not exercised — "
                "this is the failure mode the proxy's first draft actually had"
            )
            assert after.ok == 4, f"the PEP never recovered its lease: {after.as_dict()}"

        assert run.sidecar.clean, f"invariant violated: {run.sidecar.violations}"

    async def test_a_partitioned_pep_shuts_down_within_a_bound(
        self, partitioned: tuple[PepStack, FaultProxy], migrated_engine: AsyncEngine
    ) -> None:
        """Gap 21, closed by ADR-095: a partitioned PEP's graceful shutdown ends on its own.

        Until 2026-12-05 this test pinned the opposite. `LeasePool.aclose()` drains in-flight
        top-ups and then `RELEASE`s, both need the ledger, and nothing bounded a ledger call:
        `asyncio.wait_for` cancelled into SQLAlchemy's greenlet bridge while asyncpg sat on
        the dead socket, measured stuck for five minutes against a 5 s bound, and only healing
        the partition released it.

        ADR-095 bounds every ledger statement and every connect at 5 s, and aborts a
        connection whose statement timed out instead of closing it gracefully: asyncpg's
        graceful close waits for a cancel request that, behind a black hole, never ends.
        Measured: the shutdown completes 35.1 s into the partition, most of it ADR-094's wait
        for the owed settlement (`retire_wait`, 30 s), after which the pool keeps the lease
        for the reaper rather than release it owing. The money is as safe as in CH-3: the
        lease strands for at most TTL + S, and a settlement that never arrives is spec 04
        §14's item 3.

        Waited on with `asyncio.wait`, not cancelled, so a regression fails here instead of
        hanging the suite.
        """
        stack, proxy = partitioned

        async with chaos_run(
            "CH-04-shutdown",
            title="Partition PEP <-> ledger — graceful shutdown",
            expected=(
                "a partitioned PEP's `LeasePool.aclose()` completes within a bound, without "
                "the partition healing"
            ),
            engine=migrated_engine,
        ) as run:
            await stack.pay(PAYMENT)

            # Drive the lease below the low-water mark so a top-up is actually scheduled;
            # without one in flight, `drain()` has nothing to wait on and closes cleanly.
            below_water = int(LEASE_SIZE * Decimal("0.8") / PAYMENT)
            await drive_load(
                lambda _i: stack.pay(PAYMENT),
                label="drive below low-water",
                total=below_water,
                concurrency=1,
            )
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stack.pool.drain(), timeout=30)

            run.event("cutting, then asking the pool to close")
            proxy.cut(FaultMode.BLACKHOLE)
            # One more reserve past the low-water mark schedules the top-up that will hang.
            await stack.pay(PAYMENT)

            loop = asyncio.get_running_loop()
            started = loop.time()
            shutdown = asyncio.ensure_future(stack.pool.aclose())
            done, _pending = await asyncio.wait({shutdown}, timeout=SHUTDOWN_BOUND_S)
            closed = bool(done)
            run.measure("graceful_close_completed_while_partitioned", closed)
            run.measure("graceful_close_seconds", round(loop.time() - started, 1))
            run.measure("leases_kept_owing", stack.pool.kept_owing)
            if closed:
                raised = shutdown.exception()
                run.measure("graceful_close_raised", repr(raised) if raised else None)
            assert closed, (
                f"a partitioned PEP did not finish shutting down within {SHUTDOWN_BOUND_S} s: "
                "STATUS.md gap 21 is back"
            )

            run.event("healing")
            proxy.heal()
            run.note(
                "Until ADR-095 a partitioned PEP could not complete a graceful shutdown: "
                "`aclose()` drains in-flight top-ups and then RELEASEs, both need the ledger, "
                "and nothing bounded a ledger call; only healing the partition released it. "
                "Every ledger statement and connect is now bounded at 5 s, and a connection "
                "whose statement timed out is aborted rather than closed gracefully, because "
                "asyncpg's graceful close waits for a cancel request that a black hole never "
                "answers. The shutdown now ends inside the partition, mostly spent in ADR-094's "
                "wait for the owed settlement; the pool then keeps the lease for the reaper, "
                "so it strands for at most TTL + S, as in CH-3."
            )

        assert run.sidecar.clean, f"invariant violated: {run.sidecar.violations}"
