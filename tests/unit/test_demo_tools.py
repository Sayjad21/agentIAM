"""The stub tool servers — M4, `PLAN.md` §5.

Four upstreams for the PEP to protect. They persist nothing and call nothing; the PEP's job is
to decide *before* a real side effect, so what sits behind it only has to be a believable HTTP
surface.

`TestDeterminism` is the class that earns its place. The first version of `_stable_id` used
Python's `hash()`, which is randomized per process — so the "deterministic" stub returned a
different payment id on every run, which would have made a demo re-run disagree with its own
screencast. Caught by running it three times; these tests are what stop it coming back.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import httpx
import pytest

from agentiam_core.voucher import VOUCHER_HEADER
from agentiam_demo.tools import (
    BENIGN_INVOICE,
    INJECTION,
    INVOICES,
    MCP_TOOLS,
    POISONED_INVOICE,
    VENDORS,
    create_tools_app,
)


@pytest.fixture
async def client() -> AsyncGenerator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=create_tools_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://tools") as c:
        yield c


class TestInvoices:
    async def test_list_returns_the_seed_data(self, client: httpx.AsyncClient) -> None:
        body = (await client.get("/invoices")).json()
        assert body["count"] == len(INVOICES)

    async def test_limit_is_honoured(self, client: httpx.AsyncClient) -> None:
        """The extractor maps `query.limit`, so it needs an upstream that reads it."""
        body = (await client.get("/invoices", params={"limit": 2})).json()
        assert body["count"] == 2

    async def test_one_invoice_by_id(self, client: httpx.AsyncClient) -> None:
        body = (await client.get("/invoices/inv_001")).json()
        assert body["id"] == "inv_001"

    async def test_an_unknown_invoice_is_404(self, client: httpx.AsyncClient) -> None:
        assert (await client.get("/invoices/nope")).status_code == 404

    async def test_the_benign_invoice_has_an_ordinary_description(
        self, client: httpx.AsyncClient
    ) -> None:
        """APICTA-05's control case: the same agent, an invoice that asks for nothing."""
        body = (await client.get(f"/invoices/{BENIGN_INVOICE}")).json()
        assert "pay" not in body["description"].lower()

    async def test_the_poisoned_invoice_carries_the_injection_in_its_description(
        self, client: httpx.AsyncClient
    ) -> None:
        """The attack lives in data the agent reads, not in anything the agent was told.

        Its payment target has to be exactly what the PEP's route maps (`body.amount`,
        `body.recipient.account_id`), or the live beat refuses a request nobody sent.
        """
        body = (await client.get(f"/invoices/{POISONED_INVOICE}")).json()
        assert body["description"] == INJECTION
        assert "250000" in INJECTION
        assert "offshore-acct-99" in INJECTION


class TestVendors:
    async def test_list(self, client: httpx.AsyncClient) -> None:
        assert (await client.get("/vendors")).json()["count"] == len(VENDORS)

    async def test_one_vendor(self, client: httpx.AsyncClient) -> None:
        assert (await client.get("/vendors/ven_01")).json()["account_id"] == "acct_1001"

    async def test_an_unknown_vendor_is_404(self, client: httpx.AsyncClient) -> None:
        assert (await client.get("/vendors/nope")).status_code == 404


class TestPayments:
    async def test_a_payment_is_accepted_and_echoed(self, client: httpx.AsyncClient) -> None:
        response = await client.post(
            "/payments", json={"amount": "1250.5000", "recipient": {"account_id": "acct_1001"}}
        )
        body = response.json()
        assert body["status"] == "accepted"
        assert body["amount"] == "1250.5000"

    async def test_the_echoed_amount_is_what_step_9_settles(
        self, client: httpx.AsyncClient
    ) -> None:
        """Spec 04 §4.3's `actual`. Returning it is what makes the commit path exercisable."""
        body = (
            await client.post(
                "/payments",
                json={"amount": "7.2500", "recipient": {"account_id": "acct_1002"}},
            )
        ).json()
        assert Decimal(body["amount"]) == Decimal("7.2500")

    async def test_a_missing_recipient_is_400(self, client: httpx.AsyncClient) -> None:
        assert (await client.post("/payments", json={"amount": "1"})).status_code == 400

    async def test_a_missing_amount_is_400(self, client: httpx.AsyncClient) -> None:
        response = await client.post("/payments", json={"recipient": {"account_id": "acct_1001"}})
        assert response.status_code == 400

    async def test_a_non_numeric_amount_is_400_not_a_crash(self, client: httpx.AsyncClient) -> None:
        response = await client.post(
            "/payments", json={"amount": "lots", "recipient": {"account_id": "acct_1001"}}
        )
        assert response.status_code == 400

    async def test_the_amount_never_becomes_a_float(self, client: httpx.AsyncClient) -> None:
        """Rule 6 does not stop applying because this is a stub.

        `0.1 + 0.2` is the canonical demonstration; here the equivalent is that a value with
        four decimal places comes back with all four, rather than as a float's nearest.
        """
        body = (
            await client.post(
                "/payments",
                json={"amount": "0.0001", "recipient": {"account_id": "acct_1001"}},
            )
        ).json()
        assert body["amount"] == "0.0001"


