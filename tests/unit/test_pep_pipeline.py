"""The ten steps, wired — T-023, spec 09.

`decide()` covers steps 3-7 and has its own 54 scenarios (T-019). This is the wiring: pulling
a request apart, verifying the token, reserving, recording, and turning the outcome into a
status code.

Two classes carry the weight:

* `TestEmitPrecedesForward` — ADR-026 says a full audit buffer denies, which is only true if
  the record is emitted before the side effect. Emitting afterwards would make the policy
  theatre, and nothing else in the suite would notice.
* `TestStatusMapping` — spec 09 §11, including that an unmapped reason code raises rather than
  defaulting to 500.
"""

from __future__ import annotations

import contextlib
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, ClassVar

import httpx
import pytest

from agentiam_core.attenuation import attenuate
from agentiam_core.decision import DriftOracle
from agentiam_core.errors import ReasonCode
from agentiam_core.escalation import Escalation, request_escalation
from agentiam_core.hashing import hash_object
from agentiam_core.models import (
    Budget,
    BudgetDimension,
    Caveat,
    CaveatKind,
    DecisionRecord,
    Mandate,
    Outcome,
    RequestContext,
    RequiresApproval,
    ScopeSubset,
    ToolDeny,
)
from agentiam_core.tokens import RootKeySet, VerifiedToken, generate_keypair, mint_root, verify
from agentiam_core.voucher import VOUCHER_HEADER
from agentiam_pep.app import create_app
from agentiam_pep.config import PepSettings
from agentiam_pep.drift import AssessingDriftOracle, FeatureExtractor
from agentiam_pep.emitter import BackPressure, DecisionEmitter, EmitterSettings
from agentiam_pep.errors import ReservationInsufficientError
from agentiam_pep.extractor import RouteTable
from agentiam_pep.pipeline import (
    Authorized,
    Pipeline,
    PipelineSettings,
    Refused,
    status_for,
)
from agentiam_pep.policy import AgentPrincipal, CedarEngine, PolicyBundle, ToolFacts
from agentiam_pep.pool import LeaseGrant, LeasePool, LeasePoolRegistry, PoolSettings
from agentiam_pep.revocation import InMemoryRevocationSet

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from agentiam_core.tokens import VerifiedToken
    from agentiam_pep.escalation_sink import EscalationSink
    from agentiam_pep.settlement import SettlementQueue
    from agentiam_pep.taint import TaintTracker

NOW = datetime(2026, 8, 15, 12, 0, tzinfo=UTC)
#: The mandate `a_pipeline`'s pool serves and `a_mandate` mints under by default. They were two
#: independent `uuid4()`s, which every test got away with only because the pipeline never
#: compared a token's mandate with its pool's (APICTA-02).
MANDATE_ID = uuid.UUID("d0d0d0d0-0000-4000-8000-00000000a002")
ROOT = generate_keypair()
KEY_SET = RootKeySet([ROOT.public_key])

ROUTES: dict[str, object] = {
    "routes": [
        {
            "method": "GET",
            "path": "/invoices/{id}",
            "scope": "invoice:read",
            "tool": "invoice_api",
            "args": {"invoice.id": "path.id"},
        },
        {
            "method": "POST",
            "path": "/payments",
            "scope": "payment:initiate",
            "tool": "payment_api",
            "args": {
                "payment.amount": "body.amount:number",
                "payment.to": "body.recipient.account_id",
            },
        },
    ],
    "default": {"action": "deny"},
}

POLICY = """
permit(principal, action == Action::"invoice:read", resource);
permit(principal, action == Action::"payment:initiate", resource)
when { context.amount.lessThanOrEqual(decimal("100000.0")) };
"""

TOOLS = {
    "invoice_api": ToolFacts(tool_id="invoice_api", sensitivity="low"),
    "payment_api": ToolFacts(tool_id="payment_api", sensitivity="high", is_external=True),
}


class CollectingSink:
    def __init__(self) -> None:
        """Start empty."""
        self.records: list[object] = []

    async def write(self, batch: object) -> None:
        self.records.extend(batch)  # type: ignore[arg-type]


class FakeLedger:
    def __init__(self, granted: Decimal = Decimal(1000), *, vouchers: bool = False) -> None:
        """Grant a fixed amount on every acquire, with a voucher if the budget is witnessed."""
        self.granted = granted
        self.vouchers = vouchers

    async def acquire(self, **kw: object) -> LeaseGrant:
        lease_id = uuid.uuid4()
        return LeaseGrant(
            id=lease_id,
            granted=self.granted,
            expires_at=NOW + timedelta(seconds=60),
            voucher=lease_id.hex * 2 if self.vouchers else None,
        )

    async def release(self, **kw: object) -> None:
        return None


class FakeEscalationSink:
    """Records what it was asked to persist; fails on demand."""

    def __init__(self, *, fail: bool = False) -> None:
        """Start with no calls recorded."""
        self.calls: list[dict[str, object]] = []
        self._fail = fail

    async def create(
        self,
        *,
        decision_id: uuid.UUID,
        task_id: uuid.UUID,
        agent_id: str,
        principal_id: str,
        intent_hash: str,
        requested_scopes: frozenset[str],
        requested_amount: Decimal,
        reason: str,
        now: datetime,
        ttl: timedelta,
        mandate_id: uuid.UUID | None = None,
        agent_path: tuple[str, ...] | None = None,
        pinned_args: Mapping[str, str] | None = None,
    ) -> Escalation:
        self.calls.append(
            {
                "mandate_id": mandate_id,
                "agent_path": agent_path,
                "pinned_args": pinned_args,
                "decision_id": decision_id,
                "task_id": task_id,
                "agent_id": agent_id,
                "principal_id": principal_id,
                "intent_hash": intent_hash,
                "requested_scopes": requested_scopes,
                "requested_amount": requested_amount,
                "reason": reason,
            }
        )
        if self._fail:
            raise RuntimeError("escalation store unavailable")
        return request_escalation(
            decision_id=decision_id,
            task_id=task_id,
            agent_id=agent_id,
            principal_id=principal_id,
            intent_hash=intent_hash,
            requested_scopes=requested_scopes,
            requested_amount=requested_amount,
            reason=reason,
            now=now,
            ttl=ttl,
            pinned_args=pinned_args,
        )


def a_mandate(**over: object) -> Mandate:
    base: dict[str, object] = {
        "mandate_id": MANDATE_ID,
        "task_id": uuid.uuid4(),
        "principal_id": "kc:alice",
        "intent_hash": "a" * 64,
        "scopes": frozenset({"invoice:read", "payment:initiate"}),
        "budget": Budget(spend_bdt=Decimal(500000), tool_calls=100),
        "max_depth": 4,
        "not_before": NOW - timedelta(minutes=5),
        "expires_at": NOW + timedelta(minutes=30),
    }
    return Mandate(**(base | over))  # type: ignore[arg-type]


def principal_for(token: VerifiedToken) -> AgentPrincipal:
    return AgentPrincipal(
        agent_id="agt-1",
        role="worker",
        principal_id=token.principal_id,
        task_id=token.task_id,
    )


#: Names `inv_001` deliberately — the id the invoice route actually extracts. An earlier
#: draft said `INV-2291`, and f5 correctly scored 0.0 because the argument really did not
#: appear in the task. The feature was right and the fixture was wrong; worth a note,
#: because a test whose task text and arguments disagree is testing drift, not plumbing.
TASK_INTENT = "Read invoice inv_001 from vendor Rahman Textiles"


class FakeDrift:
    """A drift oracle with a fixed answer, so the pipeline's plumbing is what is tested."""

    def __init__(self, score: Decimal | None) -> None:
        """Report `score` for any request carrying both intent strings."""
        self._score = score

    def score_for(self, context: RequestContext) -> Decimal | None:
        if not context.task_intent_text or not context.action_intent_text:
            return None
        return self._score


