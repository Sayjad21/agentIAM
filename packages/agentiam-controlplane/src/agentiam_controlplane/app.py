"""AgentIAM Control Plane Web Application.

Provides the Cedar Authoring UI (T-027).
"""

from __future__ import annotations

import asyncio
import logging
import pathlib
import re
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

import cedarpy
import httpx
from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from agentiam_controlplane.audit_api import build_router as build_audit_router
from agentiam_controlplane.auth import build_router as build_auth_router
from agentiam_controlplane.budgets_api import build_router as build_budgets_router
from agentiam_controlplane.custody_api import build_router as build_custody_router
from agentiam_controlplane.db import mandates as mandate_store
from agentiam_controlplane.db import policy_bundles as bundle_store
from agentiam_controlplane.db.escalations import list_by_state
from agentiam_controlplane.decisions_api import build_router as build_decisions_router
from agentiam_controlplane.demo_auth import build_router as build_demo_auth_router
from agentiam_controlplane.escalations_api import build_router as build_escalations_router
from agentiam_controlplane.exposure_api import build_router as build_exposure_router
from agentiam_controlplane.mandates_api import build_router as build_mandates_router
from agentiam_controlplane.metrics_api import build_router as build_metrics_router
from agentiam_controlplane.nl_compiler.compiler import compile_nl_to_policy, statement_digest
from agentiam_controlplane.nl_compiler.templates import SHAPES
from agentiam_controlplane.policy_api import build_router as build_policy_router
from agentiam_controlplane.revocations_api import build_router as build_revocations_router
from agentiam_controlplane.taint_api import build_router as build_taint_router
from agentiam_controlplane.tasks import DEFAULT_TTL as TASK_TTL
from agentiam_controlplane.tasks import (
    DEMO_MANDATE_ID,
    GRANTABLE_SCOPES,
    TaskRegistry,
    TaskRegistryError,
    describe_chain,
)
from agentiam_controlplane.tree_api import build_router as build_tree_router
from agentiam_core.corpus import CORPUS, CORPUS_SOURCE, CORPUS_TOOLS
from agentiam_core.decision import PolicyVerdict
from agentiam_core.escalation import EscalationState
from agentiam_core.hashing import DECIMAL_PLACES
from agentiam_core.policy_testing import (
    PolicyTestCase,
    run_policy_tests,
    summarize,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Sequence
    from contextlib import AbstractAsyncContextManager

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from agentiam_controlplane.db.mandates import MandatePublisher
    from agentiam_controlplane.db.policy_bundles import PolicyPublisher
    from agentiam_controlplane.db.revocations import RevocationPublisher
    from agentiam_controlplane.settings import (
        AuditSigningSettings,
        ControlPlaneSettings,
        DemoLoginSettings,
        OIDCSettings,
        PolicyPublishingSettings,
    )
    from agentiam_core.exposure import ToolRoute

# Set up paths for templates and static assets
BASE_DIR = pathlib.Path(__file__).parent / "console"
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


#: The shape `nl_compiler.compiler.statement_digest` emits. Anything else arriving in the
#: activation form's `nl_digest` field is dropped rather than stored.
_NL_DIGEST = re.compile(r"[0-9a-f]{16}")

_QUANTUM = Decimal(1).scaleb(-DECIMAL_PLACES)


def _as_cedar_decimal(value: Decimal) -> dict[str, dict[str, str]]:
    """Render money as Cedar's decimal extension value, at exactly four places."""
    return {"__extn": {"fn": "decimal", "arg": f"{value.quantize(_QUANTUM):f}"}}


def evaluate_case(engine: cedarpy.PolicySet, case: PolicyTestCase) -> PolicyVerdict:
    """Evaluate one case using Cedar.

    The principal is `Agent::"<case.agent_id>"`. It used to be a hardcoded `agent-1`, which
    ignored the case's own `agent_id` and made a rule about one agent untestable by the gate
    (APICTA-01 Part D). No corpus case names an agent, so the corpus is unaffected.
    """
    tool = CORPUS_TOOLS.get(case.tool or "")
    if tool is None:
        tool_facts = {"tool_id": "", "server": "", "sensitivity": "low", "is_external": False}
    else:
        tool_facts = {
            "tool_id": str(tool.get("tool_id", "")),
            "server": str(tool.get("server", "")),
            "sensitivity": str(tool.get("sensitivity", "low")),
            "is_external": bool(tool.get("is_external", False)),
        }

    entities = [
        {
            "uid": {"type": "Agent", "id": case.agent_id},
            "attrs": {
                "role": case.role,
                "depth": case.depth,
                "task_id": "00000000-0000-0000-0000-000000000000",
                "principal_id": "test-principal",
            },
            "parents": [],
        },
        {
            "uid": {"type": "Tool", "id": case.tool or ""},
            "attrs": tool_facts,
            "parents": [],
        },
    ]

    request = {
        "principal": f'Agent::"{case.agent_id}"',
        "action": f'Action::"{case.operation}"',
        "resource": f'Tool::"{case.tool or ""}"',
        "context": {
            "amount": _as_cedar_decimal(case.amount),
            "arg_digest": "",
            "elevated": case.elevated,
            "environment": case.environment,
        },
    }

    response = cedarpy.is_authorized(request, engine, entities)
    allowed = response.decision is cedarpy.Decision.Allow
    diagnostics = getattr(response, "diagnostics", None)
    reasons = list(getattr(diagnostics, "reasons", None) or [])

    return PolicyVerdict(
        allowed=allowed,
        statement=reasons[0] if reasons else None,
    )


def _refuse_activation(detail: str, *, status: int = 409) -> HTMLResponse:
    """A refused activation, and the current policy untouched.

    409 for a policy that fails its gate: the request is well-formed and the caller is
    permitted; what fails is the *state transition*. ADR-030 sets this out, and spec 05 §5.5
    fixes the same status for the PEP-side gate, so the two surfaces answer alike. 401/403
    for a caller who may not activate at all (spec 05 §5.7.1), 503 when publication is not
    configured. The policy page swaps all of these in; HTMX would otherwise discard them.
    """
    return HTMLResponse(content=f'<div class="alert danger">{detail}</div>', status_code=status)


#: Spec 04 §4.6's own pseudocode: `REAP() # background, every TTL/4`. The PEP's default
#: lease TTL is 60 s (`scripts/pep_service.DEFAULT_LEASE_TTL_S`), so 15 s.
DEFAULT_REAPER_INTERVAL_S = 15.0

#: `AGENTIAM_CONTROLPLANE_REAPER_INTERVAL_S`. `0` disables the reaper — a legitimate
#: configuration for a deployment running `reap()` some other way (a k8s CronJob, say),
#: and one an operator should be able to choose without editing code.
_REAPER_INTERVAL_ENV = "AGENTIAM_CONTROLPLANE_REAPER_INTERVAL_S"

logger = logging.getLogger(__name__)


def _reaper_interval_s() -> float | None:
    """How often to sweep expired leases, from the environment. `None` disables."""
    import os

    raw = os.environ.get(_REAPER_INTERVAL_ENV, "").strip()
    if not raw:
        return DEFAULT_REAPER_INTERVAL_S
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{_REAPER_INTERVAL_ENV} is not a number: {raw!r}") from exc
    if value < 0:
        raise ValueError(f"{_REAPER_INTERVAL_ENV} must not be negative, got {raw!r}")
    return value or None


_BDT_PER_USD_ENV = "AGENTIAM_CONTROLPLANE_BDT_PER_USD"
_ROUTES_PATH_ENV = "AGENTIAM_CONTROLPLANE_ROUTES_PATH"
_COMPILE_TIMEOUT_ENV = "AGENTIAM_CONTROLPLANE_COMPILE_TIMEOUT_S"


def _compile_timeout_s() -> float:
    """How long `/policy/compile` waits for the model. Unset keeps 20 s."""
    import os

    raw = os.environ.get(_COMPILE_TIMEOUT_ENV, "").strip()
    if not raw:
        return 20.0
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{_COMPILE_TIMEOUT_ENV} is not a number: {raw!r}") from exc
    if not value > 0:
        raise ValueError(f"{_COMPILE_TIMEOUT_ENV} must be greater than zero, got {raw!r}")
    return value


def _bdt_per_usd() -> Decimal:
    """The console's fixed display rate, from the environment. Unset keeps the default."""
    import os

    from agentiam_controlplane.console.money import DEFAULT_BDT_PER_USD

    raw = os.environ.get(_BDT_PER_USD_ENV, "").strip()
    if not raw:
        return DEFAULT_BDT_PER_USD
    try:
        value = Decimal(raw)
    except InvalidOperation as exc:
        raise ValueError(f"{_BDT_PER_USD_ENV} is not a number: {raw!r}") from exc
    if not value.is_finite() or value <= 0:
        raise ValueError(f"{_BDT_PER_USD_ENV} must be a positive number, got {raw!r}")
    return value


def _routes() -> tuple[ToolRoute, ...] | None:
    """The PEPs' route table, for the exposure graph (spec 11 §5). Unset: `None`.

    `None` makes every scope count as spending, which over-states. A path that is set and
    cannot be read raises: a console that silently over-stated would look like a finding.
    """
    import json
    import os

    from agentiam_core.exposure import routes_from_table

    raw = os.environ.get(_ROUTES_PATH_ENV, "").strip()
    if not raw:
        return None
    try:
        table = json.loads(pathlib.Path(raw).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"{_ROUTES_PATH_ENV} could not be read as a route table: {raw!r}") from exc
    return routes_from_table(table)


def _reaper_lifespan(
    session_factory: async_sessionmaker[AsyncSession],
    interval_s: float,
    now: Callable[[], datetime],
) -> Callable[[FastAPI], AbstractAsyncContextManager[None]]:
    """A lifespan that runs `LEDGER.REAP` on a loop — spec 04 §4.6, STATUS gap 27.

    A lease stranded by a hard-killed PEP stays `ACTIVE` and its budget stays `leased`
    until something retires it. `reap()` has existed and been correct since T-013, and
    CH-3/CH-4 exercise it by advancing a clock and calling it directly — which is why the
    chaos suite's prose reports "REAP reclaims it" as a running fact. Nothing scheduled it:
    not this module, not `scripts/pep_service.py`, not `serve_pep.py`, not either compose
    file, not `deploy/k3s/`.

    A lifespan rather than `@app.on_event`, which FastAPI 0.141 deprecates and
    `tests/unit/test_pep_service.py` already asserts the PEP does not use.

    Failures are logged and the loop continues. A sweep that cannot reach Postgres is the
    same outage the request path already fails closed on, and killing the control plane
    over it would take the console and the escalation queue down with it.
    """
    import asyncio
    import contextlib

    from agentiam_controlplane.db.ledger import reap

    async def _sweep_forever() -> None:
        while True:
            # Sleep first: at startup every lease is either fresh or already stranded, and
            # sweeping in the first milliseconds of boot races the migrations a compose
            # stack may still be applying.
            await asyncio.sleep(interval_s)
            try:
                # On the ledger's own clock, the one a PEP login's lease is stamped on
                # (spec 04 §9.4). This process's clock would be a third, and a control plane
                # running ahead of the database reclaimed leases early.
                async with session_factory() as session:
                    reclaimed = await reap(session)
            except Exception:
                logger.exception("lease reaper sweep failed; retrying in %.1fs", interval_s)
                continue
            if reclaimed:
                # Only when it did something. A line every 15 seconds reading "reclaimed 0"
                # is how a log stops being read.
                logger.info("lease reaper reclaimed %d expired lease(s)", len(reclaimed))

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        task = asyncio.create_task(_sweep_forever())
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    return lifespan


def _sealer_lifespan(
    session_factory: async_sessionmaker[AsyncSession],
    audit: AuditSigningSettings,
    now: Callable[[], datetime],
) -> Callable[[FastAPI], AbstractAsyncContextManager[None]]:
    """Seal the audit chain on a loop — spec 12 §4.3, BC-06.

    Every `audit.seal_interval_s` the audit service certifies newly registered PEP keys and
    signs a Merkle checkpoint over the records since the last one. `seal()` does nothing when
    nothing is new, so a quiet system writes no checkpoints. The interval is also the window
    in which a database writer could still fabricate records (spec 12 §9 row 2), which is why
    it is short by default.

    Failures are logged and the loop continues, as the reaper's are.
    """
    import asyncio
    import contextlib

    from agentiam_controlplane.db.custody import seal

    async def _seal_forever() -> None:
        while True:
            await asyncio.sleep(audit.seal_interval_s)
            try:
                async with session_factory() as session:
                    checkpoint = await seal(session, audit.signing_key, now=now())
            except Exception:
                logger.exception("audit seal failed; retrying in %.1fs", audit.seal_interval_s)
                continue
            if checkpoint is not None:
                logger.info(
                    "sealed audit checkpoint %d over seq %d-%d",
                    checkpoint.id,
                    checkpoint.seq_from,
                    checkpoint.seq_to,
                )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        task = asyncio.create_task(_seal_forever())
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    return lifespan


def _startup_lifespan(
    session_factory: async_sessionmaker[AsyncSession],
    publishing: PolicyPublishingSettings | None,
    background: Sequence[Callable[[FastAPI], AbstractAsyncContextManager[None]]],
    now: Callable[[], datetime],
) -> Callable[[FastAPI], AbstractAsyncContextManager[None]]:
    """Import the deployment's boot bundle, then run the reaper — APICTA-01.

    The import runs before the app serves anything, so the first bundle an operator
    publishes is numbered past the one every PEP booted from (spec 05 §5.7.3). A boot bundle
    that does not verify raises here and stops startup: no PEP would accept it either, and a
    control plane that published past an unverifiable bundle would hide the misconfiguration.
    """

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if publishing is not None:
            async with session_factory() as session:
                imported = await bundle_store.import_initial_from(session, publishing, now=now())
            if imported is not None:
                logger.info("imported the boot policy bundle as serial %d", imported.serial)
        async with AsyncExitStack() as stack:
            for task in background:
                await stack.enter_async_context(task(app))
            yield

    return lifespan


def create_app(
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    escalation_settings: ControlPlaneSettings | None = None,
    oidc_settings: OIDCSettings | None = None,
    demo_login_settings: DemoLoginSettings | None = None,
    revocation_publisher: RevocationPublisher | None = None,
    mandate_publisher: MandatePublisher | None = None,
    reaper_interval_s: float | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    bdt_per_usd: Decimal | None = None,
    policy_publishing: PolicyPublishingSettings | None = None,
    policy_publisher: PolicyPublisher | None = None,
    compile_timeout_s: float = 20.0,
    compiler_offline: bool = False,
    routes: Sequence[ToolRoute] | None = None,
    audit_signing: AuditSigningSettings | None = None,
) -> FastAPI:
    """Create the FastAPI application for the Control Plane.

    The escalation queue (`/v1/escalations`, `GET /escalations`) and the revocation API
    (`/v1/revocations`) are mounted only when both `session_factory` and `escalation_settings`
    are supplied — no database has ever been reachable from this app before T-037, and a
    console built for a demo without one should keep working exactly as before rather than
    fail to start. `escalation_settings` is shared between the two: T-038's revoke endpoint
    reuses its `approvers` set (ADR-041's stopgap) rather than inventing a second one.

    Whenever those two are supplied, `SessionMiddleware` is installed too (keyed by
    `escalation_settings.session_secret_key`) — `POST /v1/escalations/.../approve` and
    `.../deny` require a real session unconditionally as of T-043 (ADR-046), independent of
    whether login itself is wired up. `oidc_settings` is what wires login up: supplying it
    additionally mounts `/auth/login`, `/auth/callback`, `/auth/logout` against a real
    Keycloak realm. Without it, the escalation routes still demand a session — a test (or an
    operator) has to produce one some other way, e.g. a signed cookie built directly with the
    same secret — the same "wired means it does the thing, unwired means it visibly doesn't"
    shape as the PEP's `enforcing` flag.

    `demo_login_settings` is the passwordless stand-in for that, and it is **ignored whenever
    `oidc_settings` is present**: a real issuer always wins, so switching real login on cannot
    leave a credential-free door open beside it. Without either, the queue still renders and
    approving still answers 401 — which is the pre-existing behaviour, now stated in the top
    bar rather than discovered at the first approval.

    `revocation_publisher` is independently optional (spec 07 §5.2): a `None` publisher still
    lets `POST /v1/revocations` persist and `GET /v1/revocations` serve pulls — a deployment
    without Redis wired up is correct, only slower.

    `reaper_interval_s` schedules `LEDGER.REAP` (spec 04 §4.6). **`None` — the default —
    means no reaper**, which is deliberate: this constructor is what the test suite drives,
    and a background task retiring expired leases underneath a ledger test would make it
    flaky in a way that looks like a ledger bug. `create_app_from_env()` turns it on, the
    same split `pep_service.py` uses for everything a deployment needs and a test does not.

    `bdt_per_usd` is the console's fixed display rate for the dollar figure shown beside
    every taka amount (`console/money.py`). Display only: nothing is converted.

    `compile_timeout_s` bounds how long `/policy/compile` waits for the model before the offline
    template compiler answers instead (about 8x the measured 2.6 s median compile);
    `compiler_offline` skips the model altogether, for a venue with no network (DEMO.md F-1/F-2).

    `policy_publishing` turns on publication (spec 05 §5.7): with it and a database, an
    approver's activation is signed and stored, and the lifespan imports the boot bundle.
    Without it activation answers 503. `policy_publisher` announces each new serial to PEPs;
    `None` leaves them to their pull.

    `audit_signing` turns on signed custody (spec 12): approvals are attested, `/v1/custody`
    exports verifiable bundles, and, when its interval is positive, the lifespan seals the
    chain on that interval. Without it the custody routes answer 503.
    """
    from agentiam_controlplane.console.avatars import avatar_colour
    from agentiam_controlplane.console.money import DEFAULT_BDT_PER_USD, format_bdt, format_taka

    display_rate = bdt_per_usd if bdt_per_usd is not None else DEFAULT_BDT_PER_USD
    # One shared `Jinja2Templates`, so the rate is the last app built's. Deployments build one.
    templates.env.globals["bdt_per_usd"] = f"{display_rate.normalize():f}"
    templates.env.filters["bdt"] = lambda value: format_bdt(
        Decimal(str(value)), bdt_per_usd=display_rate
    )
    templates.env.filters["taka"] = lambda value: format_taka(Decimal(str(value)))
    templates.env.filters["avatar_colour"] = avatar_colour

    reaper = (
        _reaper_lifespan(session_factory, reaper_interval_s, now)
        if session_factory is not None and reaper_interval_s is not None and reaper_interval_s > 0
        else None
    )
    sealer = (
        _sealer_lifespan(session_factory, audit_signing, now)
        if session_factory is not None
        and audit_signing is not None
        and audit_signing.seal_interval_s > 0
        else None
    )
    background = [task for task in (reaper, sealer) if task is not None]
    lifespan = (
        _startup_lifespan(session_factory, policy_publishing, background, now)
        if session_factory is not None and (policy_publishing is not None or background)
        else None
    )
    app = FastAPI(title="AgentIAM Control Plane", lifespan=lifespan)

    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")

    registry = (
        TaskRegistry(
            root_private_key=escalation_settings.root_private_key,
            root_public_key=escalation_settings.root_public_key,
            now=now,
        )
        if escalation_settings is not None and escalation_settings.root_public_key is not None
        else None
    )
    # Exposed so a test can read what a form actually minted; the tokens never reach a page.
    app.state.task_registry = registry
    pep_url = escalation_settings.pep_url if escalation_settings is not None else ""

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        """Liveness. Deliberately checks nothing external — T-056.

        Same rule as the PEP's (`agentiam_pep.app`): a liveness probe that depends on
        Postgres turns one database outage into a restart loop that cannot converge,
        because restarting this process does nothing to fix the database.
        """
        return JSONResponse({"status": "ok"})

    @app.get("/readyz")
    async def readyz() -> JSONResponse:
        """Readiness, reporting only what is actually wired — T-056.

        This reflects *wiring*, not *reachability*, and that is deliberate. Every
        database-backed route here already answers 503 without one rather than failing to
        boot (T-046/T-047/T-048's "visibly not wired" shape), so the process can genuinely
        serve without Postgres. A probe that dialled the database would pull every replica
        out of rotation on a blip — including the console an operator would use to
        diagnose it — converting a degraded state into a total outage.
        """
        return JSONResponse(
            {
                "status": "ready",
                "checks": {
                    "database": session_factory is not None,
                    "escalations": session_factory is not None and escalation_settings is not None,
                    "auth": oidc_settings is not None,
                    # Reported apart from `auth` on purpose. Both put a principal in the
                    # session, but only one of them checked anything to do it, and a probe
                    # that could not tell them apart would read a demo console as secured.
                    "demo_login": demo_login_settings is not None and oidc_settings is None,
                    "revocation_publisher": revocation_publisher is not None,
                    # Can an approver's activation reach the PEPs (spec 05 §5.7)?
                    "policy_publishing": session_factory is not None
                    and policy_publishing is not None,
                    # Signed custody (spec 12): approvals attested, bundles exportable.
                    "audit_signing": session_factory is not None and audit_signing is not None,
                },
            }
        )

    if session_factory is not None and escalation_settings is not None:
        app.add_middleware(
            SessionMiddleware,
            secret_key=escalation_settings.session_secret_key,
            same_site="lax",
        )
        app.include_router(
            build_escalations_router(
                session_factory=session_factory,
                settings=escalation_settings,
                now=now,
                audit_key=audit_signing.signing_key if audit_signing is not None else None,
            )
        )
        app.include_router(
            build_revocations_router(
                session_factory=session_factory,
                settings=escalation_settings,
                publisher=revocation_publisher,
                now=now,
            )
        )
        # APICTA-02: issuing a mandate allocates money, so it sits behind the same session
        # middleware and approver set as revocation.
        app.include_router(
            build_mandates_router(
                session_factory=session_factory,
                settings=escalation_settings,
                publisher=mandate_publisher,
                now=now,
            )
        )
        if oidc_settings is not None:
            app.include_router(build_auth_router(settings=oidc_settings))
        elif demo_login_settings is not None:
            # Only in the `else`: a deployment with a real issuer never also serves this.
            app.include_router(
                build_demo_auth_router(
                    settings=demo_login_settings,
                    approvers=escalation_settings.approvers,
                    templates=templates,
                )
            )

    # Read by `base.html` to decide between a "Sign in" link and "login not configured".
    # On app state rather than threaded through every view's context: it is a property of
    # how the process was wired, identical for every page, and there are ten of them.
    app.state.login_mode = (
        "oidc"
        if oidc_settings is not None
        else ("demo" if demo_login_settings is not None and session_factory is not None else None)
    )

    app.include_router(build_tree_router(session_factory=session_factory, now=now))
    # BC-04, spec 11: the worst case if a node is hijacked. 503 without a database.
    app.include_router(
        build_exposure_router(session_factory=session_factory, routes=routes, now=now)
    )
    # GET /v1/policy/bundles/{current,serial} — what PEPs fetch (spec 05 §5.7.3).
    if session_factory is not None:
        app.include_router(build_policy_router(session_factory=session_factory))

    # T-046. Mounted unconditionally, like the tree: both routes answer 503 without a
    # database, which is visibly "not wired" rather than a boot failure.
    app.include_router(build_decisions_router(session_factory=session_factory))

    # T-047, same shape: 503 without a database rather than a boot failure.
    app.include_router(build_budgets_router(session_factory=session_factory, now=now))

    # T-048, same shape: 503 without a database rather than a boot failure.
    app.include_router(build_audit_router(session_factory=session_factory))

    # BC-06, spec 12: the signed custody bundle and its graph. 503 without a database or an
    # audit key.
    app.include_router(
        build_custody_router(session_factory=session_factory, audit=audit_signing, now=now)
    )

    # BC-07, spec 13 §8: where a sink value came from. 503 without a database.
    app.include_router(build_taint_router(session_factory=session_factory, now=now))

    # T-049: Prometheus scrapes this for the Decisions and Budgets Grafana dashboards.
    # Same shape again: 503 without a database rather than a boot failure or a 500 a
    # scrape target would report as the target itself being down.
    app.include_router(build_metrics_router(session_factory=session_factory, now=now))

    @app.get("/", response_class=HTMLResponse)
    async def overview_console(request: Request) -> HTMLResponse:
        """The console landing page.

        There was no `/` at all before this: every console page was reachable only by
        typing its path, and none of them linked to any other. This is the entry point
        the nav in `base.html` points home to, and DEMO.md beat 0 ("console open") now
        has something to be open *on*.

        It reports rather than computes — `/readyz` for subsystem state and
        `/v1/budgets/dashboard` for the ledger — so it cannot disagree with the pages it
        links to.
        """
        return templates.TemplateResponse(
            request=request,
            name="overview.html",
            context={"active": "overview", "has_database": session_factory is not None},
        )

    @app.get("/budgets", response_class=HTMLResponse)
    async def budgets_console(request: Request) -> HTMLResponse:
        """The budget and lease dashboard — T-047's console surface."""
        return templates.TemplateResponse(
            request=request,
            name="budgets.html",
            context={"active": "budgets", "has_database": session_factory is not None},
        )

    @app.get("/decisions", response_class=HTMLResponse)
    async def decisions_console(
        request: Request,
        outcome: str | None = Query(default=None),
        agent_id: str | None = Query(default=None),
        scope: str | None = Query(default=None),
    ) -> HTMLResponse:
        """The live decision stream — T-046's console surface.

        The filters are read here only to seed the form and the initial `EventSource` URL;
        the filtering itself happens in SQL (`db/decisions.py`), because the audit chain
        grows without bound.
        """
        return templates.TemplateResponse(
            request=request,
            name="decisions.html",
            context={
                "active": "decisions",
                "outcome": outcome or "",
                "agent_id": agent_id or "",
                "scope": scope or "",
                "streaming": session_factory is not None,
            },
        )

    def _revoker(request: Request) -> str | None:
        if escalation_settings is None or "session" not in request.scope:
            return None
        principal = request.session.get("principal_id")
        if isinstance(principal, str) and principal in escalation_settings.approvers:
            return principal
        return None

    @app.get("/identity-tree", response_class=HTMLResponse)
    async def identity_tree(
        request: Request, task_id: str | None = Query(default=None)
    ) -> HTMLResponse:
        """The agent delegation tree visualizer — T-045's console acceptance criterion."""
        return templates.TemplateResponse(
            request=request,
            name="identity_tree.html",
            context={
                "active": "identity-tree",
                "task_id": task_id,
                # APICTA-04: who may use the revoke button. Only a signed-in approver — the
                # same rule `POST /v1/revocations` applies — because a button that can only
                # answer 403 is worse than none. The API is still the gate.
                "revoker": _revoker(request),
                # So the empty state offers a pick rather than demanding a pasted uuid.
                "known_tasks": [t.as_dict() for t in registry.list_tasks()] if registry else [],
            },
        )

    @app.get("/audit", response_class=HTMLResponse)
    async def audit_console(request: Request) -> HTMLResponse:
        """The audit explorer + custody view — T-048's console surface.

        Search, custody, and verification all go through `/v1/audit/*` from the browser;
        this route only serves the shell, the same split `decisions_console` and
        `budgets_console` use.
        """
        return templates.TemplateResponse(
            request=request,
            name="audit.html",
            context={"active": "audit", "has_database": session_factory is not None},
        )

    @app.get("/custody", response_class=HTMLResponse)
    async def custody_picker(request: Request) -> HTMLResponse:
        """BC-06: pick a payment to see its signed custody."""
        return templates.TemplateResponse(
            request=request,
            name="custody.html",
            context={
                "active": "custody",
                "decision_id": None,
                "has_database": session_factory is not None,
                "has_audit_key": audit_signing is not None,
            },
        )

    @app.get("/custody/{decision_id}", response_class=HTMLResponse)
    async def custody_console(request: Request, decision_id: uuid.UUID) -> HTMLResponse:
        """BC-06, spec 12 §8: one payment's custody, drawn as a graph, every edge verified.

        The page fetches `/v1/custody/{decision_id}/graph`, which runs the same `verify_bundle`
        the offline CLI does, so what is green here is what an auditor's laptop says.
        """
        return templates.TemplateResponse(
            request=request,
            name="custody.html",
            context={
                "active": "custody",
                "decision_id": str(decision_id),
                "has_database": session_factory is not None,
                "has_audit_key": audit_signing is not None,
            },
        )

    @app.get("/escalations", response_class=HTMLResponse)
    async def escalation_queue(
        request: Request, state: str = Query(default="pending")
    ) -> HTMLResponse:
        """The pending-approval queue — T-037's console acceptance criterion.

        Approve/deny still post straight to the JSON API; T-050 owns the richer inline
        screen. Viewing the queue stays open to anyone who can reach the console (T-037's
        original scope) — only the approve/deny *actions* require a session (T-043).
        """
        pending: list[dict[str, object]] = []
        error: str | None = None
        principal_id: str | None = None
        display_name: str | None = None
        if session_factory is None:
            error = "the escalation queue has no database configured"
        else:
            principal_id = request.session.get("principal_id")
            display_name = request.session.get("display_name")
            try:
                parsed_state = EscalationState(state)
            except ValueError:
                parsed_state = EscalationState.PENDING
            instant = now()
            async with session_factory() as session:
                found = await list_by_state(session, state=parsed_state, now=instant)
            pending = [
                {
                    "id": str(e.id),
                    "task_id": str(e.task_id),
                    "agent_id": e.agent_id,
                    "principal_id": e.principal_id,
                    "requested_scopes": sorted(e.requested_scopes),
                    "requested_amount": str(e.requested_amount),
                    "reason": e.reason,
                    "expires_at": e.expires_at.isoformat(),
                    # Spec 13 §6: what an approval pins, so the approver sees the payee.
                    "pinned_args": sorted(e.pinned_args.items()),
                }
                for e in found
            ]
        return templates.TemplateResponse(
            request=request,
            name="escalations.html",
            context={
                "active": "escalations",
                "pending": pending,
                "error": error,
                "state": state,
                "principal_id": principal_id,
                "display_name": display_name,
                # Checked here only to *say* so — `escalations_api` is the gate, and it
                # re-checks against the same allowlist. Telling an approver up front beats
                # letting them narrow a grant carefully and then meet a 403.
                "is_approver": (
                    escalation_settings is not None
                    and principal_id is not None
                    and principal_id in escalation_settings.approvers
                ),
                "login_wired": oidc_settings is not None or demo_login_settings is not None,
            },
        )

    # ---- policy: author, test, activate, roll back ---------------------------------
    #
    # The current policy is the newest published bundle (spec 05 §5.7.3). A console built
    # without a database has no store, so it diffs against the shipped corpus policy and
    # cannot activate — the T-027 UI, unchanged.

    async def _current_source() -> str:
        if session_factory is None:
            return CORPUS_SOURCE
        async with session_factory() as session:
            row = await bundle_store.current(session)
        return row.cedar_source if row is not None else CORPUS_SOURCE

    def _policy_actor(request: Request) -> tuple[str | None, HTMLResponse | None]:
        """Who is activating, or the refusal to send instead (spec 05 §5.7.1)."""
        principal = request.session.get("principal_id") if "session" in request.scope else None
        if not isinstance(principal, str) or not principal:
            return None, _refuse_activation(
                "Activating policy requires signing in as an approver. Nothing was published.",
                status=401,
            )
        if escalation_settings is None or principal not in escalation_settings.approvers:
            return None, _refuse_activation(
                f"{principal} is not an approver. Nothing was published.", status=403
            )
        if session_factory is None or policy_publishing is None:
            return None, _refuse_activation(
                "Policy publication is not configured on this control plane (no bundle-signing "
                "key). Nothing was published.",
                status=503,
            )
        return principal, None

    @app.get("/policy", response_class=HTMLResponse)
    async def get_policy_editor(request: Request) -> HTMLResponse:
        """Render the main Cedar authoring UI, with the published history beneath it."""
        bundles: list[dict[str, object]] = []
        if session_factory is not None:
            async with session_factory() as session:
                rows = await bundle_store.history(session)
            bundles = [
                {
                    "serial": r.serial,
                    "version": r.version,
                    "activated_by": r.activated_by,
                    "activated_at": r.activated_at,
                    "source_serial": r.source_serial,
                    "nl_digest": r.nl_digest,
                }
                for r in rows
            ]
        return templates.TemplateResponse(
            request=request,
            name="authoring.html",
            context={
                "active": "policy",
                "source": await _current_source(),
                "bundles": bundles,
                "can_publish": session_factory is not None and policy_publishing is not None,
                "examples": SHAPES,
            },
        )

    @app.post("/policy/test", response_class=HTMLResponse)
    async def test_policy(request: Request, source: str = Form(...)) -> HTMLResponse:
        """Evaluate the provided source against the test corpus and render the diff view."""
        try:
            candidate_engine = cedarpy.PolicySet.from_str(source)
        except Exception as exc:
            return templates.TemplateResponse(
                request=request,
                name="authoring_results.html",
                context={
                    "error": str(exc),
                    "summary": None,
                    "diffs": None,
                },
            )

        try:
            current_engine = cedarpy.PolicySet.from_str(await _current_source())
        except Exception:
            current_engine = None

        def eval_candidate(case: PolicyTestCase) -> PolicyVerdict:
            return evaluate_case(candidate_engine, case)

        def eval_current(case: PolicyTestCase) -> PolicyVerdict | None:
            if current_engine is None:
                return None
            return evaluate_case(current_engine, case)

        candidate_results = run_policy_tests(CORPUS, eval_candidate)
        summary = summarize(candidate_results)

        # Calculate diffs against current bundle
        diffs = []
        for res in candidate_results:
            current_verdict = eval_current(res.case)
            if current_verdict is None:
                changed = True
            else:
                changed = current_verdict.allowed != res.actual

            diffs.append(
                {
                    "case": res.case,
                    "passed": res.passed,
                    "candidate_allowed": res.actual,
                    "current_allowed": current_verdict.allowed if current_verdict else None,
                    "changed": changed,
                }
            )

        return templates.TemplateResponse(
            request=request,
            name="authoring_results.html",
            context={
                "error": None,
                "summary": summary,
                "diffs": diffs,
            },
        )

    @app.post("/policy/compile", response_class=HTMLResponse)
    async def compile_policy(
        request: Request, nl_source: str = Form(...), offline: str = Form("")
    ) -> HTMLResponse:
        """Compile a sentence into an updated policy, then test it like any other candidate.

        The compiler is given the current policy, so what comes back — from the model or the
        offline templates — is the whole updated policy, and the corpus gate judges that. A
        single rule tested on its own scored 27/51 every time, so nothing could be activated.
        """
        try:
            output = await compile_nl_to_policy(
                nl_source,
                current_policy=await _current_source(),
                timeout_s=compile_timeout_s,
                offline=compiler_offline or bool(offline),
            )
        except Exception as exc:
            return templates.TemplateResponse(
                request=request,
                name="nl_results.html",
                context={"error": str(exc)},
            )

        compiler = {"compiled_by": output.compiled_by, "fallback_reason": output.fallback_reason}
        if output.clarifying_question:
            return templates.TemplateResponse(
                request=request,
                name="nl_results.html",
                context={"clarifying_question": output.clarifying_question, **compiler},
            )

        # We have a valid generated policy, let's test it!
        cedar_source = output.cedar_source or ""

        try:
            candidate_engine = cedarpy.PolicySet.from_str(cedar_source)
        except Exception as exc:
            return templates.TemplateResponse(
                request=request,
                name="nl_results.html",
                context={"error": f"Generated Cedar is invalid: {exc}"},
            )

        # 1. Evaluate the auto-generated tests — through the *same* evaluator the corpus
        #    and the activation gate use. They previously ran against an empty entity
        #    list, so they could only turn on guessed ids rather than on the policy being
        #    right (STATUS gap 19).
        auto_test_results = []
        auto_tests_passed = True

        for t in output.tests:
            try:
                verdict = evaluate_case(candidate_engine, t.as_policy_test_case())
                passed = verdict.allowed == t.expected
                if not passed:
                    auto_tests_passed = False
                auto_test_results.append({"test": t, "allowed": verdict.allowed, "passed": passed})
            except Exception as exc:
                auto_tests_passed = False
                auto_test_results.append({"test": t, "error": str(exc), "passed": False})

        # 2. Evaluate master corpus
        try:
            current_engine = cedarpy.PolicySet.from_str(await _current_source())
        except Exception:
            current_engine = None

        def eval_candidate(case: PolicyTestCase) -> PolicyVerdict:
            return evaluate_case(candidate_engine, case)

        def eval_current(case: PolicyTestCase) -> PolicyVerdict | None:
            if current_engine is None:
                return None
            return evaluate_case(current_engine, case)

        candidate_results = run_policy_tests(CORPUS, eval_candidate)
        summary = summarize(candidate_results)

        diffs = []
        for test_res in candidate_results:
            current_verdict = eval_current(test_res.case)
            if current_verdict is None:
                changed = True
            else:
                changed = current_verdict.allowed != test_res.actual

            diffs.append(
                {
                    "case": test_res.case,
                    "passed": test_res.passed,
                    "candidate_allowed": test_res.actual,
                    "current_allowed": current_verdict.allowed if current_verdict else None,
                    "changed": changed,
                }
            )

        corpus_passed = len(summary.failures) == 0

        return templates.TemplateResponse(
            request=request,
            name="nl_results.html",
            context={
                "error": None,
                "cedar_source": cedar_source,
                "auto_test_results": auto_test_results,
                "auto_tests_passed": auto_tests_passed,
                "summary": summary,
                "diffs": diffs,
                "corpus_passed": corpus_passed,
                "can_activate": auto_tests_passed and corpus_passed,
                # Carried to the activation form so the bundle records which English it came
                # from without ever storing the English (spec 05 §5.7.3).
                "nl_digest": statement_digest(nl_source),
                **compiler,
            },
        )

    @app.post("/policy/activate", response_class=HTMLResponse)
    async def activate_policy(
        request: Request, source: str = Form(""), nl_digest: str = Form("")
    ) -> HTMLResponse:
        """Publish a policy to every PEP — but only for an approver, and only if it earns it.

        Who first (spec 05 §5.7.1): this answered 200 to a request with no session at all,
        which was harmless while it wrote a stub and is not now that it reaches every PEP.
        Then the gate `PLAN.md` §907, T-030 and ADR-030 require: parse, then the full corpus,
        409 on any failure, the previous policy still serving (spec 05 §5.5). Then sign,
        store and announce (§5.7.3).
        """
        actor, refusal = _policy_actor(request)
        if actor is None or session_factory is None or policy_publishing is None:
            return refusal or _refuse_activation("Publication is unavailable.", status=503)

        try:
            candidate_engine = cedarpy.PolicySet.from_str(source)
        except Exception as exc:
            return _refuse_activation(f"Generated Cedar does not parse: {exc}")

        def eval_candidate(case: PolicyTestCase) -> PolicyVerdict:
            return evaluate_case(candidate_engine, case)

        summary = summarize(run_policy_tests(CORPUS, eval_candidate))
        if not summary.all_passed:
            failed = ", ".join(r.case.name for r in summary.failures[:5])
            more = "" if summary.failed <= 5 else f" (and {summary.failed - 5} more)"
            return _refuse_activation(
                f"Refused: {summary.failed} of {summary.total} corpus tests failed "
                f"&mdash; {failed}{more}. The previous policy is still serving."
            )

        async with session_factory() as session:
            row = await bundle_store.publish(
                session,
                cedar_source=source,
                signing_key=policy_publishing.signing_key,
                activated_by=actor,
                now=now(),
                nl_digest=nl_digest if _NL_DIGEST.fullmatch(nl_digest) else None,
                publisher=policy_publisher,
            )
        return HTMLResponse(
            content=(
                f'<div class="alert success">Published as <strong>{row.version}</strong> '
                f"(serial {row.serial}). {summary.passed}/{summary.total} corpus tests passed. "
                f"Connected PEPs load it on their next sync.</div>"
            ),
            status_code=200,
        )

    @app.post("/policy/republish", response_class=HTMLResponse)
    async def republish_policy(request: Request, serial: str = Form("")) -> HTMLResponse:
        """Roll back by publishing an earlier bundle again, as a new serial (spec 05 §5.7.3).

        No corpus run: the bundle being re-published already passed it when it was first
        activated, and the corpus is part of the code, not of the bundle.
        """
        actor, refusal = _policy_actor(request)
        if actor is None or session_factory is None or policy_publishing is None:
            return refusal or _refuse_activation("Publication is unavailable.", status=503)
        if not serial.isdigit():
            return _refuse_activation("Choose a published serial to roll back to.", status=400)
        try:
            async with session_factory() as session:
                row = await bundle_store.republish(
                    session,
                    source_serial=int(serial),
                    signing_key=policy_publishing.signing_key,
                    activated_by=actor,
                    now=now(),
                    publisher=policy_publisher,
                )
        except bundle_store.BundleNotFound:
            return _refuse_activation(f"No bundle has serial {serial}.", status=404)
        return HTMLResponse(
            content=(
                f'<div class="alert success">Rolled back: serial {serial} re-published as '
                f"<strong>{row.version}</strong> (serial {row.serial}). Connected PEPs load it "
                f"on their next sync.</div>"
            ),
            status_code=200,
        )

    # ---- the demo driver: start a task, spawn agents under it, drive them ---------
    #
    # Every other console page inspects a scenario something else already ran. This is the
    # one place a human starts one. Mounted only when the control plane holds both halves
    # of the root keypair: without them nothing here could mint, and a page whose only
    # button fails is worse than a page that says why it is unavailable.

    def _run_page(
        request: Request,
        *,
        error: str | None = None,
        notice: str | None = None,
        last_call: str | None = None,
        active_task: str = "",
    ) -> HTMLResponse:
        # The banner for the last call through the PEP: this request's, else the session's.
        # A console with no database has no session middleware, and `request.session` then
        # raises — which took the whole page down rather than the banner.
        if last_call is None and notice is None and "session" in request.scope:
            last_call = request.session.get("last_call")
        return templates.TemplateResponse(
            request=request,
            name="run.html",
            context={
                "active": "run",
                "registry_ready": registry is not None,
                "tasks": [t.as_dict() for t in registry.list_tasks()] if registry else [],
                "scopes": list(GRANTABLE_SCOPES),
                "error": error,
                "notice": notice,
                "last_call": last_call,
                "active_task": active_task,
                "pep_url": pep_url,
            },
        )

    @app.get("/run", response_class=HTMLResponse)
    async def get_run(request: Request) -> HTMLResponse:
        """The task driver: name the work, set the ceiling, then delegate and watch."""
        return _run_page(request)

    @app.post("/run/task", response_class=HTMLResponse)
    async def post_run_task(
        request: Request,
        description: str = Form(...),
        budget: str = Form(...),
        scopes: list[str] = Form(default=[]),  # noqa: B008 — FastAPI reads it, never mutates
        principal_id: str = Form(default="kc:11111111-1111-1111-1111-111111111111"),
    ) -> HTMLResponse:
        """Issue a mandate for a new task, with its ceiling as the pool, and mint the task under it.

        APICTA-02 Part C. With a database, a task is its own mandate (`db.mandates.create`):
        its pool is the ceiling typed here, announced so every PEP readies it. That makes this
        form something that creates budget, so it takes what `POST /v1/mandates` takes — a
        signed-in approver, who becomes the principal; the form's `principal_id` is ignored.
        The form is validated *before* anything is issued, so a typo leaves no orphan pool.
        Without a database nothing can be issued, and the task falls back to the demo mandate.
        """
        if registry is None:
            return _run_page(request, error="Task creation is not configured on this deployment.")
        try:
            ceiling = Decimal(budget)
            summary = registry.validate(
                description=description, budget=ceiling, scopes=frozenset(scopes)
            )
        except (TaskRegistryError, InvalidOperation) as exc:
            return _run_page(request, error=str(exc))

        mandate_id, task_id = DEMO_MANDATE_ID, None
        if session_factory is not None and escalation_settings is not None:
            signed_in = request.session.get("principal_id")
            if not signed_in:
                return _run_page(
                    request,
                    error=(
                        "Sign in as an approver to start a task: it issues a mandate with "
                        "its own budget."
                    ),
                )
            if signed_in not in escalation_settings.approvers:
                return _run_page(
                    request,
                    error=(f"{signed_in} is not an approver, and starting a task issues budget."),
                )
            principal_id = str(signed_in)
            instant = now()
            async with session_factory() as session:
                issued = await mandate_store.create(
                    session,
                    mandate_id=uuid.uuid4(),
                    task_id=uuid.uuid4(),
                    principal_id=principal_id,
                    spend_total=ceiling,
                    expires_at=instant + TASK_TTL,
                    now=instant,
                    publisher=mandate_publisher,
                )
            mandate_id, task_id = issued.mandate_id, issued.task_id
        created = registry.create_task(
            description=summary,
            budget=ceiling,
            scopes=frozenset(scopes),
            principal_id=principal_id,
            ttl=TASK_TTL,
            mandate_id=mandate_id,
            task_id=task_id,
        )
        return _run_page(request, active_task=str(created.task_id))

    @app.post("/run/agent", response_class=HTMLResponse)
    async def post_run_agent(
        request: Request,
        task_id: str = Form(...),
        parent_id: str = Form(...),
        agent_id: str = Form(...),
        role: str = Form(...),
        ceiling: str = Form(...),
        scopes: list[str] = Form(default=[]),  # noqa: B008 — see above
    ) -> HTMLResponse:
        """Attenuate a parent's token into a strictly narrower child."""
        if registry is None:
            return _run_page(request, error="Task creation is not configured on this deployment.")
        try:
            spawned = registry.spawn_agent(
                task_id=uuid.UUID(task_id),
                parent_id=parent_id,
                agent_id=agent_id,
                role=role,
                scopes=frozenset(scopes),
                ceiling=Decimal(ceiling),
            )
        except (TaskRegistryError, InvalidOperation, ValueError) as exc:
            return _run_page(request, error=str(exc), active_task=task_id)
        # Gap 42: a spawn used to leave the previous call's banner up, with no word that it
        # had worked. Say so, with the chain the new token actually carries.
        if "session" in request.scope:
            request.session.pop("last_call", None)
        return _run_page(
            request,
            notice=(
                f"Spawned {spawned.agent_id} under {parent_id}. It holds "
                f"{describe_chain(spawned.chain)}."
            ),
            active_task=task_id,
        )

    @app.post("/run/call", response_class=HTMLResponse)
    async def post_run_call(
        request: Request,
        task_id: str = Form(...),
        agent_id: str = Form(...),
        action: str = Form(...),
        amount: str = Form(default="1000.0000"),
    ) -> HTMLResponse:
        """Send one request through the PEP as the chosen agent, and report what it said.

        The point of the page: the operator picks an agent and an action, and the
        enforcement point answers. A refusal is the interesting outcome, so the reason code
        is what gets rendered, not the upstream body.
        """
        if registry is None:
            return _run_page(request, error="Task creation is not configured on this deployment.")
        try:
            token = registry.token_for(uuid.UUID(task_id), agent_id)
        except (TaskRegistryError, ValueError) as exc:
            return _run_page(request, error=str(exc), active_task=task_id)

        request_args: dict[str, Any] = {"headers": {"Authorization": f"Bearer {token}"}}
        if action == "pay":
            request_args |= {
                "method": "POST",
                "url": f"{pep_url}/proxy/payments",
                "json": {"amount": amount, "recipient": {"account_id": "acct_9001"}},
            }
        elif action == "read-invoice":
            request_args |= {"method": "GET", "url": f"{pep_url}/proxy/invoices/inv_001"}
        elif action == "read-vendor":
            request_args |= {"method": "GET", "url": f"{pep_url}/proxy/vendors/ven_01"}
        else:
            return _run_page(request, error=f"unknown action {action!r}", active_task=task_id)

        def reason_of(response: httpx.Response) -> str:
            try:
                return str(response.json().get("reason_code", "OK"))
            except (ValueError, AttributeError):
                return "OK"

        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                response = await client.request(**request_args)
                # A new task's first request can reach a PEP before its pool exists; the PEP
                # creates it as it refuses (ADR-078). One retry, so the operator sees the
                # authorization decision rather than the setup (APICTA-02 Part C).
                if response.status_code == 429 and reason_of(response) == "LEASE_UNAVAILABLE":
                    await asyncio.sleep(0.5)
                    response = await client.request(**request_args)
            outcome = f"{response.status_code} {reason_of(response)}"
        except httpx.HTTPError as exc:
            # The PEP being unreachable is an operator problem, not an authorization one.
            # Saying which it was keeps the page honest about what it just proved.
            outcome = f"could not reach the enforcement point: {exc}"

        last_call = f"{agent_id} · {action} → {outcome}"
        if "session" in request.scope:
            request.session["last_call"] = last_call
        return _run_page(request, last_call=last_call, active_task=task_id)

    return app


def create_app_from_env() -> FastAPI:
    """Build the control plane from environment variables — the deployment entry point.

    T-056. A container runs this as a uvicorn factory:

        uvicorn agentiam_controlplane.app:create_app_from_env --factory --host 0.0.0.0

    **This is not `app` below, and the difference matters.** `app` is `create_app()` with
    no arguments — no database, so no escalation router, no revocation router, no session
    middleware and no login. That is correct for the Cedar authoring console (T-027) and
    is what `tests/unit/test_controlplane_ui.py` drives, but pointing a deployment at it
    yields a control plane that silently cannot approve an escalation or revoke a token.

    What is required versus optional follows the shape the rest of the package already
    uses. `ControlPlaneSettings.from_env()` is **required** and raises if the signing key,
    the approver allowlist or the session secret is missing — a control plane that booted
    without them would accept an approval it could not mint a token for, and only find out
    when a human clicked the button. The database URL is **optional**: without it the app
    still boots and `/readyz` reports `database: false`, because the console is useful
    without one and a misconfigured deployment should be diagnosable through the endpoint
    that reports the problem rather than through a crash loop. OIDC is optional as a
    *whole* — but `OIDCSettings.from_env()` raises on a partial configuration, so the
    dangerous middle state (login routes that exist and cannot complete a flow) is refused
    at boot rather than discovered at the redirect.

    Raises:
        ValueError: A required `AGENTIAM_CONTROLPLANE_*` variable is missing or malformed,
            or OIDC is partially configured.
    """
    import os

    from agentiam_controlplane.db.base import make_engine, make_session_factory
    from agentiam_controlplane.settings import (
        AuditSigningSettings,
        ControlPlaneSettings,
        DemoLoginSettings,
        OIDCSettings,
        PolicyPublishingSettings,
    )

    settings = ControlPlaneSettings.from_env()

    # `DATABASE_URL` is the fallback because that is the name `alembic.ini` and
    # `.env.example` already use; a deployment that sets only that must not come up
    # database-less without saying so.
    database_url = os.environ.get("AGENTIAM_CONTROLPLANE_DATABASE_URL") or os.environ.get(
        "DATABASE_URL"
    )
    session_factory = make_session_factory(make_engine(database_url)) if database_url else None

    # Absent entirely means "login not wired"; partially present raises inside `from_env`.
    oidc_settings = (
        OIDCSettings.from_env()
        if any(
            os.environ.get(f"AGENTIAM_CONTROLPLANE_OIDC_{name}")
            for name in ("ISSUER", "CLIENT_ID", "CLIENT_SECRET")
        )
        else None
    )

    # Off unless explicitly switched on, and inert when OIDC is configured. `from_env`
    # returns `None` for absent/empty/`0`/`false`/`no` — see `DemoLoginSettings`.
    demo_login_settings = DemoLoginSettings.from_env()

    redis_url = os.environ.get("AGENTIAM_CONTROLPLANE_REDIS_URL")
    revocation_publisher = None
    policy_publisher = None
    mandate_publisher = None
    if redis_url:
        from redis.asyncio import Redis

        from agentiam_controlplane.db.mandates import RedisMandatePublisher
        from agentiam_controlplane.db.policy_bundles import RedisPolicyPublisher
        from agentiam_controlplane.db.revocation_publisher import RedisRevocationPublisher

        # One client, three channels: the same "one pool for the process" reasoning.
        redis_client = Redis.from_url(redis_url)
        revocation_publisher = RedisRevocationPublisher(redis_client)
        policy_publisher = RedisPolicyPublisher(redis_client)
        mandate_publisher = RedisMandatePublisher(redis_client)

    return create_app(
        session_factory=session_factory,
        escalation_settings=settings,
        oidc_settings=oidc_settings,
        demo_login_settings=demo_login_settings,
        revocation_publisher=revocation_publisher,
        mandate_publisher=mandate_publisher,
        # Spec 04 §4.6 prescribes `REAP() # background, every TTL/4`, and until now
        # nothing anywhere called it outside a test: not this module, not
        # `scripts/pep_service.py`, not `serve_pep.py`, not either compose file, not
        # `deploy/k3s/` (STATUS gap 27, found by grepping every non-test call site). A
        # lease stranded by a crash or a SIGKILL therefore stayed `leased` and
        # unavailable — not lost, since `committed` is untouched, but never reclaimed.
        #
        # It belongs here rather than in the PEP for two reasons: the ledger is this
        # service's, and a PEP that died is exactly the one that cannot reap its own lease.
        reaper_interval_s=_reaper_interval_s(),
        bdt_per_usd=_bdt_per_usd(),
        policy_publishing=PolicyPublishingSettings.from_env(),
        policy_publisher=policy_publisher,
        # BC-06, spec 12: off without a key, which is visible as 503 on /v1/custody.
        audit_signing=AuditSigningSettings.from_env(),
        compile_timeout_s=_compile_timeout_s(),
        compiler_offline=os.environ.get("AGENTIAM_CONTROLPLANE_COMPILER_OFFLINE", "")
        .strip()
        .lower()
        in {"1", "true", "yes", "on"},
        routes=_routes(),
    )


#: The console-only app: no database, no auth, no escalations. Imported by T-027's UI
#: tests. **Not a deployment entry point** — use `create_app_from_env()` for that.
app = create_app()
