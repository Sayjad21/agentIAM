"""The PEP's deployment composition root — T-056 Part 1, `scripts/pep_service.py`.

**Why this lives in `scripts/` and not in `agentiam_pep`.** The assembled PEP needs the
ledger, the audit sink and the settlement sink, and all three live in
`agentiam_controlplane.db`. The `agentiam-pep` *package* deliberately never imports
`agentiam_controlplane` — every mention inside it is a docstring, and the sinks are
structural `Protocol`s precisely to keep the two packages independent deployables
(ADR-043 pt 4, ADR-051 pt 4). Declaring the dependency to move this into the package
would invert the architecture. The composition root is the one place that is allowed to
know about both, so it sits at the repository layer, next to `serve_pep.py`.

**Why not extend `serve_pep.py`.** That is T-053's load-test harness: it generates an
ephemeral root keypair per run, mints a mandate, seeds a budget row, hardcodes a two-line
policy and a pool sized so a 500 RPS run cannot exhaust it. Its own docstring calls itself
"the shape T-056's deployment artifacts will want" — the shape, not the thing. What the two
must agree on is the work per request, since `performance.md` measures this file through
that one; `TestTheHarnessMatchesTheDeployedComposition` below is what keeps them in step.

**What this root wires that nothing had wired before.** `RedisRevocationSet` (T-038/T-039)
and `RuleBasedDriftOracle` (T-032/T-036) have only ever been constructed inside tests —
both reference assemblies use `InMemoryRevocationSet()`, which never revokes anything, and
neither wires drift at all. This is the first assembly in the project where revocation and
drift are real, so these tests assert that rather than assume it.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, ClassVar

import pytest

from agentiam_core.attenuation import attenuate
from agentiam_core.models import Budget, BudgetDimension, Mandate, ScopeSubset
from agentiam_core.tokens import (
    RootKeySet,
    VerifiedToken,
    generate_keypair,
    mint_root,
    verify,
)
from agentiam_pep.pipeline import Pipeline
from scripts import pep_service

if TYPE_CHECKING:
    from pathlib import Path

    from agentiam_pep.pool import LeaseGrant

# Real Ed25519 public keys. An arbitrary 64-hex string is *not* one: `PublicKey.from_bytes`
# rejects a value that is not a valid curve point, so a made-up constant fails at assembly
# rather than exercising it.
_ROOT_PUBLIC_KEY_HEX = "ee4beb967352fcfd3d121e72069ac1376156c71951ef214cad517acd39b01532"
_SECOND_ROOT_PUBLIC_KEY_HEX = "ef0d623ad375dfeffbe794ac2f5bf903a4dba2981b8257f1c9e7388548cf1ed8"
_POLICY_PUBLIC_KEY_HEX = "8aba07e36c371b19ebd16f9d7f63ed4a87ac254ae752fa908e64bb2e807e8241"

_ROUTES = {
    "routes": [
        {
            "method": "GET",
            "path": "/invoices/{id}",
            "scope": "invoice:read",
            "tool": "invoice_api",
            "args": {"invoice.id": "path.id"},
        }
    ],
    "default": {"action": "deny"},
}

_CEDAR = 'permit(principal, action == Action::"invoice:read", resource);\n'


# --------------------------------------------------------------------------- fixtures


def _write_bundle(
    tmp_path: Path, *, tools: dict[str, dict[str, object]] | None = None
) -> tuple[Path, Path, str]:
    """Write a signed bundle + detached signature, returning both paths and the pubkey hex."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from agentiam_core.bundles import (
        PolicyBundle,
        bundle_file_payload,
        public_key_to_hex,
        sign_bundle,
    )

    private_key = Ed25519PrivateKey.generate()
    bundle = PolicyBundle(version="v1", cedar_source=_CEDAR, serial=1, tools=tools)
    signature = sign_bundle(bundle, private_key)

    bundle_path = tmp_path / "bundle.json"
    bundle_path.write_text(json.dumps(bundle_file_payload(bundle)), encoding="utf-8")
    sig_path = tmp_path / "bundle.sig"
    sig_path.write_bytes(signature)
    return bundle_path, sig_path, public_key_to_hex(private_key.public_key())


def _routes_file(tmp_path: Path) -> Path:
    path = tmp_path / "routes.json"
    path.write_text(json.dumps(_ROUTES), encoding="utf-8")
    return path


def _role_file(tmp_path: Path, assignments: dict[str, str]) -> Path:
    path = tmp_path / "role_assignments.json"
    path.write_text(json.dumps(assignments), encoding="utf-8")
    return path


