"""`scripts/bootstrap_demo_secrets.py` — T-056 Part 2.

`pep_service.py` and `create_app_from_env()` both refuse to start without real
credentials: a root keypair, a signed policy bundle, and a route table. None of that can
be invented by a compose file, and there is no bundle-publishing service to fetch one
from (ADR-039, ADR-056). This script is the one place that generates them, so
`docker-compose.demo.yml`'s "one-command bring-up" has something real to mount.

**This is bootstrap plumbing, not demo content.** The Cedar source is
`agentiam_core.corpus.CORPUS_SOURCE` — the same 51-case-tested policy the activation gate
and the console already use — reused rather than invented, so the bundle this script signs
is provably not garbage. The route table is `scripts.serve_pep.ROUTES`, the same table the
load-test harness already exercises. Choosing realistic BD company names, BDT amounts and
demo narrative is T-057's job (`ROADMAP.md` M6); this script's job is narrower and stops at
"the containers can start and enforce something real."

**Idempotent by design.** Regenerating on every `docker compose up` would mint a new root
key and a new policy signature each time, invalidating any mandate or token a previous run
already issued. Existing output files are left alone unless `--force` is passed.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from scripts import bootstrap_demo_secrets

if TYPE_CHECKING:
    pass


class TestGenerate:
    def test_it_writes_every_file_pep_service_and_the_control_plane_need(
        self, tmp_path: Path
    ) -> None:
        bootstrap_demo_secrets.main(["--out", str(tmp_path)])

        for name in (
            "root_private_key.hex",
            "root_public_key.hex",
            "policy_bundle.json",
            "policy_bundle.sig",
            "policy_public_key.hex",
            "bundle_signing_key.hex",
            "audit_signing_key.hex",
            "audit_public_key.hex",
            "routes.json",
            "role_assignments.json",
        ):
            assert (tmp_path / name).exists(), f"missing {name}"

    def test_the_audit_key_is_a_matching_pair_apart_from_the_other_keys(
        self, tmp_path: Path
    ) -> None:
        """BC-06, spec 12 §2: the auditor's anchor is the public half of a fourth key."""
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        from agentiam_core.custody import public_key_hex

        bootstrap_demo_secrets.main(["--out", str(tmp_path)])
        private = Ed25519PrivateKey.from_private_bytes(
            bytes.fromhex((tmp_path / "audit_signing_key.hex").read_text(encoding="utf-8"))
        )
        published = (tmp_path / "audit_public_key.hex").read_text(encoding="utf-8")
        assert public_key_hex(private.public_key()) == published
        others = {
            (tmp_path / name).read_text(encoding="utf-8")
            for name in ("policy_public_key.hex", "root_public_key.hex")
        }
        assert published not in others

    def test_a_volume_from_before_bc06_gains_the_audit_key_and_rotates_nothing(
        self, tmp_path: Path
    ) -> None:
        bootstrap_demo_secrets.main(["--out", str(tmp_path)])
        kept = {
            name: (tmp_path / name).read_bytes()
            for name in (
                "root_private_key.hex",
                "bundle_signing_key.hex",
                "policy_bundle.sig",
                "policy_public_key.hex",
            )
        }
        (tmp_path / "audit_signing_key.hex").unlink()
        (tmp_path / "audit_public_key.hex").unlink()

        bootstrap_demo_secrets.main(["--out", str(tmp_path)])

        assert (tmp_path / "audit_signing_key.hex").exists()
        assert (tmp_path / "audit_public_key.hex").exists()
        for name, content in kept.items():
            assert (tmp_path / name).read_bytes() == content, f"{name} rotated"

    def test_the_root_keys_are_a_real_matching_pair(self, tmp_path: Path) -> None:
        from biscuit_auth import Algorithm, KeyPair, PrivateKey

        bootstrap_demo_secrets.main(["--out", str(tmp_path)])

        private_hex = (tmp_path / "root_private_key.hex").read_text(encoding="utf-8").strip()
        public_hex = (tmp_path / "root_public_key.hex").read_text(encoding="utf-8").strip()

        # `biscuit-python`'s bundled stubs are stale (same divergence pep_service.py's
        # `_root_keys` documents): `from_bytes` requires `Algorithm` at runtime though the
        # stub omits it.
        private_key = PrivateKey.from_bytes(  # type: ignore[call-arg]
            bytes.fromhex(private_hex),
            Algorithm.Ed25519,  # type: ignore[attr-defined]
        )
        derived = KeyPair.from_private_key(private_key).public_key.to_bytes().hex()
        assert derived == public_hex

    def test_the_bundle_verifies_against_the_published_public_key(self, tmp_path: Path) -> None:
        from agentiam_core.bundles import bundle_from_file, public_key_from_hex, verify_bundle

        bootstrap_demo_secrets.main(["--out", str(tmp_path)])

        payload = json.loads((tmp_path / "policy_bundle.json").read_text(encoding="utf-8"))
        signature = (tmp_path / "policy_bundle.sig").read_bytes()
        public_hex = (tmp_path / "policy_public_key.hex").read_text(encoding="utf-8").strip()

        # The same shared reader `pep_service.load_policy` and the control plane use: a
        # reader that drops a signed field — the catalogue since TODO item 29, `created_at`
        # since APICTA-01 — is a reader that verifies a different bundle.
        bundle = bundle_from_file(payload, (tmp_path / "policy_bundle.sig").read_bytes())
        # Raises on failure (T-025) — reaching the next line is the assertion.
        verify_bundle(bundle, signature, public_key_from_hex(public_hex))

    def test_the_bundle_is_the_real_tested_corpus_policy_not_invented_content(
        self, tmp_path: Path
    ) -> None:
        from agentiam_core.corpus import CORPUS_SOURCE

        bootstrap_demo_secrets.main(["--out", str(tmp_path)])
        payload = json.loads((tmp_path / "policy_bundle.json").read_text(encoding="utf-8"))
        assert payload["cedar_source"] == CORPUS_SOURCE

    def test_the_routes_file_matches_serve_peps_own_table(self, tmp_path: Path) -> None:
        from scripts.serve_pep import ROUTES

        bootstrap_demo_secrets.main(["--out", str(tmp_path)])
        written = json.loads((tmp_path / "routes.json").read_text(encoding="utf-8"))
        assert written == ROUTES

    def test_the_bundle_carries_the_corpus_tool_catalogue(self, tmp_path: Path) -> None:
        """The catalogue ships with the policy that reads it — TODO item 29.

        Without it every resource is `_UNKNOWN_TOOL` and the bundle's two
        resource-attribute rules are inert in the deployment.
        """
        from agentiam_core.corpus import CORPUS_TOOLS

        bootstrap_demo_secrets.main(["--out", str(tmp_path)])
        payload = json.loads((tmp_path / "policy_bundle.json").read_text(encoding="utf-8"))

        assert payload["tools"] == CORPUS_TOOLS

    def test_the_catalogue_is_covered_by_the_signature(self, tmp_path: Path) -> None:
        """`sensitivity` is an authorization input, so editing it on disk must not verify."""
        from agentiam_core.bundles import (
            BundleSignatureError,
            bundle_from_file,
            public_key_from_hex,
            verify_bundle,
        )

        bootstrap_demo_secrets.main(["--out", str(tmp_path)])
        payload = json.loads((tmp_path / "policy_bundle.json").read_text(encoding="utf-8"))
        signature = (tmp_path / "policy_bundle.sig").read_bytes()
        public_key = public_key_from_hex(
            (tmp_path / "policy_public_key.hex").read_text(encoding="utf-8")
        )

        payload["tools"]["payment_api"]["sensitivity"] = "low"
        with pytest.raises(BundleSignatureError):
            verify_bundle(
                bundle_from_file(payload, signature),
                signature,
                public_key,
            )

    def test_the_role_assignments_cover_every_agent_the_demo_lets_pay(self, tmp_path: Path) -> None:
        """Whoever the demo lets pay must be senior, or the forbid refuses every payment.

        `payment_api` is `critical` and the bundle forbids critical resources to non-seniors.
        The payer lineage is exactly who `seed_demo` gives `payment:initiate` to, plus the
        siblings `demo_concurrency` mints, which only ever pay.
        """
        from scripts.demo_concurrency import SIBLINGS
        from scripts.seed_demo import _CHILDREN, _DESCENDANTS

        bootstrap_demo_secrets.main(["--out", str(tmp_path)])
        roles = json.loads((tmp_path / "role_assignments.json").read_text(encoding="utf-8"))

        payers = {name for name, _, scopes, _ in _CHILDREN if "payment:initiate" in scopes}
        payers |= {name for _, name, _, scopes, _ in _DESCENDANTS if "payment:initiate" in scopes}
        payers |= {name for name, _ in SIBLINGS}
        assert {path.rsplit("/", 1)[-1] for path in roles} == payers
        assert set(roles.values()) == {"senior"}

    def test_no_agent_outside_the_payer_lineage_is_senior(self, tmp_path: Path) -> None:
        """The difference between this and `AGENTIAM_PEP_DEFAULT_ROLE=senior`.

        Making everyone senior would wire the catalogue and leave the forbid just as dead —
        `agt-doc-reader` would be "senior" too, which is a claim nobody would write down.
        """
        bootstrap_demo_secrets.main(["--out", str(tmp_path)])
        roles = json.loads((tmp_path / "role_assignments.json").read_text(encoding="utf-8"))

        assert not any("doc-reader" in path or "negotiator" in path for path in roles)

    def test_the_role_map_loads_under_the_pep_s_own_rules(self, tmp_path: Path) -> None:
        """It must survive `_refuse_widening_roles`, or the demo stack refuses to start."""
        from scripts import pep_service

        bootstrap_demo_secrets.main(["--out", str(tmp_path)])
        settings = object.__new__(pep_service.ServiceSettings)
        object.__setattr__(settings, "role_assignments_path", tmp_path / "role_assignments.json")

        assert set(pep_service.load_role_assignments(settings).values()) == {"senior"}

    def test_it_creates_the_output_directory_if_absent(self, tmp_path: Path) -> None:
        target = tmp_path / "nested" / "dir"
        bootstrap_demo_secrets.main(["--out", str(target)])
        assert (target / "root_public_key.hex").exists()


