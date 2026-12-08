"""The PEP as a deployable service — T-056, `PLAN.md` §9 T-056.

This is the composition root a container runs. It is not `serve_pep.py`, and the split is
deliberate rather than duplication for its own sake:

* **`serve_pep.py` (T-053)** is the load-test harness. It generates an ephemeral root
  keypair per run, mints a mandate, seeds a budget row, hardcodes a two-line policy and a
  pool sized so a 500 RPS run cannot exhaust it. Its own docstring calls itself *"the shape
  T-056's deployment artifacts will want"* — the shape, not the thing. What it must *not*
  differ on is the work done per request: `docs/benchmarks/performance.md` is a claim about
  this file's overhead, measured through that one. It drifted once — the harness hardcoded
  its principal and read no caveats while this file did both (ADR-057) — and the two are
  back in step. A change here that adds work to the request path belongs there too.
* **This file** takes every one of those from configuration, seeds nothing, mints nothing,
  and refuses to start if anything it needs to enforce with is absent.

**Why `scripts/` and not `agentiam_pep`.** An assembled PEP needs the ledger
(`ACQUIRE`/`RELEASE`), the audit sink and the settlement sink — all three in
`agentiam_controlplane.db`. The `agentiam-pep` *package* deliberately never imports
`agentiam_controlplane`: every mention inside it is a docstring, and the sinks are declared
as structural `Protocol`s precisely so the two stay independent deployables (ADR-043 pt 4,
ADR-051 pt 4). Adding the dependency to move this inside the package would invert the
architecture. A composition root is the one component allowed to know about both, so it
lives at the repository layer.

**What this wires that nothing had wired before.** Checked against the running code rather
than assumed:

* `RedisRevocationSet` (T-038/T-039) had **never been constructed outside a test**. Both
  reference assemblies — `serve_pep.py` and `tests/chaos/pepstack.py` — use
  `InMemoryRevocationSet()`, which never revokes anything. So the push/pull consumer and
  the Bloom filter measured for NFR-4 had never run in an assembled PEP. **Required**,
  not defaulted: an in-memory revocation set is a PEP that cannot be told to stop
  trusting a stolen token, which is INV-10 enforced by nothing.
* `RuleBasedDriftOracle` (T-032/T-036) had been wired only by a chaos-test helper.
  **Optional**, not required, and for a different reason than revocation: `decide()`'s
  own contract is that `drift=None` means *no assessment*, not a failure (spec 06 §2.1 —
  an oracle failure is advisory, never fatal, which is the opposite posture from
  revocation). Configuring `AGENTIAM_PEP_OLLAMA_URL` wires a real
  `RuleBasedDriftOracle`; leaving it unset is a legitimate, safe configuration and
  `Service.drift_oracle` reports which one is in effect rather than leaving it to be
  inferred.

**Policy is a signed bundle read from disk, verified, and used directly** — not through
`PolicyCache`. That looks like the wrong choice and is not. `PolicyCache` adds staleness
(`POLICY_BUNDLE_STALE`), rollback protection and hot reload, all of which need something
to *publish* a newer bundle; no such service exists (ADR-039 — the console's
`DummyBundleStore` is still a stub). Wired against a file loaded once at boot, its
staleness clock would fire after `max_staleness` (300 s by default) and the PEP would begin
refusing every request five minutes after starting. The signature check is what actually
carries T-025's guarantee here, and it is applied directly. See ADR-056; the consequence —
that `POLICY_BUNDLE_STALE` is unreachable in this configuration — is recorded as a gap
rather than left for a reader of spec 09 §7 to discover.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

# `python scripts/pep_service.py` puts `scripts/` at sys.path[0], not the repo root;
# pytest's `pythonpath = ["."]` only applies under pytest. Same bootstrap as
# `generate_evidence_pack.py`, and for the same reason.
_REPO_ROOT: Final = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Sequence

    from biscuit_auth import PublicKey
    from fastapi import FastAPI

    from agentiam_core.bundles import PolicyBundle
    from agentiam_core.decision import DriftOracle
    from agentiam_core.models import BudgetDimension
    from agentiam_core.tokens import VerifiedToken
    from agentiam_pep.config import PepSettings
    from agentiam_pep.mandate_watch import MandateWatch
    from agentiam_pep.pipeline import Pipeline
    from agentiam_pep.policy import AgentPrincipal, CedarEngine
    from agentiam_pep.policy_cache import PolicyCache
    from agentiam_pep.policy_sync import PolicySync
    from agentiam_pep.pool import LeaseGrant, LeasePoolRegistry
    from agentiam_pep.taint import TaintTracker

logger = logging.getLogger(__name__)

ENV_PREFIX: Final = "AGENTIAM_PEP_"

#: Lease sizing. Spec 04 §12's defaults; adaptive sizing is T-015 and deferred.
DEFAULT_LEASE_SIZE: Final = Decimal("5000.0000")
#: Spec 04 §12: an adaptive lease covers this much observed spend.
DEFAULT_LEASE_HORIZON_S: Final = 30.0
DEFAULT_LEASE_TTL_S: Final = 60.0
#: A *fraction* of the lease, not an absolute amount — `PoolSettings` rejects anything
#: outside [0, 1). Measured against the real constructor rather than assumed.
DEFAULT_LOW_WATER: Final = Decimal("0.25")

#: The Cedar role an agent gets when the deployment's role map does not name it. The *least*
#: privileged thing the shipped corpus recognises, deliberately: an agent the organization
#: has said nothing about must not land on the side of a `role == "senior"` guard that grants.
DEFAULT_ROLE: Final = "agent"
#: ADR-095: how long one ledger statement may wait for its answer. The same value as
#: `agentiam_controlplane.db.base.DEFAULT_LEDGER_COMMAND_TIMEOUT_S`, which a unit test pins;
#: repeated here because this module imports nothing but the standard library at load.
DEFAULT_LEDGER_TIMEOUT_S: Final = 5.0


class ServiceConfigError(RuntimeError):
    """The service cannot be assembled from the configuration it was given."""


def _require(name: str) -> str:
    """Read a required variable, naming it in the error so a container log is actionable."""
    value = os.environ.get(name, "").strip()
    if not value:
        raise ValueError(f"{name} is required and is unset or empty")
    return value


def _decimal_env(name: str, default: Decimal) -> Decimal:
    """Read an optional positive-decimal setting, refusing anything that is not one.

    Unset means the default. Set-but-unparseable is an error rather than a silent fall
    back to the default: a typo in a lease size would otherwise take effect as "the number
    you did not write", and the whole point of this module is that a misconfigured PEP
    refuses to start rather than looking like it enforces.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = Decimal(raw)
    except ArithmeticError as exc:
        raise ValueError(f"{name} is not a decimal number: {raw!r}") from exc
    if value <= 0:
        raise ValueError(f"{name} must be greater than zero, got {raw!r}")
    return value