def intent_headers(
    mandate: Mandate | None = None, action: str = "Read invoice inv_001"
) -> list[tuple[str, str]]:
    """Bearer plus the two intent strings, with a task text that hash-matches the token.

    The mandate defaults to one whose `intent_hash` **is** `hash_object(TASK_INTENT)`.
    That is not decoration: spec 06 §1.1 has the PEP hash the asserted task text and
    compare it against the token, so a mandate carrying an arbitrary hash denies with
    `INTENT_MISMATCH` at step 3 and drift is never reached. Getting this wrong would make
    every drift test below pass for the wrong reason — by never running drift at all.
    """
    if mandate is None:
        mandate = a_mandate(intent_hash=hash_object(TASK_INTENT))
    return [
        *bearer(mandate),
        ("AgentIAM-Task-Intent", TASK_INTENT),
        ("AgentIAM-Action-Intent", action),
    ]


async def a_pipeline(
    *,
    emitter: DecisionEmitter | None = None,
    revoked: list[str] | None = None,
    policy_source: str = POLICY,
    granted: Decimal = Decimal(1000),
    drift: DriftOracle | AssessingDriftOracle | None = None,
    features: FeatureExtractor | None = None,
    caveats: tuple[Caveat, ...] = (),
    escalation_sink: EscalationSink | None = None,
    mandate_id: uuid.UUID = MANDATE_ID,
    pools: LeasePoolRegistry | None = None,
    settlement: SettlementQueue | None = None,
    routes: dict[str, object] = ROUTES,
    taint: TaintTracker | None = None,
    vouchers: bool = False,
) -> tuple[Pipeline, CollectingSink, LeasePool]:
    sink = CollectingSink()
    pool = LeasePool(
        FakeLedger(granted, vouchers=vouchers),
        PoolSettings(pep_id="pep-1", lease_size=granted),
        mandate_id=mandate_id,
        now=lambda: NOW,
    )
    await pool.prime(BudgetDimension.SPEND_BDT)
    pipeline = Pipeline(
        routes=RouteTable.from_config(routes),
        key_set=KEY_SET,
        policy=CedarEngine(
            PolicyBundle(version="bundle-1", cedar_source=policy_source), tools=TOOLS
        ),
        principal_for=principal_for,
        pool=pools if pools is not None else pool,
        emitter=emitter or DecisionEmitter(sink, EmitterSettings(capacity=64)),
        revocation=InMemoryRevocationSet(revoked or []),
        settings=PipelineSettings(pep_id="pep-1"),
        now=lambda: NOW,
        caveats_for=(lambda _token: caveats) if caveats else None,
        drift_oracle=drift,
        features=features,
        escalation_sink=escalation_sink,
        settlement=settlement,
        taint=taint,
    )
    return pipeline, sink, pool


def bearer(mandate: Mandate) -> list[tuple[str, str]]:
    return [("authorization", f"Bearer {mint_root(mandate, ROOT.private_key)}")]


class TestHappyPath:
    async def test_a_valid_read_is_authorized(self) -> None:
        pipeline, _, _ = await a_pipeline()
        result = await pipeline.authorize(
            method="GET", path="/invoices/inv_001", headers=bearer(a_mandate())
        )
        assert isinstance(result, Authorized)
        assert result.extraction.scope == "invoice:read"

    async def test_a_payment_reserves_budget(self) -> None:
        pipeline, _, pool = await a_pipeline()
        before = pool.remaining(BudgetDimension.SPEND_BDT)
        result = await pipeline.authorize(
            method="POST",
            path="/payments",
            headers=bearer(a_mandate()),
            body=b'{"amount": "250.0000", "recipient": {"account_id": "acct_1"}}',
        )
        assert isinstance(result, Authorized)
        assert result.reservation is not None
        assert pool.remaining(BudgetDimension.SPEND_BDT) == before - Decimal(250)

    async def test_settling_returns_an_overestimate(self) -> None:
        pipeline, _, pool = await a_pipeline()
        result = await pipeline.authorize(
            method="POST",
            path="/payments",
            headers=bearer(a_mandate()),
            body=b'{"amount": "250.0000", "recipient": {"account_id": "acct_1"}}',
        )
        assert isinstance(result, Authorized)
        pipeline.settle(result, actual=Decimal(100))
        assert pool.remaining(BudgetDimension.SPEND_BDT) == Decimal(900)

    async def test_a_read_reserves_nothing(self) -> None:
        pipeline, _, pool = await a_pipeline()
        before = pool.remaining(BudgetDimension.SPEND_BDT)
        result = await pipeline.authorize(
            method="GET", path="/invoices/inv_001", headers=bearer(a_mandate())
        )
        assert isinstance(result, Authorized)
        assert result.reservation is None
        assert pool.remaining(BudgetDimension.SPEND_BDT) == before


