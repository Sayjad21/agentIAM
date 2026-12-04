"""Signed custody, without a database — spec 12, BC-06, ADR-091.

`verify_bundle` is the auditor's whole trust in a payment: these build a bundle the way the
control plane does (`assemble_bundle`), then change it the ways an attacker would and require
that the check that fails is the one that names what was changed.
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from agentiam_core.custody import (
    APPROVAL_TAG,
    CHECKPOINT_TAG,
    KEY_TAG,
    BundleFormatError,
    BundleVerification,
    RecordSigner,
    SealedRange,
    approval_statement,
    assemble_bundle,
    checkpoint_statement,
    custody_graph,
    inclusion_proof,
    key_id_for,
    key_statement,
    leaf_hash,
    merkle_root,
    public_key_hex,
    record_message,
    sign_statement,
    statement_hash,
    statement_message,
    verify_bundle,
    verify_inclusion,
    verify_signature,
)
from agentiam_core.errors import ReasonCode
from agentiam_core.hashing import chain_hash
from agentiam_core.models import Budget, DecisionRecord, Outcome

T0 = datetime(2026, 12, 4, 10, 0, tzinfo=UTC)


class TestTheMerkleTree:
    #: RFC 6962's reference leaves and the roots of their first n, from the Certificate
    #: Transparency test suite. Matching all eight pins the tree to the standard.
    LEAVES = ("", "00", "10", "2021", "3031", "40414243", "5051525354555657",
              "606162636465666768696a6b6c6d6e6f")  # fmt: skip
    ROOTS = (
        "6e340b9cffb37a989ca544e6bb780a2c78901d3fb33738768511a30617afa01d",
        "fac54203e7cc696cf0dfcb42c92a1d9dbaf70ad9e621f4bd8d98662f00e3c125",
        "aeb6bcfe274b70a14fb067a5e5578264db0fa9b51af5e0ba159158f329e06e77",
        "d37ee418976dd95753c1c73862b9398fa2a2cf9b4ff0fdfe8b30cd95209614b7",
        "4e3bbb1f7b478dcfe71fb631631519a3bca12c9aefca1612bfce4c13a86264d4",
        "76e67dadbcdf1e10e1b74ddc608abd2f98dfb16fbce75277b5232a127f2087ef",
        "ddb89be403809e325750d3d263cd78929c2942b7942a34b77e122c9594a74c8c",
        "5dc9da79a70659a9ad559cb701ded9a2ab9d823aad2f4960cfe370eff4604328",
    )

    @staticmethod
    def _hashed(leaves: tuple[str, ...]) -> list[bytes]:
        return [hashlib.sha256(b"\x00" + bytes.fromhex(x)).digest() for x in leaves]

    def test_the_roots_are_rfc_6962s(self) -> None:
        hashed = self._hashed(self.LEAVES)
        for n, expected in enumerate(self.ROOTS, start=1):
            assert merkle_root(hashed[:n]).hex() == expected, n

    def test_every_leaf_of_every_tree_up_to_40_proves_its_inclusion(self) -> None:
        for n in range(1, 41):
            leaves = [leaf_hash(seq, f"{seq:064x}") for seq in range(n)]
            root = merkle_root(leaves)
            for i in range(n):
                proof = inclusion_proof(leaves, i)
                assert verify_inclusion(leaves[i], i, n, proof, root), (n, i)
                assert len(proof) <= max(1, (n - 1).bit_length())

    def test_a_proof_for_the_wrong_leaf_index_or_size_fails(self) -> None:
        leaves = [leaf_hash(seq, f"{seq:064x}") for seq in range(13)]
        root = merkle_root(leaves)
        proof = inclusion_proof(leaves, 5)
        assert not verify_inclusion(leaves[6], 5, 13, proof, root)
        assert not verify_inclusion(leaves[5], 4, 13, proof, root)
        # The size fixes the path's shape. (It comes from the signed checkpoint, so a verifier
        # never takes it from the proof's sender; one that changes the shape must fail.)
        assert not verify_inclusion(leaves[5], 5, 6, proof, root)
        assert not verify_inclusion(leaves[5], 13, 13, proof, root)
        tampered = [proof[0][:-1] + bytes([proof[0][-1] ^ 1]), *proof[1:]]
        assert not verify_inclusion(leaves[5], 5, 13, tampered, root)

    def test_an_interior_node_cannot_pass_for_a_leaf(self) -> None:
        # The second-preimage attack (RFC 6962 §2.1): present the left subtree's root as a leaf.
        # At the tree's signed size the path is the wrong length for it...
        leaves = [leaf_hash(seq, f"{seq:064x}") for seq in range(4)]
        root = merkle_root(leaves)
        left = merkle_root(leaves[:2])
        assert not verify_inclusion(left, 0, 4, [merkle_root(leaves[2:])], root)
        # ...and no record hashes to it: a leaf is hashed under 0x00, a node under 0x01.
        joined = leaves[0] + leaves[1]
        assert hashlib.sha256(b"\x00" + joined).digest() != left
        assert hashlib.sha256(b"\x01" + joined).digest() == left

    def test_the_leaf_binds_the_seq(self) -> None:
        assert leaf_hash(7, "ab" * 32) != leaf_hash(8, "ab" * 32)


class TestSignatures:
    def test_a_key_id_is_the_first_16_hex_of_the_keys_sha256(self) -> None:
        signer = RecordSigner.generate()
        raw = bytes.fromhex(signer.public_key)
        assert signer.key_id == hashlib.sha256(raw).hexdigest()[:16] == key_id_for(raw.hex())

    def test_a_record_signature_verifies_and_one_changed_field_does_not(self) -> None:
        signer = RecordSigner.generate()
        body = _record(seq_agent="agt-payer").model_dump(mode="json")
        signature = signer.sign(body)
        public = signer.private_key.public_key()
        assert verify_signature(public, record_message(body), signature)
        body["outcome"] = "deny"
        assert not verify_signature(public, record_message(body), signature)

    def test_one_purposes_signature_never_verifies_as_anothers(self) -> None:
        key = Ed25519PrivateKey.generate()
        statement = {"id": 1, "approver": "kc:cfo"}
        signed = sign_statement(key, CHECKPOINT_TAG, statement)
        public = key.public_key()
        assert verify_signature(
            public, statement_message(CHECKPOINT_TAG, statement), signed["signature"]
        )
        for tag in (APPROVAL_TAG, KEY_TAG):
            assert not verify_signature(
                public, statement_message(tag, statement), signed["signature"]
            )

    def test_malformed_signature_hex_is_a_failure_not_an_exception(self) -> None:
        key = Ed25519PrivateKey.generate()
        assert not verify_signature(key.public_key(), b"x", "not-hex")

    def test_signing_cost(self) -> None:
        """Spec 12 §10: printed with `-s`; bounded loosely so a slow CI box does not flake."""
        signer = RecordSigner.generate()
        bodies = [_record(seq_agent=f"agt-{i}").model_dump(mode="json") for i in range(500)]
        start = time.perf_counter()
        for body in bodies:
            signer.sign(body)
        per_record_us = (time.perf_counter() - start) / len(bodies) * 1e6
        print(f"\nEd25519 record signature, canonicalization included: {per_record_us:.1f} µs")
        assert per_record_us < 2000


# --- a bundle built the way the control plane builds one -------------------------------------


def _record(
    *,
    seq_agent: str,
    task_id: uuid.UUID | None = None,
    ids: list[str] | None = None,
    outcome: Outcome = Outcome.ALLOW,
    pep_id: str = "pep-1",
    at: datetime = T0,
) -> DecisionRecord:
    reason = {
        Outcome.ALLOW: ReasonCode.OK,
        Outcome.ESCALATE: ReasonCode.APPROVAL_REQUIRED,
        Outcome.DENY: ReasonCode.POLICY_DENIED,
    }[outcome]
    return DecisionRecord(
        decision_id=uuid.uuid4(),
        trace_id="trace",
        timestamp=at,
        pep_id=pep_id,
        token_chain_ids=ids or ["blk-root"],
        principal_id="kc:rahim",
        task_id=task_id or uuid.uuid4(),
        agent_id=seq_agent,
        depth=len(ids or ["blk-root"]) - 1,
        scope="payment:initiate",
        tool_id="payment_api",
        arg_digest="a" * 64,
        outcome=outcome,
        reason_code=reason,
        policy_version="demo-1",
        budget_before=Budget(spend_bdt=Decimal(100000)),
        budget_after=Budget(spend_bdt=Decimal(25000)),
        latency_us=40,
    )


class Story:
    """One task, two PEPs, an escalation, an approval, two checkpoints, other tasks between.

    The payer delegates to the settlement agent; its ৳75,000 payment escalates; `kc:cfo`
    approves, which mints an elevated token rooted at `blk-elev`; the settlement agent pays
    with it. Records of an unrelated task sit between, so the task's seqs are not contiguous.
    """

    def __init__(self) -> None:
        """Two PEPs, keys registered, the story's records signed and sealed."""
        self.audit_key = Ed25519PrivateKey.generate()
        self.peps = {"pep-1": RecordSigner.generate(), "pep-2": RecordSigner.generate()}
        self.logins = {"pep-1": "pep_1", "pep-2": "pep_2"}
        self.task_id = uuid.uuid4()
        other = uuid.uuid4()
        t = self.task_id
        rows: list[tuple[DecisionRecord, str]] = [
            (_record(seq_agent="agt-payer", task_id=t, ids=["blk-root"]), "pep-1"),
            (_record(seq_agent="agt-x", task_id=other, pep_id="pep-2"), "pep-2"),
            (
                _record(
                    seq_agent="agt-settlement",
                    task_id=t,
                    ids=["blk-root", "blk-settle"],
                    outcome=Outcome.ESCALATE,
                ),
                "pep-1",
            ),
            (_record(seq_agent="agt-y", task_id=other, pep_id="pep-2"), "pep-2"),
            (_record(seq_agent="agt-z", task_id=other, pep_id="pep-2"), "pep-2"),
            (
                _record(
                    seq_agent="agt-settlement",
                    task_id=t,
                    ids=["blk-elev", "blk-elev-payer", "blk-elev-settle"],
                    pep_id="pep-2",
                    at=T0 + timedelta(minutes=2),
                ),
                "pep-2",
            ),
            (_record(seq_agent="agt-w", task_id=other, pep_id="pep-2"), "pep-2"),
        ]
        self.chain: list[dict[str, Any]] = []
        prev: str | None = None
        for seq, (record, pep) in enumerate(rows, start=1):
            body = record.model_dump(mode="json")
            record_hash = chain_hash(prev, body)
            self.chain.append(
                {
                    "seq": seq,
                    "prev_hash": prev,
                    "record_hash": record_hash,
                    "record": body,
                    "key_id": self.peps[pep].key_id,
                    "signature": self.peps[pep].sign(body),
                }
            )
            prev = record_hash
        self.escalated = self.chain[2]
        self.payment = self.chain[5]

        leaves = [(r["seq"], r["record_hash"]) for r in self.chain]
        first = checkpoint_statement(
            checkpoint_id=1, leaves=leaves[:4], prev=None, signed_at="2026-12-04T10:01:00Z"
        )
        second = checkpoint_statement(
            checkpoint_id=2,
            leaves=leaves[4:],
            prev=statement_hash(CHECKPOINT_TAG, first),
            signed_at="2026-12-04T10:03:00Z",
        )
        self.sealed = [
            SealedRange(sign_statement(self.audit_key, CHECKPOINT_TAG, first), leaves[:4]),
            SealedRange(sign_statement(self.audit_key, CHECKPOINT_TAG, second), leaves[4:]),
        ]
        self.keys = [
            sign_statement(
                self.audit_key,
                KEY_TAG,
                key_statement(
                    key_id=signer.key_id,
                    public_key=signer.public_key,
                    login=self.logins[pep],
                    pep_id=pep,
                    registered_at="2026-12-04T09:00:00Z",
                ),
            )
            for pep, signer in self.peps.items()
        ]
        self.approvals = [
            sign_statement(
                self.audit_key,
                APPROVAL_TAG,
                approval_statement(
                    escalation_id=str(uuid.uuid4()),
                    decision_id=self.escalated["record"]["decision_id"],
                    task_id=str(t),
                    agent_id="agt-settlement",
                    principal_id="kc:rahim",
                    approver="kc:cfo",
                    resolved_at="2026-12-04T10:01:30Z",
                    scopes=["payment:initiate"],
                    amount="75000.0000",
                    elevated_root="blk-elev",
                ),
            )
        ]

    def bundle(self, **over: Any) -> dict[str, Any]:
        args: dict[str, Any] = {
            "subject": {
                "decision_id": self.payment["record"]["decision_id"],
                "task_id": str(self.task_id),
            },
            "exported_at": "2026-12-04T10:05:00Z",
            "audit_key": self.audit_key,
            "keys": self.keys,
            "records": [r for r in self.chain if r["record"]["task_id"] == str(self.task_id)],
            "sealed": self.sealed,
            "approvals": self.approvals,
        }
        return assemble_bundle(**(args | over))

    def verify(self, bundle: dict[str, Any]) -> BundleVerification:
        return verify_bundle(bundle, self.audit_key.public_key())


