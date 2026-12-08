"""Spend vouchers as a state machine: spec 14 §7's theorem, checked (`scripts/voucher_model.py`).

The rules are pinned one by one, the theorem is checked exhaustively at bounds small enough for
a unit test, each removed safeguard must produce a trace past the share that replays to a
violating state, and the committed page must be what its results render.
`tests/integration/test_voucher_model.py` checks the model against the real ledger.
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest

from scripts.run_voucher_model_check import OUTPUT, RESULTS, render
from scripts.voucher_model import (
    MUTANTS,
    Config,
    Lease,
    State,
    charge,
    drawn,
    explore,
    replay,
    successors,
    violations,
    walk,
)

#: Small enough to exhaust in well under a second, large enough for every counterexample.
SMALL = Config(max_time=1, max_leases=2)
LARGE = Config(total=20, cap=5, window=4, max_time=30, max_leases=12)


def _steps(state: State, config: Config) -> set[str]:
    return {label for label, _ in successors(state, config)}


class TestTheRules:
    def test_a_held_lease_is_charged_its_whole_grant(self) -> None:
        assert charge(Lease(granted=2, at=0), Config()) == 2
        released_but_claimed = Lease(granted=2, at=0, active=False, closed_at=0, claimed=True)
        assert charge(released_but_claimed, Config()) == 2

    def test_a_finalized_lease_is_charged_the_larger_of_settled_and_redeemed(self) -> None:
        lease = Lease(
            granted=2,
            at=0,
            settled=1,
            active=False,
            closed_at=0,
            claimed=True,
            redeemed=2,
            finalized=True,
        )
        assert charge(lease, Config()) == 2
        assert charge(lease, Config(mutants=frozenset({"settled-charge"}))) == 1

    def test_releasing_a_claimed_lease_holds_its_budget_until_the_witness_finalizes(
        self,
    ) -> None:
        held = replay(Config(), ["acquire 2 -> 2", "pay 0 1", "settle 0 1", "release 0"])
        assert (held.committed, held.leased, drawn(held, Config())) == (1, 1, 2)
        done = replay(
            Config(),
            ["acquire 2 -> 2", "pay 0 1", "settle 0 1", "release 0", "report", "finalize 0"],
        )
        assert (done.committed, done.leased, drawn(done, Config())) == (1, 0, 1)

    def test_an_unclaimed_lease_returns_its_budget_at_release(self) -> None:
        state = replay(Config(), ["acquire 2 -> 2", "release 0"])
        assert (state.leased, state.leases[0].finalized) == (0, True)

    def test_a_closed_leases_voucher_cannot_be_claimed(self) -> None:
        state = replay(Config(), ["acquire 1 -> 1", "release 0"])
        assert "pay 0 1" not in _steps(state, Config())

    def test_the_witness_refuses_past_the_grant(self) -> None:
        state = replay(Config(), ["acquire 2 -> 2", "pay 0 2"])
        assert not any(step.startswith("pay 0") for step in _steps(state, Config()))

    def test_a_payment_past_the_grant_is_refused_but_still_claims_the_voucher(self) -> None:
        """As the real witness does: it claims on first sight, then checks the amount."""
        state = replay(Config(), ["acquire 1 -> 1", "pay 0 2"])
        assert (state.leases[0].claimed, state.leases[0].moved) == (True, 0)

    def test_once_reported_closed_a_voucher_is_honoured_no_more(self) -> None:
        state = replay(Config(), ["acquire 2 -> 2", "pay 0 1", "release 0", "report"])
        assert state.leases[0].known_closed
        assert "pay 0 1" not in _steps(state, Config())

    def test_as_built_a_crash_changes_nothing_because_the_count_was_journaled(
        self,
    ) -> None:
        state = replay(Config(), ["acquire 2 -> 2", "pay 0 2"])
        assert "crash" not in _steps(state, Config())

    def test_without_a_journal_a_crash_lets_the_grant_be_spent_again(self) -> None:
        config = Config(mutants=frozenset({"no-journal"}))
        state = replay(config, ["acquire 2 -> 2", "pay 0 2", "crash", "pay 0 2"])
        assert (state.leases[0].moved, state.leases[0].counted) == (4, 2)
        assert "money" in violations(state, config)

    def test_a_trace_that_is_not_possible_is_refused(self) -> None:
        with pytest.raises(ValueError, match="not a step"):
            replay(Config(), ["pay 0 1"])


class TestTheTheorem:
    def test_as_built_no_property_breaks_in_any_reachable_state(self) -> None:
        outcome = explore(SMALL)
        assert outcome.states > 1_000
        assert outcome.violated == ()

    @pytest.mark.parametrize("mutant", MUTANTS)
    def test_each_safeguard_is_needed_for_the_bound(self, mutant: str) -> None:
        config = replace(SMALL, mutants=frozenset({mutant}))
        outcome = explore(config)
        assert "money" in outcome.violated
        assert "money" in violations(replay(config, outcome.found["money"]), config)

    def test_stopping_at_the_first_violation_finds_the_same_shortest_trace(self) -> None:
        """What the runner relies on for mutants, whose full spaces are far larger."""
        config = replace(SMALL, mutants=frozenset({"settled-charge"}))
        full, stopped = explore(config), explore(config, stop_at="money")
        assert stopped.states < full.states
        assert stopped.found["money"] == full.found["money"]

    def test_random_walks_find_nothing_as_built_and_the_settled_charge_gap_without(
        self,
    ) -> None:
        assert walk(LARGE, walks=50, length=60, seed=3).violated == ()
        broken = walk(
            replace(LARGE, mutants=frozenset({"settled-charge"})), walks=50, length=60, seed=3
        )
        assert "money" in broken.violated


class TestThePage:
    @pytest.fixture(scope="class")
    def results(self) -> dict[str, Any]:
        loaded: dict[str, Any] = json.loads(RESULTS.read_text(encoding="utf-8"))
        return loaded

    def test_the_committed_page_is_what_the_results_render(self, results: dict[str, Any]) -> None:
        assert OUTPUT.read_text(encoding="utf-8") == render(results)

    def test_the_committed_results_hold_as_built_and_break_without_each_safeguard(
        self, results: dict[str, Any]
    ) -> None:
        built, *mutants = results["variants"]
        assert built["mutant"] is None
        assert built["exhaustive"]["complete"] is True
        assert built["exhaustive"]["violated"] == []
        assert built["walked"]["violated"] == []
        assert {variant["mutant"] for variant in mutants} == set(MUTANTS)
        assert all("money" in variant["exhaustive"]["violated"] for variant in mutants)