class TestRefusals:
    async def test_no_token_is_401(self) -> None:
        """EC-T01."""
        pipeline, _, _ = await a_pipeline()
        result = await pipeline.authorize(method="GET", path="/invoices/inv_001")
        assert isinstance(result, Refused)
        assert result.status == 401

    async def test_an_authorization_header_without_the_bearer_scheme_is_refused(self) -> None:
        """`Authorization: <token>` used to authenticate, and nothing said so.

        The extraction was `raw[7:] if raw.lower().startswith("bearer ") else raw.strip()`, so a
        header carrying no scheme at all fell through to the bare-token branch. Measured against
        a live PEP while sweeping the demo stack: it returned 200.

        Nothing exploitable followed — the token still had to verify against a root key — and
        nothing depended on it either: `SdkClient`, both reference assemblies, the load driver
        and every test in this file send `Bearer`. What it was, is an undocumented and untested
        tolerance in the one step whose job is deciding whether a caller is who they say, in a
        codebase where every deviation is written down. RFC 6750 §2.1 makes the scheme part of
        the credential, so the strict reading is also the fail-closed one.
        """
        pipeline, _, _ = await a_pipeline()
        mandate = a_mandate()
        raw = str(mint_root(mandate, ROOT.private_key))

        result = await pipeline.authorize(
            method="GET", path="/invoices/inv_001", headers=[("authorization", raw)]
        )

        assert isinstance(result, Refused)
        assert result.reason_code is ReasonCode.MALFORMED_REQUEST
        assert result.status == 401

    async def test_the_scheme_is_matched_case_insensitively(self) -> None:
        """RFC 6750 §2.1: the scheme is case-insensitive, so `bearer` must still work."""
        pipeline, _, _ = await a_pipeline()
        raw = str(mint_root(a_mandate(), ROOT.private_key))

        result = await pipeline.authorize(
            method="GET", path="/invoices/inv_001", headers=[("authorization", f"bearer {raw}")]
        )

        assert not isinstance(result, Refused)

    async def test_a_scheme_with_no_credential_is_refused(self) -> None:
        """`Authorization: Bearer` alone names a scheme and hands over nothing."""
        pipeline, _, _ = await a_pipeline()
        result = await pipeline.authorize(
            method="GET", path="/invoices/inv_001", headers=[("authorization", "Bearer")]
        )
        assert isinstance(result, Refused)
        assert result.reason_code is ReasonCode.MALFORMED_REQUEST

    async def test_an_unmapped_route_is_401_malformed(self) -> None:
        pipeline, _, _ = await a_pipeline()
        result = await pipeline.authorize(
            method="GET", path="/admin/keys", headers=bearer(a_mandate())
        )
        assert isinstance(result, Refused)
        assert result.reason_code is ReasonCode.MALFORMED_REQUEST

    async def test_an_expired_token_is_401(self) -> None:
        pipeline, _, _ = await a_pipeline()
        expired = a_mandate(
            not_before=NOW - timedelta(hours=2), expires_at=NOW - timedelta(hours=1)
        )
        result = await pipeline.authorize(
            method="GET", path="/invoices/inv_001", headers=bearer(expired)
        )
        assert isinstance(result, Refused)
        assert result.reason_code is ReasonCode.TOKEN_EXPIRED
        assert result.status == 401

    async def test_a_scope_the_mandate_lacks_is_403(self) -> None:
        pipeline, _, _ = await a_pipeline()
        narrow = a_mandate(scopes=frozenset({"vendor:read"}))
        result = await pipeline.authorize(
            method="GET", path="/invoices/inv_001", headers=bearer(narrow)
        )
        assert isinstance(result, Refused)
        assert result.reason_code is ReasonCode.SCOPE_NOT_GRANTED
        assert result.status == 403

    async def test_a_policy_denial_is_403(self) -> None:
        """The amount must sit *between* the two ceilings, or this tests the wrong step.

        `POLICY` refuses above 100,000; `a_mandate()` grants 500,000. The original 999,999
        was over both, and once the token's own budget checks started binding (spec 01
        §2.3) it was refused at step 4 and never reached Cedar at all — so the test passed
        for years while measuring the step above the one it names. 200,000 is inside the
        mandate and outside the policy, which is the only band that isolates step 5.
        """
        pipeline, _, _ = await a_pipeline()
        result = await pipeline.authorize(
            method="POST",
            path="/payments",
            headers=bearer(a_mandate()),
            body=b'{"amount": "200000.0000", "recipient": {"account_id": "acct_1"}}',
        )
        assert isinstance(result, Refused)
        assert result.reason_code is ReasonCode.POLICY_DENIED
        assert result.status == 403

    async def test_a_revoked_token_is_401(self) -> None:
        mandate = a_mandate()
        token_text = mint_root(mandate, ROOT.private_key)
        from agentiam_core.tokens import verify

        verified = verify(token_text, KEY_SET, now=NOW)
        pipeline, _, _ = await a_pipeline(revoked=list(verified.revocation_ids))

        result = await pipeline.authorize(
            method="GET",
            path="/invoices/inv_001",
            headers=[("authorization", f"Bearer {token_text}")],
        )
        assert isinstance(result, Refused)
        assert result.reason_code is ReasonCode.TOKEN_REVOKED
        assert result.status == 401

    async def test_exhausted_budget_is_429(self) -> None:
        pipeline, _, _ = await a_pipeline(granted=Decimal(10))
        result = await pipeline.authorize(
            method="POST",
            path="/payments",
            headers=bearer(a_mandate()),
            body=b'{"amount": "500.0000", "recipient": {"account_id": "acct_1"}}',
        )
        assert isinstance(result, Refused)
        assert result.status == 429

    async def test_a_recorded_refusal_carries_a_decision_id(self) -> None:
        """Spec 09 §11.3 — *why was I denied?* must be answerable from the client's side."""
        pipeline, _, _ = await a_pipeline()
        result = await pipeline.authorize(
            method="GET", path="/invoices/inv_001", headers=bearer(a_mandate(scopes=frozenset()))
        )
        assert isinstance(result, Refused)
        body = result.body()
        assert body["decision_id"], "a refusal that reached the ledger must name its record"
        assert body["reason_code"] == result.reason_code.value

    async def test_a_refusal_before_verification_omits_the_decision_id(self) -> None:
        """Spec 09 §11.3. There is no record, so there must be no id pointing at one.

        A `DecisionRecord` needs `principal_id`, `task_id`, `agent_id`, `depth` and
        `token_chain_ids` — all read off a *verified* token — so a missing credential
        cannot be recorded, and recording it would let anyone who can reach the PEP grow
        the hash chain without presenting one.

        Measured before this changed: an unauthenticated request returned
        `decision_id: b67e507f-…`, and searching the audit chain for it returned
        `{"results": [], "total": 0}`. The client had an identifier an operator could only
        fail to find.
        """
        pipeline, _, _ = await a_pipeline()
        result = await pipeline.authorize(method="GET", path="/invoices/inv_001")
        assert isinstance(result, Refused)

        body = result.body()
        assert "decision_id" not in body
        # `trace_id` survives: it is the question a client can actually get answered here,
        # correlating the refusal with the PEP's own logs and spans.
        assert body["trace_id"]
        assert body["reason_code"] == result.reason_code.value

    async def test_an_unmapped_route_omits_it_too(self) -> None:
        """Routing is decided at step 1, before there is a token to record anything about."""
        pipeline, _, _ = await a_pipeline()
        result = await pipeline.authorize(method="GET", path="/nope", headers=bearer(a_mandate()))
        assert isinstance(result, Refused)
        assert "decision_id" not in result.body()


class TestEscalation:
    """T-037: an `ESCALATE` outcome opens a queue entry before it reaches the agent."""

    async def test_without_a_sink_configured_there_is_no_escalation_id(self) -> None:
        pipeline, _, _ = await a_pipeline(
            caveats=(RequiresApproval(scopes=frozenset({"invoice:read"})),)
        )
        result = await pipeline.authorize(
            method="GET", path="/invoices/inv_001", headers=bearer(a_mandate())
        )
        assert isinstance(result, Refused)
        assert result.reason_code is ReasonCode.APPROVAL_REQUIRED
        assert result.status == 403
        assert result.escalation_id is None
        assert "escalation_id" not in result.body()

    async def test_a_sink_opens_an_escalation_and_its_id_travels_in_the_body(self) -> None:
        """Spec 09 §11: 'the escalation id travels in the body ... cannot follow up' otherwise."""
        sink = FakeEscalationSink()
        pipeline, _, _ = await a_pipeline(
            caveats=(RequiresApproval(scopes=frozenset({"invoice:read"})),),
            escalation_sink=sink,
        )
        mandate = a_mandate()
        result = await pipeline.authorize(
            method="GET", path="/invoices/inv_001", headers=bearer(mandate)
        )
        assert isinstance(result, Refused)
        assert result.escalation_id is not None
        assert result.body()["escalation_id"] == str(result.escalation_id)

        assert len(sink.calls) == 1
        call = sink.calls[0]
        assert call["task_id"] == mandate.task_id
        assert call["principal_id"] == mandate.principal_id
        assert call["requested_scopes"] == frozenset({"invoice:read"})
        assert call["requested_amount"] == Decimal(0)

    async def test_the_escalation_names_the_mandate_and_the_delegation_path(self) -> None:
        """APICTA-03: what an approval needs to mint a token the PEP will accept.

        The mandate, so the elevated token spends from the task's own pool rather than a
        fresh mandate no pool serves; the path, because the role assignment that lets this
        agent pay at all is keyed on it (ADR-057) — a bare root token gets the default role.
        """
        sink = FakeEscalationSink()
        pipeline, _, _ = await a_pipeline(
            caveats=(RequiresApproval(scopes=frozenset({"invoice:read"})),),
            escalation_sink=sink,
        )
        mandate = a_mandate()
        parent = verify(mint_root(mandate, ROOT.private_key), KEY_SET, now=NOW)
        child = attenuate(
            parent,
            [ScopeSubset(scopes=frozenset({"invoice:read", "payment:initiate"}))],
            agent_id="agt-treasury",
            role="payer",
        )
        grandchild = attenuate(
            verify(child, KEY_SET, now=NOW),
            [ScopeSubset(scopes=frozenset({"invoice:read"}))],
            agent_id="agt-bulk-buyer",
            role="payer",
        )
        result = await pipeline.authorize(
            method="GET",
            path="/invoices/inv_001",
            headers=[("authorization", f"Bearer {grandchild}")],
        )
        assert isinstance(result, Refused)
        assert result.reason_code is ReasonCode.APPROVAL_REQUIRED
        (call,) = sink.calls
        assert call["mandate_id"] == mandate.mandate_id
        assert call["agent_path"] == ("agt-treasury", "agt-bulk-buyer")

    async def test_a_sink_that_fails_denies_closed_rather_than_hiding_the_escalation(self) -> None:
        sink = FakeEscalationSink(fail=True)
        pipeline, sink_records, _ = await a_pipeline(
            caveats=(RequiresApproval(scopes=frozenset({"invoice:read"})),),
            escalation_sink=sink,
        )
        emitter = pipeline._emitter
        await emitter.start()
        result = await pipeline.authorize(
            method="GET", path="/invoices/inv_001", headers=bearer(a_mandate())
        )
        assert isinstance(result, Refused)
        assert result.reason_code is ReasonCode.CONTROL_PLANE_UNAVAILABLE_FAIL_CLOSED
        assert result.status == 503
        assert result.escalation_id is None

        await emitter.flush()
        assert len(sink_records.records) == 1
        assert sink_records.records[0].outcome is Outcome.DENY  # type: ignore[attr-defined]

    async def test_drift_escalation_also_opens_a_queue_entry(self) -> None:
        """The sink is generic across every `ESCALATE` reason, not just `RequiresApproval`."""
        sink = FakeEscalationSink()
        pipeline, _, _ = await a_pipeline(drift=FakeDrift(Decimal("0.9")), escalation_sink=sink)
        result = await pipeline.authorize(
            method="GET", path="/invoices/inv_001", headers=intent_headers()
        )
        assert isinstance(result, Refused)
        assert result.reason_code is ReasonCode.DRIFT_ESCALATION
        assert result.escalation_id is not None
        assert len(sink.calls) == 1


