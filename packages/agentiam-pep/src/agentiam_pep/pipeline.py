"""The ten steps, wired — T-023, spec 09.

`decide()` is steps 3-7 and is pure. This module is everything around it: pulling a request
apart (T-020), verifying the token (T-007), reserving budget (T-021), recording the decision
(T-022), and turning the outcome into an HTTP response (spec 09 §11).

**The record is emitted before the request is forwarded, not after.** Spec 09 numbers emit as
step 10 and forward as step 8, but the ordering of those two is the PEP's to choose, and
ADR-026 forces this one: a full audit buffer must *deny*, and a policy that denies after the
upstream has already acted is not a policy. Everything the record contains — the verdict, the
failing cause, the reservation, the budget before and after — is known once step 7 finishes.
What is *not* in it is the upstream's answer, and spec 09 §6 says that was never a decision.

The cost is that a record exists for a call the upstream may then fail. That is the correct
direction: the record says *this was authorized*, which remains true.

Step 9 (settle) runs after the response, because only then is the real amount known.
"""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Final, Literal, Protocol

from agentiam_core.attenuation import effective_bound, grant_caveats
from agentiam_core.datalog import chain_identity
from agentiam_core.decision import DriftOracle, decide
from agentiam_core.errors import ReasonCode, TokenError
from agentiam_core.exposure import SPEND_ARGUMENT
from agentiam_core.models import (
    BudgetDimension,
    Outcome,
    RecordedAuthority,
    RecordedFlow,
    RecordedTaint,
    RequestContext,
)
from agentiam_core.taint import Label, Source
from agentiam_core.tokens import verify
from agentiam_pep.drift import AssessingDriftOracle, ScoreNotReady
from agentiam_pep.emitter import AuditBufferFullError, current_trace_id
from agentiam_pep.errors import ReservationInsufficientError
from agentiam_pep.extractor import ExtractionError, extract
from agentiam_pep.pool import LeasePool, LeasePoolRegistry, PoolStatus
from agentiam_pep.taint import Observation

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence
    from contextlib import AbstractContextManager
    from datetime import datetime

    from opentelemetry.trace import Span

    from agentiam_core.bundles import PolicyBundle
    from agentiam_core.models import Caveat, CaveatRef, DecisionRecord
    from agentiam_core.taint import TaintVerdict
    from agentiam_core.tokens import RootKeySet, VerifiedToken
    from agentiam_pep.drift import FeatureExtractor
    from agentiam_pep.emitter import DecisionEmitter
    from agentiam_pep.escalation_sink import EscalationSink
    from agentiam_pep.extractor import Extraction, RouteTable
    from agentiam_pep.lease import Reservation
    from agentiam_pep.policy import AgentPrincipal, BoundCedarEngine
    from agentiam_pep.settlement import SettlementQueue
    from agentiam_pep.taint import TaintTracker

logger = logging.getLogger(__name__)

__all__ = ["Authorized", "Pipeline", "PipelineSettings", "Refused", "status_for"]


class PolicySource(Protocol):
    """What step 5 needs from policy: an engine per principal, and the bundle's label.

    A `CedarEngine` (one bundle for the process — tests and the load harness) or a
    `PolicyCache` (the deployed PEP, whose bundle `PolicySync` replaces while it runs; spec 05
    §5.7.4). Read once per request, so a request decides under one bundle even if a new one
    lands mid-flight.
    """

    @property
    def bundle(self) -> PolicyBundle:
        """The bundle being enforced; its `version` goes on every decision record."""
        ...

    def bound(self, principal: AgentPrincipal) -> BoundCedarEngine:
        """An engine over the current bundle, for one agent."""
        ...


class _DriftMissRecorder:
    """Hands `decide()` the drift oracle and notes whether step 6 needed the model.

    `decide()` is pure, so it cannot wait for an embedding. Wrapping the oracle for a first
    pass tells `authorize()` whether step 6 was reached *and* missed the cache — the one case
    worth awaiting the model for. A request refused at steps 3-5 never reaches step 6, so it
    never costs an embedding: scoring before `decide()` would let any token holder make the PEP
    call the model with requests that are refused anyway.
    """

    def __init__(self, oracle: DriftOracle) -> None:
        """Wrap `oracle`; nothing has missed yet."""
        self._oracle = oracle
        self.missed = False

    def score_for(self, context: RequestContext) -> Decimal | None:
        try:
            return self._oracle.score_for(context)
        except ScoreNotReady:
            self.missed = True
            raise


