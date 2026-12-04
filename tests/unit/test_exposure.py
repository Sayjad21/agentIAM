"""The worst case if a node is hijacked — spec 11, BC-04, ADR-088.

Each rule of spec 11 §3 and §4.1 is pinned with the smallest facts that make it bind, then
two properties: narrowing an agent's scopes never raises its exposure, and no figure exceeds
what the pools hold.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from agentiam_core.exposure import (
    SPEND_ARGUMENT,
    Agent,
    Draw,
    ExposureGraph,
    Login,
    Pool,
    ToolRoute,
    build_graph,
    routes_from_table,
)

NOW = datetime(2026, 12, 4, 9, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)

ROUTES = (
    ToolRoute("invoice:read", "invoice_api", spends=False),
    ToolRoute("email:send", "email_external", spends=False),
    ToolRoute("payment:initiate", "payment_api", spends=True),
)
POOL = Pool(
    budget_id="b-task",
    mandate_id="m-task",
    total=Decimal(100_000),
    committed=Decimal(10_000),
)
OTHER = Pool(
    budget_id="b-other",
    mandate_id="m-other",
    total=Decimal(40_000),
    committed=Decimal(0),
)
PEPS = (Login("pep_1"), Login("pep_2"), Login("pep_3"))


def agent(
    agent_id: str = "agt-payer",
    *,
    scopes: frozenset[str] | None = frozenset({"payment:initiate"}),
    ceiling: Decimal | None = Decimal(5_000),
    not_after: datetime | None = None,
    revoked: bool = False,
    parent_id: str | None = None,
) -> Agent:
    return Agent(
        agent_id=agent_id,
        parent_id=parent_id,
        depth=0 if parent_id is None else 1,
        scopes=scopes,
        ceiling=ceiling,
        not_after=not_after,
        revoked=revoked,
    )


def graph_of(*agents: Agent, **overrides: object) -> ExposureGraph:
    facts: dict[str, object] = {
        "agents": agents,
        "routes": ROUTES,
        "task_pool": POOL,
        "pools": (POOL, OTHER),
        "logins": PEPS,
        "draws": (),
        "now": NOW,
    }
    facts.update(overrides)
    return build_graph(**facts)  # type: ignore[arg-type]


class TestTheRouteTable:
    def test_a_route_spends_only_when_it_extracts_the_payment_amount(self) -> None:
        table = {
            "routes": [
                {"scope": "invoice:read", "tool": "invoice_api", "args": {"invoice.id": "path.id"}},
                {
                    "scope": "payment:initiate",
                    "tool": "payment_api",
                    "args": {SPEND_ARGUMENT: "body.amount:number", "payment.to": "body.to"},
                },
                # The MCP twin of the same tool: one edge, not two.
                {
                    "method": "POST",
                    "path": "/mcp",
                    "mcp_tool": "pay",
                    "scope": "payment:initiate",
                    "tool": "payment_api",
                    "args": {SPEND_ARGUMENT: "body.params.arguments.amount:number"},
                },
            ]
        }
        assert routes_from_table(table) == (
            ToolRoute("invoice:read", "invoice_api", spends=False),
            ToolRoute("payment:initiate", "payment_api", spends=True),
        )

    def test_the_pep_and_this_module_name_the_same_argument(self) -> None:
        from agentiam_pep import pipeline

        # Imported, not restated: one definition of which argument spends.
        assert vars(pipeline)["SPEND_ARGUMENT"] is SPEND_ARGUMENT


class TestAHijackedAgent:
    def test_an_agent_with_no_spending_scope_is_worth_nothing(self) -> None:
        reader = agent("agt-doc-reader", scopes=frozenset({"invoice:read", "email:send"}))
        exposure = graph_of(reader).exposures["agt-doc-reader"]
        assert exposure.worst_case == 0
        assert exposure.binding == "A1"

    def test_its_reach_stops_at_tools_that_move_no_money(self) -> None:
        reader = agent("agt-doc-reader", scopes=frozenset({"invoice:read"}))
        graph = graph_of(reader)
        reached = {
            (graph.edges[i].source, graph.edges[i].target) for i in graph.reach(reader.agent_id)
        }
        assert reached == {("agt-doc-reader", "tool:invoice_api")}

    def test_a_payer_with_no_expiry_can_spend_what_the_pool_has_left(self) -> None:
        exposure = graph_of(agent()).exposures["agt-payer"]
        assert exposure.worst_case == Decimal(90_000)
        assert exposure.binding == "pool"

    def test_the_per_call_ceiling_does_not_bound_the_total(self) -> None:
        exposure = graph_of(agent(ceiling=Decimal(5_000))).exposures["agt-payer"]
        assert exposure.worst_case is not None
        assert exposure.worst_case > Decimal(5_000)

    def test_a_short_lived_token_is_bounded_by_the_logins_shares(self) -> None:
        # Three logins, each a quarter of 100,000 per hour; the token expires in 40 minutes.
        payer = agent(not_after=NOW + timedelta(minutes=40))
        exposure = graph_of(payer).exposures["agt-payer"]
        assert exposure.worst_case == Decimal(75_000)
        assert exposure.binding == "rate"

    def test_each_window_the_token_outlives_adds_a_share_per_login(self) -> None:
        # 61 minutes is two windows: three logins x two windows x a tenth of 1,000,000.
        payer = agent(not_after=NOW + HOUR + timedelta(minutes=1))
        large = Pool(
            "b-task",
            "m-task",
            total=Decimal(1_000_000),
            committed=Decimal(0),
            max_fraction=Decimal("0.1"),
        )
        exposure = graph_of(payer, task_pool=large, pools=(large,)).exposures["agt-payer"]
        assert exposure.worst_case == 3 * 2 * Decimal(100_000)
        assert exposure.binding == "rate"

    @pytest.mark.parametrize(
        ("change", "rule"),
        [
            ({"revoked": True}, "A3"),
            ({"not_after": NOW - timedelta(seconds=1)}, "A4"),
            ({"ceiling": Decimal(0)}, "A2"),
        ],
    )
    def test_revoked_expired_or_zero_ceiling_is_worth_nothing(
        self, change: dict[str, object], rule: str
    ) -> None:
        exposure = graph_of(agent(**change)).exposures["agt-payer"]  # type: ignore[arg-type]
        assert (exposure.worst_case, exposure.binding) == (Decimal(0), rule)

    def test_an_uncapped_drawer_voids_the_rate_bound(self) -> None:
        payer = agent(not_after=NOW + timedelta(minutes=40))
        pool = Pool(
            "b-task",
            "m-task",
            total=Decimal(100_000),
            committed=Decimal(10_000),
            uncapped_drawer=True,
        )
        exposure = graph_of(payer, task_pool=pool, pools=(pool,)).exposures["agt-payer"]
        assert exposure.worst_case == Decimal(90_000)
        assert any(bound.rule == "rate" and bound.value is None for bound in exposure.bounds)

    def test_with_no_logins_provisioned_the_rate_bound_does_not_apply(self) -> None:
        payer = agent(not_after=NOW + timedelta(minutes=40))
        exposure = graph_of(payer, logins=()).exposures["agt-payer"]
        assert exposure.worst_case == Decimal(90_000)

    def test_without_a_route_table_every_scope_is_taken_to_spend(self) -> None:
        reader = agent("agt-doc-reader", scopes=frozenset({"invoice:read"}))
        exposure = graph_of(reader, routes=None).exposures["agt-doc-reader"]
        assert exposure.worst_case == Decimal(90_000)
        assert any("route table" in a for a in exposure.assumptions)

    def test_an_unconstrained_agent_reaches_every_tool(self) -> None:
        root = agent("root", scopes=None)
        graph = graph_of(root)
        tools = {graph.edges[i].target for i in graph.reach("root")} - {"pool:b-task"}
        assert tools == {"tool:invoice_api", "tool:email_external", "tool:payment_api"}

    def test_a_spending_path_ends_at_the_task_pool(self) -> None:
        graph = graph_of(agent())
        reached = [graph.edges[i] for i in graph.reach("agt-payer")]
        assert [(e.source, e.target) for e in reached] == [
            ("agt-payer", "tool:payment_api"),
            ("tool:payment_api", "pool:b-task"),
        ]

    def test_delegation_is_an_edge_but_not_part_of_a_parents_reach(self) -> None:
        parent = agent("agt-procurement")
        child = agent("agt-payer-child", parent_id="agt-procurement")
        graph = graph_of(parent, child)
        assert any(
            e.kind == "delegates" and (e.source, e.target) == ("agt-procurement", "agt-payer-child")
            for e in graph.edges
        )
        assert all(graph.edges[i].kind != "delegates" for i in graph.reach("agt-procurement"))


class TestAHijackedPep:
    def test_a_fresh_login_can_take_one_share_of_every_pool(self) -> None:
        exposure = graph_of().exposures["pep:pep_1"]
        # Quarter of 100,000 and of 40,000: it is not limited to the pools it has used.
        assert exposure.worst_case == Decimal(25_000) + Decimal(10_000)
        assert exposure.per_window == Decimal(35_000)
        assert exposure.binding == "share"

    def test_what_it_holds_and_what_is_left_of_its_share(self) -> None:
        # Drew 15,000 (holds 5,000 of it unspent): it can settle the 5,000 and lease 10,000 more.
        draws = (Draw("pep_1", "b-task", holding=Decimal(5_000), drawn=Decimal(15_000)),)
        exposure = graph_of(draws=draws, pools=(POOL,)).exposures["pep:pep_1"]
        assert exposure.worst_case == Decimal(15_000)

    def test_a_draw_past_the_share_leaves_only_what_it_holds(self) -> None:
        # Drawn before the cap was lowered: no room, but what it holds it can still settle.
        draws = (Draw("pep_1", "b-task", holding=Decimal(2_000), drawn=Decimal(30_000)),)
        exposure = graph_of(draws=draws, pools=(POOL,)).exposures["pep:pep_1"]
        assert exposure.worst_case == Decimal(2_000)

    def test_a_nearly_spent_pool_bounds_the_share(self) -> None:
        dry = Pool("b-dry", "m-dry", total=Decimal(100_000), committed=Decimal(99_000))
        exposure = graph_of(task_pool=dry, pools=(dry,)).exposures["pep:pep_1"]
        assert exposure.worst_case == Decimal(1_000)
        assert exposure.binding == "pool"

    def test_an_uncapped_login_is_bounded_only_by_the_pools(self) -> None:
        owner = Login("agentiam", exempt=True)
        exposure = graph_of(logins=(*PEPS, owner)).exposures["pep:agentiam"]
        assert exposure.worst_case == Decimal(90_000) + Decimal(40_000)
        assert exposure.binding == "uncapped"
        assert exposure.per_window is None

    def test_its_direct_calls_to_spending_tools_are_drawn_unbounded(self) -> None:
        graph = graph_of()
        exposure = graph.exposures["pep:pep_1"]
        assert exposure.outside_books == ("payment_api",)
        direct = [
            graph.edges[i] for i in graph.reach("pep:pep_1") if graph.edges[i].kind == "proxies"
        ]
        assert {(e.target, e.unbounded) for e in direct} == {
            ("tool:invoice_api", False),
            ("tool:email_external", False),
            ("tool:payment_api", True),
        }

    def test_an_expired_mandates_pool_gives_only_what_it_holds(self) -> None:
        # Migration 0013: `ledger_acquire` refuses an expired mandate, but a lease already held
        # can still be settled, so that is all a login can move there.
        expired = dataclasses.replace(OTHER, expired=True)
        draws = (Draw("pep_1", "b-other", holding=Decimal(1_500), drawn=Decimal(3_000)),)
        exposure = graph_of(pools=(POOL, expired), draws=draws).exposures["pep:pep_1"]
        assert exposure.worst_case == Decimal(25_000) + Decimal(1_500)
        assert exposure.per_window == Decimal(25_000)

    def test_an_expired_pool_is_drawn_as_settle_only(self) -> None:
        graph = graph_of(pools=(POOL, dataclasses.replace(OTHER, expired=True)))
        labels = {
            e.target: e.label
            for e in graph.edges
            if e.kind == "acquires" and e.source == "pep:pep_1"
        }
        assert labels["pool:b-other"] == "mandate expired: settles only"
        assert labels["pool:b-task"].endswith("per window")

    def test_it_reaches_every_pool(self) -> None:
        graph = graph_of()
        pools = {
            graph.edges[i].target
            for i in graph.reach("pep:pep_1")
            if graph.edges[i].kind == "acquires"
        }
        assert pools == {"pool:b-task", "pool:b-other"}


_SCOPES = ("invoice:read", "email:send", "payment:initiate")


class TestProperties:
    @given(
        scopes=st.frozensets(st.sampled_from(_SCOPES)),
        removed=st.frozensets(st.sampled_from(_SCOPES)),
        minutes=st.integers(min_value=1, max_value=600),
        committed=st.integers(min_value=0, max_value=100_000),
    )
    def test_narrowing_scopes_never_raises_exposure(
        self, scopes: frozenset[str], removed: frozenset[str], minutes: int, committed: int
    ) -> None:
        pool = Pool("b-task", "m-task", total=Decimal(100_000), committed=Decimal(committed))
        expiry = NOW + timedelta(minutes=minutes)
        wide = agent("wide", scopes=scopes, not_after=expiry)
        narrow = agent("narrow", scopes=scopes - removed, not_after=expiry)
        graph = graph_of(wide, narrow, task_pool=pool, pools=(pool,))
        wide_case, narrow_case = (
            graph.exposures["wide"].worst_case,
            graph.exposures["narrow"].worst_case,
        )
        assert wide_case is not None
        assert narrow_case is not None
        assert narrow_case <= wide_case <= pool.unspent

    @given(
        holding=st.integers(min_value=0, max_value=25_000),
        drawn_extra=st.integers(min_value=0, max_value=50_000),
        committed=st.integers(min_value=0, max_value=100_000),
    )
    def test_a_capped_login_never_exceeds_a_share_or_the_pool(
        self, holding: int, drawn_extra: int, committed: int
    ) -> None:
        pool = Pool("b-task", "m-task", total=Decimal(100_000), committed=Decimal(committed))
        draws = (
            Draw("pep_1", "b-task", holding=Decimal(holding), drawn=Decimal(holding + drawn_extra)),
        )
        exposure = graph_of(task_pool=pool, pools=(pool,), draws=draws).exposures["pep:pep_1"]
        assert exposure.worst_case is not None
        assert exposure.worst_case <= min(pool.unspent, max(pool.cap, Decimal(holding)))