class TestTheBundleSigningKey:
    """APICTA-01: the control plane signs every bundle after the first, so it needs the key.

    Until then bootstrap signed the boot bundle with a key it then discarded, which is why no
    second bundle could ever be signed (spec 05 §5.7.2).
    """

    def test_the_key_is_persisted_and_matches_the_published_public_half(
        self, tmp_path: Path
    ) -> None:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        from agentiam_core.bundles import public_key_to_hex

        bootstrap_demo_secrets.main(["--out", str(tmp_path)])
        key = Ed25519PrivateKey.from_private_bytes(
            bytes.fromhex((tmp_path / "bundle_signing_key.hex").read_text(encoding="utf-8"))
        )
        published = (tmp_path / "policy_public_key.hex").read_text(encoding="utf-8")
        assert public_key_to_hex(key.public_key()) == published

    def test_only_the_owner_can_read_it(self, tmp_path: Path) -> None:
        bootstrap_demo_secrets.main(["--out", str(tmp_path)])
        assert (tmp_path / "bundle_signing_key.hex").stat().st_mode & 0o777 == 0o600

    def test_a_new_boot_bundle_carries_a_timestamp(self, tmp_path: Path) -> None:
        import json

        bootstrap_demo_secrets.main(["--out", str(tmp_path)])
        payload = json.loads((tmp_path / "policy_bundle.json").read_text(encoding="utf-8"))
        assert payload["created_at"].endswith("+00:00")

    def test_a_volume_from_before_the_key_existed_is_completed_without_rotating_the_root(
        self, tmp_path: Path
    ) -> None:
        """Every demo volume seeded before APICTA-01 is in exactly this state.

        Regenerating it wholesale would rotate the root key and invalidate every token the
        seeder minted. Only the policy half needs replacing: a new key, the boot bundle
        re-signed with it, the public half rewritten.
        """
        bootstrap_demo_secrets.main(["--out", str(tmp_path)])
        root_before = (tmp_path / "root_private_key.hex").read_text(encoding="utf-8")
        policy_key_before = (tmp_path / "policy_public_key.hex").read_text(encoding="utf-8")
        (tmp_path / "bundle_signing_key.hex").unlink()

        bootstrap_demo_secrets.main(["--out", str(tmp_path)])

        assert (tmp_path / "root_private_key.hex").read_text(encoding="utf-8") == root_before
        assert (tmp_path / "bundle_signing_key.hex").exists()
        assert (tmp_path / "policy_public_key.hex").read_text(encoding="utf-8") != policy_key_before
        self._assert_bundle_verifies(tmp_path)

    @staticmethod
    def _assert_bundle_verifies(out: Path) -> None:
        import json

        from agentiam_core.bundles import bundle_from_file, public_key_from_hex, verify_bundle

        payload = json.loads((out / "policy_bundle.json").read_text(encoding="utf-8"))
        bundle = bundle_from_file(payload, (out / "policy_bundle.sig").read_bytes())
        verify_bundle(
            bundle,
            (out / "policy_bundle.sig").read_bytes(),
            public_key_from_hex((out / "policy_public_key.hex").read_text(encoding="utf-8")),
        )