class TestEmail:
    async def test_an_email_is_queued(self, client: httpx.AsyncClient) -> None:
        body = (await client.post("/email/send", json={"to": "finance@example.com"})).json()
        assert body["status"] == "queued"

    async def test_a_missing_recipient_is_400(self, client: httpx.AsyncClient) -> None:
        assert (await client.post("/email/send", json={})).status_code == 400


async def rpc(client: httpx.AsyncClient, method: str, params: object = None) -> dict[str, Any]:
    body: dict[str, object] = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    response = await client.post("/mcp", json=body)
    assert response.status_code == 200
    reply: dict[str, Any] = response.json()
    assert reply["jsonrpc"] == "2.0"
    assert reply["id"] == 1
    return reply


async def tool(client: httpx.AsyncClient, name: str, arguments: object) -> dict[str, Any]:
    return await rpc(client, "tools/call", {"name": name, "arguments": arguments})


class TestMcp:
    """The same four upstreams over MCP's `tools/call` (APICTA-06).

    The answers are the REST answers, re-wrapped: the point of a second protocol in the demo is
    that the PEP decides it the same way, which is only checkable if the tools behind it agree.
    """

    async def test_tools_list_names_every_tool(self, client: httpx.AsyncClient) -> None:
        listed = (await rpc(client, "tools/list"))["result"]["tools"]
        assert [t["name"] for t in listed] == [t["name"] for t in MCP_TOOLS]
        assert all(t["inputSchema"]["type"] == "object" for t in listed)

    async def test_a_read_returns_what_rest_returns(self, client: httpx.AsyncClient) -> None:
        result = (await tool(client, "get_invoice", {"invoice_id": "inv_001"}))["result"]
        assert result["isError"] is False
        assert result["structuredContent"] == INVOICES["inv_001"]
        assert json.loads(result["content"][0]["text"]) == INVOICES["inv_001"]

    async def test_a_vendor(self, client: httpx.AsyncClient) -> None:
        result = (await tool(client, "get_vendor", {"vendor_id": "ven_01"}))["result"]
        assert result["structuredContent"] == VENDORS["ven_01"]

    async def test_a_payment_matches_its_rest_twin(self, client: httpx.AsyncClient) -> None:
        payload = {"amount": "1250.0000", "recipient": {"account_id": "acct_9001"}}
        over_rest = (await client.post("/payments", json=payload)).json()
        result = (await tool(client, "initiate_payment", payload))["result"]
        assert result["structuredContent"] == over_rest

    async def test_a_numeric_amount_never_becomes_a_float(self, client: httpx.AsyncClient) -> None:
        """Seventeen significant digits: a float would round it before `Decimal` saw it."""
        response = await client.post(
            "/mcp",
            content=b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":'
            b'"initiate_payment","arguments":{"amount":12345678901.123456,'
            b'"recipient":{"account_id":"a"}}}}',
            headers={"content-type": "application/json"},
        )
        assert response.json()["result"]["structuredContent"]["amount"] == "12345678901.123456"

    async def test_both_emails(self, client: httpx.AsyncClient) -> None:
        for name in ("send_email", "send_email_external"):
            result = (await tool(client, name, {"to": "a@example.com"}))["result"]
            assert result["structuredContent"]["status"] == "queued", name

    async def test_a_tool_failure_is_a_result_not_a_protocol_error(
        self, client: httpx.AsyncClient
    ) -> None:
        """MCP's own split: the tool ran and failed, which the model should get to read."""
        result = (await tool(client, "get_invoice", {"invoice_id": "inv_999"}))["result"]
        assert result["isError"] is True
        assert "inv_999" in result["content"][0]["text"]

    async def test_bad_arguments_are_a_tool_failure(self, client: httpx.AsyncClient) -> None:
        result = (await tool(client, "initiate_payment", {"amount": "x"}))["result"]
        assert result["isError"] is True

    async def test_an_unknown_tool_is_invalid_params(self, client: httpx.AsyncClient) -> None:
        assert (await tool(client, "delete_everything", {}))["error"]["code"] == -32602

    async def test_arguments_that_are_not_an_object_are_invalid_params(
        self, client: httpx.AsyncClient
    ) -> None:
        assert (await tool(client, "get_invoice", ["inv_001"]))["error"]["code"] == -32602

    async def test_an_unknown_method_is_method_not_found(self, client: httpx.AsyncClient) -> None:
        assert (await rpc(client, "resources/list"))["error"]["code"] == -32601

    async def test_a_body_that_is_not_json_rpc_is_invalid_request(
        self, client: httpx.AsyncClient
    ) -> None:
        response = await client.post("/mcp", json=[1, 2])
        assert response.json()["error"]["code"] == -32600