def _optional_positive_float(name: str) -> float | None:
    """Read an optional positive number of seconds. Unset means "use the default".

    Same stance as `_decimal_env`: set-but-unusable refuses to start rather than falling
    back, because a typo would otherwise take effect as a value nobody wrote.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} is not a number: {raw!r}") from exc
    if not value > 0 or value == float("inf"):
        raise ValueError(f"{name} must be a finite number greater than zero, got {raw!r}")
    return value


def _optional_decimal(name: str) -> Decimal | None:
    """`_decimal_env` with no default: unset means "not configured"."""
    return _decimal_env(name, Decimal(0)) if os.environ.get(name, "").strip() else None


def _flag(name: str) -> bool:
    """Read an on/off setting. Unset is off; anything but a recognised spelling refuses."""
    raw = os.environ.get(name, "").strip().lower()
    if raw in ("", "0", "false", "no", "off"):
        return False
    if raw in ("1", "true", "yes", "on"):
        return True
    raise ValueError(f"{name} must be true or false, got {raw!r}")


def _optional_path(name: str) -> Path | None:
    """Read an optional path setting. Unset or empty means the feature is not configured.

    Deliberately *not* validated here: a path that does not exist is caught by the loader
    that reads it, which can say what the file was for.
    """
    raw = os.environ.get(name, "").strip()
    return Path(raw) if raw else None


def _mandate_id() -> uuid.UUID:
    """Parse `AGENTIAM_PEP_MANDATE_ID`, refusing anything that is not a UUID."""
    raw = _require(f"{ENV_PREFIX}MANDATE_ID")
    try:
        return uuid.UUID(raw)
    except ValueError as exc:
        raise ValueError(f"{ENV_PREFIX}MANDATE_ID is not a valid UUID: {raw!r}") from exc


@dataclass(frozen=True, slots=True)
class ServiceSettings:
    """Everything the deployed PEP needs, all of it from the environment.

    Nothing here has a fallback that would let the service start in a state where it
    looks like it is enforcing and is not. That is the whole difference between this and
    the load-test harness.
    """

    pep: PepSettings
    pep_id: str
    database_url: str
    redis_url: str
    #: Where the pull backstop reads `GET /v1/revocations?since=seq`. Required, not
    #: optional: spec 07 §5.2 makes pull the *correctness* path and push the latency
    #: optimisation — "a deployment could delete the Redis channel entirely and still be
    #: correct, only slower. The reverse is not true."
    control_plane_url: str
    #: **The boot mandate**, whose pool is primed in the lifespan. Since APICTA-02 a PEP serves a
    #: pool per mandate (`LeasePoolRegistry`): any other mandate's pool is created when the
    #: control plane announces it or when its first token arrives (ADR-078). Until then this
    #: was the *only* mandate a process could enforce budget for (gap 25, ADR-056).
    mandate_id: uuid.UUID
    root_public_keys_hex: tuple[str, ...]
    policy_bundle_path: Path
    policy_bundle_sig_path: Path
    policy_public_key_hex: str
    routes_path: Path
    lease_size: Decimal = DEFAULT_LEASE_SIZE
    #: Spec 04 §12's adaptive sizing (BC-03). Off by default: fixed `lease_size` stays the
    #: deployed behaviour until `docs/benchmarks/lease-sizing.md` says otherwise.
    lease_adaptive: bool = False
    lease_min: Decimal | None = None
    lease_max: Decimal | None = None
    lease_horizon_s: float = DEFAULT_LEASE_HORIZON_S
    lease_ttl_s: float = DEFAULT_LEASE_TTL_S
    low_water: Decimal = DEFAULT_LOW_WATER
    #: How long an escalation this PEP opens stays actionable. `None` keeps
    #: `PipelineSettings`' own default (15 minutes) — right for a real approver on call, too
    #: short for a demo queue opened well before anyone looks at it.
    escalation_ttl_s: float | None = None
    #: Every statement on the ledger connection fails after this long rather than waiting
    #: for an answer that may never come (ADR-095, found by CH-6). A dead connection then
    #: costs one failed call, not a PEP that denies until TCP keepalive notices.
    ledger_timeout_s: float = DEFAULT_LEDGER_TIMEOUT_S
    #: What `principal.role` a Cedar policy sees. Configuration, deliberately, and *not* the
    #: `role` fact in the token's attenuation block — that one is written by the delegating
    #: parent, and spec 01 §6.1 assigns it to the console and the audit trail. A Cedar bundle
    #: that grants on `principal.role` is asking what the *organization* says this agent is,
    #: and a delegating agent is not the organization. ADR-057; `principal_for` has the
    #: attack this closes. The parent's claim still reaches the console, as
    #: `AgentPrincipal.declared_role` and `DecisionRecord.role`.
    default_role: str = DEFAULT_ROLE
    #: Per-agent overrides of `default_role`, read from
    #: `AGENTIAM_PEP_ROLE_ASSIGNMENTS_PATH`. `None` when the deployment mounts no file, in
    #: which case every agent gets `default_role` — the behaviour this setting replaced.
    #:
    #: **Keyed by delegation path, not by agent id**, `"agt-payer/agt-settlement"`, root-first
    #: and `/`-separated, with `""` for the root token itself. A bare id would be worthless:
    #: ids are written by the delegating parent, so any agent could name a child `agt-payer`
    #: and collect its role. A path can only be forged by an agent already on it — see
    #: `agentiam_core.datalog.chain_identity` for the argument and its one residual.
    #:
    #: **Still organization-asserted, which is the whole of ADR-057's requirement.** The ADR
    #: rules out the `role` fact in the token's attenuation block because a delegating parent
    #: is not the organization; it does not require any particular organization-side
    #: mechanism, and configuration mounted by the operator has always been the one this
    #: deployment has. What it could not do until now is say *different things about
    #: different agents*: one process-wide constant makes a policy that discriminates on
    #: `principal.role` always-on or always-off, never discriminating, so the shipped
    #: corpus's own intent — a worker paying through a critical tool refused, a senior
    #: allowed — was inexpressible. A file keyed by agent is the smallest change that lets
    #: configuration state the truth it already owns.
    #:
    #: It is not the issuance service (`STATUS.md` gap 7, ADR-039). Roles here are static
    #: until an operator edits the file and restarts; nothing rotates, expires, or attests
    #: them. That service is still the answer for a deployment whose agent population
    #: changes without a redeploy.
    role_assignments_path: Path | None = None
    #: Where `RuleBasedDriftOracle` reaches an embedding model. `None` disables drift
    #: entirely — a legitimate configuration, not a degraded one (spec 06 §2.1).
    ollama_url: str | None = None
    #: How long one request may wait for the embedding model before its drift score is
    #: "not assessed" (APICTA-07). `None` keeps `drift.DEFAULT_ASSESS_TIMEOUT_S`, which is
    #: measured; see its comment. Read from `AGENTIAM_PEP_DRIFT_EMBED_TIMEOUT_MS`.
    drift_embed_timeout_ms: float | None = None
    #: How often the PEP fetches the control plane's current policy bundle regardless of
    #: pushes (spec 05 §5.7.4). `AGENTIAM_PEP_POLICY_PULL_INTERVAL_S`.
    policy_pull_interval_s: float = 30.0
    #: How long a bundle may go unconfirmed before the PEP refuses with
    #: `POLICY_BUNDLE_STALE` (spec 05 §5.3). `AGENTIAM_PEP_POLICY_MAX_STALENESS_S`.
    policy_max_staleness_s: float = 300.0
    #: Spec 13 §3: the most of one source response buffered for the taint index.
    #: `AGENTIAM_PEP_TAINT_MAX_BODY_BYTES`, 256 KiB by default.
    taint_max_body_bytes: int = 256 * 1024
    #: Spec 13 §7: the backstop pull of every task's shared reads.
    #: `AGENTIAM_PEP_TAINT_PULL_INTERVAL_S`, 15 s by default.
    taint_pull_interval_s: float = 15.0
    #: Spec 13 §7: past this since the last good pull, a sink request escalates with
    #: `TAINT_UNKNOWN`. `AGENTIAM_PEP_TAINT_MAX_STALENESS_S`, 60 s by default.
    taint_max_staleness_s: float = 60.0

    @classmethod
    def from_env(cls) -> ServiceSettings:
        """Build from `AGENTIAM_PEP_*`.

        Raises:
            ValueError: Any required variable is unset, empty, or malformed. The message
                names the variable, because the first reader of it is a container log.
        """
        from agentiam_pep.config import PepSettings

        keys_raw = _require(f"{ENV_PREFIX}ROOT_PUBLIC_KEYS")
        keys = tuple(part.strip() for part in keys_raw.split(",") if part.strip())
        for key in keys:
            # Validated here rather than at first use: a malformed root key means no token
            # can ever verify, and finding that out on the first request is finding out
            # too late.
            if len(key) != 64 or any(c not in "0123456789abcdefABCDEF" for c in key):
                raise ValueError(
                    f"{ENV_PREFIX}ROOT_PUBLIC_KEYS entry {key!r} is not 32 bytes of hex"
                )

        return cls(
            pep=PepSettings.from_env(),
            pep_id=os.environ.get(f"{ENV_PREFIX}ID", "").strip() or "pep-1",
            database_url=_require(f"{ENV_PREFIX}DATABASE_URL"),
            redis_url=_require(f"{ENV_PREFIX}REDIS_URL"),
            control_plane_url=_require(f"{ENV_PREFIX}CONTROL_PLANE_URL"),
            mandate_id=_mandate_id(),
            root_public_keys_hex=keys,
            policy_bundle_path=Path(_require(f"{ENV_PREFIX}POLICY_BUNDLE_PATH")),
            policy_bundle_sig_path=Path(_require(f"{ENV_PREFIX}POLICY_BUNDLE_SIG_PATH")),
            policy_public_key_hex=_require(f"{ENV_PREFIX}POLICY_PUBLIC_KEY"),
            routes_path=Path(_require(f"{ENV_PREFIX}ROUTES_PATH")),
            role_assignments_path=_optional_path(f"{ENV_PREFIX}ROLE_ASSIGNMENTS_PATH"),
            # Read here for the first time. `default_role`'s own docstring called it
            # configuration and `serve_pep.py` names the variable in a comment, but nothing
            # ever looked it up — so the one role the deployed PEP could assert was the
            # dataclass default, and no deployment could change it.
            default_role=os.environ.get(f"{ENV_PREFIX}DEFAULT_ROLE", "").strip() or DEFAULT_ROLE,
            ollama_url=os.environ.get(f"{ENV_PREFIX}OLLAMA_URL", "").strip() or None,
            drift_embed_timeout_ms=_optional_positive_float(f"{ENV_PREFIX}DRIFT_EMBED_TIMEOUT_MS"),
            policy_pull_interval_s=_optional_positive_float(f"{ENV_PREFIX}POLICY_PULL_INTERVAL_S")
            or 30.0,
            policy_max_staleness_s=_optional_positive_float(f"{ENV_PREFIX}POLICY_MAX_STALENESS_S")
            or 300.0,
            ledger_timeout_s=_optional_positive_float(f"{ENV_PREFIX}LEDGER_TIMEOUT_S")
            or DEFAULT_LEDGER_TIMEOUT_S,
            # Every other setting here reads an override and this one did not, so the
            # 5,000 default was the hard ceiling on any single payment a deployed PEP
            # could authorize — a request larger than the lease is refused with
            # LEASE_UNAVAILABLE and retrying never helps, because a top-up refills to
            # the lease size rather than to cover the request. Measured: three
            # attempts three seconds apart, all 429, against a 500,000 mandate.
            lease_size=_decimal_env(f"{ENV_PREFIX}LEASE_SIZE", DEFAULT_LEASE_SIZE),
            lease_adaptive=_flag(f"{ENV_PREFIX}LEASE_ADAPTIVE"),
            lease_min=_optional_decimal(f"{ENV_PREFIX}LEASE_MIN"),
            lease_max=_optional_decimal(f"{ENV_PREFIX}LEASE_MAX"),
            lease_horizon_s=_optional_positive_float(f"{ENV_PREFIX}LEASE_HORIZON_S")
            or DEFAULT_LEASE_HORIZON_S,
            escalation_ttl_s=_optional_positive_float(f"{ENV_PREFIX}ESCALATION_TTL_S"),
            taint_max_body_bytes=int(
                _optional_positive_float(f"{ENV_PREFIX}TAINT_MAX_BODY_BYTES") or 256 * 1024
            ),
            taint_pull_interval_s=_optional_positive_float(f"{ENV_PREFIX}TAINT_PULL_INTERVAL_S")
            or 15.0,
            taint_max_staleness_s=_optional_positive_float(f"{ENV_PREFIX}TAINT_MAX_STALENESS_S")
            or 60.0,
        )


def load_policy_cache(settings: ServiceSettings, *, now: Callable[[], datetime]) -> PolicyCache:
    """The boot bundle in a `PolicyCache` — what the deployed PEP enforces (APICTA-01).

    The same file, the same strict reader and the same signature check as `load_policy`, but
    loaded into the cache `PolicySync` keeps current, so a bundle published later replaces this
    one without a restart and an unchanged one is confirmed rather than going stale (spec 05
    §5.7.4). The cache takes each bundle's own tool catalogue (spec 05 §5.6).

    Raises:
        ServiceConfigError: Unreadable, malformed, unverifiable, or unparseable — fail closed
            at boot, as before.
    """
    from agentiam_core.bundles import public_key_from_hex
    from agentiam_pep.policy_cache import BundleRejected, PolicyCache

    bundle, signature = _read_boot_bundle(settings)
    try:
        public_key = public_key_from_hex(settings.policy_public_key_hex)
    except ValueError as exc:
        raise ServiceConfigError(f"policy public key is malformed: {exc}") from exc
    cache = PolicyCache(
        public_key=public_key,
        max_staleness=timedelta(seconds=settings.policy_max_staleness_s),
        now=now,
    )
    try:
        cache.load(bundle, signature)
    except BundleRejected as exc:
        raise ServiceConfigError(f"policy bundle refused at boot: {exc}") from exc
    return cache


def _read_boot_bundle(settings: ServiceSettings) -> tuple[PolicyBundle, bytes]:
    """Read the boot bundle file and its signature with the shared reader."""
    import json

    from agentiam_core.bundles import BundleWireError, bundle_from_file

    try:
        payload = json.loads(settings.policy_bundle_path.read_text(encoding="utf-8"))
        signature = settings.policy_bundle_sig_path.read_bytes()
    except OSError as exc:
        raise ServiceConfigError(f"cannot read the policy bundle: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ServiceConfigError(f"policy bundle is not valid JSON: {exc}") from exc
    try:
        return bundle_from_file(payload, signature), signature
    except BundleWireError as exc:
        raise ServiceConfigError(f"policy bundle file is malformed: {exc}") from exc


def load_policy(settings: ServiceSettings) -> CedarEngine:
    """Read the bundle, verify its signature, and build the engine.

    Raises:
        ServiceConfigError: The bundle is unreadable, its signature does not verify, or
            its Cedar does not parse. Every one of those is fail-closed at boot.
    """
    from agentiam_core.bundles import BundleSignatureError, public_key_from_hex, verify_bundle
    from agentiam_pep.policy import CedarEngine, PolicyBundleError

    # The one shared reader (`bundle_from_file`), strict about every signed field — the
    # catalogue included, so a tampered `sensitivity` is a boot failure rather than a silently
    # disarmed forbid. It used to rebuild the bundle field by field here, and would have
    # verified a different bundle the moment bootstrap began signing `created_at`.
    bundle, signature = _read_boot_bundle(settings)

    try:
        verify_bundle(bundle, signature, public_key_from_hex(settings.policy_public_key_hex))
    except (BundleSignatureError, ValueError) as exc:
        # Deliberately not "load it anyway and warn": an unverified bundle is an
        # authorization layer anyone with disk access can rewrite.
        raise ServiceConfigError(f"policy bundle signature did not verify: {exc}") from exc

    try:
        # No `tools=`: the engine takes the catalogue from the bundle it was just handed, so
        # the deployed PEP cannot be running a policy about `resource.sensitivity` against a
        # catalogue that never arrived. It was, for as long as this call passed neither — and
        # both resource-attribute rules in the shipped bundle were inert with nothing saying
        # so, because `_UNKNOWN_TOOL` answers every lookup with the safe end of every axis.
        return CedarEngine(bundle)
    except PolicyBundleError as exc:
        raise ServiceConfigError(f"policy bundle does not parse: {exc}") from exc


def load_role_assignments(settings: ServiceSettings) -> dict[str, str]:
    """Read the organization's per-agent role assignments. `{}` when none are configured.

    Raises:
        ServiceConfigError: The file is unreadable, is not a JSON object, or maps an agent to
            something that is not a string. Fail-closed at boot, like every other loader
            here: a role map that half-loaded would grant or withhold authority by accident,
            and the accident is invisible from the outside — every request still returns a
            decision.
    """
    import json

    path = settings.role_assignments_path
    if path is None:
        return {}

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ServiceConfigError(f"cannot read the role assignments: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ServiceConfigError(f"role assignments are not valid JSON: {exc}") from exc

    if not isinstance(payload, dict):
        raise ServiceConfigError(
            f"role assignments must be a JSON object of delegation path to role, not "
            f"{type(payload).__name__}"
        )
    for path, role in payload.items():
        if not isinstance(role, str) or not role:
            raise ServiceConfigError(
                f"role assignment for {path!r} is {role!r}; a role is a non-empty string"
            )

    _refuse_widening_roles(payload)
    return dict(payload)


def _refuse_widening_roles(assignments: dict[str, str]) -> None:
    """Refuse a map where a descendant holds a role its ancestor does not.

    The one residual in `chain_identity`'s argument, made unreachable. An agent can forge any
    path that *extends* its own, so if `agt-payer` is `agent` while `agt-payer/agt-settlement`
    is `senior`, `agt-payer` reaches `senior` by minting a child it names `agt-settlement`.
    Refusing the shape at boot is the only place this can be caught: at request time the
    forged chain is indistinguishable from the real one, because it *is* a real one.

    Roles are unordered here — this module knows nothing about what a Cedar bundle grants to
    which — so "wider" is read as "different from the ancestor's". That over-refuses a map
    that moves an agent sideways into an equally-privileged role, and the cost of that is an
    operator writing one more line. Under-refusing costs an escalation nobody can see.

    Raises:
        ServiceConfigError: A path's role differs from that of a configured ancestor.
    """
    for path, role in assignments.items():
        if not path:
            continue
        segments = path.split("/")
        for cut in range(1, len(segments)):
            ancestor = "/".join(segments[:cut])
            ancestor_role = assignments.get(ancestor)
            if ancestor_role is not None and ancestor_role != role:
                raise ServiceConfigError(
                    f"role assignment {path!r} is {role!r} but its ancestor {ancestor!r} is "
                    f"{ancestor_role!r}; an ancestor can mint any descendant path, so it "
                    f"would reach {role!r} regardless. Give the ancestor the same role, or "
                    f"leave the descendant unassigned."
                )


def _root_keys(settings: ServiceSettings) -> list[PublicKey]:
    """Decode the accepted root public keys, failing closed with an actionable message.

    `PublicKey.from_bytes` requires the algorithm explicitly — there is no `from_hex` —
    and it rejects any 32 bytes that are not a valid curve point. Measured against the
    installed `biscuit_auth`, not assumed. `from_env` already checked length and charset;
    this is where a well-formed-but-invalid key is caught, and it names the variable
    because the first reader of the error is a container log.
    """
    from biscuit_auth import Algorithm, PublicKey

    keys: list[PublicKey] = []
    for hexed in settings.root_public_keys_hex:
        try:
            # `biscuit-python`'s bundled stubs are stale: they declare
            # `from_bytes(cls, data)` and omit `Algorithm` entirely, while the runtime
            # requires the algorithm as a second argument (measured — a one-argument call
            # raises `TypeError: missing 1 required positional argument: 'alg'`). Same
            # stub-versus-runtime divergence ADR-021 records for `limits()`/`set_limits()`,
            # and handled the same way rather than by relaxing the strict-mypy config.
            keys.append(
                PublicKey.from_bytes(  # type: ignore[call-arg]
                    bytes.fromhex(hexed),
                    Algorithm.Ed25519,  # type: ignore[attr-defined]
                )
            )
        except ValueError as exc:
            raise ServiceConfigError(
                f"{ENV_PREFIX}ROOT_PUBLIC_KEYS entry {hexed!r} is not a valid "
                f"Ed25519 public key: {exc}"
            ) from exc
    return keys


class SessionLedger:
    """The real `ACQUIRE`/`RELEASE` over the configured DSN — spec 04 §4.1, §4.5.

    **An empty pool is `None`, not an exception.** The pool's `LedgerClient` contract
    returns `None` when the ledger has nothing left, and that `None` is what sets
    `mandate_exhausted` — the difference between `BUDGET_EXHAUSTED_MANDATE` ("the budget is
    spent") and `LEASE_UNAVAILABLE` ("this PEP's lease is empty, try again"). The ledger
    raises `LeaseUnavailableError` for the same outcome (rule 5). Nested inside
    `build_service` and untranslated, that exception escaped every top-up task — 1,131
    unretrieved task exceptions in one PEP during the first `make demo-conc` — and a spent
    mandate was reported as a lease that would come back. Only that error is translated:
    a dead database is not an empty pool.
    """

    def __init__(self, factory: Callable[[], Any]) -> None:
        """`factory` opens one `AsyncSession` per call, as `make_session_factory` does."""
        self._factory = factory

    async def acquire(
        self,
        *,
        mandate_id: uuid.UUID,
        dimension: BudgetDimension,
        requested: Decimal,
        pep_id: str,
        ttl: timedelta,
        now: datetime,
    ) -> LeaseGrant | None:
        """Lease up to `requested`, or `None` if the pool has nothing left to give."""
        from sqlalchemy.exc import NoResultFound

        from agentiam_controlplane.db import ledger as ledger_db
        from agentiam_controlplane.errors import LeaseCappedError, LeaseUnavailableError
        from agentiam_pep.errors import ShareCappedError, UnknownMandateError
        from agentiam_pep.pool import LeaseGrant

        try:
            async with self._factory() as session:
                lease = await ledger_db.acquire(
                    session,
                    mandate_id=mandate_id,
                    dimension=dimension.value,
                    requested=requested,
                    pep_id=pep_id,
                    ttl=ttl,
                    now=now,
                )
        except LeaseCappedError as exc:
            # Before `LeaseUnavailableError`, its base: the pool is not spent, this login has
            # drawn its share (BC-03, spec 04 §18.3). `None` would mark the mandate exhausted.
            raise ShareCappedError(str(exc)) from exc
        except LeaseUnavailableError:
            return None
        except NoResultFound as exc:
            # No budget row: a mandate nobody funded, which the pool must refuse rather than
            # retry as if the ledger were down (APICTA-02).
            raise UnknownMandateError(
                f"the ledger holds no budget for mandate {mandate_id}"
            ) from exc
        if lease is None or lease.granted <= 0:
            return None
        # Counted from `now`, when this PEP asked, on its own clock (spec 04 §9.4): the ledger
        # stamped the lease on its clock, and the two need not agree.
        return LeaseGrant.on_local_clock(
            id=lease.id,
            granted=lease.granted,
            granted_at=lease.granted_at,
            expires_at=lease.expires_at,
            sent_at=now,
            # Spec 14 §4: a witnessed budget's voucher, sent with the calls this lease funds.
            voucher=lease.voucher,
        )

    async def release(self, *, lease_id: uuid.UUID) -> None:
        """Return a lease's outstanding budget to the pool."""
        from agentiam_controlplane.db import ledger as ledger_db

        async with self._factory() as session:
            await ledger_db.release(session, lease_id=lease_id)


@dataclass(frozen=True, slots=True)
class Service:
    """The assembled object graph, exposed so tests can assert on the parts."""

    app: FastAPI
    revocation: object
    #: The cache `policy_sync` keeps current (APICTA-01) — not a fixed engine any more.
    policy: PolicyCache
    policy_sync: PolicySync
    #: `None` when `AGENTIAM_PEP_OLLAMA_URL` is unset — a legitimate, safe configuration
    #: (spec 06 §2.1), not a degraded one. Exposed rather than left implicit so a caller
    #: (or a test) does not have to infer it from an absent constructor argument.
    drift_oracle: DriftOracle | None
    #: The lease pools, one per mandate (APICTA-02), exposed so a test can assert the lifespan
    #: primes the boot mandate's. It once did not, and nothing noticed: every budgeted request
    #: was refused with LEASE_UNAVAILABLE while `tests/unit/test_pep_service.py` stayed green,
    #: because the pool was unreachable from here.
    pools: LeasePoolRegistry
    #: Listens for `mandate:created` and readies the pool (APICTA-02 Part B).
    mandate_watch: MandateWatch
    #: How a verified token becomes a policy principal. Exposed for the same reason as
    #: `pool`: while this was only a closure nothing outside `build_service` could see it,
    #: and it spent that time returning `agt-depth-{N}` for every agent at a depth — which
    #: the identity tree drew as one node per level instead of one per agent. A test that
    #: cannot reach the function cannot notice that.
    principal_for: Callable[[VerifiedToken], AgentPrincipal]
    #: The assembled pipeline. Exposed alongside `principal_for` for the same reason: what
    #: it was handed at construction — the caveat reader especially — is otherwise
    #: unobservable, and spec 09 §4's `failing_caveat` was empty for exactly as long.
    pipeline: Pipeline
    #: Spec 13's taint state: what the gateway tees into and `decide()` reads.
    taint: TaintTracker


def build_service(settings: ServiceSettings) -> Service:
    """Assemble the whole PEP from configuration. Performs no I/O against its dependencies.

    Constructing an engine or a Redis client does not connect, so this is safe to call in a
    test without a live Postgres or Redis; the connections happen inside the lifespan.
    """
    from contextlib import asynccontextmanager

    import httpx
    from redis.asyncio import Redis

    from agentiam_controlplane.db.audit_sink import LedgerAuditSink
    from agentiam_controlplane.db.base import make_ledger_engine, make_session_factory
    from agentiam_controlplane.db.custody import register_key
    from agentiam_controlplane.db.escalation_sink import LedgerEscalationSink
    from agentiam_controlplane.db.settlement_sink import LedgerSettlementSink
    from agentiam_core.custody import RecordSigner
    from agentiam_core.datalog import chain_identity, token_caveats
    from agentiam_core.models import BudgetDimension
    from agentiam_core.tokens import RootKeySet
    from agentiam_pep.app import create_app
    from agentiam_pep.drift import DEFAULT_ASSESS_TIMEOUT_S, RuleBasedDriftOracle
    from agentiam_pep.emitter import DecisionEmitter, EmitterSettings
    from agentiam_pep.extractor import RouteTable
    from agentiam_pep.mandate_watch import MandateWatch
    from agentiam_pep.pipeline import Pipeline, PipelineSettings
    from agentiam_pep.policy import AgentPrincipal
    from agentiam_pep.policy_sync import PolicySync
    from agentiam_pep.pool import LeasePoolRegistry, PoolSettings
    from agentiam_pep.revocation import RedisRevocationSet
    from agentiam_pep.settlement import SettlementQueue, SettlementSettings
    from agentiam_pep.taint import TaintTracker

    engine = make_ledger_engine(settings.database_url, command_timeout_s=settings.ledger_timeout_s)
    factory = make_session_factory(engine)
    policy = load_policy_cache(settings, now=lambda: datetime.now(UTC))
    role_assignments = load_role_assignments(settings)

    settlement = SettlementQueue(
        LedgerSettlementSink(factory), SettlementSettings(), now=lambda: datetime.now(UTC)
    )
    # One pool per mandate (APICTA-02). The boot mandate's is created and primed in the
    # lifespan, as the single pool was; any other mandate's is created the first time a token
    # minted under it arrives, off the request path. Every pool shares the settlement queue,
    # whose entries carry their own lease id, and drains it before any RELEASE (ADR-049).
    pools = LeasePoolRegistry(
        SessionLedger(factory),
        PoolSettings(
            pep_id=settings.pep_id,
            lease_size=settings.lease_size,
            low_water=settings.low_water,
            ttl=timedelta(seconds=settings.lease_ttl_s),
            adaptive=settings.lease_adaptive,
            min_lease=settings.lease_min,
            max_lease=settings.lease_max,
            target_horizon=timedelta(seconds=settings.lease_horizon_s),
        ),
        now=lambda: datetime.now(UTC),
        before_release=settlement.drain,
        owes=settlement.owes,
    )
    # BC-06, spec 12 §2: this process's record key. Generated here, held only in memory, and
    # registered under this PEP's database login in the lifespan, before the first record.
    # A restart registers a new one; records signed by the old one keep their certificate.
    signer = RecordSigner.generate()
    emitter = DecisionEmitter(LedgerAuditSink(factory, signer=signer), EmitterSettings())

    # One Redis client and one control-plane client, shared by the two background consumers
    # that keep this PEP current: revocations (spec 07 §5) and policy (spec 05 §5.7.4).
    redis_client = Redis.from_url(settings.redis_url)
    control_plane_client = httpx.AsyncClient(base_url=settings.control_plane_url)
    revocation = RedisRevocationSet(
        redis_client=redis_client,
        control_plane_client=control_plane_client,
    )
    # Readies a mandate's pool when the control plane announces it, so its first request finds
    # a lease. Latency only: the first token creates the pool anyway (ADR-078).
    mandate_watch = MandateWatch(registry=pools, redis_client=redis_client)
    policy_sync = PolicySync(
        cache=policy,
        control_plane_client=control_plane_client,
        redis_client=redis_client,
        pull_interval_s=settings.policy_pull_interval_s,
    )
    # Spec 13: always on, because it acts only on routes that declare `taint` or `sinks`. Shared
    # through the same Redis, so a payment decided here sees a read another PEP served.
    taint = TaintTracker(
        redis_client=redis_client,
        max_body_bytes=settings.taint_max_body_bytes,
        pull_interval_s=settings.taint_pull_interval_s,
        max_staleness_s=settings.taint_max_staleness_s,
    )

    drift_oracle = (
        RuleBasedDriftOracle(
            base_url=settings.ollama_url,
            assess_timeout_s=(
                settings.drift_embed_timeout_ms / 1000
                if settings.drift_embed_timeout_ms is not None
                else DEFAULT_ASSESS_TIMEOUT_S
            ),
        )
        if settings.ollama_url
        else None
    )

    def principal_for(token: VerifiedToken) -> AgentPrincipal:
        """Read the policy principal off the verified token.

        `agent_id` and `role` are not on `VerifiedToken` — they live in attenuation block
        facts (spec 01 §6.1), and block facts are invisible to the authorizer (spec 02 §9
        finding 13), so `block_source()` is the only route to them. `datalog.chain_identity`
        is that route, and until it existed this returned `agt-depth-{N}`: every sibling at a
        depth shared one name, and the identity tree drew them as one node.

        **`role` still comes from configuration, and that is the point** (ADR-057). The
        block's `role` is written by the delegating parent, and spec 01 §6.1 gives it to "the
        console and audit". Cedar's `principal.role` is an authority attribute — the corpus
        bundle grants `invoice:write` on `role == "senior"` and forbids critical resources
        without it — so sourcing it from the block would let any agent that can attenuate
        name its own child `"senior"` and pass both guards. That is `declared_depth`'s
        mistake (ADR-005) one field over. The parent's claim travels as `declared_role`, onto
        the decision record and from there to the identity tree, where it belongs.

        What changed is *how much* configuration can say, not who says it. A single
        process-wide `default_role` made every policy that discriminates on `principal.role`
        always-on or always-off — the shipped corpus asserts both that a worker paying
        through a critical tool is refused and that a senior is allowed, and one constant can
        satisfy exactly one of those at a time. `role_assignments` is the same organization
        speaking per agent instead of per process. It is keyed on the *delegation path*
        rather than the terminal `agent_id`, because the id is the parent's word and the path
        is not (`chain_identity`); a bare id would have let the parent pick its child's role
        after all, by picking its name.

        `agent_id` falls back to the depth-derived name when the token declares none — a root
        token has no attenuation block, and a block whose `agent` fact was rendered
        ambiguously (TM-24) has none that can be believed. That fallback is not cosmetic: the
        alternative is letting a crafted block choose the Cedar entity uid.
        """
        chain = chain_identity(token)
        identity = chain.terminal
        return AgentPrincipal(
            agent_id=identity.agent_id or f"agt-depth-{token.depth}",
            role=role_assignments.get("/".join(chain.path), settings.default_role),
            principal_id=token.principal_id,
            task_id=token.task_id,
            declared_role=identity.role or "",
        )

    pipeline = Pipeline(
        routes=RouteTable.from_file(settings.routes_path),
        key_set=RootKeySet(_root_keys(settings)),
        policy=policy,
        principal_for=principal_for,
        # Spec 09 §4's stated limitation, closed. `decide()` takes the caveat list as an
        # input because a `VerifiedToken` exposes the grant and not what later blocks added,
        # and a deployed PEP had nothing to pass — so `failing_caveat` was always `None`. An
        # incomplete list stays safe by construction: the caveat loop only ever adds a
        # denial, and biscuit's own authorizer enforces the chain regardless.
        caveats_for=token_caveats,
        pool=pools,
        emitter=emitter,
        revocation=revocation,
        settlement=settlement,
        settings=(
            PipelineSettings(pep_id=settings.pep_id)
            if settings.escalation_ttl_s is None
            else PipelineSettings(
                pep_id=settings.pep_id, escalation_ttl_s=settings.escalation_ttl_s
            )
        ),
        now=lambda: datetime.now(UTC),
        drift_oracle=drift_oracle,
        # Without it an `ESCALATE` decision is a 403 no human is ever asked about: the
        # pipeline opens a queue entry only when it has somewhere to open one. Same session
        # factory as the audit and settlement sinks; a failed write refuses the request
        # rather than telling the agent a human was asked (pipeline.py, ADR-026).
        escalation_sink=LedgerEscalationSink(factory),
        taint=taint,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        """Start the background workers, then drain them in settle-before-release order.

        `@app.on_event` is deprecated in FastAPI 0.141; this is the supported replacement.
        The shutdown order is not arbitrary — settlement drains before the pool releases,
        because a lease retired while it still owes the ledger is ADR-049's second
        double-spend route.
        """
        # Register the record key before anything can be recorded (spec 12 §3.2). A refusal
        # — the `pep_id` belongs to another login — stops the boot: a PEP that cannot sign as
        # itself would write records no verifier accepts.
        async with factory() as session:
            key_id = await register_key(
                session, public_key=signer.public_key, pep_id=settings.pep_id
            )
        logger.info("record key %s registered for %s", key_id, settings.pep_id)
        await emitter.start()
        await settlement.start()
        await revocation.start()
        # One bounded fetch before serving, so a PEP restarted after a policy change does not
        # spend a pull interval enforcing its stale boot file; then push and pull run on.
        await policy_sync.start()
        # Keeps the held lease fresh on a timer rather than waiting for a request to notice
        # it aged out. Started before `prime()` so the first lease is under renewal from the
        # moment it exists; the sweep does nothing until there is something to renew.
        await pools.start()
        await mandate_watch.start()
        # Loads every task's shared reads before serving; a failed load leaves sink requests
        # escalating with TAINT_UNKNOWN until a pull succeeds (spec 13 §7).
        await taint.start()

        # Draw the boot mandate's first lease. Without this the pool holds no `_Held` for the
        # dimension, and `LeasePool.covers()` refuses *every* budgeted request with
        # LEASE_UNAVAILABLE — its own docstring names this case ("a PEP that never primed
        # the dimension, not one that ran dry"), and the refusal path cannot recover from
        # it because top-ups are scheduled only from an existing lease. The e2e slice
        # primed by hand (`tests/e2e/test_thin_slice.py`), so nothing caught that the
        # deployed service never did: measured against a live PEP, `leases` stayed empty
        # and every payment returned 429 while `budgets.committed` never left 0.
        #
        # Not fatal if it fails: an unreachable ledger at boot is the fail-closed case the
        # PEP already handles per request, and crash-looping here would take out the
        # read-only paths (`invoice:read` needs no budget) along with it.
        #
        # **`prime()` raises as well as returning False, and the difference is not
        # cosmetic.** `ACQUIRE` does `scalar_one()` on the budget row, so a mandate with no
        # row at all raises `NoResultFound`, and an exhausted pool raises
        # `LeaseUnavailableError`; neither the pool nor this module's ledger client catches
        # either. Handling only the `False` return turned both into a boot failure — and
        # `docker-compose.demo.yml` points the PEP at a *placeholder* mandate that has no
        # budget row by design ("this placeholder lets the container start and prove the
        # pipeline wiring"), so the container stopped starting and CI's demo-stack job
        # timed out waiting for it. Reproduced against a real Postgres before this line
        # existed.
        try:
            primed = await pools.ensure(settings.mandate_id) is not None
        except Exception:
            logger.warning(
                "could not acquire an initial %s lease (the mandate may have no budget row "
                "yet); budgeted requests will be refused until a top-up succeeds",
                BudgetDimension.SPEND_BDT.value,
                exc_info=True,
            )
        else:
            if not primed:
                logger.warning(
                    "could not acquire an initial %s lease for mandate %s; its requests will "
                    "be refused until the ledger can lease it one",
                    BudgetDimension.SPEND_BDT.value,
                    settings.mandate_id,
                )
        warm_up = None
        if drift_oracle is not None:
            # In the background, not awaited: a cold model load can take a minute (ADR-037
            # measured 14,244 ms for the embedding call alone), and the PEP is ready to
            # serve without it — drift fails open until the model answers (spec 06 §2.1).
            # Awaiting it here used to hold startup, and `make demo-up`'s cold start, hostage
            # to an advisory heuristic. `warm()` never raises.
            import asyncio

            warm_up = asyncio.get_running_loop().create_task(drift_oracle.embeddings.warm())
        try:
            yield
        finally:
            if warm_up is not None:
                warm_up.cancel()
            if drift_oracle is not None:
                await drift_oracle.embeddings.aclose()
            await taint.aclose()
            await policy_sync.aclose()
            await revocation.aclose()
            await settlement.aclose()
            await mandate_watch.aclose()
            await pools.aclose()
            await emitter.aclose()
            await engine.dispose()

    app = create_app(
        settings=settings.pep,
        pipeline=pipeline,
        lifespan=lifespan,
        readiness=lambda: {"policy": policy_sync.status()},
    )
    return Service(
        app=app,
        revocation=revocation,
        policy=policy,
        policy_sync=policy_sync,
        drift_oracle=drift_oracle,
        pools=pools,
        mandate_watch=mandate_watch,
        principal_for=principal_for,
        pipeline=pipeline,
        taint=taint,
    )


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI. Separate from `main` so it can be tested without binding a port."""
    parser = argparse.ArgumentParser(
        prog="pep_service",
        description="Run the AgentIAM PEP as a deployable service (T-056).",
    )
    parser.add_argument("--host", default="0.0.0.0")  # noqa: S104  # nosec B104
    parser.add_argument("--port", type=int, default=8080)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Assemble from the environment and serve. Returns the process exit code."""
    args = build_parser().parse_args(argv)

    import uvicorn

    try:
        settings = ServiceSettings.from_env()
        service = build_service(settings)
    except (ValueError, ServiceConfigError) as exc:
        print(f"refusing to start: {exc}", file=sys.stderr)
        return 2

    uvicorn.run(service.app, host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    sys.exit(main())
