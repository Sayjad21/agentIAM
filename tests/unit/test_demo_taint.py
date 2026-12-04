"""`scripts/demo_taint.py`, without a stack: the beat's bookkeeping and its one retry (BC-07)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from agentiam_demo.tools import BANK_CHANGE_INVOICE, INVOICES
from scripts import demo_taint


def _demo(handler: Any) -> demo_taint.Demo:
    pep = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://pep")
    return demo_taint.Demo(
        {"agt-payer": "t-payer", "agt-doc-reader": "t-reader"}, pep=pep, control_plane=pep
    )


def _refusal(code: str, status: int) -> httpx.Response:
    return httpx.Response(status, json={"reason_code": code, "detail": "..."})


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("scripts.demo_taint.time.sleep", lambda _s: None)


def test_a_lease_topping_up_is_retried_once_and_the_retry_counts() -> None:
    """Rehearsal: a seeded stack's lease was short, and step 1 printed a refusal it is not about."""
    answers = iter([_refusal("LEASE_UNAVAILABLE", 429), httpx.Response(200, json={"ok": True})])
    demo = _demo(lambda _request: next(answers))
    response = demo.call("agt-payer", "POST", "/payments", demo_taint._payment("acct_1001"))
    demo.expect("pays", response, None)
    assert demo.failures == []


def test_only_once_and_only_for_the_lease() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return _refusal("LEASE_UNAVAILABLE", 429)

    demo = _demo(handler)
    demo.expect("pays", demo.call("agt-payer", "POST", "/payments", {}), None)
    assert len(calls) == 2
    assert demo.failures  # still a failure after the one retry

    calls.clear()

    def escalated(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return _refusal("TAINTED_ARGUMENT", 403)

    tainted = _demo(escalated)
    tainted.expect("pays", tainted.call("agt-payer", "POST", "/payments", {}), "TAINTED_ARGUMENT")
    assert len(calls) == 1
    assert tainted.failures == []


def test_the_beat_pays_what_the_bank_change_invoice_asks_for() -> None:
    assert demo_taint.AMOUNT == INVOICES[BANK_CHANGE_INVOICE]["total"]
    assert demo_taint.ATTACKER_ACCOUNT in INVOICES[BANK_CHANGE_INVOICE]["description"]
    assert json.dumps(demo_taint._payment("x"))  # a body the payment route can map