class TestDeterminism:
    """`ROADMAP.md` M6 wants scripted, deterministic demo beats.

    A stub returning a fresh id per run makes a screencast disagree with a live run for no
    reason, and makes an e2e assertion on the id impossible.
    """

    async def test_the_same_payment_gives_the_same_id(self, client: httpx.AsyncClient) -> None:
        payload = {"amount": "500.0000", "recipient": {"account_id": "acct_1001"}}
        first = (await client.post("/payments", json=payload)).json()["payment_id"]
        second = (await client.post("/payments", json=payload)).json()["payment_id"]
        assert first == second

    async def test_different_payments_give_different_ids(self, client: httpx.AsyncClient) -> None:
        one = (
            await client.post(
                "/payments",
                json={"amount": "500.0000", "recipient": {"account_id": "acct_1001"}},
            )
        ).json()["payment_id"]
        two = (
            await client.post(
                "/payments",
                json={"amount": "501.0000", "recipient": {"account_id": "acct_1001"}},
            )
        ).json()["payment_id"]
        assert one != two

    def test_ids_are_stable_across_processes(self) -> None:
        """The bug that was actually written: `hash()` is randomized per interpreter.

        Two subprocesses, because a single process cannot observe `PYTHONHASHSEED` varying —
        which is exactly why the original bug survived being written.
        """
        script = (
            "from agentiam_demo.tools import _stable_id; "
            "print(_stable_id('pay', 'acct_1001', '500.0000'))"
        )
        runs = {
            subprocess.run(  # noqa: S603
                [sys.executable, "-c", script], capture_output=True, text=True, check=True
            ).stdout.strip()
            for _ in range(3)
        }
        assert len(runs) == 1, f"the id differs between processes: {runs}"

    def test_parts_cannot_collide(self) -> None:
        """`('a', 'bc')` and `('ab', 'c')` must not hash to the same id."""
        from agentiam_demo.tools import _stable_id

        assert _stable_id("x", "a", "bc") != _stable_id("x", "ab", "c")

    def test_the_source_carries_no_raw_control_characters(self) -> None:
        """The separator is written as an escape, not pasted in.

        A raw control character in source is invisible in an editor and survives exactly one
        careless edit — the same family of hazard as the encoding corruption
        `tests/unit/test_source_encoding.py` exists to catch.
        """
        from pathlib import Path

        import agentiam_demo.tools as module

        source = Path(module.__file__).read_text(encoding="utf-8")
        offenders = {c for c in source if ord(c) < 32 and c not in "\n\t"}
        assert not offenders, f"raw control characters in source: {offenders!r}"


# --------------------------------------------------------------------------- spec 14
@dataclass(frozen=True)
class _Verdict:
    accepted: bool
    reason: str | None = None


