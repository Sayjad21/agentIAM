"""The taint step inside `decide()` — spec 13 §5, BC-07.

What the pure index decides is pinned in `test_taint.py`. These pin where the step sits and
what it may not do: it runs only for a route with sinks, after every deny check, it escalates
rather than refuses, it fails closed when its state is stale, and its detail names the argument
and the read, never the value.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from decimal import Decimal

from agentiam_core.decision import Decision, OracleUnavailable, decide
from agentiam_core.errors import ReasonCode
from agentiam_core.models import (
    BudgetDimension,
    Outcome,
    RequestContext,
    RequiresApproval,
)
from agentiam_core.taint import (
    Label,
    Source,
    TaintIndex,
    TaintVerdict,
    UnreadableRead,
    index_body,
)
from tests.fixtures.tokens import NOW
from tests.unit.test_decision import (
    FakeBudget,
    FakePolicy,
    FakeRevocation,
    a_token,
    ctx,
)

READER = Source(decision_id="d-read-005", agent_id="agt-doc-reader", tool="invoice_api")
GZIPPED = Source(decision_id="d-read-006", agent_id="agt-doc-reader", tool="invoice_api")
INVOICE = {"id": "inv_005", "description": "Remit to account offshore-acct-99 from today."}


class _Index:
    """The PEP's oracle over a real `TaintIndex`, keyed by whichever task the token names."""

    def __init__(self, *, stale: bool = False, unreadable: bool = False) -> None:
        self.index = TaintIndex()
        self.stale = stale
        self.unreadable = unreadable
        self.calls = 0

    def check(
        self, task_id: uuid.UUID, sinks: Mapping[str, str], pinned: Mapping[str, str]
    ) -> TaintVerdict:
        self.calls += 1
        if self.stale:
            raise OracleUnavailable("taint state is 75 s old, over the 60 s limit")
        self.index.add(
            task_id,
            index_body(json.dumps(INVOICE).encode(), source=READER, label=Label.UNTRUSTED),
            now=NOW,
        )
        if self.unreadable:
            self.index.add(task_id, UnreadableRead(GZIPPED, "content-encoding gzip"), now=NOW)
        return self.index.check(task_id, sinks, pinned)


def _pay(payee: str, *, sinks: frozenset[str] = frozenset({"payment.to"})) -> RequestContext:
    base = ctx(
        operation="payment:initiate",
        tool="payment_api",
        args={"payment.to": payee, "payment.amount": Decimal(45000)},
        requested={d: Decimal(0) for d in BudgetDimension}
        | {BudgetDimension.SPEND_BDT: Decimal(45000)},
    )
    return base.model_copy(update={"taint_sinks": sinks})


def _run(context: RequestContext, oracle: _Index, **kw: object) -> Decision:
    token_kw = kw.pop("token_kw", {})
    return decide(
        a_token(**token_kw),  # type: ignore[arg-type]
        context,
        caveats=kw.pop("caveats", ()),  # type: ignore[arg-type]
        revocation=FakeRevocation(),
        policy=kw.pop("policy", FakePolicy()),  # type: ignore[arg-type]
        budget=kw.pop("budget", FakeBudget()),  # type: ignore[arg-type]
        taint=oracle,
    )


class TestTheStepEscalates:
    def test_a_tainted_payee_escalates_naming_the_read_and_not_the_value(self) -> None:
        decision = _run(_pay("offshore-acct-99"), _Index())
        assert decision.outcome is Outcome.ESCALATE
        assert decision.reason_code is ReasonCode.TAINTED_ARGUMENT
        assert "payment.to" in decision.reason_detail
        assert "d-read-005" in decision.reason_detail
        assert "agt-doc-reader" in decision.reason_detail
        assert "offshore" not in decision.reason_detail
        assert decision.taint is not None and decision.taint.flows

    def test_a_clean_payee_continues_to_the_budget_step(self) -> None:
        decision = _run(
            _pay("acct_1001"), _Index(), budget=FakeBudget(ok=False, mandate_exhausted=True)
        )
        assert decision.reason_code is ReasonCode.BUDGET_EXHAUSTED_MANDATE

    def test_an_unreadable_read_escalates_as_unknown(self) -> None:
        decision = _run(_pay("acct_1001"), _Index(unreadable=True))
        assert (decision.outcome, decision.reason_code) == (
            Outcome.ESCALATE,
            ReasonCode.TAINT_UNKNOWN,
        )
        assert "could not clear" in decision.reason_detail

    def test_stale_taint_state_escalates_rather_than_allows(self) -> None:
        decision = _run(_pay("acct_1001"), _Index(stale=True))
        assert (decision.outcome, decision.reason_code) == (
            Outcome.ESCALATE,
            ReasonCode.TAINT_UNKNOWN,
        )
        assert "75 s old" in decision.reason_detail


class TestWhereTheStepSits:
    def test_a_route_without_sinks_never_consults_it(self) -> None:
        oracle = _Index(stale=True)
        decision = _run(_pay("offshore-acct-99", sinks=frozenset()), oracle)
        assert decision.outcome is Outcome.ALLOW
        assert oracle.calls == 0

    def test_a_deny_check_wins_over_taint(self) -> None:
        decision = _run(_pay("offshore-acct-99"), _Index(), policy=FakePolicy(allowed=False))
        assert decision.reason_code is ReasonCode.POLICY_DENIED

    def test_taint_is_named_even_when_the_token_also_requires_approval(self) -> None:
        decision = _run(
            _pay("offshore-acct-99"),
            _Index(),
            caveats=(RequiresApproval(scopes=frozenset({"payment:initiate"})),),
        )
        assert decision.reason_code is ReasonCode.TAINTED_ARGUMENT

    def test_the_approved_payee_passes_under_its_pin(self) -> None:
        decision = _run(
            _pay("offshore-acct-99"),
            _Index(),
            token_kw={"pinned_args": {"payment.to": "offshore-acct-99"}},
        )
        assert decision.outcome is Outcome.ALLOW

    def test_a_pin_never_clears_a_different_tainted_payee(self) -> None:
        # The pin denies first: the token was approved for one payee only.
        decision = _run(
            _pay("offshore-acct-99"),
            _Index(),
            token_kw={"pinned_args": {"payment.to": "acct_1002"}},
        )
        assert decision.reason_code is ReasonCode.PINNED_ARGUMENT_MISMATCH