#: Spec 09 §11. Anything absent from this map is a bug rather than a default, so `status_for`
#: raises rather than guessing — a reason code with no defined status would otherwise ship as
#: a silent 500.
_STATUS: Final[dict[ReasonCode, int]] = {
    ReasonCode.MALFORMED_REQUEST: 401,
    ReasonCode.TOKEN_INVALID_SIGNATURE: 401,
    ReasonCode.TOKEN_EXPIRED: 401,
    ReasonCode.TOKEN_NOT_YET_VALID: 401,
    ReasonCode.TOKEN_TOO_LARGE: 401,
    ReasonCode.TOKEN_REVOKED: 401,
    ReasonCode.ANCESTOR_REVOKED: 401,
    ReasonCode.SCOPE_NOT_GRANTED: 403,
    ReasonCode.SCOPE_ATTENUATED_AWAY: 403,
    ReasonCode.TOOL_DENIED: 403,
    ReasonCode.ARG_PREDICATE_FAILED: 403,
    ReasonCode.INTENT_MISMATCH: 403,
    ReasonCode.DEPTH_EXCEEDED: 403,
    ReasonCode.POLICY_DENIED: 403,
    ReasonCode.APPROVAL_REQUIRED: 403,
    ReasonCode.DRIFT_ESCALATION: 403,
    ReasonCode.TAINTED_ARGUMENT: 403,
    ReasonCode.TAINT_UNKNOWN: 403,
    ReasonCode.PINNED_ARGUMENT_MISMATCH: 403,
    ReasonCode.BUDGET_EXHAUSTED_MANDATE: 429,
    # 403, not 429: no pool means nothing will refill one. A mandate funded later is served
    # once the registry re-asks the ledger (`LeasePoolRegistry.unknown_ttl`).
    ReasonCode.MANDATE_UNKNOWN: 403,
    ReasonCode.BUDGET_EXHAUSTED_CAVEAT: 429,
    ReasonCode.LEASE_UNAVAILABLE: 429,
    ReasonCode.RATE_LIMITED: 429,
    ReasonCode.CONTROL_PLANE_UNAVAILABLE_FAIL_CLOSED: 503,
    ReasonCode.POLICY_BUNDLE_STALE: 503,
    ReasonCode.VERIFICATION_LIMIT_EXCEEDED: 503,
    ReasonCode.LEASE_NOT_ACTIVE: 503,
    ReasonCode.UPSTREAM_ERROR: 502,
}

#: The header carrying the caller's asserted intent hash. Absent means the caller asserted
#: nothing, and the token's own intent is used — so `INTENT_MISMATCH` is reachable only when a
#: caller actually claims an intent. Binding it properly is T-032's job.
INTENT_HEADER: Final = "x-agentiam-intent"

#: Where the bearer token comes from.
AUTH_HEADER: Final = "authorization"


def status_for(reason: ReasonCode) -> int:
    """The HTTP status spec 09 §11 assigns to a reason code.

    Raises:
        KeyError: The code has no defined status. Deliberately not a default: a new code
            shipping as a silent 500 is exactly the kind of thing `PLAN.md` §6.9's closed
            enum exists to prevent.
    """
    return _STATUS[reason]


@dataclass(frozen=True, slots=True)
class PipelineSettings:
    """What the pipeline needs to know about itself."""

    pep_id: str
    policy_version_fallback: str = "none"
    #: How long a pending escalation stays actionable before `state_at()` reports it
    #: `EXPIRED` — spec: "expiry is a state, not a sweeper." 15 minutes by default: long
    #: enough for a human to notice a queue notification, short enough that a stale
    #: request does not sit there looking approvable.
    escalation_ttl_s: float = 900.0


@dataclass(frozen=True, slots=True)
class Refused:
    """A decision that stops the request here."""

    status: int
    reason_code: ReasonCode
    detail: str
    #: `None` for a refusal that never reached the audit chain — spec 09 §11.3. Everything
    #: refused *before* the token verifies is in that class: a `DecisionRecord` needs
    #: `principal_id`, `task_id`, `agent_id`, `depth` and `token_chain_ids`, all read off a
    #: verified token, so there is nothing truthful to record and nothing for an id to
    #: point at. Handing one back anyway gives the client an identifier an operator will
    #: look up and not find, which reads as a *lost* record rather than an absent one.
    decision_id: uuid.UUID | None
    trace_id: str
    #: Set only for `APPROVAL_REQUIRED` / `DRIFT_ESCALATION` with a sink configured — spec
    #: 09 §11: "the escalation id travels in the body, because a client that cannot see it
    #: cannot follow up."
    escalation_id: uuid.UUID | None = None

    def body(self) -> dict[str, str]:
        """The response body spec 09 §11.3 fixes."""
        body = {
            "reason_code": self.reason_code.value,
            "detail": self.detail,
            "trace_id": self.trace_id,
        }
        if self.decision_id is not None:
            body["decision_id"] = str(self.decision_id)
        if self.escalation_id is not None:
            body["escalation_id"] = str(self.escalation_id)
        return body


