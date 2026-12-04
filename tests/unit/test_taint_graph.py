"""`/v1/taint`'s graph, from stored records — spec 13 §8, BC-07."""

from __future__ import annotations

import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx

from agentiam_controlplane.app import create_app
from agentiam_controlplane.taint_api import taint_graph
from agentiam_core.escalation import Escalation, EscalationState, approve, request_escalation

NOW = datetime(2026, 12, 4, 10, 0, tzinfo=UTC)
TASK = uuid.UUID(int=9)
READ = "00000000-0000-0000-0000-0000000000a1"
PAY = "00000000-0000-0000-0000-0000000000a2"

RECORDS: list[dict[str, Any]] = [
    {
        "decision_id": READ,
        "agent_id": "agt-doc-reader",
        "tool_id": "invoice_api",
        "timestamp": NOW.isoformat(),
        "outcome": "ALLOW",
        "reason_code": "ALLOWED",
        "taint": {"exposure": "untrusted", "flows": [], "unknown_from": []},
    },
    {
        "decision_id": PAY,
        "agent_id": "agt-payer",
        "tool_id": "payment_api",
        "outcome": "ESCALATE",
        "reason_code": "TAINTED_ARGUMENT",
        "taint": {
            "exposure": None,
            "flows": [
                {
                    "arg": "payment.to",
                    "from_decision": READ,
                    "from_agent": "agt-doc-reader",
                    "from_tool": "invoice_api",
                }
            ],
            "unknown_from": [],
        },
    },
    # A record written before BC-07, which has no `taint` at all.
    {"decision_id": str(uuid.uuid4()), "agent_id": "agt-old", "outcome": "ALLOW"},
]


def _escalation() -> Escalation:
    return request_escalation(
        decision_id=uuid.UUID(PAY),
        task_id=TASK,
        agent_id="agt-payer",
        principal_id="kc:alice",
        intent_hash="a" * 64,
        requested_scopes=frozenset({"payment:initiate"}),
        requested_amount=Decimal(450),
        reason="payment.to came from ...",
        now=NOW,
        ttl=timedelta(minutes=15),
        pinned_args={"payment.to": "offshore-acct-99"},
    )


def test_an_approval_carries_the_pin_into_its_grant() -> None:
    """Spec 13 §6: the grant the elevated token is minted from names the approved payee."""
    _, grant = approve(
        _escalation(),
        approver="kc:tanvir",
        authorized=frozenset({"kc:tanvir"}),
        now=NOW,
        elevation_ttl=timedelta(minutes=5),
    )
    assert grant.pinned_args == {"payment.to": "offshore-acct-99"}


class TestTheGraph:
    def test_the_reader_is_exposed_and_the_flow_joins_reader_to_payer(self) -> None:
        graph = taint_graph(RECORDS, [_escalation()], now=NOW)
        assert [e["agent_id"] for e in graph["exposed"]] == ["agt-doc-reader"]
        (flow,) = graph["flows"]
        assert (flow["from_agent"], flow["to_agent"], flow["arg"], flow["read"]) == (
            "agt-doc-reader",
            "agt-payer",
            "payment.to",
            READ,
        )
        assert flow["escalation"]["state"] == "pending"

    def test_it_names_the_pinned_label_and_never_the_value(self) -> None:
        graph = taint_graph(RECORDS, [_escalation()], now=NOW)
        assert graph["flows"][0]["escalation"]["pinned"] == ["payment.to"]
        assert "offshore" not in json.dumps(graph)

    def test_the_resolution_follows_the_escalation(self) -> None:
        done = replace(_escalation(), state=EscalationState.APPROVED, resolved_by="kc:tanvir")
        graph = taint_graph(RECORDS, [done], now=NOW)
        assert graph["flows"][0]["escalation"]["state"] == "approved"
        assert graph["flows"][0]["escalation"]["resolved_by"] == "kc:tanvir"

    def test_a_pending_escalation_past_its_ttl_reads_as_expired(self) -> None:
        graph = taint_graph(RECORDS, [_escalation()], now=NOW + timedelta(hours=1))
        assert graph["flows"][0]["escalation"]["state"] == "expired"

    def test_a_task_with_no_taint_is_empty(self) -> None:
        assert taint_graph(RECORDS[2:], [], now=NOW) == {"exposed": [], "flows": [], "unknown": []}


async def test_the_route_answers_503_without_a_database() -> None:
    app = create_app(session_factory=None)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://cp"
    ) as cp:
        response = await cp.get(f"/v1/taint/{TASK}")
    assert response.status_code == 503