class TestRecording:
    async def test_an_allow_is_recorded(self) -> None:
        pipeline, sink, _ = await a_pipeline()
        emitter = pipeline._emitter
        await emitter.start()
        await pipeline.authorize(
            method="GET", path="/invoices/inv_001", headers=bearer(a_mandate())
        )
        await emitter.flush()
        assert len(sink.records) == 1

    async def test_a_denial_is_recorded_too(self) -> None:
        """An unaudited denial is how *we never saw that request* happens."""
        pipeline, sink, _ = await a_pipeline()
        emitter = pipeline._emitter
        await emitter.start()
        narrow = a_mandate(scopes=frozenset({"vendor:read"}))
        await pipeline.authorize(method="GET", path="/invoices/inv_001", headers=bearer(narrow))
        await emitter.flush()
        assert len(sink.records) == 1

    async def test_the_record_carries_the_digest_not_the_arguments(self) -> None:
        pipeline, sink, _ = await a_pipeline()
        emitter = pipeline._emitter
        await emitter.start()
        await pipeline.authorize(
            method="POST",
            path="/payments",
            headers=bearer(a_mandate()),
            body=b'{"amount": "250.0000", "recipient": {"account_id": "acct_secret"}}',
        )
        await emitter.flush()
        record = sink.records[0]
        assert len(record.arg_digest) == 64  # type: ignore[attr-defined]
        assert "acct_secret" not in record.model_dump_json()  # type: ignore[attr-defined]

    async def test_a_refusal_before_verification_is_not_recorded(self) -> None:
        """No token means no principal, no task, no depth — nothing to write a record about.

        Stated because it is a real gap rather than an oversight: a flood of unauthenticated
        requests is a load-balancer problem, and inventing a record with empty identity
        fields would put unattributable rows in a chain of custody.
        """
        pipeline, sink, _ = await a_pipeline()
        emitter = pipeline._emitter
        await emitter.start()
        await pipeline.authorize(method="GET", path="/invoices/inv_001")
        await emitter.flush()
        assert sink.records == []


class TestDriftIsRecorded:
    """A score that decides something and is then thrown away is not evidence.

    `decide()` has populated `Decision.drift_score` since T-032, and `DecisionRecord` has
    carried the field since T-019 — but the pipeline never read one into the other, so it
    was `None` on every record, including on a `DRIFT_ESCALATION` denial where the score is
    the entire justification. `log_only` mode was worse than useless: two embedding
    round-trips per request producing nothing observable, which is exactly what spec 06 §3
    says that mode is *for*.
    """

    async def test_the_score_reaches_the_record_on_an_allow(self) -> None:
        pipeline, sink, _ = await a_pipeline(drift=FakeDrift(Decimal("0.25")))
        emitter = pipeline._emitter
        await emitter.start()
        await pipeline.authorize(method="GET", path="/invoices/inv_001", headers=intent_headers())
        await emitter.flush()
        assert sink.records[0].drift_score == Decimal("0.25")  # type: ignore[attr-defined]

    async def test_the_score_reaches_the_record_on_an_escalation(self) -> None:
        """The case that matters: a denial's own justification must be auditable."""
        pipeline, sink, _ = await a_pipeline(drift=FakeDrift(Decimal("0.9")))
        emitter = pipeline._emitter
        await emitter.start()
        result = await pipeline.authorize(
            method="GET", path="/invoices/inv_001", headers=intent_headers()
        )
        await emitter.flush()
        assert isinstance(result, Refused)
        assert result.reason_code is ReasonCode.DRIFT_ESCALATION
        assert sink.records[0].drift_score == Decimal("0.9")  # type: ignore[attr-defined]

    async def test_an_unscored_request_records_no_score(self) -> None:
        # Absent must stay distinguishable from 0.0 — a request nobody assessed is not a
        # request assessed as perfectly aligned.
        pipeline, sink, _ = await a_pipeline()
        emitter = pipeline._emitter
        await emitter.start()
        await pipeline.authorize(
            method="GET", path="/invoices/inv_001", headers=bearer(a_mandate())
        )
        await emitter.flush()
        assert sink.records[0].drift_score is None  # type: ignore[attr-defined]

    async def test_features_reach_the_record(self) -> None:
        pipeline, sink, _ = await a_pipeline(features=FeatureExtractor(None))
        emitter = pipeline._emitter
        await emitter.start()
        await pipeline.authorize(method="GET", path="/invoices/inv_001", headers=intent_headers())
        await emitter.flush()
        # f5 needs no model, so it is present even with embeddings disabled.
        assert sink.records[0].drift_features == {  # type: ignore[attr-defined]
            "f5": Decimal("1.0000")
        }

    async def test_absent_features_are_omitted_rather_than_recorded_as_null(self) -> None:
        pipeline, sink, _ = await a_pipeline(features=FeatureExtractor(None))
        emitter = pipeline._emitter
        await emitter.start()
        # No intent headers, so there is no task text and nothing is computable.
        await pipeline.authorize(
            method="GET", path="/invoices/inv_001", headers=bearer(a_mandate())
        )
        await emitter.flush()
        assert sink.records[0].drift_features is None  # type: ignore[attr-defined]

    async def test_f5_records_a_mismatch_when_the_argument_is_not_in_the_task(self) -> None:
        """Found by getting a fixture wrong, and worth keeping.

        The task authorises `inv_001`; the request fetches `inv_999`. f5 scores 0.0 — the
        symbolic feature noticing an argument the task never mentioned. This is the shape
        of the amount attack spec 06 §5.1 measured embeddings failing to see, and it is now
        visible in the audit record rather than only inside the extractor.
        """
        pipeline, sink, _ = await a_pipeline(features=FeatureExtractor(None))
        emitter = pipeline._emitter
        await emitter.start()
        await pipeline.authorize(method="GET", path="/invoices/inv_999", headers=intent_headers())
        await emitter.flush()
        assert sink.records[0].drift_features == {  # type: ignore[attr-defined]
            "f5": Decimal("0.0000")
        }

    async def test_a_broken_extractor_does_not_break_the_request(self) -> None:
        """Spec 06 §5.3: features are observational, so they must never deny.

        `FeatureExtractor.extract` already swallows its own failures, so this exercises
        the pipeline's second line of defence — the one that matters if a future extractor
        forgets. No feature is worth failing a request policy and budget both allowed.
        """

        class BrokenExtractor(FeatureExtractor):
            def extract(self, context: RequestContext) -> object:  # type: ignore[override]
                raise RuntimeError("extractor exploded")

        pipeline, sink, _ = await a_pipeline(features=BrokenExtractor(None))
        emitter = pipeline._emitter
        await emitter.start()
        result = await pipeline.authorize(
            method="GET", path="/invoices/inv_001", headers=intent_headers()
        )
        await emitter.flush()
        assert isinstance(result, Authorized)
        assert sink.records[0].drift_features is None  # type: ignore[attr-defined]

    async def test_the_digest_is_still_the_only_argument_trace(self) -> None:
        """NFR-5: features must not smuggle argument values into the record."""
        pipeline, sink, _ = await a_pipeline(features=FeatureExtractor(None))
        emitter = pipeline._emitter
        await emitter.start()
        await pipeline.authorize(
            method="POST",
            path="/payments",
            headers=intent_headers(),
            body=b'{"amount": "250.0000", "recipient": {"account_id": "acct_secret"}}',
        )
        await emitter.flush()
        assert "acct_secret" not in sink.records[0].model_dump_json()  # type: ignore[attr-defined]