@dataclass(frozen=True, slots=True)
class Authorized:
    """An allow, carrying what step 9 needs to settle it afterwards."""

    extraction: Extraction
    token: VerifiedToken
    reservation: Reservation | None
    decision_id: uuid.UUID
    trace_id: str
    #: The pool `reservation` was drawn from — the token's mandate's (APICTA-02). Carried so
    #: settlement goes back to the pool the money came from without a second lookup.
    pool: LeasePool | None = field(default=None, repr=False, compare=False)
    #: Set for a read on a declared source route (spec 13 §3): the gateway tees the response
    #: into the taint index under this read's decision id, agent and tool.
    observe: Observation | None = None


#: What the registry's answer means to the agent, when it has no pool to hand back.
_NO_POOL: Final[dict[PoolStatus, tuple[ReasonCode, str]]] = {
    PoolStatus.UNKNOWN: (
        ReasonCode.MANDATE_UNKNOWN,
        "no budget pool exists for mandate {mandate_id}",
    ),
    PoolStatus.PENDING: (
        ReasonCode.LEASE_UNAVAILABLE,
        "this PEP is acquiring its first lease for mandate {mandate_id}; retry",
    ),
    PoolStatus.EXHAUSTED: (
        ReasonCode.BUDGET_EXHAUSTED_MANDATE,
        "the budget for mandate {mandate_id} is spent",
    ),
    PoolStatus.CAPPED: (
        ReasonCode.LEASE_UNAVAILABLE,
        "this PEP has drawn its share of mandate {mandate_id} for now; retry later",
    ),
}


#: A route's declaration as the record spells it (spec 13 §5).
_EXPOSURE: Final[dict[Label, Literal["untrusted", "trusted"]]] = {
    Label.UNTRUSTED: "untrusted",
    Label.TRUSTED: "trusted",
}


def _recorded_taint(
    extraction: Extraction, outcome: Outcome, verdict: TaintVerdict | None
) -> RecordedTaint | None:
    """Spec 13 §5's `DecisionRecord.taint`: the read's exposure and the flows, never a value.

    Exposure is recorded only for an allowed read: a refused read reached no content.
    """
    exposure = (
        _EXPOSURE[extraction.taint]
        if extraction.taint is not None and outcome is Outcome.ALLOW
        else None
    )
    if exposure is None and verdict is None:
        return None
    flows = verdict.flows if verdict is not None else ()
    unknown = verdict.unknown_from if verdict is not None else ()
    return RecordedTaint(
        exposure=exposure,
        flows=[
            RecordedFlow(
                arg=flow.arg,
                from_decision=flow.source.decision_id,
                from_agent=flow.source.agent_id,
                from_tool=flow.source.tool,
            )
            for flow in flows
        ],
        unknown_from=[read.source.decision_id for read in unknown],
    )


