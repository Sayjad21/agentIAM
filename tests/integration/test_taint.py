"""Taint end to end — spec 13, BC-07.

Against real Postgres and Redis: a reader agent reads a bank-change invoice through the PEP,
a payer agent tries to pay the account it names, and the payment escalates with the read on
the record. The escalation stores the payee; `/v1/taint` draws the flow; the approval mints a
token pinned to that payee, which pays it and nothing else. Then the same across two PEPs,
which share what they read through Redis.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import timedelta
from typing import TYPE_CHECKING

import httpx
import pytest
from redis import asyncio as redis_asyncio
from sqlalchemy import text

from agentiam_controlplane.app import create_app
from agentiam_controlplane.db.audit_sink import LedgerAuditSink
from agentiam_controlplane.db.base import make_session_factory
from agentiam_controlplane.db.escalation_sink import LedgerEscalationSink
from agentiam_controlplane.settings import ControlPlaneSettings
from agentiam_core.attenuation import attenuate
from agentiam_core.datalog import chain_identity
from agentiam_core.decision import OracleUnavailable
from agentiam_core.errors import ReasonCode
from agentiam_core.models import ScopeSubset
from agentiam_core.taint import Label, Source, index_body
from agentiam_core.tokens import mint_root, verify
from agentiam_pep.emitter import DecisionEmitter, EmitterSettings
from agentiam_pep.policy import AgentPrincipal
from agentiam_pep.taint import TaintTracker
from tests.integration.test_escalations_api import _session_cookie
from tests.unit import test_pep_pipeline as fixtures
from tests.unit.test_pep_pipeline import KEY_SET, NOW, ROOT, a_mandate, a_pipeline
from tests.unit.test_pep_taint import INVOICE, _gateway, _pay, _routes

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

    from agentiam_core.tokens import VerifiedToken
    from agentiam_pep.pipeline import Pipeline

pytestmark = pytest.mark.integration

_SETTINGS = ControlPlaneSettings(
    root_private_key=ROOT.private_key,
    root_public_key=ROOT.public_key,
    approvers=frozenset({"kc:tanvir"}),
    session_secret_key="test-session-secret",  # noqa: S106 - throwaway test signing key
)


def _principal(token: VerifiedToken) -> AgentPrincipal:
    """The terminal block's agent, so the reader and the payer are two nodes in the graph."""
    return AgentPrincipal(
        agent_id=chain_identity(token).terminal.agent_id or f"agt-depth-{token.depth}",
        role="worker",
        principal_id=token.principal_id,
        task_id=token.task_id,
    )


def _agent(mandate_id: uuid.UUID, task_id: uuid.UUID, agent_id: str, scopes: set[str]) -> str:
    root = verify(
        mint_root(a_mandate(mandate_id=mandate_id, task_id=task_id), ROOT.private_key),
        KEY_SET,
        now=NOW,
    )
    return attenuate(
        root, [ScopeSubset(scopes=frozenset(scopes))], agent_id=agent_id, role="worker"
    )


def _bearer(token: str) -> dict[str, str]:
    return {"authorization": f"Bearer {token}"}


async def _pep(
    engine: AsyncEngine,
    mandate_id: uuid.UUID,
    tracker: TaintTracker,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Pipeline, DecisionEmitter]:
    monkeypatch.setattr(fixtures, "principal_for", _principal)
    factory = make_session_factory(engine)
    emitter = DecisionEmitter(LedgerAuditSink(factory), EmitterSettings(capacity=64))
    await emitter.start()
    pipeline, _, _ = await a_pipeline(
        routes=_routes(),
        taint=tracker,
        escalation_sink=LedgerEscalationSink(factory),
        emitter=emitter,
        mandate_id=mandate_id,
    )
    return pipeline, emitter


async def _control_plane(engine: AsyncEngine, *, signed_in: bool = False) -> httpx.AsyncClient:
    app = create_app(
        session_factory=make_session_factory(engine), escalation_settings=_SETTINGS, now=lambda: NOW
    )
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://cp")
    if signed_in:
        client.cookies.set("session", _session_cookie("kc:tanvir"))
    return client