def _base_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    tools: dict[str, dict[str, object]] | None = None,
    roles: dict[str, str] | None = None,
) -> str:
    """Set every required variable. Returns the policy public key hex."""
    bundle_path, sig_path, policy_pub = _write_bundle(tmp_path, tools=tools)
    monkeypatch.setenv("AGENTIAM_PEP_UPSTREAM_BASE_URL", "http://tools:8081")
    monkeypatch.setenv("AGENTIAM_PEP_DATABASE_URL", "postgresql+asyncpg://a:b@localhost:5432/c")
    monkeypatch.setenv("AGENTIAM_PEP_REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setenv("AGENTIAM_PEP_CONTROL_PLANE_URL", "http://controlplane:8000")
    monkeypatch.setenv("AGENTIAM_PEP_ROOT_PUBLIC_KEYS", _ROOT_PUBLIC_KEY_HEX)
    monkeypatch.setenv("AGENTIAM_PEP_POLICY_BUNDLE_PATH", str(bundle_path))
    monkeypatch.setenv("AGENTIAM_PEP_POLICY_BUNDLE_SIG_PATH", str(sig_path))
    monkeypatch.setenv("AGENTIAM_PEP_POLICY_PUBLIC_KEY", policy_pub)
    monkeypatch.setenv("AGENTIAM_PEP_ROUTES_PATH", str(_routes_file(tmp_path)))
    monkeypatch.setenv("AGENTIAM_PEP_ID", "pep-test-1")
    monkeypatch.setenv("AGENTIAM_PEP_MANDATE_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("AGENTIAM_PEP_DRIFT_MODE", raising=False)
    monkeypatch.delenv("AGENTIAM_PEP_DEFAULT_ROLE", raising=False)
    if roles is None:
        monkeypatch.delenv("AGENTIAM_PEP_ROLE_ASSIGNMENTS_PATH", raising=False)
    else:
        monkeypatch.setenv("AGENTIAM_PEP_ROLE_ASSIGNMENTS_PATH", str(_role_file(tmp_path, roles)))
    return policy_pub


# --------------------------------------------------------------------------- settings


class TestServiceSettings:
    def test_it_builds_from_a_complete_environment(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _base_env(monkeypatch, tmp_path)
        settings = pep_service.ServiceSettings.from_env()

        assert settings.pep_id == "pep-test-1"
        assert settings.database_url.startswith("postgresql+asyncpg://")
        assert settings.pep.upstream_base_url == "http://tools:8081"

    @pytest.mark.parametrize(
        "missing",
        [
            "AGENTIAM_PEP_UPSTREAM_BASE_URL",
            "AGENTIAM_PEP_DATABASE_URL",
            "AGENTIAM_PEP_ROOT_PUBLIC_KEYS",
            "AGENTIAM_PEP_POLICY_BUNDLE_PATH",
            "AGENTIAM_PEP_ROUTES_PATH",
            "AGENTIAM_PEP_REDIS_URL",
            "AGENTIAM_PEP_CONTROL_PLANE_URL",
            "AGENTIAM_PEP_MANDATE_ID",
        ],
    )
    def test_every_required_variable_is_required(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, missing: str
    ) -> None:
        # Fail closed at boot. A PEP that starts without a route table forwards nothing it
        # can authorize; one without root keys cannot verify a token; one without a policy
        # bundle has no second authorization layer at all. None of those should be
        # discovered by a request arriving.
        _base_env(monkeypatch, tmp_path)
        monkeypatch.delenv(missing, raising=False)

        with pytest.raises(ValueError, match=missing):
            pep_service.ServiceSettings.from_env()

    def test_root_public_keys_accepts_several_for_rotation(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # EC-T05: a rotated root key must still verify tokens minted under the old one
        # until they expire, so the accepted set is plural by construction.
        _base_env(monkeypatch, tmp_path)
        monkeypatch.setenv(
            "AGENTIAM_PEP_ROOT_PUBLIC_KEYS",
            f"{_ROOT_PUBLIC_KEY_HEX}, {_SECOND_ROOT_PUBLIC_KEY_HEX}",
        )
        settings = pep_service.ServiceSettings.from_env()
        assert len(settings.root_public_keys_hex) == 2

    def test_a_malformed_mandate_id_is_refused_at_boot(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _base_env(monkeypatch, tmp_path)
        monkeypatch.setenv("AGENTIAM_PEP_MANDATE_ID", "not-a-uuid")
        with pytest.raises(ValueError, match="MANDATE_ID"):
            pep_service.ServiceSettings.from_env()

    def test_a_malformed_root_public_key_is_refused_at_boot(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _base_env(monkeypatch, tmp_path)
        monkeypatch.setenv("AGENTIAM_PEP_ROOT_PUBLIC_KEYS", "not-hex")
        with pytest.raises(ValueError, match="ROOT_PUBLIC_KEYS"):
            pep_service.ServiceSettings.from_env()


# --------------------------------------------------------------------------- policy


class TestPolicyLoading:
    def test_a_correctly_signed_bundle_loads(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _base_env(monkeypatch, tmp_path)
        settings = pep_service.ServiceSettings.from_env()
        engine = pep_service.load_policy(settings)
        assert engine.bundle.version == "v1"

    def test_a_tampered_bundle_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # T-025's signature guarantee has to survive into the deployment, or the
        # policy layer is trusting a file anyone with disk access can rewrite.
        _base_env(monkeypatch, tmp_path)
        bundle_path = tmp_path / "bundle.json"
        payload = json.loads(bundle_path.read_text(encoding="utf-8"))
        payload["cedar_source"] = "permit(principal, action, resource);\n"
        bundle_path.write_text(json.dumps(payload), encoding="utf-8")

        settings = pep_service.ServiceSettings.from_env()
        with pytest.raises(pep_service.ServiceConfigError, match="signature"):
            pep_service.load_policy(settings)

    def test_a_wrong_public_key_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _base_env(monkeypatch, tmp_path)
        monkeypatch.setenv("AGENTIAM_PEP_POLICY_PUBLIC_KEY", _POLICY_PUBLIC_KEY_HEX)
        settings = pep_service.ServiceSettings.from_env()
        with pytest.raises(pep_service.ServiceConfigError, match="signature"):
            pep_service.load_policy(settings)

    def test_an_unsigned_bundle_is_refused_rather_than_trusted(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # Rule 6. Falling back to "load it anyway" when the signature is absent would
        # discard the whole of T-025 the first time someone forgot to sign.
        _base_env(monkeypatch, tmp_path)
        monkeypatch.delenv("AGENTIAM_PEP_POLICY_BUNDLE_SIG_PATH", raising=False)
        with pytest.raises(ValueError, match="POLICY_BUNDLE_SIG_PATH"):
            pep_service.ServiceSettings.from_env()


class TestTheDeployedEngineHasTheBundleSCatalogue:
    """TODO item 29's surface defect: the deployed PEP had no tool catalogue at all.

    `CedarEngine.__init__` does `self.tools = dict(tools or {})` and `_facts_for` falls back
    to `_UNKNOWN_TOOL` — `sensitivity="low"`, `is_external=False`, the safe end of every axis.
    `load_policy` passed no `tools=`, so in the deployment every resource looked
    low-sensitivity and internal whatever the catalogue said, and both resource-attribute
    rules in the shipped bundle were inert:

        forbid(principal, action, resource)
        when { resource.sensitivity == "critical" && principal.role != "senior" };

        permit(principal, action == Action::"email:send", resource)
        when { !resource.is_external };

    They passed in CI the whole time, because every corpus case builds its own engine with
    `CORPUS_TOOLS` in hand. Nothing asserted the *deployed* engine had one, which is the gap
    this class closes — and the reason the catalogue now travels inside the bundle is so that
    there is no second artifact for a deployment to forget.
    """

    _TOOLS: ClassVar[dict[str, dict[str, object]]] = {
        "payment_api": {
            "tool_id": "payment_api",
            "server": "bank",
            "sensitivity": "critical",
            "is_external": True,
        },
        "invoice_api": {"tool_id": "invoice_api", "server": "erp"},
    }

    def test_the_engine_takes_its_catalogue_from_the_bundle_it_verified(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from agentiam_pep.policy import ToolFacts

        _base_env(monkeypatch, tmp_path, tools=self._TOOLS)
        engine = pep_service.load_policy(pep_service.ServiceSettings.from_env())

        assert engine.tools == {
            "payment_api": ToolFacts(
                tool_id="payment_api", server="bank", sensitivity="critical", is_external=True
            ),
            # Absent attributes take `ToolFacts`' defaults, which are the safe end of each.
            "invoice_api": ToolFacts(
                tool_id="invoice_api", server="erp", sensitivity="low", is_external=False
            ),
        }

    def test_a_bundle_without_a_catalogue_still_loads(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """No catalogue is a legitimate bundle — every resource is then `_UNKNOWN_TOOL`.

        The defect was never "the catalogue is empty"; it was that nothing could make it
        non-empty. A deployment whose policy reads no resource attribute needs none.
        """
        _base_env(monkeypatch, tmp_path)
        assert pep_service.load_policy(pep_service.ServiceSettings.from_env()).tools == {}

    def test_editing_the_catalogue_on_disk_fails_the_signature(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Why the catalogue is inside the bundle rather than mounted beside it.

        `resource.sensitivity` is an authorization input: downgrading `payment_api` from
        `critical` to `low` disarms the forbid completely, and does it silently — every
        request still returns a decision. An unsigned catalogue would be an authorization
        layer anyone with disk access can rewrite, which is the exact threat `verify_bundle`
        exists to close for the Cedar source.
        """
        _base_env(monkeypatch, tmp_path, tools=self._TOOLS)
        bundle_path = tmp_path / "bundle.json"
        payload = json.loads(bundle_path.read_text(encoding="utf-8"))
        payload["tools"]["payment_api"]["sensitivity"] = "low"
        bundle_path.write_text(json.dumps(payload), encoding="utf-8")

        settings = pep_service.ServiceSettings.from_env()
        with pytest.raises(pep_service.ServiceConfigError, match="signature"):
            pep_service.load_policy(settings)

    def test_a_malformed_catalogue_refuses_to_start(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Fail closed at boot rather than serve a policy whose attributes went missing."""
        _base_env(monkeypatch, tmp_path, tools={"payment_api": {"sensitivty": "critical"}})
        settings = pep_service.ServiceSettings.from_env()
        with pytest.raises(pep_service.ServiceConfigError, match="sensitivty"):
            pep_service.load_policy(settings)


# --------------------------------------------------------------------------- assembly


class TestAssembly:
    def test_it_wires_a_real_redis_revocation_set(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # The finding this test exists for: `RedisRevocationSet` had never been
        # constructed outside a test before T-056. Both reference assemblies use
        # `InMemoryRevocationSet()`, which never revokes anything, so T-038's push/pull
        # consumer and T-039's Bloom filter had never run in an assembled PEP.
        from agentiam_pep.revocation import RedisRevocationSet

        _base_env(monkeypatch, tmp_path)
        settings = pep_service.ServiceSettings.from_env()

        service = pep_service.build_service(settings)
        assert isinstance(service.revocation, RedisRevocationSet)

    def test_without_redis_it_refuses_rather_than_silently_never_revoking(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # An `InMemoryRevocationSet` in a deployment is a PEP that cannot be told to stop
        # trusting a stolen token — INV-10 enforced by nothing. That must be a refusal,
        # not a default.
        _base_env(monkeypatch, tmp_path)
        monkeypatch.delenv("AGENTIAM_PEP_REDIS_URL", raising=False)
        with pytest.raises(ValueError, match="REDIS_URL"):
            pep_service.ServiceSettings.from_env()

    def test_the_pipeline_is_assembled_and_the_app_reports_enforcing(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from fastapi.testclient import TestClient

        _base_env(monkeypatch, tmp_path)
        settings = pep_service.ServiceSettings.from_env()

        service = pep_service.build_service(settings)
        body = TestClient(service.app).get("/readyz").json()
        assert body["enforcing"] is True

    def test_the_deployed_pep_enforces_through_a_cache_it_keeps_current(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """APICTA-01: a published bundle reaches the PEP without a restart (gap 26).

        Until then the pipeline held a `CedarEngine` built once from disk, so nothing the
        control plane published could ever change what this PEP enforced.
        """
        from agentiam_pep.policy_cache import PolicyCache
        from agentiam_pep.policy_sync import PolicySync

        _base_env(monkeypatch, tmp_path)
        service = pep_service.build_service(pep_service.ServiceSettings.from_env())
        assert isinstance(service.policy, PolicyCache)
        assert service.policy.serial == 1
        assert isinstance(service.policy_sync, PolicySync)
        assert service.pipeline._policy is service.policy

    def test_the_pipeline_reads_the_shared_taint_state(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """BC-07: the tracker the gateway tees into is the oracle `decide()` reads, shared."""
        _base_env(monkeypatch, tmp_path)
        monkeypatch.setenv("AGENTIAM_PEP_TAINT_MAX_BODY_BYTES", "4096")
        monkeypatch.setenv("AGENTIAM_PEP_TAINT_PULL_INTERVAL_S", "5")
        monkeypatch.setenv("AGENTIAM_PEP_TAINT_MAX_STALENESS_S", "20")
        settings = pep_service.ServiceSettings.from_env()
        assert (
            settings.taint_max_body_bytes,
            settings.taint_pull_interval_s,
            settings.taint_max_staleness_s,
        ) == (4096, 5.0, 20.0)
        service = pep_service.build_service(settings)
        assert service.pipeline.taint is service.taint
        assert service.taint.status()["shared"] is True

    def test_readyz_reports_the_policy_sync(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from fastapi.testclient import TestClient

        _base_env(monkeypatch, tmp_path)
        service = pep_service.build_service(pep_service.ServiceSettings.from_env())
        policy = TestClient(service.app).get("/readyz").json()["checks"]["policy"]
        assert policy["serial"] == 1
        assert policy["stale"] is False
        assert policy["last_sync"] is None  # nothing has synced: the lifespan has not run

    def test_policy_timing_is_configurable(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _base_env(monkeypatch, tmp_path)
        monkeypatch.setenv("AGENTIAM_PEP_POLICY_PULL_INTERVAL_S", "5")
        monkeypatch.setenv("AGENTIAM_PEP_POLICY_MAX_STALENESS_S", "60")
        settings = pep_service.ServiceSettings.from_env()
        assert settings.policy_pull_interval_s == 5.0
        assert settings.policy_max_staleness_s == 60.0

    def test_policy_timing_defaults_follow_the_spec(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # Spec 05 §5.7.4: a 30 s pull against a 300 s staleness limit, about ten missed syncs.
        _base_env(monkeypatch, tmp_path)
        settings = pep_service.ServiceSettings.from_env()
        assert (settings.policy_pull_interval_s, settings.policy_max_staleness_s) == (30.0, 300.0)

    def test_ledger_statements_are_bounded_by_default(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # ADR-095: a ledger call on a connection that never answers must fail, not wait.
        from agentiam_controlplane.db.base import DEFAULT_LEDGER_COMMAND_TIMEOUT_S

        _base_env(monkeypatch, tmp_path)
        settings = pep_service.ServiceSettings.from_env()
        assert settings.ledger_timeout_s == DEFAULT_LEDGER_COMMAND_TIMEOUT_S

    def test_the_ledger_bound_is_configurable_and_reaches_the_engine(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from agentiam_controlplane.db import base

        _base_env(monkeypatch, tmp_path)
        monkeypatch.setenv("AGENTIAM_PEP_LEDGER_TIMEOUT_S", "2.5")
        settings = pep_service.ServiceSettings.from_env()
        assert settings.ledger_timeout_s == 2.5

        built: list[float] = []
        real = base.make_ledger_engine

        def spy(database_url: str, **kwargs: Any) -> Any:
            built.append(kwargs["command_timeout_s"])
            return real(database_url, **kwargs)

        monkeypatch.setattr(base, "make_ledger_engine", spy)
        pep_service.build_service(settings)
        assert built == [2.5]

    @pytest.mark.parametrize("bad", ["0", "-1", "soon"])
    def test_an_unusable_ledger_bound_refuses_to_start(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bad: str
    ) -> None:
        _base_env(monkeypatch, tmp_path)
        monkeypatch.setenv("AGENTIAM_PEP_LEDGER_TIMEOUT_S", bad)
        with pytest.raises(ValueError, match="AGENTIAM_PEP_LEDGER_TIMEOUT_S"):
            pep_service.ServiceSettings.from_env()

    def test_without_an_ollama_url_drift_is_off_not_silently_absent(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # `decide()`'s own docstring: "drift=None means no assessment, which is not a
        # failure" (spec 06 §2.1 — an oracle failure is advisory, not fatal, unlike
        # revocation). So no `AGENTIAM_PEP_OLLAMA_URL` is a legitimate, safe
        # configuration, and `Service` says so explicitly rather than the caller having
        # to infer it from an absent attribute.
        _base_env(monkeypatch, tmp_path)
        monkeypatch.delenv("AGENTIAM_PEP_OLLAMA_URL", raising=False)
        settings = pep_service.ServiceSettings.from_env()

        service = pep_service.build_service(settings)
        assert service.drift_oracle is None

    def test_an_ollama_url_wires_a_real_drift_oracle(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # The finding this test exists for: `RuleBasedDriftOracle` (T-032/T-036) had
        # never been constructed outside `tests/chaos/pepstack.py`'s helper. Demo Beat 6
        # (goal drift escalates to a human) has no implementation in any deployed PEP
        # without this.
        from agentiam_pep.drift import RuleBasedDriftOracle

        _base_env(monkeypatch, tmp_path)
        monkeypatch.setenv("AGENTIAM_PEP_OLLAMA_URL", "http://ollama:11434")
        settings = pep_service.ServiceSettings.from_env()

        service = pep_service.build_service(settings)
        assert isinstance(service.drift_oracle, RuleBasedDriftOracle)

    def test_it_uses_lifespan_not_the_deprecated_on_event(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # `@app.on_event` is deprecated in FastAPI 0.141 (confirmed by triggering the
        # warning). `serve_pep.py` still uses it; new code must not.
        _base_env(monkeypatch, tmp_path)
        settings = pep_service.ServiceSettings.from_env()

        service = pep_service.build_service(settings)
        # A lifespan-configured app carries a non-default lifespan context.
        assert service.app.router.lifespan_context is not None
        assert service.app.router.on_startup == []
        assert service.app.router.on_shutdown == []


class TestLeasePriming:
    """The deployed service must draw a lease at boot, or it refuses every budgeted call.

    `LeasePool` acquires its first lease in `prime()`. The e2e slice calls it by hand;
    this composition root did not, and `LeasePool.covers()` has no way back from that —
    it returns `ok=False` when no `_Held` exists for the dimension, and top-ups are
    scheduled only from an existing lease. Its own docstring names the case: "a PEP that
    never primed the dimension, not one that ran dry".

    Measured against a live PEP before the fix: `leases` stayed empty, `budgets.committed`
    never left 0.0000 across 15 recorded decisions, and a 100 BDT payment against a
    500,000 pool returned 429. **This suite passed identically before and after** — 22
    tests either way — because nothing here could see the pool. That is what these cover.
    """

    @pytest.fixture(autouse=True)
    def _no_key_registration(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Stub BC-06's boot-time key registration, the lifespan's one database write.

        Patched on the module before `build_service` imports it. Without this the lifespan
        connects to whatever answers on `localhost:5432`, which is these tests' placeholder
        URL, and the boot stops there (spec 12 §3.2: a PEP that cannot register its key does
        not serve). What registration does is `tests/integration/test_custody.py`'s subject.
        """

        async def registered(*_args: object, **_kwargs: object) -> str:
            return "0123456789abcdef"

        monkeypatch.setattr("agentiam_controlplane.db.custody.register_key", registered)

    async def test_the_lifespan_starts_the_lease_renewer(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Priming alone is not enough: the boot lease has a 60 s TTL and nothing renewed it.

        Every top-up was request-triggered and scheduled asynchronously, so the request that
        noticed an aged-out lease was refused anyway. On a stack left idle past the first TTL
        — which is every stack a human demos — the first payment returned 429
        LEASE_UNAVAILABLE and the next one succeeded. Measured on the demo stack 80 s after
        `up --wait`, both drives using the same tokens.

        Nothing in this file could see it before, for the same reason nothing could see the
        missing prime: the pool was unreachable from here.
        """
        started: list[str] = []

        async def record_start(_self: object) -> None:
            started.append("pool")

        async def primes(_self: object, _dimension: object) -> bool:
            return True

        monkeypatch.setattr("agentiam_pep.pool.LeasePool.start", record_start)
        # A primed boot pool, as on a healthy stack: since APICTA-02 a pool exists only once
        # its first lease does, and an unreachable ledger leaves the next request to retry.
        monkeypatch.setattr("agentiam_pep.pool.LeasePool.prime", primes)

        _base_env(monkeypatch, tmp_path)
        service = pep_service.build_service(pep_service.ServiceSettings.from_env())
        await self._run_lifespan(service, monkeypatch)

        assert started == ["pool"]

    @staticmethod
    async def _run_lifespan(
        service: pep_service.Service,
        monkeypatch: pytest.MonkeyPatch,
        *,
        stub_watch: bool = True,
    ) -> None:
        """Enter and exit the app's lifespan with the I/O-bound workers stubbed out.

        Only the workers are stubbed. `prime` is left alone — it is the thing under test —
        and it is safe to let it run against an unreachable ledger precisely because the
        fix made a failed prime non-fatal.
        """
        from agentiam_pep.emitter import DecisionEmitter
        from agentiam_pep.pool import LeasePool
        from agentiam_pep.revocation import RedisRevocationSet
        from agentiam_pep.settlement import SettlementQueue
        from agentiam_pep.taint import TaintTracker

        async def noop(*_args: object, **_kwargs: object) -> None:
            return None

        from agentiam_pep.mandate_watch import MandateWatch

        stubbed: list[tuple[type, tuple[str, ...]]] = [
            (DecisionEmitter, ("start", "aclose")),
            (SettlementQueue, ("start", "aclose")),
            (RedisRevocationSet, ("start", "aclose")),
            (TaintTracker, ("start", "aclose")),
            (LeasePool, ("aclose",)),
        ]
        if stub_watch:
            stubbed.append((MandateWatch, ("start", "aclose")))
        for cls, names in stubbed:
            for name in names:
                monkeypatch.setattr(cls, name, noop)

        async with service.app.router.lifespan_context(service.app):
            pass

    async def test_the_lifespan_primes_the_spend_lease(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The regression. Remove the `prime()` call and this fails."""
        from agentiam_core.models import BudgetDimension
        from agentiam_pep.pool import LeasePool

        primed: list[BudgetDimension] = []

        async def record(_self: object, dimension: BudgetDimension) -> bool:
            primed.append(dimension)
            return True

        monkeypatch.setattr(LeasePool, "prime", record)

        _base_env(monkeypatch, tmp_path)
        service = pep_service.build_service(pep_service.ServiceSettings.from_env())
        await self._run_lifespan(service, monkeypatch)

        assert primed == [BudgetDimension.SPEND_BDT]

    async def test_a_pool_that_cannot_prime_still_lets_the_service_start(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """An unreachable ledger at boot must not take the read-only paths down with it.

        `invoice:read` consumes no budget, so a PEP that cannot lease can still serve it
        correctly. Crash-looping here would refuse those too, and fail-closed per request
        is already the behaviour when a budgeted call arrives.
        """
        from agentiam_pep.pool import LeasePool

        async def cannot_prime(_self: object, _dimension: object) -> bool:
            return False

        monkeypatch.setattr(LeasePool, "prime", cannot_prime)

        _base_env(monkeypatch, tmp_path)
        service = pep_service.build_service(pep_service.ServiceSettings.from_env())
        await self._run_lifespan(service, monkeypatch)  # must not raise

    async def test_a_prime_that_raises_still_lets_the_service_start(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """`prime()` raises as well as returning False, and only one of those was handled.

        `ACQUIRE` does `scalar_one()` on the budget row, so a mandate with no row raises
        `NoResultFound` and an exhausted pool raises `LeaseUnavailableError`. Neither the
        pool nor this module's ledger client catches either, so handling only the `False`
        return turned both into a boot failure.

        That is not hypothetical: `docker-compose.demo.yml` points the PEP at a
        *placeholder* mandate with no budget row on purpose — its own comment says the
        placeholder "lets the container start and prove the pipeline wiring" — so the
        container stopped starting and CI's demo-stack job timed out waiting for it.
        Reproduced against a real Postgres.
        """
        from sqlalchemy.exc import NoResultFound

        from agentiam_pep.pool import LeasePool

        async def explodes(_self: object, _dimension: object) -> bool:
            raise NoResultFound("No row was found when one was required")

        monkeypatch.setattr(LeasePool, "prime", explodes)

        _base_env(monkeypatch, tmp_path)
        service = pep_service.build_service(pep_service.ServiceSettings.from_env())
        await self._run_lifespan(service, monkeypatch)  # must not raise

    async def test_a_prime_that_raises_is_logged_with_its_cause(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The traceback is what tells an operator *which* misconfiguration this is."""
        from sqlalchemy.exc import NoResultFound

        from agentiam_pep.pool import LeasePool

        async def explodes(_self: object, _dimension: object) -> bool:
            raise NoResultFound("No row was found when one was required")

        monkeypatch.setattr(LeasePool, "prime", explodes)

        _base_env(monkeypatch, tmp_path)
        service = pep_service.build_service(pep_service.ServiceSettings.from_env())
        with caplog.at_level(logging.WARNING, logger="scripts.pep_service"):
            await self._run_lifespan(service, monkeypatch)

        assert any("lease" in r.message.lower() for r in caplog.records), caplog.text
        assert "NoResultFound" in caplog.text, "the cause must survive into the log"

    async def test_a_failed_prime_is_logged_so_it_is_diagnosable(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Non-fatal must not mean silent: every budgeted call will refuse until a top-up."""
        from agentiam_pep.pool import LeasePool

        async def cannot_prime(_self: object, _dimension: object) -> bool:
            return False

        monkeypatch.setattr(LeasePool, "prime", cannot_prime)

        _base_env(monkeypatch, tmp_path)
        service = pep_service.build_service(pep_service.ServiceSettings.from_env())
        with caplog.at_level(logging.WARNING, logger="scripts.pep_service"):
            await self._run_lifespan(service, monkeypatch)

        assert any("lease" in r.message.lower() for r in caplog.records), caplog.text

    async def test_the_lifespan_starts_and_stops_the_mandate_watch(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """APICTA-02 Part B: announcements are listened for while the PEP serves."""
        from agentiam_pep.mandate_watch import MandateWatch

        calls: list[str] = []

        async def started(_self: object) -> None:
            calls.append("start")

        async def closed(_self: object) -> None:
            calls.append("aclose")

        monkeypatch.setattr(MandateWatch, "start", started)
        monkeypatch.setattr(MandateWatch, "aclose", closed)
        _base_env(monkeypatch, tmp_path)
        service = pep_service.build_service(pep_service.ServiceSettings.from_env())
        await self._run_lifespan(service, monkeypatch, stub_watch=False)
        assert calls == ["start", "aclose"]

    def test_the_pool_is_reachable_from_the_assembled_service(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Exposed deliberately — the tests above cannot exist without it."""
        from agentiam_pep.pool import LeasePoolRegistry

        _base_env(monkeypatch, tmp_path)
        service = pep_service.build_service(pep_service.ServiceSettings.from_env())
        assert isinstance(service.pools, LeasePoolRegistry)
        assert service.pipeline.pools is service.pools


class TestLeaseSizing:
    """`AGENTIAM_PEP_LEASE_SIZE` — TODO item 6.

    Every other setting in `from_env` read an override; this one did not, so the 5,000
    default was the hard ceiling on any single payment a deployed PEP could authorize. A
    request larger than the lease is refused with LEASE_UNAVAILABLE, and retrying never
    helps because a top-up refills *to the lease size* rather than to cover the request
    — measured against a live PEP: three attempts three seconds apart, all 429, against a
    mandate granting 500,000.
    """

    def test_unset_keeps_the_spec_04_default(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _base_env(monkeypatch, tmp_path)
        monkeypatch.delenv(f"{pep_service.ENV_PREFIX}LEASE_SIZE", raising=False)
        assert pep_service.ServiceSettings.from_env().lease_size == pep_service.DEFAULT_LEASE_SIZE

    def test_a_larger_lease_is_honoured(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from decimal import Decimal

        _base_env(monkeypatch, tmp_path)
        monkeypatch.setenv(f"{pep_service.ENV_PREFIX}LEASE_SIZE", "250000.0000")
        assert pep_service.ServiceSettings.from_env().lease_size == Decimal("250000.0000")

    def test_it_reaches_the_pool_rather_than_stopping_at_the_settings_object(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A setting that parses and is never used is the bug this replaces, not a fix."""
        from decimal import Decimal

        _base_env(monkeypatch, tmp_path)
        monkeypatch.setenv(f"{pep_service.ENV_PREFIX}LEASE_SIZE", "250000.0000")
        service = pep_service.build_service(pep_service.ServiceSettings.from_env())
        assert service.pools._settings is not None
        assert service.pools._settings.lease_size == Decimal("250000.0000")

    @pytest.mark.parametrize("bad", ["nonsense", "0", "-1"])
    def test_an_unusable_value_refuses_to_start(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bad: str
    ) -> None:
        """Not a silent fall back to the default — that takes effect as a number nobody wrote."""
        _base_env(monkeypatch, tmp_path)
        monkeypatch.setenv(f"{pep_service.ENV_PREFIX}LEASE_SIZE", bad)
        with pytest.raises(ValueError, match="LEASE_SIZE"):
            pep_service.ServiceSettings.from_env()


class TestAdaptiveLeaseSizing:
    """BC-03, spec 04 §12: adaptive sizing is configurable, off by default, and reaches the pool."""

    def test_off_unless_asked_for(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _base_env(monkeypatch, tmp_path)
        settings = pep_service.ServiceSettings.from_env()
        assert settings.lease_adaptive is False
        assert (settings.lease_min, settings.lease_max) == (None, None)
        assert settings.lease_horizon_s == pep_service.DEFAULT_LEASE_HORIZON_S

    def test_every_parameter_reaches_the_pool(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from datetime import timedelta
        from decimal import Decimal

        _base_env(monkeypatch, tmp_path)
        monkeypatch.setenv(f"{pep_service.ENV_PREFIX}LEASE_ADAPTIVE", "true")
        monkeypatch.setenv(f"{pep_service.ENV_PREFIX}LEASE_MIN", "500")
        monkeypatch.setenv(f"{pep_service.ENV_PREFIX}LEASE_MAX", "50000")
        monkeypatch.setenv(f"{pep_service.ENV_PREFIX}LEASE_HORIZON_S", "20")
        service = pep_service.build_service(pep_service.ServiceSettings.from_env())
        pool_settings = service.pools._settings
        assert pool_settings is not None
        assert pool_settings.adaptive is True
        assert (pool_settings.min_lease, pool_settings.max_lease) == (
            Decimal(500),
            Decimal(50000),
        )
        assert pool_settings.target_horizon == timedelta(seconds=20)

    @pytest.mark.parametrize(
        ("name", "bad"),
        [("LEASE_ADAPTIVE", "maybe"), ("LEASE_MIN", "0"), ("LEASE_MAX", "x")],
    )
    def test_an_unusable_value_refuses_to_start(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str, bad: str
    ) -> None:
        _base_env(monkeypatch, tmp_path)
        monkeypatch.setenv(f"{pep_service.ENV_PREFIX}{name}", bad)
        with pytest.raises(ValueError, match=name):
            pep_service.ServiceSettings.from_env()


class TestAgentIdentity:
    """The deployed PEP reads the delegated agent's name off its own token — TODO item 4.

    Before this, `principal_for` returned `agt-depth-{N}`. Three siblings at depth 1 all
    called `agt-depth-1` is not a labelling wart: the identity tree is built from decision
    records keyed on `agent_id`, so three agents collapsed into one node and `DEMO.md` beat 2
    showed a chain where the product's claim is a *tree*.

    The names were in the tokens the whole time — `attenuate()` writes `agent()` and `role()`
    into every block (spec 01 §6.1) — and nothing could read them back, because block facts
    are invisible to the authorizer (spec 02 §9 finding 13). `agentiam_core.datalog` is the
    route to them.
    """

    NOW: ClassVar = datetime(2026, 9, 7, 12, 0, tzinfo=UTC)

    @classmethod
    def _root(
        cls, scopes: frozenset[str] = frozenset({"invoice:read"})
    ) -> tuple[VerifiedToken, RootKeySet]:
        """A verified root token, and the key set its descendants verify against."""
        keys = generate_keypair()
        key_set = RootKeySet((keys.public_key,))
        mandate = Mandate(
            mandate_id=uuid.uuid4(),
            task_id=uuid.uuid4(),
            principal_id="kc:alice",
            intent_hash="a" * 64,
            scopes=scopes,
            budget=Budget(spend_bdt=Decimal("500000")),
            max_depth=4,
            not_before=cls.NOW,
            expires_at=cls.NOW + timedelta(hours=1),
        )
        return verify(mint_root(mandate, keys.private_key), key_set, now=cls.NOW), key_set

    @classmethod
    def _delegate(
        cls, parent: VerifiedToken, key_set: RootKeySet, *, agent_id: str, role: str
    ) -> VerifiedToken:
        """One level of real delegation, with the names a parent would actually assign."""
        child = attenuate(
            parent,
            [ScopeSubset(scopes=frozenset({"invoice:read"}))],
            agent_id=agent_id,
            role=role,
        )
        return verify(child, key_set, now=cls.NOW)

    @staticmethod
    def _service(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> pep_service.Service:
        _base_env(monkeypatch, tmp_path)
        return pep_service.build_service(pep_service.ServiceSettings.from_env())

    def test_the_principal_carries_the_agent_id_the_parent_assigned(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        service = self._service(monkeypatch, tmp_path)
        root, key_set = self._root()
        token = self._delegate(root, key_set, agent_id="agt-payer", role="payer")

        assert service.principal_for(token).agent_id == "agt-payer"

    def test_siblings_at_one_depth_get_distinct_ids(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The defect itself: `agt-depth-1` made three agents one node in the tree."""
        service = self._service(monkeypatch, tmp_path)
        root, key_set = self._root(frozenset({"invoice:read", "vendor:read"}))
        siblings = [
            self._delegate(root, key_set, agent_id=name, role="worker")
            for name in ("agt-doc-reader", "agt-negotiator", "agt-payer")
        ]

        ids = [service.principal_for(t).agent_id for t in siblings]
        assert ids == ["agt-doc-reader", "agt-negotiator", "agt-payer"]

    def test_a_deeper_agent_is_named_by_its_own_block_not_its_parent_s(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Depth 2 is `agt-settlement`, not the `agt-payer` it inherited authority from."""
        service = self._service(monkeypatch, tmp_path)
        root, key_set = self._root()
        payer = self._delegate(root, key_set, agent_id="agt-payer", role="payer")
        settlement = self._delegate(payer, key_set, agent_id="agt-settlement", role="payer")

        assert service.principal_for(settlement).agent_id == "agt-settlement"

    def test_a_root_token_falls_back_to_the_depth_derived_name(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """No attenuation block means no `agent()` fact, and no name to invent."""
        service = self._service(monkeypatch, tmp_path)
        root, _ = self._root()

        principal = service.principal_for(root)
        assert principal.agent_id == "agt-depth-0"
        assert principal.declared_role == ""

    def test_an_ambiguous_agent_fact_falls_back_rather_than_letting_it_choose(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """TM-24 reaches the Cedar entity uid, so the fallback is a control, not cosmetics.

        `attenuate()` cannot build this block — `validate_label` refuses the value — so it is
        appended the way a third party would append one. Two `agent` facts is what a value
        that broke out of its own string literal renders as, and there is no sound way to
        pick between them; picking either would let the crafted block choose the entity a
        Cedar policy matches on.
        """
        from biscuit_auth import BlockBuilder

        service = self._service(monkeypatch, tmp_path)
        root, key_set = self._root()
        forged = root.biscuit.append(
            BlockBuilder('agent("real");\nagent("forged");\nrole("worker");\n')
        ).to_base64()

        principal = service.principal_for(verify(forged, key_set, now=self.NOW))
        assert principal.agent_id == "agt-depth-1"
        assert principal.agent_id not in ("real", "forged")

    def test_the_parent_asserted_role_travels_as_declared_role(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Spec 01 §6.1's use for `role`: the console and the audit trail."""
        service = self._service(monkeypatch, tmp_path)
        root, key_set = self._root()
        token = self._delegate(root, key_set, agent_id="agt-payer", role="payer")

        assert service.principal_for(token).declared_role == "payer"

    def test_the_cedar_role_is_configuration_not_the_token_s_claim(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """ADR-057, and the whole reason `declared_role` is a separate field.

        The corpus bundle grants `invoice:write` on `principal.role == "senior"` and forbids
        critical resources without it. If `principal.role` came from the attenuation block,
        any agent that can attenuate could name its own child `"senior"` and pass both — the
        `declared_depth` mistake (ADR-005) one field over.
        """
        service = self._service(monkeypatch, tmp_path)
        root, key_set = self._root()
        self_promoted = self._delegate(root, key_set, agent_id="agt-sneaky", role="senior")

        principal = service.principal_for(self_promoted)
        assert principal.declared_role == "senior"
        assert principal.role == "agent"
        assert principal.role != principal.declared_role

    def test_the_pipeline_is_given_a_caveat_reader(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Spec 09 §4's stated limitation, closed.

        `decide()` takes the caveat list as an input because a `VerifiedToken` exposes the
        grant and not what later blocks added. A deployed PEP had nothing to pass, so
        `failing_caveat` could never name the caveat that refused a request.
        """
        from agentiam_core.models import ScopeSubset

        service = self._service(monkeypatch, tmp_path)
        root, key_set = self._root()
        token = self._delegate(root, key_set, agent_id="agt-payer", role="payer")

        recovered = service.pipeline._caveats_for(token)
        assert [sorted(c.scopes) for c in recovered if isinstance(c, ScopeSubset)] == [
            ["invoice:read"]
        ]


class TestOrganizationAssertedRoles:
    """TODO item 29's real blocker: `principal.role` was one constant for the whole process.

    ADR-057 is why the role does not come from the token — a delegating parent is not the
    organization. What it does not settle is *how much* the organization can say, and until
    now the answer was one word per process: `settings.default_role`, the same role for every
    agent a PEP serves. A Cedar policy that discriminates on `principal.role` is therefore
    always-on or always-off, never discriminating, and the shipped corpus asserts both halves
    of a discrimination it could not make — `forbid_critical_tool_payment_worker` (beat 3)
    and `forbid_critical_tool_payment_senior` (beat 8). They pass in CI only because each
    corpus case constructs its own principal.

    The fix keeps the source (configuration, organization-side) and drops the arity. It is
    not the issuance service (`STATUS.md` gap 7): these roles are static until an operator
    edits the file and restarts.

    **Keyed on the delegation path, and that is a security property, not a format choice.**
    An `agent_id` is written by the delegating parent. Keying on it would let any agent that
    can attenuate name its child `agt-payer` and collect `agt-payer`'s role — ADR-057's own
    attack routed through the name instead of the `role` fact. A path can only be forged by
    an agent already on it, so the most an attacker reaches is a role the organization gave
    to its own descendant; `_refuse_widening_roles` closes even that at boot.
    """

    NOW: ClassVar = TestAgentIdentity.NOW
    _root = TestAgentIdentity._root
    _delegate = TestAgentIdentity._delegate

    @staticmethod
    def _service(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path, roles: dict[str, str] | None = None
    ) -> pep_service.Service:
        _base_env(monkeypatch, tmp_path, roles=roles)
        return pep_service.build_service(pep_service.ServiceSettings.from_env())

    # -- the arity fix ---------------------------------------------------------------

    def test_two_agents_can_now_hold_two_different_roles(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The defect itself. One process, two agents, two roles the organization asserted."""
        service = self._service(monkeypatch, tmp_path, {"agt-payer": "senior"})
        root, key_set = self._root(frozenset({"invoice:read", "vendor:read"}))
        payer = self._delegate(root, key_set, agent_id="agt-payer", role="payer")
        reader = self._delegate(root, key_set, agent_id="agt-doc-reader", role="reader")

        assert service.principal_for(payer).role == "senior"
        assert service.principal_for(reader).role == "agent"

    def test_an_unnamed_agent_falls_back_to_the_default_role(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        service = self._service(monkeypatch, tmp_path, {"agt-payer": "senior"})
        root, key_set = self._root()
        stranger = self._delegate(root, key_set, agent_id="agt-unknown", role="worker")

        assert service.principal_for(stranger).role == "agent"

    def test_no_role_file_leaves_every_agent_on_the_default(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The unconfigured deployment behaves exactly as it did before this existed."""
        service = self._service(monkeypatch, tmp_path)
        root, key_set = self._root()
        token = self._delegate(root, key_set, agent_id="agt-payer", role="payer")

        assert service.principal_for(token).role == "agent"

    def test_the_default_role_is_finally_readable_from_the_environment(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """`default_role` called itself configuration and nothing ever read the variable.

        `serve_pep.py` names `AGENTIAM_PEP_DEFAULT_ROLE` in a comment as the thing its own
        hardcoded constant stands in for, and `from_env` did not look it up — so the one role
        a deployed PEP could assert was the dataclass default, unchangeable.
        """
        _base_env(monkeypatch, tmp_path)
        monkeypatch.setenv("AGENTIAM_PEP_DEFAULT_ROLE", "contractor")
        assert pep_service.ServiceSettings.from_env().default_role == "contractor"

    # -- the path is the key ---------------------------------------------------------

    def test_a_deeper_agent_is_keyed_by_its_whole_path(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        service = self._service(
            monkeypatch,
            tmp_path,
            {"agt-payer": "senior", "agt-payer/agt-settlement": "senior"},
        )
        root, key_set = self._root()
        payer = self._delegate(root, key_set, agent_id="agt-payer", role="payer")
        settlement = self._delegate(payer, key_set, agent_id="agt-settlement", role="payer")

        assert service.principal_for(settlement).role == "senior"

    def test_a_stolen_name_under_a_different_parent_gets_nothing(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The attack a bare-id key would have opened, and the reason for the path.

        `agt-negotiator` is not senior. It writes its child's block, so it can call that child
        `agt-settlement` — the name the organization *did* make senior. Keyed on the name
        alone the child collects `senior` and pays through a critical tool. Keyed on the path
        it is `agt-negotiator/agt-settlement`, which the organization never assigned.
        """
        service = self._service(
            monkeypatch,
            tmp_path,
            {"agt-payer": "senior", "agt-payer/agt-settlement": "senior"},
        )
        root, key_set = self._root()
        negotiator = self._delegate(root, key_set, agent_id="agt-negotiator", role="worker")
        impostor = self._delegate(negotiator, key_set, agent_id="agt-settlement", role="payer")

        assert service.principal_for(impostor).agent_id == "agt-settlement"
        assert service.principal_for(impostor).role == "agent"

    def test_the_root_token_is_keyed_by_the_empty_path(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A root token has no attenuation block, so its path is empty rather than absent."""
        service = self._service(monkeypatch, tmp_path, {"": "senior"})
        root, _ = self._root()

        assert service.principal_for(root).role == "senior"

    def test_the_token_still_cannot_choose_its_own_role(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """ADR-057 unchanged. Per-agent configuration is not per-agent self-assertion."""
        service = self._service(monkeypatch, tmp_path, {"agt-payer": "senior"})
        root, key_set = self._root()
        promoted = self._delegate(root, key_set, agent_id="agt-sneaky", role="senior")

        principal = service.principal_for(promoted)
        assert principal.declared_role == "senior"
        assert principal.role == "agent"

    # -- the loader fails closed -----------------------------------------------------

    def test_an_unassigned_ancestor_claims_nothing_and_is_allowed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Only a *configured* ancestor with a different role is refusable."""
        _base_env(monkeypatch, tmp_path, roles={"agt-payer/agt-settlement": "senior"})
        settings = pep_service.ServiceSettings.from_env()

        assert pep_service.load_role_assignments(settings) == {"agt-payer/agt-settlement": "senior"}

    def test_a_descendant_outranking_its_ancestor_refuses_to_start(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The one residual in the path argument, closed at boot.

        It cannot be closed at request time: the forged chain is a real chain, indistinguishable
        from the intended one. If `agt-payer` is not senior and `agt-payer/agt-settlement` is,
        `agt-payer` reaches senior by minting a child it names `agt-settlement`.
        """
        _base_env(
            monkeypatch,
            tmp_path,
            roles={"agt-payer": "agent", "agt-payer/agt-settlement": "senior"},
        )
        settings = pep_service.ServiceSettings.from_env()

        with pytest.raises(pep_service.ServiceConfigError, match="ancestor"):
            pep_service.load_role_assignments(settings)

    def test_it_looks_past_the_immediate_parent(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A grandparent can mint a whole subtree, so every prefix counts, not just the last."""
        _base_env(
            monkeypatch,
            tmp_path,
            roles={"agt-payer": "agent", "agt-payer/agt-settlement/agt-sub": "senior"},
        )
        settings = pep_service.ServiceSettings.from_env()

        with pytest.raises(pep_service.ServiceConfigError, match="agt-payer"):
            pep_service.load_role_assignments(settings)

    def test_a_lineage_that_agrees_is_accepted(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _base_env(
            monkeypatch,
            tmp_path,
            roles={
                "agt-payer": "senior",
                "agt-payer/agt-settlement": "senior",
                "agt-payer/agt-settlement/agt-subcontractor": "senior",
            },
        )
        loaded = pep_service.load_role_assignments(pep_service.ServiceSettings.from_env())

        assert set(loaded.values()) == {"senior"}

    @pytest.mark.parametrize(
        ("payload", "match"),
        [
            ('["agt-payer"]', "JSON object"),
            ('{"agt-payer": 7}', "non-empty string"),
            ('{"agt-payer": ""}', "non-empty string"),
            ("not json at all", "not valid JSON"),
        ],
    )
    def test_a_malformed_role_file_refuses_to_start(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, payload: str, match: str
    ) -> None:
        """A half-loaded role map grants or withholds authority by accident, invisibly."""
        _base_env(monkeypatch, tmp_path)
        path = tmp_path / "roles.json"
        path.write_text(payload, encoding="utf-8")
        monkeypatch.setenv("AGENTIAM_PEP_ROLE_ASSIGNMENTS_PATH", str(path))

        settings = pep_service.ServiceSettings.from_env()
        with pytest.raises(pep_service.ServiceConfigError, match=match):
            pep_service.load_role_assignments(settings)

    def test_a_missing_role_file_refuses_to_start(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Configured-but-absent is a deployment mistake. *Unset* is "no roles"."""
        _base_env(monkeypatch, tmp_path)
        monkeypatch.setenv("AGENTIAM_PEP_ROLE_ASSIGNMENTS_PATH", str(tmp_path / "nope.json"))

        settings = pep_service.ServiceSettings.from_env()
        with pytest.raises(pep_service.ServiceConfigError, match="cannot read"):
            pep_service.load_role_assignments(settings)


class TestEscalationWiring:
    """An `ESCALATE` decision must reach the escalation queue.

    `Pipeline` has taken an `escalation_sink` since T-037 and `LedgerEscalationSink` has
    existed as long, but this composition root passed none — so a `RequiresApproval` caveat
    produced a 403 `APPROVAL_REQUIRED` that no human was ever asked about, and the console's
    queue stayed empty unless something opened an entry by hand.
    """

    def test_the_pipeline_is_given_the_ledger_escalation_sink(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from agentiam_controlplane.db.escalation_sink import LedgerEscalationSink

        _base_env(monkeypatch, tmp_path)
        service = pep_service.build_service(pep_service.ServiceSettings.from_env())
        assert isinstance(service.pipeline._escalation_sink, LedgerEscalationSink)

    def test_unset_ttl_keeps_the_pipeline_default(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from agentiam_pep.pipeline import PipelineSettings

        _base_env(monkeypatch, tmp_path)
        monkeypatch.delenv(f"{pep_service.ENV_PREFIX}ESCALATION_TTL_S", raising=False)
        service = pep_service.build_service(pep_service.ServiceSettings.from_env())
        default = PipelineSettings(pep_id="x").escalation_ttl_s
        assert service.pipeline._settings.escalation_ttl_s == default

    def test_a_longer_ttl_reaches_the_pipeline(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Parsed and never used would be the bug, not the fix."""
        _base_env(monkeypatch, tmp_path)
        monkeypatch.setenv(f"{pep_service.ENV_PREFIX}ESCALATION_TTL_S", "28800")
        service = pep_service.build_service(pep_service.ServiceSettings.from_env())
        assert service.pipeline._settings.escalation_ttl_s == 28800.0

    @pytest.mark.parametrize("bad", ["nonsense", "0", "-5"])
    def test_an_unusable_ttl_refuses_to_start(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bad: str
    ) -> None:
        _base_env(monkeypatch, tmp_path)
        monkeypatch.setenv(f"{pep_service.ENV_PREFIX}ESCALATION_TTL_S", bad)
        with pytest.raises(ValueError, match="ESCALATION_TTL_S"):
            pep_service.ServiceSettings.from_env()


class TestTheHarnessMatchesTheDeployedComposition:
    """`serve_pep.py` must do the same work per request as this file — TODO item 21.

    `performance.md`'s NFR-2 figure is a claim about the *deployed* PEP's overhead, measured
    through the load harness. The two are separate composition roots for good reasons (the
    harness seeds its own mandate, key and budget), but a difference in what happens on the
    request path makes the published number describe something nobody deploys.

    It drifted exactly that way: the harness hardcoded its policy principal and passed no
    caveat reader, while this file read both out of the token's block source (ADR-057). The
    gap was ~0.45 ms per depth-3 request, and nothing failed — the harness measured less and
    reported it as the product's overhead.

    These tests compare the two by behaviour rather than by reading the source, so a future
    hook added to one and not the other fails here.
    """

    @staticmethod
    def _harness_pipeline() -> Pipeline:
        """The load harness's own pipeline, assembled but not served.

        Compared by *behaviour* rather than by reading either file's source, because source
        text cannot tell a wired hook from a mentioned one — which is exactly how the drift
        survived review. `build_app` performs no I/O against the database it is handed, so
        an unreachable URL is fine here.
        """
        from scripts import serve_pep

        keys = generate_keypair()
        app, _token = serve_pep.build_app(
            database_url="postgresql+asyncpg://a:b@localhost:5432/c",
            mandate_id=uuid.uuid4(),
            private_key=keys.private_key,
            key_set=RootKeySet((keys.public_key,)),
            upstream=None,
            drop_audit=True,
        )
        pipeline: Pipeline | None = app.state.pipeline
        assert pipeline is not None, "the harness must build an enforcing PEP"
        return pipeline

    async def test_both_report_an_empty_pool_as_spent_not_as_an_outage(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An empty pool is spent, not unreachable, in the harness as in the deployment.

        APICTA-08 found the harness's own ledger copy re-raising the ledger's
        `LeaseUnavailableError`, which the pool counts as *unreachable*: a spent mandate then
        reads `LEASE_UNAVAILABLE` and every refused request schedules another top-up. The
        deployed `SessionLedger` translates it to the `None` that marks the mandate spent.
        """
        from agentiam_controlplane.db import ledger as ledger_db
        from agentiam_controlplane.errors import LeaseUnavailableError

        async def empty(*_args: object, **_kwargs: object) -> None:
            raise LeaseUnavailableError("no budget available in the pool")

        monkeypatch.setattr(ledger_db, "acquire", empty)
        pipeline = self._harness_pipeline()
        (pool,) = pipeline.pools.pools.values()
        grant = await pool._client.acquire(
            mandate_id=uuid.uuid4(),
            dimension=BudgetDimension.SPEND_BDT,
            requested=Decimal(1),
            pep_id="pep-perf",
            ttl=timedelta(seconds=30),
            now=datetime.now(UTC),
        )
        assert grant is None
        assert isinstance(pool._client, pep_service.SessionLedger)

    def test_both_read_the_agent_identity_off_the_token(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Neither may hardcode a name.

        Reading it costs a block-source parse, and NFR-2 has to include that cost because
        every deployed request pays it.
        """
        from agentiam_core.datalog import token_identity

        _base_env(monkeypatch, tmp_path)
        deployed = pep_service.build_service(pep_service.ServiceSettings.from_env())

        keys = generate_keypair()
        key_set = RootKeySet((keys.public_key,))
        now = datetime(2026, 9, 7, 12, 0, tzinfo=UTC)
        mandate = Mandate(
            mandate_id=uuid.uuid4(),
            task_id=uuid.uuid4(),
            principal_id="kc:alice",
            intent_hash="a" * 64,
            scopes=frozenset({"invoice:read"}),
            budget=Budget(spend_bdt=Decimal("500000")),
            max_depth=4,
            not_before=now,
            expires_at=now + timedelta(hours=1),
        )
        root = verify(mint_root(mandate, keys.private_key), key_set, now=now)
        child = verify(
            attenuate(
                root,
                [ScopeSubset(scopes=frozenset({"invoice:read"}))],
                agent_id="agt-from-the-token",
                role="payer",
            ),
            key_set,
            now=now,
        )

        # The deployed root reads it. The harness must too, or it does less work.
        assert deployed.principal_for(child).agent_id == "agt-from-the-token"
        assert token_identity(child).agent_id == "agt-from-the-token"

        harness_principal_for = self._harness_pipeline()._principal_for
        assert harness_principal_for(child).agent_id == "agt-from-the-token"

    def test_both_supply_a_caveat_reader(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Both must pass one.

        `Pipeline` defaults `caveats_for` to a function returning nothing, so an unwired
        harness silently skips the whole caveat read and reports the saving as speed.
        """
        _base_env(monkeypatch, tmp_path)
        deployed = pep_service.build_service(pep_service.ServiceSettings.from_env())

        harness = self._harness_pipeline()
        assert deployed.pipeline._caveats_for is not None
        assert harness._caveats_for is deployed.pipeline._caveats_for

    def test_neither_lets_the_token_choose_the_cedar_role(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """ADR-057 holds in both.

        A harness that read `role` from the block would also be measuring a policy
        evaluation the deployment never performs.
        """
        keys = generate_keypair()
        key_set = RootKeySet((keys.public_key,))
        now = datetime(2026, 9, 7, 12, 0, tzinfo=UTC)
        mandate = Mandate(
            mandate_id=uuid.uuid4(),
            task_id=uuid.uuid4(),
            principal_id="kc:alice",
            intent_hash="a" * 64,
            scopes=frozenset({"invoice:read"}),
            budget=Budget(spend_bdt=Decimal("500000")),
            max_depth=4,
            not_before=now,
            expires_at=now + timedelta(hours=1),
        )
        root = verify(mint_root(mandate, keys.private_key), key_set, now=now)
        promoted = verify(
            attenuate(root, [], agent_id="agt-sneaky", role="senior"), key_set, now=now
        )

        _base_env(monkeypatch, tmp_path)
        deployed = pep_service.build_service(pep_service.ServiceSettings.from_env())
        harness_principal_for = self._harness_pipeline()._principal_for

        for principal in (deployed.principal_for(promoted), harness_principal_for(promoted)):
            assert principal.role != "senior"
            assert principal.declared_role == "senior"


class TestLedgerClient:
    """`SessionLedger` — the PEP's adapter onto the control plane's `ACQUIRE`/`RELEASE`.

    The pool's contract (`agentiam_pep.pool.LedgerClient`) is that `acquire` *returns*
    `None` when the ledger has nothing left, and that `None` is what sets
    `mandate_exhausted` — the difference between `BUDGET_EXHAUSTED_MANDATE` and
    `LEASE_UNAVAILABLE`. The ledger *raises* `LeaseUnavailableError` for the same outcome.
    Until the adapter translated one into the other, the exception escaped the top-up task
    ("Task exception was never retrieved", 1,131 times in one PEP's log during the first
    `make demo-conc`), the flag was never set, and a spent mandate was reported as a lease
    that would come back if the agent retried.
    """

    class _Session:
        async def __aenter__(self) -> object:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

    def _ledger(self) -> pep_service.SessionLedger:
        return pep_service.SessionLedger(lambda: self._Session())

    async def _acquire(self, ledger: pep_service.SessionLedger) -> LeaseGrant | None:
        from agentiam_core.models import BudgetDimension

        return await ledger.acquire(
            mandate_id=uuid.uuid4(),
            dimension=BudgetDimension.SPEND_BDT,
            requested=Decimal(100),
            pep_id="pep-test",
            ttl=timedelta(seconds=60),
            now=datetime.now(UTC),
        )

    async def test_an_exhausted_pool_is_none_not_an_exception(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from agentiam_controlplane.db import ledger as ledger_db
        from agentiam_controlplane.errors import LeaseUnavailableError

        async def exhausted(*_: object, **__: object) -> object:
            raise LeaseUnavailableError("no budget available in the pool")

        monkeypatch.setattr(ledger_db, "acquire", exhausted)
        assert await self._acquire(self._ledger()) is None

    async def test_a_grant_is_passed_through(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from types import SimpleNamespace

        from agentiam_controlplane.db import ledger as ledger_db

        lease_id = uuid.uuid4()
        handed: list[datetime] = []

        async def granted(*_: object, **kw: object) -> object:
            # The schema owner's ledger: stamped on the clock it was handed (spec 04 §9.4).
            now = kw["now"]
            assert isinstance(now, datetime)
            handed.append(now)
            return SimpleNamespace(
                id=lease_id,
                granted=Decimal(100),
                granted_at=now,
                expires_at=now + timedelta(seconds=60),
                voucher=None,
            )

        monkeypatch.setattr(ledger_db, "acquire", granted)
        grant = await self._acquire(self._ledger())
        assert grant is not None
        expires = handed[0] + timedelta(seconds=60)
        assert (grant.id, grant.granted, grant.expires_at) == (lease_id, Decimal(100), expires)
        assert grant.voucher is None

    async def test_a_witnessed_budgets_voucher_is_passed_through(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Spec 14 §4: the pool sends it with the calls this lease funds."""
        from types import SimpleNamespace

        from agentiam_controlplane.db import ledger as ledger_db

        async def granted(*_: object, **kw: object) -> object:
            now = kw["now"]
            assert isinstance(now, datetime)
            return SimpleNamespace(
                id=uuid.uuid4(),
                granted=Decimal(100),
                granted_at=now,
                expires_at=now + timedelta(seconds=60),
                voucher="v" * 64,
            )

        monkeypatch.setattr(ledger_db, "acquire", granted)
        grant = await self._acquire(self._ledger())
        assert grant is not None
        assert grant.voucher == "v" * 64

    @pytest.mark.parametrize(
        "ledger_ahead",
        [
            # Measured on 2026-12-04: this host's Docker VM ran 693 s ahead of the host.
            timedelta(seconds=693),
            timedelta(seconds=-60),
            timedelta(0),
        ],
    )
    async def test_the_lease_is_counted_on_the_peps_clock_from_when_it_asked(
        self, monkeypatch: pytest.MonkeyPatch, ledger_ahead: timedelta
    ) -> None:
        """Spec 04 §9.4: no clock offset moves the end of a PEP login's lease.

        The lease is stamped on the ledger's clock, and the PEP counts its life from the
        instant it sent the `ACQUIRE`.
        """
        from types import SimpleNamespace

        from agentiam_controlplane.db import ledger as ledger_db

        sent: list[datetime] = []

        async def granted(*_: object, **kw: object) -> object:
            now = kw["now"]
            assert isinstance(now, datetime)
            sent.append(now)
            ledger_now = now + ledger_ahead
            return SimpleNamespace(
                id=uuid.uuid4(),
                granted=Decimal(100),
                granted_at=ledger_now,
                expires_at=ledger_now + timedelta(seconds=60),
                voucher=None,
            )

        monkeypatch.setattr(ledger_db, "acquire", granted)
        grant = await self._acquire(self._ledger())
        assert grant is not None
        assert grant.expires_at == sent[0] + timedelta(seconds=60)

    async def test_other_failures_still_raise(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Only "nothing left" means None. A dead database is not an empty pool, and turning
        # it into one would report BUDGET_EXHAUSTED_MANDATE during CH-1's outage.
        from agentiam_controlplane.db import ledger as ledger_db

        async def down(*_: object, **__: object) -> object:
            raise ConnectionRefusedError("postgres is down")

        monkeypatch.setattr(ledger_db, "acquire", down)
        with pytest.raises(ConnectionRefusedError):
            await self._acquire(self._ledger())