class TestEmitPrecedesForward:
    """ADR-026's policy is only real if the record is written before the side effect."""

    async def test_a_full_buffer_refuses_the_request(self) -> None:
        sink = CollectingSink()
        emitter = DecisionEmitter(
            sink, EmitterSettings(capacity=1, back_pressure=BackPressure.DENY)
        )
        pipeline, _, _ = await a_pipeline(emitter=emitter)

        first = await pipeline.authorize(
            method="GET", path="/invoices/inv_001", headers=bearer(a_mandate())
        )
        second = await pipeline.authorize(
            method="GET", path="/invoices/inv_002", headers=bearer(a_mandate())
        )

        assert isinstance(first, Authorized)
        assert isinstance(second, Refused)
        assert second.reason_code is ReasonCode.CONTROL_PLANE_UNAVAILABLE_FAIL_CLOSED
        assert second.status == 503

    async def test_a_refused_request_gives_its_reservation_back(self) -> None:
        """Otherwise a full audit buffer would leak budget on every refusal."""
        sink = CollectingSink()
        emitter = DecisionEmitter(
            sink, EmitterSettings(capacity=1, back_pressure=BackPressure.DENY)
        )
        pipeline, _, pool = await a_pipeline(emitter=emitter)

        await pipeline.authorize(
            method="GET", path="/invoices/inv_001", headers=bearer(a_mandate())
        )
        before = pool.remaining(BudgetDimension.SPEND_BDT)
        result = await pipeline.authorize(
            method="POST",
            path="/payments",
            headers=bearer(a_mandate()),
            body=b'{"amount": "250.0000", "recipient": {"account_id": "acct_1"}}',
        )

        assert isinstance(result, Refused)
        assert pool.remaining(BudgetDimension.SPEND_BDT) == before, "budget was not returned"


class TestStatusMapping:
    """Spec 09 §11."""

    @pytest.mark.parametrize(
        ("reason", "status"),
        [
            (ReasonCode.MALFORMED_REQUEST, 401),
            (ReasonCode.TOKEN_EXPIRED, 401),
            (ReasonCode.TOKEN_REVOKED, 401),
            (ReasonCode.SCOPE_NOT_GRANTED, 403),
            (ReasonCode.POLICY_DENIED, 403),
            (ReasonCode.APPROVAL_REQUIRED, 403),
            (ReasonCode.BUDGET_EXHAUSTED_MANDATE, 429),
            (ReasonCode.LEASE_UNAVAILABLE, 429),
            (ReasonCode.CONTROL_PLANE_UNAVAILABLE_FAIL_CLOSED, 503),
            (ReasonCode.POLICY_BUNDLE_STALE, 503),
            (ReasonCode.VERIFICATION_LIMIT_EXCEEDED, 503),
            (ReasonCode.UPSTREAM_ERROR, 502),
        ],
    )
    def test_the_documented_mapping(self, reason: ReasonCode, status: int) -> None:
        assert status_for(reason) == status

    def test_every_reason_code_except_ok_has_a_status(self) -> None:
        """A code with no status would ship as a silent 500."""
        missing = [
            code.value
            for code in ReasonCode
            if code is not ReasonCode.OK and code not in _mapping()
        ]
        assert not missing, f"no HTTP status defined for {missing}"

    def test_an_unmapped_code_raises_rather_than_defaulting(self) -> None:
        with pytest.raises(KeyError):
            status_for(ReasonCode.OK)


def _mapping() -> dict[ReasonCode, int]:
    from agentiam_pep.pipeline import _STATUS

    return _STATUS


class TestIntent:
    async def test_an_asserted_intent_that_matches_is_allowed(self) -> None:
        pipeline, _, _ = await a_pipeline()
        mandate = a_mandate()
        result = await pipeline.authorize(
            method="GET",
            path="/invoices/inv_001",
            headers=[*bearer(mandate), ("x-agentiam-intent", mandate.intent_hash)],
        )
        assert isinstance(result, Authorized)

    async def test_an_asserted_intent_that_does_not_match_is_denied(self) -> None:
        pipeline, _, _ = await a_pipeline()
        result = await pipeline.authorize(
            method="GET",
            path="/invoices/inv_001",
            headers=[*bearer(a_mandate()), ("x-agentiam-intent", "f" * 64)],
        )
        assert isinstance(result, Refused)
        assert result.reason_code is ReasonCode.INTENT_MISMATCH

    async def test_no_asserted_intent_falls_back_to_the_token(self) -> None:
        """Documented, not accidental: binding intent per request is T-032."""
        pipeline, _, _ = await a_pipeline()
        result = await pipeline.authorize(
            method="GET", path="/invoices/inv_001", headers=bearer(a_mandate())
        )
        assert isinstance(result, Authorized)


class TestCaveats:
    async def test_a_caveat_the_pipeline_is_told_about_is_enforced(self) -> None:
        """`decide()` takes caveats as an input, since a token exposes only its grant."""
        pipeline, _, _ = await a_pipeline()
        object.__setattr__(
            pipeline,
            "_caveats_for",
            lambda _token: (ScopeSubset(scopes=frozenset({"vendor:read"})),),
        )
        result = await pipeline.authorize(
            method="GET", path="/invoices/inv_001", headers=bearer(a_mandate())
        )
        assert isinstance(result, Refused)
        assert result.reason_code is ReasonCode.SCOPE_ATTENUATED_AWAY