class Pipeline:
    """Steps 1 through 10, minus the proxy hop itself."""

    def __init__(
        self,
        *,
        routes: RouteTable,
        key_set: RootKeySet,
        policy: PolicySource,
        principal_for: Callable[[VerifiedToken], AgentPrincipal],
        pool: LeasePool | LeasePoolRegistry,
        emitter: DecisionEmitter,
        revocation: object,
        settings: PipelineSettings,
        now: Callable[[], datetime],
        caveats_for: Callable[[VerifiedToken], Sequence[Caveat]] | None = None,
        drift_oracle: DriftOracle | AssessingDriftOracle | None = None,
        features: FeatureExtractor | None = None,
        escalation_sink: EscalationSink | None = None,
        settlement: SettlementQueue | None = None,
        taint: TaintTracker | None = None,
    ) -> None:
        """Assemble the five oracles and the two adapters the steps need.

        `pool` is a `LeasePoolRegistry`, or a single `LeasePool` served as a fixed registry —
        the single-mandate PEP every caller before APICTA-02 built.
        """
        self._routes = routes
        self._key_set = key_set
        self._policy = policy
        self._principal_for = principal_for
        self._pools = pool if isinstance(pool, LeasePoolRegistry) else LeasePoolRegistry.fixed(pool)
        self._emitter = emitter
        self._revocation = revocation
        self._settings = settings
        self._now = now
        self._caveats_for = caveats_for or (lambda _token: ())
        self._drift_oracle = drift_oracle
        self._features = features
        self._escalation_sink = escalation_sink
        self._settlement = settlement
        self._taint = taint

    @property
    def routes(self) -> RouteTable:
        """The route table step 1 reads — the gateway asks it which requests are MCP."""
        return self._routes

    @property
    def pools(self) -> LeasePoolRegistry:
        """The pools this PEP spends from, one per mandate."""
        return self._pools

    @property
    def taint(self) -> TaintTracker | None:
        """Where the gateway tees a source route's response (spec 13 §3); `None` when off."""
        return self._taint

    def policy_status(self) -> dict[str, object] | None:
        """The policy cache's state for `/readyz`, when the policy is a cache."""
        status = getattr(self._policy, "status", None)
        return status() if callable(status) else None

    def drift_outcomes(self) -> dict[str, int]:
        """How drift assessments that needed the model ended, for `/metrics`.

        Empty when the oracle is absent or never needs I/O.
        """
        outcomes = getattr(self._drift_oracle, "outcomes", None)
        return dict(outcomes) if outcomes is not None else {}

    def audit_health(self) -> dict[str, int]:
        """The audit emitter's state, for `/metrics` (CH-12).

        `backlog` is records buffered and not yet written; `write_failures` counts every failed
        write, retried or not; `lost` counts records the sink rejected for good. A full audit
        volume shows as a rising `write_failures` and a backlog at the buffer's capacity, which
        is the point at which this PEP starts refusing (ADR-026).
        """
        emitter = self._emitter
        return {
            "backlog": int(getattr(emitter, "backlog", 0)),
            "write_failures": int(getattr(emitter, "failed_batches", 0)),
            "lost": int(getattr(emitter, "lost_records", 0)),
        }

    def request_span(self) -> AbstractContextManager[Span | None]:
        """The whole-request span wrapping `authorize()`, `settle()`, and the upstream call.

        Must be opened by the caller *before* `authorize()` runs — T-049: `authorize()` calls
        `current_trace_id()` at its very first line, and that reads whatever span is
        already current. Opened here rather than inside `authorize()` itself so the
        upstream call the proxy makes afterward lands inside the same span — otherwise the
        decision and the call it authorized would show up as two unrelated traces in
        Tempo, which is what T-049 exists to not do. `agentiam.scope` is not known yet at
        this point (extraction hasn't run), so the caller sets it on the yielded span once
        `authorize()` returns.
        """
        return self._emitter.decision_span()

    def child_span(self, name: str) -> AbstractContextManager[Span | None]:
        """A nested span within whatever `request_span()` opened — the upstream call.

        Respects the same `tracing` on/off switch `request_span()` does, so T-053's load
        profile can measure with it fully disabled rather than half.
        """
        return self._emitter.span(name)

    async def authorize(
        self,
        *,
        method: str,
        path: str,
        query_string: str = "",
        headers: Iterable[tuple[str, str]] = (),
        body: bytes | None = None,
    ) -> Authorized | Refused:
        """Run steps 1-7, record the decision, and say whether to forward.

        Returns:
            `Authorized` when the request may proceed, `Refused` otherwise. Both carry a
            `decision_id` that ties the outcome to its audit record.
        """
        started = time.perf_counter()
        decision_id = uuid.uuid4()
        trace_id = current_trace_id() or str(decision_id)
        header_map = {name.lower(): value for name, value in headers}

        # --- step 1: extract -------------------------------------------------------
        try:
            extraction = extract(
                self._routes,
                method=method,
                path=path,
                query_string=query_string,
                headers=list(header_map.items()),
                body=body,
            )
        except ExtractionError as exc:
            return self._refuse(exc.reason, exc.detail, decision_id, trace_id)

        # --- step 2: verify --------------------------------------------------------
        # `Bearer` is required, not merely stripped when present. This used to fall back to
        # `raw.strip()` for a header carrying no scheme at all, so `Authorization: <token>`
        # authenticated — measured against a live PEP, which returned 200. Nothing exploitable
        # followed from it (the token still had to verify), and nothing in the tree relied on
        # it either: `SdkClient`, both reference assemblies, the load driver and every test
        # send `Bearer`. But it was an undocumented, untested tolerance in the one path whose
        # whole job is deciding whether a caller is who they say, and RFC 6750 §2.1 makes the
        # scheme part of the credential rather than decoration around it. Refusing is the
        # fail-closed reading, and `MALFORMED_REQUEST` says what to fix.
        raw = header_map.get(AUTH_HEADER, "").strip()
        if not raw.lower().startswith("bearer "):
            return self._refuse(
                ReasonCode.MALFORMED_REQUEST,
                f"{AUTH_HEADER} must carry a Bearer credential",
                decision_id,
                trace_id,
            )
        token_text = raw[7:].strip()
        try:
            token = verify(token_text, self._key_set, now=self._now())
        except TokenError as exc:
            reason = exc.reason_code or ReasonCode.MALFORMED_REQUEST
            return self._refuse(reason, str(exc), decision_id, trace_id)

        # --- steps 3-7: decide -----------------------------------------------------
        context = self._context_for(extraction, token, header_map)
        # Which pool this request spends from: its own mandate's (APICTA-02). Before this the
        # pipeline held one pool and never compared it with the token, so a token minted under
        # any mandate spent the boot mandate's money. Refused whatever the request costs —
        # fail closed — and recorded, because the token verified.
        found = self._pools.lookup(token.mandate_id)
        if not isinstance(found, LeasePool):
            reason, detail = _NO_POOL[found]
            return self._record_and_refuse(
                reason,
                detail.format(mandate_id=token.mandate_id),
                decision_id,
                trace_id,
                extraction=extraction,
                token=token,
                context=context,
                started=started,
            )
        pool = found
        # Resolved once and carried, not called per use. Both hooks read the token's block
        # source in a deployed PEP (`datalog`, ADR-057), which costs ~150-230 µs on a depth-3
        # chain — cheap once, and three times what it should be when the same answer is
        # recomputed for the policy binding, the escalation and the record. It was three
        # calls when `principal_for` only built a dataclass and the repetition did not
        # matter; it does now.
        principal = self._principal_for(token)
        # Hoisted out of the `decide()` call so the record can fold the same list into the
        # token's effective authority. Reading it costs a block-source parse, and the comment
        # above is about exactly this: resolve once, carry it.
        caveats = self._caveats_for(token)
        # The engine and its bundle's label are read together, with no await between them, so
        # the record names the bundle this decision was actually made under. Read again at
        # record time, a bundle `PolicySync` loaded while this request awaited an escalation
        # or a drift score would be credited with a decision it never made (APICTA-01).
        policy = self._policy.bound(principal)
        policy_version = self._policy.bundle.version
        recorder = (
            _DriftMissRecorder(self._drift_oracle) if self._drift_oracle is not None else None
        )
        decision = decide(
            token,
            context,
            caveats=caveats,
            revocation=self._revocation,  # type: ignore[arg-type]
            policy=policy,
            budget=pool,
            drift=recorder,
            taint=self._taint,
        )
        if (
            recorder is not None
            and recorder.missed
            and isinstance(self._drift_oracle, AssessingDriftOracle)
        ):
            # Step 6 needed the model. Wait for it — boundedly, and without blocking the loop
            # — then decide again with the answer in the oracle's cache. A timeout leaves the
            # cache empty, the second pass's step 6 fails open, and the request goes on
            # unassessed (spec 09 §5). Deciding twice costs one more pure `decide()`, paid only
            # on a cache miss; the alternative, threading an await through `decide()`, would
            # make the core impure. The repeated `budget.check()` is a read: its one side
            # effect, scheduling a top-up on refusal, is single-flight.
            await self._drift_oracle.assess(context)
            decision = decide(
                token,
                context,
                caveats=caveats,
                revocation=self._revocation,  # type: ignore[arg-type]
                policy=policy,
                budget=pool,
                drift=self._drift_oracle,
                taint=self._taint,
            )

        # --- an escalating outcome opens a queue entry before it is recorded --------
        escalation_id: uuid.UUID | None = None
        if decision.outcome is Outcome.ESCALATE and self._escalation_sink is not None:
            try:
                escalation = await self._escalation_sink.create(
                    decision_id=decision_id,
                    task_id=token.task_id,
                    agent_id=principal.agent_id,
                    principal_id=token.principal_id,
                    intent_hash=context.request_intent,
                    requested_scopes=frozenset({context.operation}),
                    requested_amount=context.requested.get(BudgetDimension.SPEND_BDT, Decimal(0)),
                    reason=decision.reason_detail,
                    now=self._now(),
                    ttl=timedelta(seconds=self._settings.escalation_ttl_s),
                    # What an approval needs to mint a token this PEP will accept (APICTA-03):
                    # the pool it spends from, and the path its role assignment is keyed on.
                    # A block-source parse, paid only on the escalating path.
                    mandate_id=token.mandate_id,
                    agent_path=chain_identity(token).path,
                    # Spec 13 §6: what the request names for each sink, so an approval can pin
                    # exactly that value. Every escalation on a sink route pins, whatever
                    # caused it: an approval of one payment to one payee is not one to any.
                    pinned_args={
                        label: str(context.args[label])
                        for label in extraction.sinks
                        if label in context.args
                    },
                )
            except Exception as exc:
                # ADR-026's reasoning, applied here: a system that cannot record *that a
                # human was asked* must not tell the agent one was asked.
                return self._record_and_refuse(
                    ReasonCode.CONTROL_PLANE_UNAVAILABLE_FAIL_CLOSED,
                    f"could not open an escalation: {exc}",
                    decision_id,
                    trace_id,
                    extraction=extraction,
                    token=token,
                    context=context,
                    started=started,
                )
            escalation_id = escalation.id

        reservation: Reservation | None = None
        if decision.outcome is Outcome.ALLOW:
            # Step 7 asked whether the lease covers this; now actually hold it. The gap
            # between the two is a within-process race that fails closed — a concurrent
            # request can empty the lease and this refuses (spec 04 §4.2).
            requested = context.requested[BudgetDimension.SPEND_BDT]
            if requested > 0:
                try:
                    reservation = pool.reserve(BudgetDimension.SPEND_BDT, requested)
                except ReservationInsufficientError as exc:
                    return self._record_and_refuse(
                        ReasonCode.LEASE_UNAVAILABLE,
                        str(exc),
                        decision_id,
                        trace_id,
                        extraction=extraction,
                        token=token,
                        context=context,
                        started=started,
                        pool=pool,
                    )

        record = self._record(
            decision_id=decision_id,
            trace_id=trace_id,
            extraction=extraction,
            token=token,
            context=context,
            pool=pool,
            reason=decision.reason_code,
            outcome=decision.outcome,
            detail=decision.reason_detail,
            reservation=reservation,
            started=started,
            principal=principal,
            drift_score=decision.drift_score,
            failing_caveat=decision.failing_caveat,
            policy_version=policy_version,
            context_for_features=context,
            caveats=caveats,
            taint=_recorded_taint(extraction, decision.outcome, decision.taint),
        )

        # --- step 10, deliberately before step 8 -----------------------------------
        try:
            self._emitter.emit(record)
        except AuditBufferFullError as exc:
            # ADR-026: a system that cannot record what it authorized must not authorize.
            # This is why emit precedes the forward — denying afterwards would be theatre.
            if reservation is not None:
                pool.commit(BudgetDimension.SPEND_BDT, reservation, Decimal(0))
            return self._refuse(
                ReasonCode.CONTROL_PLANE_UNAVAILABLE_FAIL_CLOSED, str(exc), decision_id, trace_id
            )

        if decision.outcome is not Outcome.ALLOW:
            return Refused(
                status=status_for(decision.reason_code),
                reason_code=decision.reason_code,
                detail=decision.reason_detail,
                decision_id=decision_id,
                trace_id=trace_id,
                escalation_id=escalation_id,
            )

        return Authorized(
            extraction=extraction,
            token=token,
            reservation=reservation,
            decision_id=decision_id,
            trace_id=trace_id,
            pool=pool,
            observe=(
                Observation(
                    task_id=token.task_id,
                    source=Source(str(decision_id), principal.agent_id, extraction.tool),
                    label=extraction.taint,
                )
                if extraction.taint is not None and self._taint is not None
                else None
            ),
        )

    def voucher_for(self, authorized: Authorized) -> str | None:
        """The voucher of the lease that funded this call, if it has one (spec 14 §4).

        The gateway sends it upstream with the call, so the witness that moves the money counts
        the payment against the lease that paid for it. `None` for a call that reserved
        nothing, so a read never discloses a voucher, and for a budget that is not witnessed.
        """
        if authorized.reservation is None:
            return None
        pool = authorized.pool or self._pools.get(authorized.token.mandate_id)
        return None if pool is None else pool.voucher_for(authorized.reservation.lease_id)

    def settle(self, authorized: Authorized, *, actual: Decimal | None = None) -> None:
        """Step 9 — settle the reservation once the real amount is known.

        `actual` defaults to what was reserved. A tool that reports its own charge (the
        payment stub echoes one) passes it here, and spec 04 §4.3's refund or shortfall path
        does the rest.

        **Two settlements happen here, not one**, and until T-052 only the first did. The
        local one draws down `remaining_local` so this PEP stops spending budget it has
        already used. The second — enqueueing the resulting `CommitOutcome` for
        `LEDGER_COMMIT` — is what tells the *ledger*, and without it `budgets.committed`
        never moved and `RELEASE` handed spent budget back to the pool (spec 04 §4.4;
        `settlement.py` has the measurement).

        Still synchronous and still off the network: `enqueue()` appends to a deque and
        returns. A missing `settlement` queue leaves the old, local-only behaviour, which is
        what the pure-unit tests of `Pipeline` use.
        """
        if authorized.reservation is None:
            return
        pool = authorized.pool or self._pools.get(authorized.token.mandate_id)
        if pool is None:
            raise RuntimeError(
                f"no pool for mandate {authorized.token.mandate_id} to settle "
                f"{authorized.reservation.id} against; a reservation implies one"
            )
        outcome = pool.commit(
            BudgetDimension.SPEND_BDT,
            authorized.reservation,
            authorized.reservation.amount if actual is None else actual,
        )
        if self._settlement is not None:
            self._settlement.enqueue(outcome, now=self._now())

    # -- internals ------------------------------------------------------------------

    def _context_for(
        self,
        extraction: Extraction,
        token: VerifiedToken,
        headers: dict[str, str],
    ) -> RequestContext:
        requested = dict.fromkeys(BudgetDimension, Decimal(0))
        # The one spending argument; spec 11 rule A1 reads the same constant.
        amount = extraction.args.get(SPEND_ARGUMENT)
        if isinstance(amount, int):
            # The extractor scales declared-numeric args by 10^4 (spec 10 §4.3); the ledger
            # and the caveat language use the same scale, so this converts back once, here.
            requested[BudgetDimension.SPEND_BDT] = Decimal(amount) / 10**4

        task_intent_text = headers.get("agentiam-task-intent") or headers.get(
            "AgentIAM-Task-Intent"
        )
        action_intent_text = headers.get("agentiam-action-intent") or headers.get(
            "AgentIAM-Action-Intent"
        )

        if task_intent_text is not None:
            # The same function the mandate was minted with. It used not to be: this
            # computed `hash_object(text)` while `seed_demo.py` minted a bare
            # `sha256(text.encode())`, so an agent using the SDK to assert the *correct*
            # intent was refused on every call (TODO item 25).
            from agentiam_core.hashing import intent_hash

            request_intent = intent_hash(task_intent_text)
        else:
            request_intent = headers.get(INTENT_HEADER, token.intent_hash)

        return RequestContext(
            operation=extraction.scope,
            requested=requested,
            current_depth=token.depth,
            request_intent=request_intent,
            now=self._now(),
            tool=extraction.tool or None,
            args=dict(extraction.args),
            task_intent_text=task_intent_text,
            action_intent_text=action_intent_text,
            drift_mode=extraction.drift_mode,
            taint_sinks=frozenset(extraction.sinks),
        )

    def _refuse(
        self, reason: ReasonCode, detail: str, decision_id: uuid.UUID, trace_id: str
    ) -> Refused:
        """Refuse *without* writing to the audit chain — spec 09 §11.3.

        `decision_id` is accepted and deliberately dropped. It stays in the signature
        because the caller has one in hand and the logs and spans still use it; what it
        must not do is reach the client, where it would name a record that does not exist
        and cannot (see `Refused.decision_id`). `_record_and_refuse` is the path that has
        a verified token and therefore something to record.
        """
        return Refused(
            status=status_for(reason),
            reason_code=reason,
            detail=detail,
            decision_id=None,
            trace_id=trace_id,
        )

    def _record_and_refuse(
        self,
        reason: ReasonCode,
        detail: str,
        decision_id: uuid.UUID,
        trace_id: str,
        *,
        extraction: Extraction,
        token: VerifiedToken,
        context: RequestContext,
        started: float,
        pool: LeasePool | None = None,
    ) -> Refused:
        record = self._record(
            decision_id=decision_id,
            trace_id=trace_id,
            extraction=extraction,
            token=token,
            context=context,
            pool=pool,
            reason=reason,
            outcome=Outcome.DENY,
            detail=detail,
            reservation=None,
            started=started,
        )
        try:
            self._emitter.emit(record)
        except AuditBufferFullError:
            # Already refusing; the buffer's own denial cannot make this worse. Nothing was
            # recorded, so the client gets no id to look up (spec 09 §11.3).
            return self._refuse(reason, detail, decision_id, trace_id)
        # Recorded, so the id goes to the client. This returned through `_refuse` and dropped
        # it, so every recorded refusal on this path — a failed escalation sink, a lease short
        # at reserve — named a record the client could not find (found in APICTA-02).
        return Refused(
            status=status_for(reason),
            reason_code=reason,
            detail=detail,
            decision_id=decision_id,
            trace_id=trace_id,
        )

    def _record(
        self,
        *,
        decision_id: uuid.UUID,
        trace_id: str,
        extraction: Extraction,
        token: VerifiedToken,
        context: RequestContext,
        pool: LeasePool | None,
        reason: ReasonCode,
        outcome: Outcome,
        detail: str,
        reservation: Reservation | None,
        started: float,
        principal: AgentPrincipal | None = None,
        drift_score: Decimal | None = None,
        failing_caveat: CaveatRef | None = None,
        context_for_features: RequestContext | None = None,
        caveats: Sequence[Caveat] | None = None,
        policy_version: str | None = None,
        taint: RecordedTaint | None = None,
    ) -> DecisionRecord:
        from agentiam_core.models import Budget, DecisionRecord

        # A refusal for want of a pool has no budget to report; zero, as for a dimension the
        # pool never primed.
        before = pool.remaining(BudgetDimension.SPEND_BDT) if pool is not None else Decimal(0)
        spent = reservation.amount if reservation is not None else Decimal(0)
        features = self._feature_vector(context_for_features)
        # Resolved by the caller wherever one exists, because reading it costs a block-source
        # parse in a deployed PEP. `_record_and_refuse` runs before the decision, so it has
        # none to pass and resolves here.
        if principal is None:
            principal = self._principal_for(token)
        return DecisionRecord(
            decision_id=decision_id,
            trace_id=trace_id,
            timestamp=self._now(),
            pep_id=self._settings.pep_id,
            token_chain_ids=list(token.revocation_ids),
            principal_id=token.principal_id,
            task_id=token.task_id,
            agent_id=principal.agent_id,
            # The *parent-asserted* role, not the one Cedar evaluated. They are different
            # claims and `AgentPrincipal` keeps them apart deliberately (ADR-057).
            role=principal.declared_role,
            depth=token.depth,
            scope=extraction.scope,
            tool_id=extraction.tool,
            arg_digest=extraction.arg_digest,
            outcome=outcome,
            reason_code=reason,
            reason_detail=detail,
            # Spec 09 §4: populated whenever the cause is a caveat. It was `None` on every
            # record ever written, and for two reasons stacked — `decide()` had no caveat
            # list to attribute against (there was no parser), *and* nothing carried the
            # `CaveatRef` it returns onto the record. Supplying the list uncovered the
            # second one; this closes it.
            failing_caveat=failing_caveat,
            policy_version=(
                (policy_version if policy_version is not None else self._policy.bundle.version)
                or self._settings.policy_version_fallback
            ),
            budget_before=Budget(spend_bdt=before + spent),
            budget_after=Budget(spend_bdt=before),
            reservation_id=reservation.id if reservation is not None else None,
            drift_score=drift_score,
            drift_features=features,
            authority=self._authority(token, caveats),
            latency_us=int((time.perf_counter() - started) * 1e6),
            taint=taint,
        )

    @staticmethod
    def _authority(
        token: VerifiedToken, caveats: Sequence[Caveat] | None
    ) -> RecordedAuthority | None:
        """Fold the chain into what it actually permits, for the console's caveat panel.

        `None` when the caller had no caveat list — `_record_and_refuse` runs before the
        decision, so the blocks have not been read and nothing here may invent a bound. A
        record with no authority is honest about that; one guessing from the grant alone
        would claim the token is wider than it is.

        No parse happens here. `authorize()` resolves the caveats once for `decide()` and
        passes the same list down, which is the rule the comment above `principal` states:
        reading block source costs ~150-230 µs on a depth-3 chain, so it happens once.
        """
        if caveats is None:
            return None
        bound = effective_bound([*grant_caveats(token), *caveats])
        return RecordedAuthority(
            scopes=sorted(bound.scopes) if bound.scopes is not None else None,
            ceilings={dimension.value: amount for dimension, amount in bound.budget.items()},
            not_after=bound.not_after,
            max_depth=bound.max_depth,
        )

    def _feature_vector(self, context: RequestContext | None) -> dict[str, Decimal] | None:
        """The drift feature vector for this request, or `None` if none was computed.

        `None` rather than `{}`: an empty dict would read as *measured, and nothing was
        found*, which is a different claim from *not measured* (spec 06 §5.3).

        Extraction is observational and already swallows its own failures, but this is on
        the audit path, so it is belt-and-braces: no feature is worth failing a request
        that policy and budget both allowed.
        """
        if self._features is None or context is None:
            return None
        try:
            computed = self._features.extract(context).as_dict()
        except Exception:
            logger.warning("drift feature extraction failed", exc_info=True)
            return None
        return computed or None
