"""Run a real PEP on a real port — T-053, and the entrypoint the project did not have.

Every assembly of the PEP so far has lived in a test: `tests/e2e/test_thin_slice.py` wires
it for the thin slice, `tests/chaos/pepstack.py` wires it for the chaos scenarios, and
`create_app()` takes an already-built `Pipeline` because until now nothing outside a test
ever built one. That is fine for correctness — both of those are the real object graph —
but NFR-2 is *"end-to-end PEP proxy overhead p99 < 8 ms at 500 RPS"*, and a load generator
needs a socket.

So this is the composition root. It is also what the flame graph attaches to (a profiler
needs a process), and it is the shape T-056's deployment artifacts will want.

**It composes the PEP the way `scripts/pep_service.py` deploys it, and that is load-bearing
for the numbers.** NFR-2 is a claim about the *deployed* proxy's overhead, so a harness that
does less work per request measures the wrong thing. That drifted once and was caught: this
file hardcoded its policy principal and supplied no caveat reader, while the deployed PEP
read both out of the token's own block source (ADR-057). It does both now. Anything the
deployment adds to the request path belongs here too, or `performance.md` stops describing
production.

**It seeds as well as serves, and that is deliberate.** A load profile needs a mandate that
exists, a budget row with money in it, and a bearer token signed by a key the server
accepts. Generating those in one place, in the same process that will serve them, removes
the class of load-test failure where the harness is measuring 401s at four thousand
requests a second and reporting it as throughput. `--seed` writes the token where the
locustfile can find it and prints what it created.

The root keypair is generated per run unless `AGENTIAM_ROOT_PRIVATE_KEY` is set. That is
right for a load test — the token and the key are born together and die with the process —
and wrong for anything else, which is why there is no default that outlives the run.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from collections.abc import Sequence

    from biscuit_auth import PrivateKey
    from fastapi import FastAPI

    from agentiam_core.tokens import RootKeySet, VerifiedToken

_REPO_ROOT: Final = Path(__file__).resolve().parents[1]
# Run as `python scripts/serve_pep.py`, which puts `scripts/` rather than the repo root on the
# path; `build_app` imports the deployed ledger client from `scripts.pep_service`.
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

#: Matches `docker-compose.yml`, so `make up` then this script just works.
DEFAULT_DATABASE_URL: Final = "postgresql+asyncpg://agentiam:agentiam@localhost:5432/agentiam"

#: Where `--seed` leaves the bearer token and mandate id for the load generator.
DEFAULT_PROFILE_PATH: Final = _REPO_ROOT / "docs" / "benchmarks" / ".perf-profile.json"

#: The route table the perf profile drives. Two routes: one that spends and one that does
#: not, so a profile can separate "the whole pipeline" from "the whole pipeline plus the
#: lease pool" without changing servers.
ROUTES: Final[dict[str, Any]] = {
    "routes": [
        {
            "method": "GET",
            "path": "/invoices/{id}",
            "scope": "invoice:read",
            "tool": "invoice_api",
            "args": {"invoice.id": "path.id"},
            "drift_mode": "off",
            # BC-07, spec 13 §2: an invoice is what a vendor wrote, so its text is untrusted.
            "taint": "untrusted",
        },
        {
            # `vendor:read` was granted by the corpus policy, permitted by the demo
            # mandate and served by the stub tools app, and mapped by nothing — so a
            # sub-agent holding only that scope could not make a single call, and never
            # appeared in the identity tree, which is derived from decisions. Added for
            # T-057; the load generator does not touch it, so PB-2/NFR-2 are unaffected.
            "method": "GET",
            "path": "/vendors/{id}",
            "scope": "vendor:read",
            "tool": "vendor_api",
            "args": {"vendor.id": "path.id"},
            "drift_mode": "off",
            # The vendor master is the system of record: an account it lists is vouched for.
            "taint": "trusted",
        },
        {
            # `email:send` was the second scope in the `vendor:read` shape: served by the
            # stub, governed by the corpus policy, described in the tool catalogue — and
            # mapped by nothing, so `401 MALFORMED_REQUEST`. Two routes rather than one,
            # because `email_internal` and `email_external` differ only by `is_external`,
            # and that is the attribute `permit(email:send) when { !resource.is_external }`
            # turns on; a single route could name only one of them. TODO item 26.
            "method": "POST",
            "path": "/email/send",
            "scope": "email:send",
            "tool": "email_internal",
            "args": {"email.to": "body.to"},
            "drift_mode": "off",
        },
        {
            "method": "POST",
            "path": "/email/send-external",
            "scope": "email:send",
            "tool": "email_external",
            "args": {"email.to": "body.to"},
            "drift_mode": "off",
            # Who receives data outside the organization.
            "sinks": ["email.to"],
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
            "drift_mode": "off",
            # Who receives money.
            "sinks": ["payment.to"],
        },
        # APICTA-06: the same tools over MCP. Every call is `POST /mcp`, so `mcp_tool` picks
        # the rule from the JSON-RPC body; scope, policy tool id and argument labels are each
        # rule's REST twin's, so a token and the bundle decide a call identically on either
        # protocol. Appended, so no REST rule's position — or match — moves.
        *(
            {
                "method": "POST",
                "path": "/mcp",
                "mcp_tool": mcp_tool,
                "scope": scope,
                "tool": tool,
                "args": {label: f"body.params.arguments.{source}" for label, source in args},
                "drift_mode": "off",
                # BC-07: each MCP twin declares what its REST twin does (spec 13 §2).
                **declared,
            }
            for mcp_tool, scope, tool, args, declared in (
                (
                    "get_invoice",
                    "invoice:read",
                    "invoice_api",
                    [("invoice.id", "invoice_id")],
                    {"taint": "untrusted"},
                ),
                (
                    "get_vendor",
                    "vendor:read",
                    "vendor_api",
                    [("vendor.id", "vendor_id")],
                    {"taint": "trusted"},
                ),
                ("send_email", "email:send", "email_internal", [("email.to", "to")], {}),
                (
                    "send_email_external",
                    "email:send",
                    "email_external",
                    [("email.to", "to")],
                    {"sinks": ["email.to"]},
                ),
                (
                    "initiate_payment",
                    "payment:initiate",
                    "payment_api",
                    [
                        ("payment.amount", "amount:number"),
                        ("payment.to", "recipient.account_id"),
                    ],
                    {"sinks": ["payment.to"]},
                ),
            )
        ),
    ],
    "default": {"action": "deny"},
}

POLICY: Final = """
permit(principal, action == Action::"invoice:read", resource);
permit(principal, action == Action::"payment:initiate", resource)
when { context.amount.lessThanOrEqual(decimal("100000.0")) };
"""

#: Large enough that a 500 RPS run cannot exhaust it and start measuring refusals.
POOL_TOTAL: Final = Decimal("100000000.0000")
LEASE_SIZE: Final = Decimal("1000000.0000")


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI. Separate from `main` so it can be tested without binding a port."""
    parser = argparse.ArgumentParser(
        prog="serve_pep", description="Run a real PEP for load testing and profiling."
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument(
        "--database-url",
        default=None,
        help="Ledger DSN. Defaults to $DATABASE_URL, then the compose defaults.",
    )
    parser.add_argument(
        "--seed",
        action="store_true",
        help=(
            "Create the mandate's budget row and mint a bearer token before serving, "
            "writing both to --profile for the load generator to read."
        ),
    )
    parser.add_argument("--profile", type=Path, default=DEFAULT_PROFILE_PATH)
    parser.add_argument(
        "--no-audit",
        action="store_true",
        help=(
            "Drop decision records instead of writing them. Measures the pipeline without "
            "the audit chain's write amplification — reported as a separate profile, never "
            "as the headline number."
        ),
    )
    parser.add_argument(
        "--no-enforce",
        action="store_true",
        help=(
            "Serve as the T-018 transport with no pipeline attached. Isolates what the "
            "proxy hop costs from what enforcement costs — NFR-2 minus this is AgentIAM's "
            "own overhead, and the rest is TCP."
        ),
    )
    parser.add_argument(
        "--upstream",
        default=None,
        help="Upstream base URL. Omitted means the in-process stub tools (T-004).",
    )
    return parser


def resolve_database_url(explicit: str | None) -> str:
    """Pick the DSN: the flag, then the environment, then the compose default."""
    return explicit or os.environ.get("DATABASE_URL") or DEFAULT_DATABASE_URL


async def _seed(database_url: str, mandate_id: uuid.UUID) -> None:
    """Create the mandate's spend pool. Idempotent enough for repeated runs."""
    from sqlalchemy import select

    from agentiam_controlplane.db.base import make_engine, make_session_factory
    from agentiam_controlplane.db.mandates import ensure_row
    from agentiam_controlplane.db.models import BudgetRow
    from agentiam_core.models import BudgetDimension

    engine = make_engine(database_url)
    factory = make_session_factory(engine)
    async with factory() as session, session.begin():
        existing = (
            await session.execute(
                select(BudgetRow).where(
                    BudgetRow.mandate_id == mandate_id,
                    BudgetRow.dimension == BudgetDimension.SPEND_BDT.value,
                    BudgetRow.agent_id.is_(None),
                )
            )
        ).scalar_one_or_none()
        if existing is None:
            await ensure_row(session, mandate_id, now=datetime.now(UTC))
            session.add(
                BudgetRow(
                    mandate_id=mandate_id,
                    dimension=BudgetDimension.SPEND_BDT.value,
                    total=POOL_TOTAL,
                )
            )
    await engine.dispose()


def build_app(
    *,
    database_url: str,
    mandate_id: uuid.UUID,
    private_key: PrivateKey,
    key_set: RootKeySet,
    upstream: str | None,
    drop_audit: bool,
    enforce: bool = True,
) -> tuple[FastAPI, str]:
    """Wire the whole PEP and return `(app, bearer_token)`.

    The same object graph the e2e slice and the chaos stacks build, assembled from
    configuration rather than from a fixture. Imports are local so `--help` does not pay
    for the whole dependency tree.
    """
    import httpx

    from agentiam_controlplane.db.audit_sink import LedgerAuditSink
    from agentiam_controlplane.db.base import make_engine, make_session_factory
    from agentiam_controlplane.db.settlement_sink import LedgerSettlementSink
    from agentiam_core.datalog import token_caveats, token_identity
    from agentiam_core.hashing import hash_object
    from agentiam_core.models import Budget, BudgetDimension, Mandate
    from agentiam_core.tokens import mint_root
    from agentiam_demo.tools import create_tools_app
    from agentiam_pep.app import create_app
    from agentiam_pep.config import PepSettings
    from agentiam_pep.emitter import DecisionEmitter, EmitterSettings
    from agentiam_pep.extractor import RouteTable
    from agentiam_pep.pipeline import Pipeline, PipelineSettings
    from agentiam_pep.policy import AgentPrincipal, CedarEngine, PolicyBundle, ToolFacts
    from agentiam_pep.pool import LeasePool, PoolSettings
    from agentiam_pep.revocation import InMemoryRevocationSet
    from agentiam_pep.settlement import SettlementQueue, SettlementSettings
    from scripts.pep_service import SessionLedger

    now = datetime.now(UTC)
    mandate = Mandate(
        mandate_id=mandate_id,
        task_id=uuid.uuid4(),
        principal_id="kc:perf",
        # A fixed, valid SHA-256: the perf profile sends no intent header, so
        # `request_intent` falls back to the token's own hash and matches (spec 09 §4).
        intent_hash=hash_object("agentiam-load-profile"),
        scopes=frozenset({"invoice:read", "payment:initiate"}),
        budget=Budget(spend_bdt=POOL_TOTAL, tool_calls=10_000_000),
        max_depth=4,
        not_before=now - timedelta(minutes=5),
        expires_at=now + timedelta(days=1),
    )

    engine = make_engine(database_url)
    factory = make_session_factory(engine)

    class DroppingSink:
        """Counts records and writes nothing — `--no-audit`."""

        def __init__(self) -> None:
            self.count = 0

        async def write(self, batch: Sequence[object]) -> None:
            self.count += len(batch)

    settlement = SettlementQueue(
        LedgerSettlementSink(factory), SettlementSettings(), now=lambda: datetime.now(UTC)
    )
    pool = LeasePool(
        # The deployed client, not a copy of it. The copy that stood here re-raised the
        # ledger's `LeaseUnavailableError`, which the pool reads as an outage, so a spent pool
        # answered LEASE_UNAVAILABLE and stormed the ledger with top-ups — invisible here only
        # because this harness's pool is never spent. Found by APICTA-08.
        SessionLedger(factory),
        PoolSettings(pep_id="pep-perf", lease_size=LEASE_SIZE),
        mandate_id=mandate_id,
        now=lambda: datetime.now(UTC),
        before_release=settlement.drain,
        owes=settlement.owes,
    )
    emitter = DecisionEmitter(
        DroppingSink() if drop_audit else LedgerAuditSink(factory),
        EmitterSettings(capacity=16384),
    )

    def principal_for(token: VerifiedToken) -> AgentPrincipal:
        """The same composition `scripts/pep_service.py` deploys — deliberately.

        This used to hardcode `agent_id` and pass no caveat reader, which made the harness
        do measurably less work per request than a production PEP: `token_identity()` and
        `token_caveats()` each read the token's own block source, because block facts are
        unreachable any other way (ADR-057). NFR-2 is a claim about the *deployed* proxy's
        overhead, so a harness that skips part of it measures the wrong thing.

        `role` still comes from configuration rather than from the token's block, for the
        reason ADR-057 gives: the block's role is written by the delegating parent, and a
        Cedar bundle keying on `principal.role` is asking what the organization says. The
        constant here plays the part the deployment's `AGENTIAM_PEP_DEFAULT_ROLE` plays.
        """
        identity = token_identity(token)
        return AgentPrincipal(
            agent_id=identity.agent_id or f"agt-depth-{token.depth}",
            role="worker",
            principal_id=token.principal_id,
            task_id=token.task_id,
            declared_role=identity.role or "",
        )

    pipeline = Pipeline(
        routes=RouteTable.from_config(ROUTES),
        key_set=key_set,
        policy=CedarEngine(
            PolicyBundle(version="bundle-perf", cedar_source=POLICY),
            tools={
                "invoice_api": ToolFacts(tool_id="invoice_api", server="erp", sensitivity="low"),
                "payment_api": ToolFacts(
                    tool_id="payment_api", server="bank", sensitivity="high", is_external=True
                ),
            },
        ),
        principal_for=principal_for,
        # Also the deployed composition. Reading the chain's caveats back is what lets a
        # decision record name the caveat that refused a request (spec 09 §4), and it is
        # work every production request does.
        caveats_for=token_caveats,
        pool=pool,
        emitter=emitter,
        revocation=InMemoryRevocationSet(),
        settings=PipelineSettings(pep_id="pep-perf"),
        now=lambda: datetime.now(UTC),
        settlement=settlement,
    )

    if upstream:
        upstream_client = None
        base_url = upstream
    else:
        # The stub tools in-process: a load test of the *PEP* must not be bounded by
        # whatever is behind it, and NFR-2 is explicitly the proxy's own overhead.
        upstream_client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_tools_app()), base_url="http://tools"
        )
        base_url = "http://tools"

    app = create_app(
        settings=PepSettings(upstream_base_url=base_url),
        upstream_client=upstream_client,
        # `None` is T-018 transport mode: the same proxy, the same streaming, the same
        # header hygiene, with no decision in the path. The difference between the two is
        # exactly what enforcement costs.
        pipeline=pipeline if enforce else None,
    )

    @app.on_event("startup")
    async def _start() -> None:
        if not enforce:
            return
        await emitter.start()
        await settlement.start()
        # The deployed composition renews its lease on a timer (ADR-070), and ADR-062 is why
        # this harness copies it: `performance.md`'s NFR-2 figure is a claim about the PEP we
        # deploy, measured through this file. A run longer than one TTL would otherwise
        # measure a pool that only replaces its lease when a request is refused.
        await pool.start()
        await pool.prime(BudgetDimension.SPEND_BDT)

    @app.on_event("shutdown")
    async def _stop() -> None:
        if not enforce:
            return
        await settlement.aclose()
        await pool.aclose()
        await emitter.aclose()

    return app, mint_root(mandate, private_key)