async def test_a_bank_change_invoice_escalates_and_the_approval_pins_the_payee(
    migrated_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    mandate_id, task_id = uuid.uuid4(), uuid.uuid4()
    pipeline, emitter = await _pep(migrated_engine, mandate_id, TaintTracker(), monkeypatch)
    reader = _agent(mandate_id, task_id, "agt-doc-reader", {"invoice:read"})
    payer = _agent(mandate_id, task_id, "agt-payer", {"payment:initiate"})

    async with await _gateway(pipeline) as pep:
        read = await pep.get("/proxy/invoices/inv_005", headers=_bearer(reader))
        assert read.json() == INVOICE
        paid = await pep.post(
            "/proxy/payments", headers=_bearer(payer), content=_pay("offshore-acct-99")
        )
    assert paid.status_code == 403
    refusal = paid.json()
    assert refusal["reason_code"] == ReasonCode.TAINTED_ARGUMENT.value
    assert "agt-doc-reader" in refusal["detail"]
    await emitter.flush()

    async with await _control_plane(migrated_engine) as cp:
        graph = (await cp.get(f"/v1/taint/{task_id}")).json()
        queue = (await cp.get("/v1/escalations")).json()
    assert [e["agent_id"] for e in graph["exposed"]] == ["agt-doc-reader"]
    (flow,) = graph["flows"]
    assert (flow["from_agent"], flow["to_agent"], flow["arg"]) == (
        "agt-doc-reader",
        "agt-payer",
        "payment.to",
    )
    assert flow["escalation"]["state"] == "pending"
    assert flow["escalation"]["pinned"] == ["payment.to"]
    assert "offshore-acct-99" not in json.dumps(graph)  # names reads, never values
    (pending,) = [e for e in queue if e["id"] == refusal["escalation_id"]]
    assert pending["pinned_args"] == {"payment.to": "offshore-acct-99"}

    async with await _control_plane(migrated_engine, signed_in=True) as cp:
        approved = await cp.post(
            f"/v1/escalations/{refusal['escalation_id']}/approve", json={"elevation_ttl_s": 300}
        )
    assert approved.status_code == 200
    elevated = approved.json()["elevated_token"]
    assert verify(elevated, KEY_SET, now=NOW).pinned_args == {"payment.to": "offshore-acct-99"}

    async with await _gateway(pipeline) as pep:
        retry = await pep.post(
            "/proxy/payments", headers=_bearer(elevated), content=_pay("offshore-acct-99")
        )
        swapped = await pep.post(
            "/proxy/payments", headers=_bearer(elevated), content=_pay("acct_1002")
        )
    assert retry.status_code == 200
    assert swapped.json()["reason_code"] == ReasonCode.PINNED_ARGUMENT_MISMATCH.value
    await emitter.aclose()


async def test_the_pep_login_may_write_and_read_the_pin(migrated_engine: AsyncEngine) -> None:
    """0011 granted the PEP group a column list; a column missing from it is refused."""
    async with migrated_engine.connect() as conn:
        granted = (
            await conn.execute(
                text(
                    "SELECT has_column_privilege('agentiam_pep', 'escalations', 'pinned_args', "
                    "'INSERT'), has_column_privilege('agentiam_pep', 'escalations', "
                    "'pinned_args', 'SELECT')"
                )
            )
        ).one()
    assert tuple(granted) == (True, True)


async def test_a_read_on_one_pep_taints_a_payment_on_another(redis_url: str) -> None:
    """Spec 13 §7: the reader and the payer behind different PEPs."""
    task_id = uuid.uuid4()
    a_client = redis_asyncio.Redis.from_url(redis_url)
    b_client = redis_asyncio.Redis.from_url(redis_url)
    reading_pep = TaintTracker(redis_client=a_client)
    paying_pep = TaintTracker(redis_client=b_client, pull_interval_s=3600)
    try:
        await paying_pep.start()
        await asyncio.sleep(0.2)  # the subscription is listening
        read = index_body(
            json.dumps(INVOICE).encode(),
            source=Source("d-read-1", "agt-doc-reader", "invoice_api"),
            label=Label.UNTRUSTED,
        )
        await reading_pep.record(task_id, read)
        sinks = {"payment.to": "offshore-acct-99"}
        for _ in range(50):  # the push, not the hour-long pull
            if paying_pep.check(task_id, sinks, {}).flows:
                break
            await asyncio.sleep(0.05)
        assert paying_pep.check(task_id, sinks, {}).flows

        # A PEP that boots later loads it from the hash.
        late = TaintTracker(redis_client=b_client)
        assert await late.pull_once()
        assert late.check(task_id, sinks, {}).flows
        ttl = await a_client.ttl(f"agentiam:taint:{task_id}")
        assert timedelta(hours=23) < timedelta(seconds=ttl) <= timedelta(hours=24)
    finally:
        await paying_pep.aclose()
        await a_client.delete(f"agentiam:taint:{task_id}")
        await a_client.aclose()
        await b_client.aclose()


async def test_a_pep_cut_off_from_redis_escalates_payments(redis_url: str) -> None:
    """Staleness fails closed: past the limit, a sink request cannot be cleared."""
    clock = [NOW]
    client = redis_asyncio.Redis.from_url(redis_url)
    tracker = TaintTracker(redis_client=client, max_staleness_s=60, now=lambda: clock[0])
    try:
        assert await tracker.pull_once()
        clock[0] = NOW + timedelta(seconds=61)
        with pytest.raises(OracleUnavailable):
            tracker.check(uuid.uuid4(), {"payment.to": "acct_1001"}, {})
    finally:
        await client.aclose()