class TestThroughTheGateway:
    """The pipeline behind the T-018 proxy, without a container.

    The e2e slice covers this against real Postgres; these are the same paths at unit speed,
    and they cover the gateway's enforcing branch — which would otherwise be exercised only by
    a test the default `make test` does not run.
    """

    @staticmethod
    async def _app(pipeline: Pipeline) -> httpx.AsyncClient:
        from starlette.applications import Starlette
        from starlette.responses import JSONResponse as StarletteJSON
        from starlette.routing import Route

        async def upstream(request: object) -> StarletteJSON:
            return StarletteJSON({"ok": True})

        tools = httpx.AsyncClient(
            transport=httpx.ASGITransport(
                app=Starlette(routes=[Route("/{path:path}", upstream, methods=["GET", "POST"])])
            ),
            base_url="http://tools",
        )
        app = create_app(
            settings=PepSettings(upstream_base_url="http://tools"),
            upstream_client=tools,
            pipeline=pipeline,
        )
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://pep")

    async def test_an_authorized_request_reaches_the_upstream(self) -> None:
        pipeline, _, _ = await a_pipeline()
        async with await self._app(pipeline) as client:
            response = await client.get(
                "/proxy/invoices/inv_001", headers=dict(bearer(a_mandate()))
            )
        assert response.status_code == 200
        assert response.json() == {"ok": True}

    async def test_a_refusal_never_reaches_the_upstream(self) -> None:
        pipeline, _, _ = await a_pipeline()
        async with await self._app(pipeline) as client:
            response = await client.get("/proxy/invoices/inv_001")
        assert response.status_code == 401
        assert response.json()["reason_code"] == ReasonCode.MALFORMED_REQUEST.value

    async def test_readyz_reports_enforcing_when_wired(self) -> None:
        pipeline, _, _ = await a_pipeline()
        async with await self._app(pipeline) as client:
            assert (await client.get("/readyz")).json()["enforcing"] is True

    async def test_a_query_string_survives_the_hop(self) -> None:
        """`request.url.query` is a `str`; treating it as bytes broke only when enforcing."""
        pipeline, _, _ = await a_pipeline()
        async with await self._app(pipeline) as client:
            response = await client.get(
                "/proxy/invoices/inv_001?a=1", headers=dict(bearer(a_mandate()))
            )
        assert response.status_code == 200

    async def test_a_json_body_is_read_for_extraction_and_still_forwarded(self) -> None:
        pipeline, _, _ = await a_pipeline()
        async with await self._app(pipeline) as client:
            response = await client.post(
                "/proxy/payments",
                headers=dict(bearer(a_mandate())),
                json={"amount": "10.0000", "recipient": {"account_id": "acct_1"}},
            )
        assert response.status_code == 200


class TestTheVoucherGoesWithTheSpend:
    """Spec 14 §4: a call that reserved spend carries its lease's voucher to the upstream."""

    _PAYMENT: ClassVar[dict[str, object]] = {
        "amount": "10.0000",
        "recipient": {"account_id": "acct_1"},
    }

    @staticmethod
    async def _app(pipeline: Pipeline, seen: list[dict[str, str]]) -> httpx.AsyncClient:
        from starlette.applications import Starlette
        from starlette.requests import Request
        from starlette.responses import JSONResponse as StarletteJSON
        from starlette.routing import Route

        async def upstream(request: Request) -> StarletteJSON:
            seen.append(dict(request.headers))
            return StarletteJSON({"ok": True})

        tools = httpx.AsyncClient(
            transport=httpx.ASGITransport(
                app=Starlette(routes=[Route("/{path:path}", upstream, methods=["GET", "POST"])])
            ),
            base_url="http://tools",
        )
        app = create_app(
            settings=PepSettings(upstream_base_url="http://tools"),
            upstream_client=tools,
            pipeline=pipeline,
        )
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://pep")

    async def test_a_payment_carries_the_voucher_of_the_lease_that_funded_it(self) -> None:
        pipeline, _, pool = await a_pipeline(vouchers=True)
        seen: list[dict[str, str]] = []
        async with await self._app(pipeline, seen) as client:
            response = await client.post(
                "/proxy/payments", headers=dict(bearer(a_mandate())), json=self._PAYMENT
            )
        assert response.status_code == 200
        voucher = seen[0][VOUCHER_HEADER]
        # The fake ledger's voucher spells its lease id twice; the pool must hold that lease.
        assert pool.voucher_for(uuid.UUID(hex=voucher[:32])) == voucher

    async def test_a_read_carries_none(self) -> None:
        pipeline, _, _ = await a_pipeline(vouchers=True)
        seen: list[dict[str, str]] = []
        async with await self._app(pipeline, seen) as client:
            await client.get("/proxy/invoices/inv_001", headers=dict(bearer(a_mandate())))
        assert VOUCHER_HEADER not in seen[0]

    async def test_a_budget_that_is_not_witnessed_sends_none(self) -> None:
        pipeline, _, _ = await a_pipeline()
        seen: list[dict[str, str]] = []
        async with await self._app(pipeline, seen) as client:
            await client.post(
                "/proxy/payments", headers=dict(bearer(a_mandate())), json=self._PAYMENT
            )
        assert VOUCHER_HEADER not in seen[0]

    async def test_an_agents_own_voucher_never_reaches_the_upstream(self) -> None:
        pipeline, _, _ = await a_pipeline(vouchers=True)
        seen: list[dict[str, str]] = []
        forged = "f" * 64
        headers = {**dict(bearer(a_mandate())), VOUCHER_HEADER: forged}
        async with await self._app(pipeline, seen) as client:
            await client.get("/proxy/invoices/inv_001", headers=headers)
            await client.post("/proxy/payments", headers=headers, json=self._PAYMENT)
        assert VOUCHER_HEADER not in seen[0]
        assert seen[1][VOUCHER_HEADER] != forged

    async def test_the_pipeline_finds_none_for_a_call_that_reserved_nothing(self) -> None:
        pipeline, _, _ = await a_pipeline(vouchers=True)
        result = await pipeline.authorize(
            method="GET", path="/invoices/inv_001", headers=bearer(a_mandate())
        )
        assert isinstance(result, Authorized)
        assert pipeline.voucher_for(result) is None


class TestCheckThenReserveRace:
    """Step 7 asks; the PEP then holds. A concurrent request can empty the lease between.

    `decide()` calls `budget.check()`, which reserves nothing (spec 05's shape and T-021's).
    The reservation happens after the whole pipeline allows, so two requests can both pass
    step 7 and only one get the budget. That fails closed — the loser is refused — and this
    is the only test that reaches the handler, because provoking it with real concurrency
    would be timing-dependent.
    """

    async def test_the_loser_is_refused_and_recorded(self) -> None:
        pipeline, sink, pool = await a_pipeline()
        emitter = pipeline._emitter
        await emitter.start()

        def reserve_fails(*_args: object, **_kw: object) -> None:
            raise ReservationInsufficientError("another request took the last of the lease")

        object.__setattr__(pool, "reserve", reserve_fails)

        result = await pipeline.authorize(
            method="POST",
            path="/payments",
            headers=bearer(a_mandate()),
            body=b'{"amount": "10.0000", "recipient": {"account_id": "acct_1"}}',
        )
        await emitter.flush()

        assert isinstance(result, Refused)
        assert result.reason_code is ReasonCode.LEASE_UNAVAILABLE
        assert result.status == 429
        assert len(sink.records) == 1, "a refusal at this point must still be audited"

    async def test_a_full_buffer_during_that_refusal_does_not_mask_it(self) -> None:
        """Both things wrong at once: the lease lost the race *and* the audit buffer is full.

        The refusal must survive. Turning it into the buffer's own denial would report a
        control-plane problem for a request that was refused on budget.
        """
        sink = CollectingSink()
        emitter = DecisionEmitter(
            sink, EmitterSettings(capacity=1, back_pressure=BackPressure.DENY)
        )
        pipeline, _, pool = await a_pipeline(emitter=emitter)

        emitter.emit(a_record_placeholder(pipeline))  # fill the single slot

        def reserve_fails(*_args: object, **_kw: object) -> None:
            raise ReservationInsufficientError("lease empty")

        object.__setattr__(pool, "reserve", reserve_fails)

        result = await pipeline.authorize(
            method="POST",
            path="/payments",
            headers=bearer(a_mandate()),
            body=b'{"amount": "10.0000", "recipient": {"account_id": "acct_1"}}',
        )

        assert isinstance(result, Refused)
        assert result.reason_code is ReasonCode.LEASE_UNAVAILABLE