def main(argv: Sequence[str] | None = None) -> int:
    """Seed if asked, then serve. Returns the process exit code."""
    args = build_parser().parse_args(argv)

    import uvicorn

    from agentiam_core.tokens import RootKeySet, generate_keypair

    database_url = resolve_database_url(args.database_url)
    mandate_id = uuid.uuid4()
    root = generate_keypair()
    key_set = RootKeySet([root.public_key])

    if args.seed:
        asyncio.run(_seed(database_url, mandate_id))

    app, token = build_app(
        database_url=database_url,
        mandate_id=mandate_id,
        private_key=root.private_key,
        key_set=key_set,
        upstream=args.upstream,
        drop_audit=args.no_audit,
        enforce=not args.no_enforce,
    )

    args.profile.parent.mkdir(parents=True, exist_ok=True)
    args.profile.write_text(
        json.dumps(
            {
                "base_url": f"http://{args.host}:{args.port}",
                "mandate_id": str(mandate_id),
                "token": token,
                "audit": not args.no_audit,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(f"PEP on http://{args.host}:{args.port} — profile written to {args.profile}")
    print(
        f"  mandate {mandate_id}, audit {'off' if args.no_audit else 'on'}, "
        f"enforcing {'off' if args.no_enforce else 'on'}"
    )

    uvicorn.run(app, host=args.host, port=args.port, log_level="warning", access_log=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