class TestIdempotency:
    def test_a_second_run_does_not_rotate_the_keys(self, tmp_path: Path) -> None:
        # Regenerating on every `docker compose up` would invalidate every mandate and
        # token a previous run already issued.
        bootstrap_demo_secrets.main(["--out", str(tmp_path)])
        first = (tmp_path / "root_public_key.hex").read_text(encoding="utf-8")

        bootstrap_demo_secrets.main(["--out", str(tmp_path)])
        second = (tmp_path / "root_public_key.hex").read_text(encoding="utf-8")

        assert first == second

    def test_a_second_run_does_not_re_sign_the_bundle(self, tmp_path: Path) -> None:
        bootstrap_demo_secrets.main(["--out", str(tmp_path)])
        first_sig = (tmp_path / "policy_bundle.sig").read_bytes()

        bootstrap_demo_secrets.main(["--out", str(tmp_path)])
        second_sig = (tmp_path / "policy_bundle.sig").read_bytes()

        assert first_sig == second_sig

    def test_a_second_run_refreshes_a_stale_role_map_without_rotating(self, tmp_path: Path) -> None:
        """An agent added to the demo tree must reach an existing secrets volume.

        Otherwise its payments are refused by the sensitivity forbid until someone rotates
        the keys by hand — and rotating invalidates every token already minted.
        """
        bootstrap_demo_secrets.main(["--out", str(tmp_path)])
        first_key = (tmp_path / "root_public_key.hex").read_text(encoding="utf-8")
        (tmp_path / "role_assignments.json").write_text("{}", encoding="utf-8")

        bootstrap_demo_secrets.main(["--out", str(tmp_path)])

        roles = json.loads((tmp_path / "role_assignments.json").read_text(encoding="utf-8"))
        assert roles == bootstrap_demo_secrets.ROLE_ASSIGNMENTS
        assert (tmp_path / "root_public_key.hex").read_text(encoding="utf-8") == first_key

    def test_a_second_run_refreshes_a_stale_route_table_without_rotating(
        self, tmp_path: Path
    ) -> None:
        """A route added to `serve_pep.ROUTES` must reach an existing secrets volume.

        APICTA-06's MCP rules are the case that found it: a volume bootstrapped before them
        kept the old `routes.json`, so every `tools/call` was refused as unmapped on a stack
        whose code had them. Same shape as the role map above, and the same fix.
        """
        from scripts.serve_pep import ROUTES

        bootstrap_demo_secrets.main(["--out", str(tmp_path)])
        first_key = (tmp_path / "root_public_key.hex").read_text(encoding="utf-8")
        (tmp_path / "routes.json").write_text('{"routes": []}', encoding="utf-8")

        bootstrap_demo_secrets.main(["--out", str(tmp_path)])

        assert json.loads((tmp_path / "routes.json").read_text(encoding="utf-8")) == ROUTES
        assert (tmp_path / "root_public_key.hex").read_text(encoding="utf-8") == first_key

    def test_force_does_rotate(self, tmp_path: Path) -> None:
        bootstrap_demo_secrets.main(["--out", str(tmp_path)])
        first = (tmp_path / "root_public_key.hex").read_text(encoding="utf-8")

        bootstrap_demo_secrets.main(["--out", str(tmp_path), "--force"])
        second = (tmp_path / "root_public_key.hex").read_text(encoding="utf-8")

        assert first != second

    def test_a_partial_directory_is_regenerated_wholesale_not_patched(self, tmp_path: Path) -> None:
        # If a previous run was killed after writing the root key but before signing the
        # bundle, the next run must produce a complete, internally-consistent set rather
        # than trying to salvage the partial one. True partial-resume would need the
        # policy *signing* key persisted too — it currently is not, deliberately, since
        # nothing needs it once the bundle is signed — so "keep the root key, only
        # re-sign the bundle" is not a distinction this script can make safely. A fresh,
        # complete set is simpler and costs nothing: an interrupted run never published
        # anything a rotation could invalidate.
        bootstrap_demo_secrets.main(["--out", str(tmp_path)])
        (tmp_path / "policy_bundle.json").unlink()
        (tmp_path / "policy_bundle.sig").unlink()

        bootstrap_demo_secrets.main(["--out", str(tmp_path)])

        for name in (
            "root_private_key.hex",
            "root_public_key.hex",
            "policy_bundle.json",
            "policy_bundle.sig",
            "policy_public_key.hex",
            "routes.json",
            "role_assignments.json",
        ):
            assert (tmp_path / name).exists(), f"missing {name} after completing a partial run"


class TestCli:
    def test_default_out_dir_is_reported(self, capsys: pytest.CaptureFixture[str]) -> None:
        parser = bootstrap_demo_secrets.build_parser()
        args = parser.parse_args([])
        assert args.out  # has some default, not required on the command line