@pytest.fixture
def story() -> Story:
    return Story()


def _failed(result: BundleVerification) -> set[tuple[str, str]]:
    return {(c.kind, c.subject) for c in result.failures}


def _seq(bundle: dict[str, Any], seq: int) -> dict[str, Any]:
    return next(r for r in bundle["records"] if r["seq"] == seq)


def _subject(record: dict[str, Any]) -> str:
    return f"seq {record['seq']} (decision {record['record']['decision_id'][:12]}…)"


class TestAnHonestBundle:
    def test_every_check_passes(self, story: Story) -> None:
        result = story.verify(story.bundle())
        assert result.ok, list(result.failures)
        kinds = {c.kind for c in result.checks}
        assert kinds == {
            "manifest",
            "key",
            "checkpoint",
            "record-signature",
            "record-hash",
            "record-inclusion",
            "approval",
            "approval-link",
        }

    def test_it_survives_a_json_round_trip(self, story: Story) -> None:
        bundle = json.loads(json.dumps(story.bundle()))
        assert story.verify(bundle).ok

    def test_it_holds_only_the_tasks_records_with_their_proofs(self, story: Story) -> None:
        bundle = story.bundle()
        assert [r["seq"] for r in bundle["records"]] == [1, 3, 6]
        assert [r["checkpoint"] for r in bundle["records"]] == [1, 1, 2]
        assert [c["statement"]["id"] for c in bundle["checkpoints"]] == [1, 2]

    def test_the_approval_links_the_escalation_to_the_payment_it_funded(self, story: Story) -> None:
        result = story.verify(story.bundle())
        link = next(c for c in result.checks if c.kind == "approval-link")
        assert link.ok
        assert "funded seq 6" in link.detail

    def test_the_graph_traces_the_payment_to_a_person(self, story: Story) -> None:
        bundle = story.bundle()
        graph = custody_graph(bundle, story.verify(bundle))
        assert graph["ok"]
        labels = {n["id"]: n["label"] for n in graph["nodes"]}
        edges = {(labels[e["source"]], labels[e["target"]], e["kind"]) for e in graph["edges"]}
        assert ("kc:rahim", "agt-payer", "mandate") in edges
        assert ("agt-payer", "agt-settlement", "delegated") in edges
        assert ("kc:cfo", "#6 payment:initiate ALLOW", "approved") in edges
        assert ("#3 payment:initiate ESCALATE", "kc:cfo", "escalated-to") in edges
        assert ("kc:cfo", "elevated mandate", "minted") in edges
        assert ("pep-2 (pep_2)", "#6 payment:initiate ALLOW", "signed") in edges
        assert ("#6 payment:initiate ALLOW", "checkpoint 2", "sealed-in") in edges
        assert all(e["ok"] for e in graph["edges"])
        subject = [n for n in graph["nodes"] if n.get("subject")]
        assert [n["seq"] for n in subject] == [6]