class TestRequestSpanDelegation:
    """`Pipeline.request_span`/`child_span` (T-049) delegate to the emitter.

    Pins the delegation itself, separately from `test_pep_emitter.py`'s coverage of the
    underlying on/off behaviour.
    """

    async def test_both_are_open_by_default(self) -> None:
        pipeline, _, _ = await a_pipeline()
        with pipeline.request_span() as span:
            assert span is not None
        with pipeline.child_span("agentiam.upstream_call") as span:
            assert span is not None

    async def test_both_respect_tracing_off(self) -> None:
        sink = CollectingSink()
        emitter = DecisionEmitter(sink, EmitterSettings(capacity=64, tracing=False))
        pipeline, _, _ = await a_pipeline(emitter=emitter)
        with pipeline.request_span() as span:
            assert span is None
        with pipeline.child_span("agentiam.upstream_call") as span:
            assert span is None


class RecordingSpan:
    """A fake `Span` that just remembers what was set on it — no OTEL SDK involved.

    Standing in for a real span lets `TestTracingLinksTheUpstreamCall` assert on
    `app.py`'s wiring (which attributes land on which span, and when) without mutating the
    process-global `TracerProvider` — installing a real one would leak into every other
    test in the session, including `test_pep_emitter.py`'s benchmark of the documented
    "no SDK attached" case.
    """

    def __init__(self, name: str) -> None:
        """Start with no attributes recorded."""
        self.name = name
        self.attributes: dict[str, object] = {}

    def set_attribute(self, key: str, value: object) -> None:
        self.attributes[key] = value


class TestTracingLinksTheUpstreamCall:
    """T-049's actual point: a decision span and its upstream call, linked.

    Verified by monkeypatching `request_span`/`child_span` to hand back `RecordingSpan`s
    and checking what `app.py` put on each — the real OTEL context-nesting behaviour is
    the SDK's own job, already exercised by `opentelemetry`'s own test suite, not this
    project's to re-prove.
    """

    @staticmethod
    def _wire_fake_spans(pipeline: Pipeline) -> tuple[list[RecordingSpan], list[RecordingSpan]]:
        request_spans: list[RecordingSpan] = []
        upstream_spans: list[RecordingSpan] = []

        @contextlib.contextmanager
        def fake_request_span() -> Iterator[RecordingSpan]:
            span = RecordingSpan("agentiam.decision")
            request_spans.append(span)
            yield span

        @contextlib.contextmanager
        def fake_child_span(name: str) -> Iterator[RecordingSpan]:
            span = RecordingSpan(name)
            upstream_spans.append(span)
            yield span

        pipeline.request_span = fake_request_span  # type: ignore[assignment]
        pipeline.child_span = fake_child_span  # type: ignore[assignment]
        return request_spans, upstream_spans

    async def test_an_authorized_request_tags_both_spans(self) -> None:
        pipeline, _, _ = await a_pipeline()
        request_spans, upstream_spans = self._wire_fake_spans(pipeline)

        async with await TestThroughTheGateway._app(pipeline) as client:
            response = await client.get(
                "/proxy/invoices/inv_001", headers=dict(bearer(a_mandate()))
            )
        assert response.status_code == 200

        assert len(request_spans) == 1
        assert request_spans[0].attributes["agentiam.outcome"] == "allow"
        assert request_spans[0].attributes["agentiam.scope"] == "invoice:read"

        assert len(upstream_spans) == 1
        assert upstream_spans[0].name == "agentiam.upstream_call"
        assert upstream_spans[0].attributes["http.request.method"] == "GET"
        assert upstream_spans[0].attributes["http.response.status_code"] == 200

    async def test_a_refusal_tags_the_decision_span_and_opens_no_upstream_span(self) -> None:
        """A refusal never opens the upstream child span either.

        `TestThroughTheGateway` already pins that a refusal never reaches `client.send`;
        an upstream span with no upstream call behind it would be a trace lying about
        what happened.
        """
        pipeline, _, _ = await a_pipeline()
        request_spans, upstream_spans = self._wire_fake_spans(pipeline)

        async with await TestThroughTheGateway._app(pipeline) as client:
            response = await client.get("/proxy/invoices/inv_001")
        assert response.status_code == 401

        assert len(request_spans) == 1
        assert request_spans[0].attributes["agentiam.outcome"] == "refuse"
        assert (
            request_spans[0].attributes["agentiam.reason_code"]
            == ReasonCode.MALFORMED_REQUEST.value
        )
        assert upstream_spans == []


def a_record_placeholder(pipeline: Pipeline) -> DecisionRecord:
    """One throwaway record, to occupy a single-slot buffer."""
    return DecisionRecord(
        decision_id=uuid.uuid4(),
        trace_id="t",
        timestamp=NOW,
        pep_id="pep-1",
        token_chain_ids=[],
        principal_id="kc:alice",
        task_id=uuid.uuid4(),
        agent_id="agt-1",
        depth=0,
        scope="invoice:read",
        tool_id="invoice_api",
        arg_digest="a" * 64,
        outcome=Outcome.ALLOW,
        reason_code=ReasonCode.OK,
        policy_version="bundle-1",
        budget_before=Budget(),
        budget_after=Budget(),
        latency_us=1,
    )


class TestFailingCaveatReachesTheRecord:
    """Spec 09 §4: `failing_caveat` is populated whenever the cause is a caveat.

    It was `None` on every record this project has ever written, and two separate things had
    to be true for that. `decide()` had no caveat list to attribute against, because there
    was no Datalog→caveat parser (`STATUS.md` gap 2) — and *even when handed one*, nothing
    carried the `CaveatRef` it returns onto the `DecisionRecord`. Supplying the list is what
    uncovered the second half; the field was unreachable behind the first, so a test could
    not have found it earlier without also inventing the parser.
    """

    @staticmethod
    async def _records_for(**over: object) -> list[DecisionRecord]:
        pipeline, sink, _ = await a_pipeline(**over)  # type: ignore[arg-type]
        emitter = pipeline._emitter
        await emitter.start()
        await pipeline.authorize(
            method="GET", path="/invoices/inv_001", headers=bearer(a_mandate())
        )
        await emitter.flush()
        return [r for r in sink.records if isinstance(r, DecisionRecord)]

    async def test_a_caveat_denial_names_the_caveat_on_the_record(self) -> None:
        (record,) = await self._records_for(
            caveats=(ScopeSubset(scopes=frozenset({"vendor:read"})),)
        )
        assert record.reason_code is ReasonCode.SCOPE_ATTENUATED_AWAY
        assert record.failing_caveat is not None
        assert record.failing_caveat.kind is CaveatKind.SCOPE_SUBSET

    async def test_the_ref_points_at_the_caveat_that_denied_not_the_first_one(self) -> None:
        """`block_index` is the caveat's position in the chain as supplied (spec 09 §4).

        An index that always read 0 would look populated while naming the wrong restriction,
        which is worse for whoever has to act on it than an honest `None`.
        """
        (record,) = await self._records_for(
            caveats=(
                ScopeSubset(scopes=frozenset({"invoice:read", "vendor:read"})),
                ToolDeny(tools=frozenset({"invoice_api"})),
            )
        )
        assert record.failing_caveat is not None
        assert record.failing_caveat.kind is CaveatKind.TOOL_DENY
        assert record.failing_caveat.block_index == 1

    async def test_a_denial_that_is_not_a_caveat_leaves_the_ref_none(self) -> None:
        """Spec 09 §4's other half: `None` where a caveat is not the cause.

        A policy refusal names a policy statement in `reason_detail`. Attaching a caveat ref
        to it would claim the token restricted something the token never mentioned.
        """
        (record,) = await self._records_for(
            policy_source='permit(principal, action == Action::"vendor:read", resource);\n'
        )
        assert record.reason_code is ReasonCode.POLICY_DENIED
        assert record.failing_caveat is None

    async def test_an_allow_names_no_caveat(self) -> None:
        """Nothing failed, so nothing is pointed at."""
        (record,) = await self._records_for(
            caveats=(ScopeSubset(scopes=frozenset({"invoice:read"})),)
        )
        assert record.outcome is Outcome.ALLOW
        assert record.failing_caveat is None


