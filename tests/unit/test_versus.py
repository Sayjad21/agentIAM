"""`scripts/run_versus.py`: AgentIAM against real gateways (ADR-099).

The opponents need Docker, so what is pinned here is the driver's own logic against a fake
system whose limit is known, that the page is what its JSON renders, and that the committed
results say what the page claims.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from scripts.run_versus import (
    BUDGET,
    OUTPUT,
    RESULTS,
    SCENARIOS,
    STOP_AFTER,
    at_once,
    paying,
    render,
    until_refused,
)


class _Limited:
    """A system that allows `limit` payments per replica (or in all, when `shared`)."""

    def __init__(self, limit: int, *, shared: bool) -> None:
        self.limit, self.shared = limit, shared
        self.used: dict[int, int] = {}
        self.calls = 0

    async def pay(self, replica: int) -> str:
        self.calls += 1
        key = 0 if self.shared else replica
        if self.used.get(key, 0) >= self.limit:
            return "429"
        self.used[key] = self.used.get(key, 0) + 1
        return "ok"


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


class TestTheLoops:
    def test_until_refused_finds_a_shared_limit_exactly(self) -> None:
        tally = _run(until_refused(_Limited(100, shared=True), [0, 1, 2]))  # type: ignore[arg-type]
        assert tally.ok == 100
        assert tally.refused["429"] == 3 * STOP_AFTER

    def test_until_refused_finds_every_replicas_own_limit(self) -> None:
        tally = _run(until_refused(_Limited(100, shared=False), [0, 1, 2]))  # type: ignore[arg-type]
        assert tally.ok == 300

    def test_paying_stops_at_the_count(self) -> None:
        system = _Limited(1000, shared=True)
        assert _run(paying(system, [0, 1, 2], 90)).ok == 90  # type: ignore[arg-type]
        assert system.calls == 90

    def test_at_once_sends_every_payment(self) -> None:
        tally = _run(at_once(_Limited(10, shared=True), [0, 1, 2], 60))  # type: ignore[arg-type]
        assert (tally.ok, tally.refused["429"]) == (10, 50)


def _results() -> dict[str, Any]:
    return {
        "measured_at": "2026-12-08T00:00:00+00:00",
        "host": {"platform": "test", "python": "3.12"},
        "budget": {"payments": BUDGET, "payment_bdt": 100},
        "systems": {"agw-local": "a gateway", "agentiam": "AgentIAM"},
        "results": {
            "agw-local": {
                "scale-out": {"applicable": True, "paid": 300},
                "outage": {"applicable": False},
            },
            "agentiam": {
                "scale-out": {"applicable": True, "paid": 100},
                "outage": {
                    "applicable": True,
                    "paid": 100,
                    "phases": {"during outage": {"ok": 7, "refused": {"429 X": 23}}},
                },
            },
        },
    }


class TestThePage:
    def test_over_budget_is_bold_and_within_is_not(self) -> None:
        page = render(_results())
        assert "| a gateway | **300** | n/a |" in page
        assert "| AgentIAM | 100 | 100 |" in page

    def test_the_outage_table_lists_only_systems_with_a_store(self) -> None:
        page = render(_results())
        assert "| AgentIAM | store down, 1 replica | `agentiam-pg` | 7 | 429 X x23 |" in page
        assert "| a gateway | `" not in page


class TestTheCommittedResults:
    @pytest.fixture(scope="class")
    def results(self) -> dict[str, Any]:
        loaded: dict[str, Any] = json.loads(RESULTS.read_text(encoding="utf-8"))
        return loaded

    def test_the_committed_page_is_what_the_results_render(self, results: dict[str, Any]) -> None:
        assert OUTPUT.read_text(encoding="utf-8") == render(results)

    def test_agentiam_never_paid_past_the_budget(self, results: dict[str, Any]) -> None:
        for scenario in SCENARIOS:
            outcome = results["results"]["agentiam"][scenario]
            assert outcome["paid"] <= BUDGET, scenario

    def test_agentiams_ledger_agrees_with_what_was_paid(self, results: dict[str, Any]) -> None:
        for scenario in SCENARIOS:
            outcome = results["results"]["agentiam"][scenario]
            committed = float(outcome["books"]["ledger_committed_bdt"])
            assert committed == outcome["paid"] * 100, scenario
