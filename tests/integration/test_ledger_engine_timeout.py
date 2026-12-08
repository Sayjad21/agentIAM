"""ADR-095 against real Postgres: a statement past the bound raises, and the engine recovers.

The unit test shows the setting is passed; this shows what it does. A statement that does not
answer in time raises instead of waiting, and the next statement on the same engine works, so
one dead or slow connection costs the PEP one failed call and not the rest of its life.
"""

from __future__ import annotations

import asyncio
import time
from urllib.parse import urlparse

import pytest
from sqlalchemy import text

from agentiam_controlplane.db.base import make_ledger_engine, make_session_factory
from tests.chaos.faultproxy import FaultMode, FaultProxy

pytestmark = pytest.mark.integration


async def test_a_statement_past_the_bound_raises_and_the_engine_recovers(
    postgres_url: str,
) -> None:
    engine = make_ledger_engine(postgres_url, command_timeout_s=0.5)
    factory = make_session_factory(engine)
    try:
        started = time.perf_counter()
        with pytest.raises(Exception) as caught:  # the driver's type, wrapped
            async with factory() as session:
                await session.execute(text("SELECT pg_sleep(5)"))
        elapsed = time.perf_counter() - started
        assert elapsed < 3.0, f"the bound did not hold: {elapsed:.1f} s"
        assert "timeout" in repr(caught.value).lower() or isinstance(
            caught.value.__cause__, TimeoutError
        ), repr(caught.value)

        async with factory() as session:
            assert (await session.execute(text("SELECT 1"))).scalar_one() == 1
    finally:
        await engine.dispose()


async def test_a_timeout_behind_a_black_hole_does_not_poison_the_engine(
    postgres_url: str,
) -> None:
    """CH-4's condition, isolated: a timeout behind a black hole leaves the engine usable.

    After a timeout asyncpg sends a cancel request on a *new* connection and waits, unbounded,
    for the server to close it; every later statement on the timed-out connection, its
    ROLLBACK and graceful close included, waits for that cancel.
    Behind a black hole that accepts connections and never answers, the cancel never ends, so
    without ADR-095's discard the session could not even be closed, before or after the heal.
    Waited on with `asyncio.wait`, not cancelled, so a regression fails here and does not hang.
    """
    parsed = urlparse(postgres_url)
    assert parsed.hostname and parsed.port
    proxy = await FaultProxy(parsed.hostname, parsed.port).start()
    engine = make_ledger_engine(proxy.rewrite(postgres_url), command_timeout_s=0.5)
    factory = make_session_factory(engine)

    async def one(statement: str) -> object:
        async with factory() as session:
            return (await session.execute(text(statement))).scalar_one()

    try:
        assert await one("SELECT 1") == 1
        stuck = asyncio.ensure_future(one("SELECT pg_sleep(2)"))
        await asyncio.sleep(0.1)
        proxy.cut(FaultMode.BLACKHOLE)
        done, _ = await asyncio.wait({stuck}, timeout=10)
        assert done, "a statement behind a black hole was not bounded, or its session not closed"
        assert stuck.exception() is not None

        proxy.heal()
        probe = asyncio.ensure_future(one("SELECT 1"))
        done, _ = await asyncio.wait({probe}, timeout=10)
        assert done, "the engine did not recover after the heal"
        assert probe.result() == 1
    finally:
        proxy.heal()
        await engine.dispose(close=False)
        await proxy.aclose()