class TestEveryChangeIsNamed:
    def test_one_changed_byte_in_the_file_names_the_signature_that_fails(
        self, story: Story
    ) -> None:
        """The demo beat: a byte changed in the exported file, not in a parsed structure."""
        text = json.dumps(story.bundle())
        before = '"spend_bdt": "25000"'
        assert before in text
        changed = json.loads(text.replace(before, '"spend_bdt": "95000"', 1))
        result = story.verify(changed)
        assert not result.ok
        first = changed["records"][0]
        assert ("record-signature", _subject(first)) in _failed(result)
        signature = next(c for c in result.failures if c.kind == "record-signature")
        assert "pep_1" in signature.detail
        assert first["key_id"] in signature.detail

    def test_a_rewritten_record_with_its_hash_recomputed_is_still_caught(
        self, story: Story
    ) -> None:
        """What a database writer does (spec 08 §7 row 2): edit, then make the chain agree."""
        bundle = story.bundle()
        target = _seq(bundle, 3)
        target["record"]["outcome"] = "allow"
        target["record"]["reason_code"] = "OK"
        target["record_hash"] = chain_hash(target["prev_hash"], target["record"])
        failed = _failed(story.verify(bundle))
        assert ("record-signature", _subject(target)) in failed
        assert ("record-inclusion", _subject(target)) in failed
        assert ("record-hash", _subject(target)) not in failed
        assert ("manifest", "manifest") in failed

    def test_a_record_claiming_another_pep_fails_even_signed_by_a_real_key(
        self, story: Story
    ) -> None:
        """A hijacked PEP framing its neighbour: pep_2's own key, pep-1's name."""
        forged = _record(seq_agent="agt-payer", task_id=story.task_id, pep_id="pep-1")
        body = forged.model_dump(mode="json")
        record = {
            "seq": 8,
            "prev_hash": story.chain[-1]["record_hash"],
            "record_hash": chain_hash(story.chain[-1]["record_hash"], body),
            "record": body,
            "key_id": story.peps["pep-2"].key_id,
            "signature": story.peps["pep-2"].sign(body),
        }
        bundle = story.bundle(records=[*story.bundle()["records"], record])
        result = story.verify(bundle)
        check = next(c for c in result.failures if c.kind == "record-signature")
        assert "claims PEP 'pep-1' but was signed by pep_2" in check.detail

    def test_a_removed_record_breaks_the_manifest_and_the_approvals_link(
        self, story: Story
    ) -> None:
        bundle = story.bundle()
        removed = _seq(bundle, 3)
        bundle["records"] = [r for r in bundle["records"] if r["seq"] != 3]
        result = story.verify(bundle)
        manifest = next(c for c in result.failures if c.kind == "manifest")
        assert "lists record seq 3, which the bundle does not hold" in manifest.detail
        link = next(c for c in result.failures if c.kind == "approval-link")
        assert removed["record"]["decision_id"][:12] in link.detail

    def test_a_changed_approver_fails_the_attestation(self, story: Story) -> None:
        bundle = story.bundle()
        bundle["approvals"][0]["statement"]["approver"] = "kc:intern"
        failed = _failed(story.verify(bundle))
        assert any(kind == "approval" and "kc:intern" in s for kind, s in failed)

    def test_a_changed_checkpoint_root_fails_it_and_every_record_it_sealed(
        self, story: Story
    ) -> None:
        bundle = story.bundle()
        bundle["checkpoints"][1]["statement"]["root"] = "00" * 32
        failed = _failed(story.verify(bundle))
        assert ("checkpoint", "checkpoint 2") in failed
        assert ("record-inclusion", _subject(_seq(bundle, 6))) in failed
        assert ("record-inclusion", _subject(_seq(bundle, 1))) not in failed

    def test_a_replaced_checkpoint_breaks_the_next_ones_prev(self, story: Story) -> None:
        leaves = story.sealed[0].leaves
        other = checkpoint_statement(
            checkpoint_id=1, leaves=leaves, prev=None, signed_at="2026-12-04T09:59:00Z"
        )
        replaced = SealedRange(sign_statement(story.audit_key, CHECKPOINT_TAG, other), leaves)
        result = story.verify(story.bundle(sealed=[replaced, story.sealed[1]]))
        check = next(c for c in result.failures if c.subject == "checkpoint 2")
        assert "prev does not name checkpoint 1" in check.detail

    def test_a_stripped_signature_is_reported_unsigned(self, story: Story) -> None:
        bundle = story.bundle()
        target = _seq(bundle, 1)
        target["signature"] = None
        check = next(c for c in story.verify(bundle).failures if c.kind == "record-signature")
        assert check.detail.startswith("unsigned")

    def test_the_wrong_trust_anchor_fails_everything_it_signed(self, story: Story) -> None:
        bundle = story.bundle()
        result = verify_bundle(bundle, Ed25519PrivateKey.generate().public_key())
        kinds = {c.kind for c in result.failures}
        assert {"manifest", "key", "checkpoint", "approval"} <= kinds
        manifest = next(c for c in result.failures if c.kind == "manifest")
        assert bundle["audit_key_id"] in manifest.detail

    def test_a_failed_check_is_a_red_edge_into_the_node_it_is_about(self, story: Story) -> None:
        bundle = story.bundle()
        _seq(bundle, 6)["record"]["agent_id"] = "agt-someone-else"
        graph = custody_graph(bundle, story.verify(bundle))
        red = [e for e in graph["edges"] if not e["ok"]]
        assert red
        assert {e["target"] for e in red if e["kind"] == "signed"} == {
            f"decision:{_seq(bundle, 6)['record']['decision_id']}"
        }

    def test_a_file_that_is_not_a_bundle_is_a_format_error(self, story: Story) -> None:
        bundle = story.bundle()
        del bundle["manifest"]
        with pytest.raises(BundleFormatError, match="manifest"):
            story.verify(bundle)
        with pytest.raises(BundleFormatError, match="format"):
            story.verify({"format": "something-else"})


def test_the_audit_key_id_is_the_anchors() -> None:
    key = Ed25519PrivateKey.generate()
    bundle = assemble_bundle(
        subject={"decision_id": "d", "task_id": "t"},
        exported_at="2026-12-04T10:05:00Z",
        audit_key=key,
        keys=[],
        records=[],
        sealed=[],
        approvals=[],
    )
    assert bundle["audit_key_id"] == key_id_for(public_key_hex(key.public_key()))
    assert verify_bundle(bundle, key.public_key()).ok
