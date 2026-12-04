"""`make bench-lease-sizing` measures what it says — BC-03, `scripts/run_lease_sizing_benchmark.py`.

Run small against the same Postgres the other integration tests use: every allowed payment is
committed and nothing else, the pool invariant holds, each PEP primes before it pays, and an
adaptive pool asks for more than its first lease once it has seen spend.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from scripts.run_lease_sizing_benchmark import PAYMENT, Profile, Sizing, measure, provision

pytestmark = pytest.mark.integration


def _steady(_index: int, _t: float) -> float:
    return 40.0


_SHORT = Profile("steady", 2.0, _steady)


async def test_a_fixed_run_commits_exactly_what_it_allowed(
    migrated_engine: AsyncEngine, postgres_url: str
) -> None:
    pep_urls = await provision(postgres_url, peps=2)
    run = await measure(postgres_url, pep_urls, Sizing("fixed 500", Decimal(500)), _SHORT)

    assert run["requests"] > 0
    assert run["refused_final"] == 0
    assert Decimal(run["committed"]) == Decimal(run["spent"]) == run["allowed"] * PAYMENT
    assert run["invariant_holds"] is True
    assert run["acquires"] >= 2, "each PEP primes before it pays"
    assert Decimal(run["largest_ask"]) == Decimal(500)


async def test_an_adaptive_run_asks_for_what_it_has_seen_spent(
    migrated_engine: AsyncEngine, postgres_url: str
) -> None:
    pep_urls = await provision(postgres_url, peps=2)
    sizing = Sizing(
        "adaptive", Decimal(200), adaptive=True, min_lease=Decimal(100), target_horizon_s=5.0
    )
    run = await measure(postgres_url, pep_urls, sizing, _SHORT)

    assert Decimal(run["committed"]) == Decimal(run["spent"])
    assert run["invariant_holds"] is True
    # 40 x 50 = 2,000 a second, times a 5 s horizon, is far above the 200 it started with.
    assert Decimal(run["largest_ask"]) > Decimal(200)