class TestThePrincipalIsResolvedOncePerRequest:
    """`principal_for` reads the token's block source in a deployed PEP, so repetition costs.

    It was called three times per request — once to bind the policy, once for an escalation,
    once for the record — which was free when it only built a dataclass. Since ADR-057 it
    parses `Biscuit.block_source()`, measured at ~150-230 µs on a depth-3 chain, and three
    calls is three parses of a token that has not changed.

    Asserted by counting rather than by reading the code, because the regression is a single
    `self._principal_for(token)` appearing somewhere new.
    """

    @staticmethod
    def _counting(pipeline: Pipeline) -> list[int]:
        calls = [0]
        inner = pipeline._principal_for

        def counted(token: VerifiedToken) -> AgentPrincipal:
            calls[0] += 1
            return inner(token)

        object.__setattr__(pipeline, "_principal_for", counted)
        return calls

    async def test_an_allow_resolves_it_once(self) -> None:
        pipeline, _, _ = await a_pipeline()
        calls = self._counting(pipeline)
        result = await pipeline.authorize(
            method="GET", path="/invoices/inv_001", headers=bearer(a_mandate())
        )
        assert isinstance(result, Authorized)
        assert calls[0] == 1

    async def test_a_denial_resolves_it_once(self) -> None:
        pipeline, _, _ = await a_pipeline(caveats=(ScopeSubset(scopes=frozenset({"vendor:read"})),))
        calls = self._counting(pipeline)
        result = await pipeline.authorize(
            method="GET", path="/invoices/inv_001", headers=bearer(a_mandate())
        )
        assert isinstance(result, Refused)
        assert calls[0] == 1

    async def test_an_escalation_resolves_it_once(self) -> None:
        """The escalation branch needs `agent_id` too, and used to ask for it separately."""
        sink = FakeEscalationSink()
        pipeline, _, _ = await a_pipeline(
            caveats=(RequiresApproval(scopes=frozenset({"invoice:read"})),),
            escalation_sink=sink,
        )
        calls = self._counting(pipeline)
        result = await pipeline.authorize(
            method="GET", path="/invoices/inv_001", headers=bearer(a_mandate())
        )
        assert isinstance(result, Refused)
        assert result.reason_code is ReasonCode.APPROVAL_REQUIRED
        assert calls[0] == 1

    async def test_a_refusal_before_the_decision_resolves_it_at_most_once(self) -> None:
        """`_record_and_refuse` runs before a principal exists, so it resolves its own.

        Still once — the point is that no path resolves it twice.
        """
        pipeline, _, _ = await a_pipeline(granted=Decimal(1))
        calls = self._counting(pipeline)
        await pipeline.authorize(
            method="POST",
            path="/payments",
            headers=bearer(a_mandate()),
            body=b'{"amount": "999999.0000", "recipient": {"account_id": "acct_1"}}',
        )
        assert calls[0] <= 1


PAY_250 = b'{"amount": "250.0000", "recipient": {"account_id": "acct_1"}}'
OTHER_MANDATE = uuid.UUID("0be00000-0000-4000-8000-00000000b002")


class TestMandateRouting:
    """APICTA-02: a request spends from the pool of the mandate its token was minted under.

    Before this the pipeline held one pool and never compared the token's `mandate_id` with
    it, so a token minted under any mandate spent from whichever pool the PEP was started
    with — the ceiling a human set on one task enforced against another task's money.
    """

    async def test_a_token_for_a_mandate_this_pep_does_not_serve_is_refused(self) -> None:
        pipeline, _, pool = await a_pipeline()
        before = pool.remaining(BudgetDimension.SPEND_BDT)
        result = await pipeline.authorize(
            method="POST",
            path="/payments",
            headers=bearer(a_mandate(mandate_id=OTHER_MANDATE)),
            body=PAY_250,
        )
        assert isinstance(result, Refused)
        assert result.reason_code is ReasonCode.MANDATE_UNKNOWN
        assert result.status == 403
        assert str(OTHER_MANDATE) in result.detail
        assert pool.remaining(BudgetDimension.SPEND_BDT) == before, "the wrong pool was spent"

    async def test_the_refusal_is_recorded_against_the_token(self) -> None:
        pipeline, sink, _ = await a_pipeline()
        emitter = pipeline._emitter
        await emitter.start()
        result = await pipeline.authorize(
            method="POST",
            path="/payments",
            headers=bearer(a_mandate(mandate_id=OTHER_MANDATE)),
            body=PAY_250,
        )
        await emitter.flush()
        assert isinstance(result, Refused)
        assert result.decision_id is not None
        (record,) = sink.records
        assert record.reason_code is ReasonCode.MANDATE_UNKNOWN  # type: ignore[attr-defined]
        assert record.decision_id == result.decision_id  # type: ignore[attr-defined]

    async def test_a_read_is_refused_too_fail_closed(self) -> None:
        """A mandate with no pool on this PEP is refused whatever the request costs."""
        pipeline, _, _ = await a_pipeline()
        result = await pipeline.authorize(
            method="GET",
            path="/invoices/inv_001",
            headers=bearer(a_mandate(mandate_id=OTHER_MANDATE)),
        )
        assert isinstance(result, Refused)
        assert result.reason_code is ReasonCode.MANDATE_UNKNOWN

    async def test_two_mandates_each_spend_from_their_own_pool(self) -> None:
        ledger = FakeLedger(Decimal(1000))
        registry = LeasePoolRegistry(
            ledger, PoolSettings(pep_id="pep-1", lease_size=Decimal(1000)), now=lambda: NOW
        )
        pool_a = await registry.ensure(MANDATE_ID)
        pool_b = await registry.ensure(OTHER_MANDATE)
        assert pool_a is not None and pool_b is not None
        pipeline, _, _ = await a_pipeline(pools=registry)

        a = await pipeline.authorize(
            method="POST", path="/payments", headers=bearer(a_mandate()), body=PAY_250
        )
        b = await pipeline.authorize(
            method="POST",
            path="/payments",
            headers=bearer(a_mandate(mandate_id=OTHER_MANDATE)),
            body=b'{"amount": "40.0000", "recipient": {"account_id": "acct_1"}}',
        )
        assert isinstance(a, Authorized) and isinstance(b, Authorized)
        assert pool_a.remaining(BudgetDimension.SPEND_BDT) == Decimal(750)
        assert pool_b.remaining(BudgetDimension.SPEND_BDT) == Decimal(960)

        pipeline.settle(b, actual=Decimal(10))
        assert pool_b.remaining(BudgetDimension.SPEND_BDT) == Decimal(990)
        assert pool_a.remaining(BudgetDimension.SPEND_BDT) == Decimal(750)

    async def test_a_mandate_not_yet_pooled_is_retryable_then_served(self) -> None:
        """The pool is created off the request path; the first request is told to retry."""
        registry = LeasePoolRegistry(
            FakeLedger(Decimal(1000)),
            PoolSettings(pep_id="pep-1", lease_size=Decimal(1000)),
            now=lambda: NOW,
        )
        pipeline, _, _ = await a_pipeline(pools=registry)
        first = await pipeline.authorize(
            method="POST", path="/payments", headers=bearer(a_mandate()), body=PAY_250
        )
        assert isinstance(first, Refused)
        assert first.reason_code is ReasonCode.LEASE_UNAVAILABLE
        assert first.status == 429

        await registry.drain()
        second = await pipeline.authorize(
            method="POST", path="/payments", headers=bearer(a_mandate()), body=PAY_250
        )
        assert isinstance(second, Authorized)
