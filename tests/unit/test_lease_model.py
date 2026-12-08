"""The lease model at bounds CI can afford — GAP-B, `scripts/lease_model.py`.

`make bench-lease-model` runs every variant at bounds that take minutes; these are the same
claims at bounds that take seconds, enough for each counterexample to exist.
"""

from __future__ import annotations

import pytest

from scripts.lease_model import GUARDS, Config, explore

#: Two PEPs, one lease each, four ticks: G1's race, G2's over-report and G4's replay all fit.
TINY = {"total": 3, "lease": 2, "ttl": 3, "skew": 1, "max_time": 3, "max_leases": 1}


def test_as_built_breaks_nothing() -> None:
    result = explore(Config(**TINY, offsets=(0, -4)))  # type: ignore[arg-type]
    assert result.violations == {}
    assert result.states > 10_000


@pytest.mark.parametrize(
    ("removed", "breaks"),
    [("G1", "pool"), ("G2", "pool"), ("G4", "books")],
)
def test_each_guard_is_load_bearing(removed: str, breaks: str) -> None:
    result = explore(Config(**TINY, guards=GUARDS - {removed}))  # type: ignore[arg-type]
    assert breaks in result.violations
    assert result.traces[breaks]


def test_g4_protects_the_books_and_not_the_pool() -> None:
    """Spec 04 §5.1: a replay without idempotency leaves the pool safe and the books wrong."""
    result = explore(Config(**TINY, guards=GUARDS - {"G4"}))  # type: ignore[arg-type]
    assert "pool" not in result.violations
    assert result.traces["books"][-1].startswith("replay")
