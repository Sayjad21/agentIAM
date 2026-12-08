"""The compromised-PEP experiment's model — BC-05, ADR-089.

What is pinned here is that each design is the rule it claims to be. The ledger is spec 04
§18.3's `min(requested, available, cap - draw)`; the PEP tops up acquire-first as the pool
does; the drain moves what spec 11 predicts; and each baseline's attacker takes what its rule
permits and no more. `tests/integration/test_compromised_pep_model.py` checks the ledger half
against Postgres.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from agentiam_core.exposure import Draw, Login, Pool, build_graph
from scripts.compromised_pep_model import (
    CentralCheck,
    FairShare,
    IssuerControls,
    LeasePep,
    Leases,
    ModelLedger,
    Payment,
    Profile,
    Scenario,
    StaticSplit,
    drain,
    fair_share,
    generate,
    simulate,
)

if TYPE_CHECKING:
    from collections.abc import Coroutine

D = Decimal
TOTAL = D(10_000)


def run[T](coroutine: Coroutine[object, object, T]) -> T:
    return asyncio.run(coroutine)


class TestTheLedger:
    def test_a_grant_is_the_least_of_request_pool_and_room(self) -> None:
        ledger = ModelLedger(TOTAL, max_fraction=D("0.25"))
        first = run(ledger.acquire("a", D(2_000), 0))
        assert first is not None and first.granted == D(2_000)
        second = run(ledger.acquire("a", D(2_000), 1))
        assert second is not None and second.granted == D(500)  # 2,500 less the 2,000 drawn
        assert run(ledger.acquire("a", D(1), 2)) is None  # capped
        other = run(ledger.acquire("b", D(9_000), 3))
        assert other is not None and other.granted == D(2_500)  # its own share

    def test_spending_inside_a_lease_frees_no_room_and_closing_counts_what_was_settled(
        self,
    ) -> None:
        ledger = ModelLedger(TOTAL, max_fraction=D("0.25"))
        lease = run(ledger.acquire("a", D(2_500), 0))
        assert lease is not None
        run(ledger.settle(lease, D(1_000), 1))
        assert ledger.draw("a", 1) == D(2_500)
        run(ledger.release(lease, 2))
        assert ledger.draw("a", 2) == D(1_000)
        assert ledger.available == TOTAL - D(1_000)

    def test_a_closed_lease_ages_out_of_the_window(self) -> None:
        ledger = ModelLedger(TOTAL, max_fraction=D("0.25"), window_s=3600)
        lease = run(ledger.acquire("a", D(2_500), 0))
        assert lease is not None
        run(ledger.settle(lease, D(2_500), 0))
        run(ledger.release(lease, 10))
        assert run(ledger.acquire("a", D(1), 3609)) is None
        assert ledger.draw("a", 3610) == 0
        assert run(ledger.acquire("a", D(1), 3610)) is not None

    def test_a_settlement_is_clamped_and_one_on_a_closed_lease_is_refused(self) -> None:
        ledger = ModelLedger(TOTAL)
        lease = run(ledger.acquire("a", D(100), 0))
        assert lease is not None
        run(ledger.settle(lease, D(500), 0))
        assert (lease.settled, ledger.committed) == (D(100), D(100))
        run(ledger.release(lease, 1))
        with pytest.raises(ValueError, match="closed"):
            run(ledger.settle(lease, D(1), 2))

    @given(
        requests=st.lists(
            st.tuples(st.sampled_from("abc"), st.integers(1, 6_000)), min_size=1, max_size=40
        )
    )
    @settings(max_examples=60, deadline=None)
    def test_with_a_whole_share_nothing_is_ever_capped(
        self, requests: list[tuple[str, int]]
    ) -> None:
        # `max_fraction = 1` is B3: the share can never bind harder than the pool.
        ledger = ModelLedger(TOTAL)
        for t, (holder, amount) in enumerate(requests):
            available = ledger.available
            lease = run(ledger.acquire(holder, D(amount), t))
            granted = lease.granted if lease is not None else D(0)
            assert granted == min(D(amount), available)
            if lease is not None and t % 2:
                run(ledger.settle(lease, lease.granted / 2, t))
                run(ledger.release(lease, t))


class TestThePep:
    def test_a_top_up_acquires_before_it_releases(self) -> None:
        # Holding 600 of a 1,000 share, a top-up for 600 is granted only the 400 left: the old
        # lease still counts. Releasing first would have been granted 600.
        ledger = ModelLedger(TOTAL, max_fraction=D("0.1"))
        pep = LeasePep("a", ledger, D(600), ttl_s=1e9)
        assert run(pep.pay(D(500), 0))
        assert pep.lease is not None
        assert pep.lease.granted == D(400)
        assert ledger.draw("a", 0) == D(500) + D(400)

    def test_a_capped_top_up_keeps_serving_from_the_lease_it_holds(self) -> None:
        ledger = ModelLedger(TOTAL, max_fraction=D("0.06"))
        pep = LeasePep("a", ledger, D(600), ttl_s=1e9)
        assert run(pep.pay(D(100), 0))
        assert run(pep.pay(D(400), 1))  # low water: the top-up is capped, the lease is kept
        assert pep.remaining == D(100)
        assert run(pep.pay(D(100), 2))
        assert not run(pep.pay(D(50), 3))

    def test_an_unreachable_ledger_is_served_from_the_lease_until_it_expires(self) -> None:
        ledger = ModelLedger(TOTAL)
        pep = LeasePep("a", ledger, D(5_000))
        run(pep.renew(0))
        assert run(pep.pay(D(100), 54, reachable=False))
        assert not run(pep.pay(D(100), 55, reachable=False))  # inside the 5 s skew

    def test_the_sweep_replaces_a_lease_past_half_its_life(self) -> None:
        ledger = ModelLedger(TOTAL)
        pep = LeasePep("a", ledger, D(5_000))
        run(pep.renew(0))
        first = pep.lease
        run(pep.renew(29))
        assert pep.lease is first
        run(pep.renew(30))
        assert pep.lease is not first
        assert first is not None and first.closed_at == 30
        assert pep.trips == 3  # acquire; acquire + release


class TestTheDrainMeetsSpec11:
    @pytest.mark.parametrize(("spent", "held"), [(0, 0), (700, 500), (1_500, 1_000)])
    def test_it_takes_exactly_the_logins_predicted_figure(self, spent: int, held: int) -> None:
        ledger = ModelLedger(TOTAL, max_fraction=D("0.25"))
        pep = LeasePep("pep_a", ledger, D(held + spent) if held + spent else D(1), ttl_s=1e9)
        if spent:
            run(pep.pay(D(spent), 0))
        holding = pep.lease.outstanding if pep.lease is not None else D(0)
        drawn = ledger.draw("pep_a", 0)

        pool = Pool("b", "m", TOTAL, ledger.committed, max_fraction=D("0.25"))
        graph = build_graph(
            agents=[],
            routes=None,
            task_pool=pool,
            pools=[pool],
            logins=[Login("pep_a")],
            draws=[Draw("pep_a", "b", holding, drawn)],
            now=datetime.now(UTC),
        )
        predicted = graph.exposures["pep:pep_a"].worst_case

        assert run(drain(pep, 1, ask=TOTAL)) == predicted


class TestTheBaselines:
    def test_a_central_check_loses_everything_left_and_stops_when_unreachable(self) -> None:
        b1 = CentralCheck(TOTAL)
        assert run(b1.pay(0, D(1_000), 0, reachable=True))
        assert not run(b1.pay(1, D(10), 1, reachable=False))
        assert run(b1.attack(0, 2)) == D(9_000)
        assert run(b1.attack(0, 3)) == 0
        assert b1.trips == 1

    def test_a_static_split_loses_only_the_attacked_slice_and_refuses_past_its_own(
        self,
    ) -> None:
        b2 = StaticSplit(TOTAL, 4)
        assert run(b2.pay(0, D(2_000), 0, reachable=False))
        assert not run(b2.pay(0, D(600), 1, reachable=True))  # 500 left in its slice
        assert run(b2.attack(1, 2)) == D(2_500)
        assert run(b2.pay(2, D(2_500), 3, reachable=True))

    def test_issuer_controls_check_every_payment_against_the_cards_rolling_limit(
        self,
    ) -> None:
        """B4: a card per PEP, limited to the share per window, under one cardholder."""
        b4 = IssuerControls(TOTAL, 4, max_fraction=D("0.25"))  # 2,500 per card per hour
        assert run(b4.pay(0, D(2_000), 0, reachable=True))
        assert not run(b4.pay(0, D(600), 1, reachable=True))  # 500 left on this card
        assert run(b4.pay(1, D(600), 2, reachable=True))  # another card, its own limit
        assert not run(b4.pay(1, D(10), 3, reachable=False))  # nothing without the issuer
        assert run(b4.pay(0, D(600), 3_601, reachable=True))  # the first payment aged out
        assert b4.trips == 4  # every payment the issuer was reachable for

    def test_the_cardholder_limit_is_the_pool(self) -> None:
        b4 = IssuerControls(D(1_000), 2, max_fraction=D(1))
        assert run(b4.pay(0, D(700), 0, reachable=True))
        assert not run(b4.pay(1, D(400), 1, reachable=True))
        assert run(b4.pay(1, D(300), 2, reachable=True))

    def test_a_hijacked_card_takes_its_window_and_nothing_once_frozen(self) -> None:
        b4 = IssuerControls(TOTAL, 4, max_fraction=D("0.25"))
        assert run(b4.pay(0, D(1_000), 0, reachable=True))
        assert run(b4.attack(0, 10)) == D(1_500)
        assert run(b4.attack(0, 20)) == 0
        assert run(b4.attack(0, 3_601)) == D(1_000)  # the honest 1,000 aged out
        run(b4.cut_off(0, 3_602))
        assert run(b4.attack(0, 7_300)) == 0
        assert not run(b4.pay(0, D(10), 7_301, reachable=True))

    @pytest.mark.parametrize(
        ("capacity", "wants", "shares"),
        [
            (100, [10, 20, 1_000], [10, 20, 70]),
            (90, [1_000, 1_000, 1_000], [30, 30, 30]),
            (100, [10, 10], [10, 10]),
        ],
    )
    def test_fair_share_is_max_min(
        self, capacity: int, wants: list[int], shares: list[int]
    ) -> None:
        assert fair_share(D(capacity), [D(w) for w in wants]) == [D(s) for s in shares]

    def test_a_hijacked_fair_share_client_states_an_infinite_want_and_takes_the_rest(
        self,
    ) -> None:
        doorman = FairShare(TOTAL, 4, floor=D(500))
        run(doorman.tick(0, reachable=True))
        assert run(doorman.attack(0, 1)) == D(500)
        run(doorman.tick(30, reachable=True))
        # The other three want their floor; the attacker is granted everything else.
        assert run(doorman.attack(0, 31)) == TOTAL - D(500) - 3 * D(500)

    def test_a_fair_share_allowance_expires_like_a_lease(self) -> None:
        doorman = FairShare(TOTAL, 2, floor=D(500))
        run(doorman.tick(0, reachable=True))
        assert run(doorman.pay(0, D(100), 54, reachable=False))
        assert not run(doorman.pay(0, D(100), 55, reachable=False))


class TestTheSimulation:
    PROFILE = Profile("even", (1, 1, 1, 1), 0.8)

    def test_a_trace_is_the_same_for_the_same_seed_and_carries_the_demand_asked(self) -> None:
        big = D(1_000_000)  # ~3,600 payments, so the sum is within a few percent of 80%
        a = generate(self.PROFILE, total=big, horizon_s=3600, seed=7)
        assert a == generate(self.PROFILE, total=big, horizon_s=3600, seed=7)
        assert a != generate(self.PROFILE, total=big, horizon_s=3600, seed=8)
        demand = sum((p.amount for p in a), start=D(0))
        assert D(700_000) < demand < D(900_000)
        assert {p.pep for p in a} == {0, 1, 2, 3}

    def test_a_smaller_amount_scale_sends_the_same_demand_in_more_payments(self) -> None:
        big = D(1_000_000)
        whole = generate(self.PROFILE, total=big, horizon_s=600, seed=7)
        tenth = generate(self.PROFILE, total=big, horizon_s=600, seed=7, amount_scale=D("0.1"))
        assert 8 * len(whole) < len(tenth) < 12 * len(whole)
        assert {p.amount for p in tenth} <= {a * D("0.1") for a in (50, 100, 250, 500, 1000)}
        spent = sum((p.amount for p in tenth), start=D(0))
        assert D(700_000) < spent < D(900_000)  # still 80 % of the pool over the horizon

    def test_the_attacked_pep_serves_no_honest_request_once_owned(self) -> None:
        payments = [Payment(t, 0, D(10)) for t in (1, 2, 3)] + [Payment(4, 1, D(10))]
        result = run(
            simulate(
                StaticSplit(TOTAL, 2),
                payments,
                Scenario(attack_at_s=2.5, attack_for_s=1, checkpoints_s=(0.5, 5)),
                horizon_s=10,
            )
        )
        assert result.served == 3
        assert result.loss == D(5_000) - D(20)
        assert result.loss_at == {0.5: result.loss, 5: result.loss}

    @given(
        fraction=st.sampled_from([D("0.05"), D("0.1"), D("0.25"), D("0.5")]),
        seed=st.integers(1, 1_000),
    )
    @settings(max_examples=12, deadline=None)
    def test_a_capped_pep_loses_at_most_its_share_in_a_window(
        self, fraction: Decimal, seed: int
    ) -> None:
        payments = generate(self.PROFILE, total=TOTAL, horizon_s=7200, seed=seed)
        design = Leases(TOTAL, 4, D(500), max_fraction=fraction)
        scenario = Scenario(attack_at_s=1800, attack_for_s=3600, attack_step_s=30)
        result = run(simulate(design, payments, scenario, horizon_s=7200))
        assert result.loss <= fraction * TOTAL
        assert design.ledger.committed + design.ledger.leased <= TOTAL
        card = IssuerControls(TOTAL, 4, max_fraction=fraction)
        assert run(simulate(card, payments, scenario, horizon_s=7200)).loss <= fraction * TOTAL

    def test_no_design_spends_more_than_the_pool(self) -> None:
        payments = generate(self.PROFILE, total=TOTAL, horizon_s=3600, seed=3)
        scenario = Scenario(attack_at_s=600, attack_for_s=1200, partition=(2000, 2100))
        for design in (
            CentralCheck(TOTAL),
            StaticSplit(TOTAL, 4),
            FairShare(TOTAL, 4, floor=D(500)),
            Leases(TOTAL, 4, D(500)),
            Leases(TOTAL, 4, D(500), max_fraction=D("0.25")),
            IssuerControls(TOTAL, 4, max_fraction=D("0.25")),
        ):
            result = run(simulate(design, payments, scenario, horizon_s=3600))
            assert result.served_amount + result.loss <= TOTAL, design.name