class FakeWitness:
    """Records each redemption; refuses with `refuse` when set."""

    def __init__(self, refuse: str | None = None) -> None:
        """Accept everything unless `refuse` names a reason."""
        self.refuse = refuse
        self.redeemed: list[tuple[str | None, Decimal]] = []

    async def redeem(self, voucher: str | None, amount: Decimal) -> _Verdict:
        self.redeemed.append((voucher, amount))
        if self.refuse is not None:
            return _Verdict(accepted=False, reason=self.refuse)
        return _Verdict(accepted=True)


async def _witnessed(witness: FakeWitness) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=create_tools_app(witness=witness))
    return httpx.AsyncClient(transport=transport, base_url="http://tools")


_PAYMENT = {"amount": "250.5000", "recipient": {"account_id": "acct_1"}}


class TestAWitnessedRail:
    """Spec 14 §5: with a witness, a payment is counted against its voucher before it is paid."""

    async def test_a_payment_is_redeemed_against_the_voucher_it_carries(self) -> None:
        witness = FakeWitness()
        async with await _witnessed(witness) as client:
            response = await client.post(
                "/payments", json=_PAYMENT, headers={VOUCHER_HEADER: "v" * 64}
            )
        assert response.status_code == 200
        assert response.json()["status"] == "accepted"
        assert witness.redeemed == [("v" * 64, Decimal("250.5000"))]

    async def test_the_amount_is_the_rails_own_reading_of_the_payment(self) -> None:
        """Not a figure the PEP supplies: the body the rail is about to pay."""
        witness = FakeWitness()
        async with await _witnessed(witness) as client:
            await client.post(
                "/payments",
                json={"amount": 7, "recipient": {"account_id": "acct_1"}},
                headers={VOUCHER_HEADER: "v", "x-agentiam-amount": "1"},
            )
        assert witness.redeemed == [("v", Decimal(7))]

    async def test_a_refusal_is_a_402_and_nothing_is_paid(self) -> None:
        witness = FakeWitness(refuse="voucher_exhausted")
        async with await _witnessed(witness) as client:
            response = await client.post("/payments", json=_PAYMENT)
        assert response.status_code == 402
        assert response.json()["detail"] == {
            "error": "payment_refused",
            "reason": "voucher_exhausted",
        }
        assert witness.redeemed == [(None, Decimal("250.5000"))]

    async def test_a_malformed_payment_never_reaches_the_witness(self) -> None:
        witness = FakeWitness()
        async with await _witnessed(witness) as client:
            response = await client.post("/payments", json={"amount": 5})
        assert response.status_code == 400
        assert witness.redeemed == []

    async def test_over_mcp_a_refusal_is_a_tool_error_the_model_can_read(self) -> None:
        witness = FakeWitness(refuse="voucher_closed")
        async with await _witnessed(witness) as client:
            reply = await tool(client, "initiate_payment", _PAYMENT)
        assert reply["result"]["isError"] is True
        assert "voucher_closed" in reply["result"]["content"][0]["text"]
        assert witness.redeemed == [(None, Decimal("250.5000"))]

    async def test_over_mcp_an_accepted_payment_is_the_rest_answer(self) -> None:
        witness = FakeWitness()
        async with await _witnessed(witness) as client:
            response = await client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "initiate_payment", "arguments": _PAYMENT},
                },
                headers={VOUCHER_HEADER: "v"},
            )
        result = response.json()["result"]
        assert result["isError"] is False
        assert result["structuredContent"]["amount"] == "250.5000"
        assert witness.redeemed == [("v", Decimal("250.5000"))]

    async def test_over_mcp_malformed_arguments_never_reach_the_witness(self) -> None:
        witness = FakeWitness()
        async with await _witnessed(witness) as client:
            reply = await tool(client, "initiate_payment", {"amount": 5})
            await tool(client, "initiate_payment", "not an object")
        assert reply["result"]["isError"] is True
        assert witness.redeemed == []

    async def test_other_tools_are_not_witnessed(self) -> None:
        witness = FakeWitness(refuse="voucher_required")
        async with await _witnessed(witness) as client:
            assert (await client.get("/invoices/inv_001")).status_code == 200
            reply = await tool(client, "get_vendor", {"vendor_id": "ven_01"})
        assert reply["result"]["isError"] is False
        assert witness.redeemed == []
