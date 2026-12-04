"""Signed custody: record signatures, Merkle checkpoints, the offline bundle — spec 12, BC-06.

Spec 08's chain is tamper-evident to anyone who cannot write the database. This module is what
turns it into evidence for someone who cannot read the database either: an auditor holding one
public key (the audit service's) and one exported file checks who decided a payment, who
approved it, and that nothing between them was changed, and is told which check fails if one
does.

Pure: no I/O, no clock. The PEP signs with `RecordSigner`, the control plane builds and signs
statements with `sign_statement`, and `verify_bundle` reads only the bundle and the trust anchor,
which is what lets `scripts/verify_custody.py` run on a laptop with no database.

The Merkle tree is RFC 9162 §2.1 (Certificate Transparency's): leaves hashed under a 0x00 prefix
and nodes under 0x01, so a leaf can never pass for an interior node.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from agentiam_core.errors import CanonicalizationError
from agentiam_core.hashing import canonical_json, chain_hash, sha256_hex

__all__ = [
    "APPROVAL_TAG",
    "BUNDLE_FORMAT",
    "CHECKPOINT_TAG",
    "KEY_TAG",
    "MANIFEST_TAG",
    "RECORD_TAG",
    "BundleFormatError",
    "BundleVerification",
    "Check",
    "RecordSigner",
    "SealedRange",
    "approval_statement",
    "assemble_bundle",
    "checkpoint_statement",
    "custody_graph",
    "inclusion_proof",
    "key_id_for",
    "key_statement",
    "leaf_hash",
    "manifest_statement",
    "merkle_root",
    "public_key_from_hex",
    "public_key_hex",
    "record_message",
    "sign_statement",
    "statement_hash",
    "statement_message",
    "verify_bundle",
    "verify_inclusion",
    "verify_signature",
]

#: Domain tags (spec 12 §2). Each ends in a newline, and a policy bundle's payload begins with
#: `{`, so no message of one kind can equal a message of another.
RECORD_TAG: Final = b"agentiam.audit.record.v1\n"
KEY_TAG: Final = b"agentiam.audit.key.v1\n"
CHECKPOINT_TAG: Final = b"agentiam.audit.checkpoint.v1\n"
APPROVAL_TAG: Final = b"agentiam.audit.approval.v1\n"
MANIFEST_TAG: Final = b"agentiam.custody.manifest.v1\n"

BUNDLE_FORMAT: Final = "agentiam.custody.v1"

_LEAF_PREFIX: Final = b"\x00"
_NODE_PREFIX: Final = b"\x01"


# --- keys and signatures ----------------------------------------------------------------------


def public_key_hex(public_key: Ed25519PublicKey) -> str:
    """The raw 32-byte public key as 64 lower-case hex characters."""
    return public_key.public_bytes(Encoding.Raw, PublicFormat.Raw).hex()


def public_key_from_hex(text: str) -> Ed25519PublicKey:
    """Parse a published public key: 64 hex characters, surrounding whitespace ignored.

    Raises:
        ValueError: It is not hex, or not 32 bytes.
    """
    try:
        raw = bytes.fromhex(text.strip())
    except ValueError as exc:
        raise ValueError("the key is not hex") from exc
    if len(raw) != 32:
        raise ValueError(f"the key is {len(raw)} bytes; an Ed25519 public key is 32")
    return Ed25519PublicKey.from_public_bytes(raw)


def key_id_for(public_key: str) -> str:
    """A key's id: the first 16 hex characters of `sha256(raw key)` — spec 12 §3.2.

    The same expression migration `0014`'s `audit_register_key` computes in SQL, so the id a
    PEP is told at registration is the id a verifier recomputes from the certificate.
    """
    return hashlib.sha256(bytes.fromhex(public_key)).hexdigest()[:16]


def record_message(body: Mapping[str, Any]) -> bytes:
    """What a PEP signs: the record tag and the canonical stored body — spec 12 §3.1."""
    return RECORD_TAG + canonical_json(body)


def statement_message(tag: bytes, statement: Mapping[str, Any]) -> bytes:
    """What the audit service signs: a tag and the canonical statement — spec 12 §2."""
    return tag + canonical_json(statement)


def statement_hash(tag: bytes, statement: Mapping[str, Any]) -> str:
    """The hash a later checkpoint's `prev` names — spec 12 §4.1."""
    return sha256_hex(statement_message(tag, statement))


def sign_statement(
    private_key: Ed25519PrivateKey, tag: bytes, statement: Mapping[str, Any]
) -> dict[str, Any]:
    """`{"statement", "signature"}` — the shape every signed object in a bundle has."""
    signature = private_key.sign(statement_message(tag, statement)).hex()
    return {"statement": dict(statement), "signature": signature}


def verify_signature(public_key: Ed25519PublicKey, message: bytes, signature: str) -> bool:
    """Whether `signature` (hex) is `public_key`'s over `message`. Malformed hex is False."""
    try:
        public_key.verify(bytes.fromhex(signature), message)
    except (InvalidSignature, ValueError):
        return False
    return True


@dataclass(frozen=True, slots=True)
class RecordSigner:
    """A PEP's record key, held in memory for the life of the process — spec 12 §2.

    Generated at boot (`generate()`), registered under the PEP's login, and never written
    anywhere: a restarted PEP registers a new one, so rotation costs nothing and there is no
    file to steal.
    """

    private_key: Ed25519PrivateKey
    key_id: str
    public_key: str

    @classmethod
    def generate(cls) -> RecordSigner:
        """A fresh key."""
        return cls.from_private_key(Ed25519PrivateKey.generate())

    @classmethod
    def from_private_key(cls, private_key: Ed25519PrivateKey) -> RecordSigner:
        """Wrap an existing key; the id is derived, never chosen."""
        public = public_key_hex(private_key.public_key())
        return cls(private_key=private_key, key_id=key_id_for(public), public_key=public)

    def sign(self, body: Mapping[str, Any]) -> str:
        """The hex signature over `record_message(body)`."""
        return self.sign_canonical(canonical_json(body))

    def sign_canonical(self, body_bytes: bytes) -> str:
        """`sign` for a body already canonicalized, so `append()` canonicalizes once."""
        return self.private_key.sign(RECORD_TAG + body_bytes).hex()


# --- the Merkle tree (RFC 9162 §2.1) ----------------------------------------------------------


def leaf_hash(seq: int, record_hash: str) -> bytes:
    """`sha256(0x00 ‖ canonical_json([seq, record_hash]))` — spec 12 §4.2.

    The leaf carries `seq` as well as the hash, so a proof also pins where in the chain the
    record sits.
    """
    return hashlib.sha256(_LEAF_PREFIX + canonical_json([seq, record_hash])).digest()


def _node(left: bytes, right: bytes) -> bytes:
    return hashlib.sha256(_NODE_PREFIX + left + right).digest()


def _split(n: int) -> int:
    """The largest power of two strictly less than `n` (n > 1)."""
    k = 1
    while k * 2 < n:
        k *= 2
    return k


def merkle_root(leaves: Sequence[bytes]) -> bytes:
    """MTH over already-hashed leaves. The empty tree's root is `sha256("")`."""
    if not leaves:
        return hashlib.sha256(b"").digest()
    if len(leaves) == 1:
        return leaves[0]
    k = _split(len(leaves))
    return _node(merkle_root(leaves[:k]), merkle_root(leaves[k:]))


def inclusion_proof(leaves: Sequence[bytes], index: int) -> list[bytes]:
    """PATH(index, leaves): the audit path RFC 6962 §2.1.1 defines, leaf-side first.

    Raises:
        IndexError: `index` is outside the tree.
    """
    if not 0 <= index < len(leaves):
        raise IndexError(f"leaf {index} is outside a tree of {len(leaves)}")
    if len(leaves) == 1:
        return []
    k = _split(len(leaves))
    if index < k:
        return [*inclusion_proof(leaves[:k], index), merkle_root(leaves[k:])]
    return [*inclusion_proof(leaves[k:], index - k), merkle_root(leaves[:k])]


def verify_inclusion(
    leaf: bytes, index: int, size: int, proof: Sequence[bytes], root: bytes
) -> bool:
    """RFC 9162 §2.1.3.2, step for step."""
    if index < 0 or index >= size:
        return False
    fn, sn = index, size - 1
    r = leaf
    for p in proof:
        if sn == 0:
            return False
        if fn & 1 or fn == sn:
            r = _node(p, r)
            if not fn & 1:
                while not fn & 1 and fn != 0:
                    fn >>= 1
                    sn >>= 1
        else:
            r = _node(r, p)
        fn >>= 1
        sn >>= 1
    return sn == 0 and r == root


# --- the bundle ---------------------------------------------------------------------------------


class BundleFormatError(ValueError):
    """The file is not a custody bundle this verifier can read — the CLI's exit 2.

    Distinct from a failed check: a bundle that parses and fails says *what* was changed; one
    that does not parse says nothing beyond where reading stopped.
    """


def _get(obj: object, key: str, kind: type, where: str) -> Any:  # noqa: ANN401 - JSON
    if not isinstance(obj, Mapping) or key not in obj:
        raise BundleFormatError(f"{where}: missing {key!r}")
    value = obj[key]
    if kind is int and isinstance(value, bool):
        raise BundleFormatError(f"{where}.{key}: expected int")
    if not isinstance(value, kind):
        raise BundleFormatError(f"{where}.{key}: expected {kind.__name__}")
    return value


@dataclass(frozen=True, slots=True)
class _Signed:
    statement: Mapping[str, Any]
    signature: str


def _signed(obj: object, where: str) -> _Signed:
    return _Signed(
        statement=_get(obj, "statement", Mapping, where),
        signature=_get(obj, "signature", str, where),
    )


@dataclass(frozen=True, slots=True)
class _Record:
    seq: int
    prev_hash: str | None
    record_hash: str
    record: Mapping[str, Any]
    key_id: str | None
    signature: str | None
    checkpoint: int | None
    leaf_index: int | None
    proof: tuple[str, ...]


def _record(obj: object, where: str) -> _Record:
    assert isinstance(obj, Mapping)  # noqa: S101 - `_get` checked the list's items' parent
    prev = obj.get("prev_hash")
    key_id = obj.get("key_id")
    signature = obj.get("signature")
    checkpoint = obj.get("checkpoint")
    leaf_index = obj.get("leaf_index")
    proof = obj.get("proof", [])
    if prev is not None and not isinstance(prev, str):
        raise BundleFormatError(f"{where}.prev_hash: expected string or null")
    for name, value, kind in (
        ("key_id", key_id, str),
        ("signature", signature, str),
        ("checkpoint", checkpoint, int),
        ("leaf_index", leaf_index, int),
    ):
        if value is not None and (not isinstance(value, kind) or isinstance(value, bool)):
            raise BundleFormatError(f"{where}.{name}: expected {kind.__name__} or null")
    if not isinstance(proof, list) or not all(isinstance(p, str) for p in proof):
        raise BundleFormatError(f"{where}.proof: expected a list of hex strings")
    return _Record(
        seq=_get(obj, "seq", int, where),
        prev_hash=prev,
        record_hash=_get(obj, "record_hash", str, where),
        record=_get(obj, "record", Mapping, where),
        key_id=key_id,
        signature=signature,
        checkpoint=checkpoint,
        leaf_index=leaf_index,
        proof=tuple(proof),
    )


@dataclass(frozen=True, slots=True)
class _Bundle:
    subject: Mapping[str, Any]
    exported_at: str
    audit_key_id: str
    keys: tuple[_Signed, ...]
    records: tuple[_Record, ...]
    checkpoints: tuple[_Signed, ...]
    approvals: tuple[_Signed, ...]
    manifest: _Signed


def _parse(bundle: object) -> _Bundle:
    if _get(bundle, "format", str, "bundle") != BUNDLE_FORMAT:
        raise BundleFormatError(f"bundle.format: expected {BUNDLE_FORMAT!r}")

    def items(name: str) -> list[Any]:
        found: list[Any] = _get(bundle, name, list, "bundle")
        for i, item in enumerate(found):
            if not isinstance(item, Mapping):
                raise BundleFormatError(f"bundle.{name}[{i}]: expected an object")
        return found

    return _Bundle(
        subject=_get(bundle, "subject", Mapping, "bundle"),
        exported_at=_get(bundle, "exported_at", str, "bundle"),
        audit_key_id=_get(bundle, "audit_key_id", str, "bundle"),
        keys=tuple(_signed(k, f"bundle.keys[{i}]") for i, k in enumerate(items("keys"))),
        records=tuple(_record(r, f"bundle.records[{i}]") for i, r in enumerate(items("records"))),
        checkpoints=tuple(
            _signed(c, f"bundle.checkpoints[{i}]") for i, c in enumerate(items("checkpoints"))
        ),
        approvals=tuple(
            _signed(a, f"bundle.approvals[{i}]") for i, a in enumerate(items("approvals"))
        ),
        manifest=_signed(_get(bundle, "manifest", Mapping, "bundle"), "bundle.manifest"),
    )


def manifest_statement(
    *,
    subject: Mapping[str, Any],
    exported_at: str,
    records: Sequence[tuple[int, str]],
    approvals: Sequence[str],
    checkpoints: Sequence[int],
    keys: Sequence[str],
) -> dict[str, Any]:
    """What the audit service signs about a bundle's contents — spec 12 §6."""
    return {
        "subject": dict(subject),
        "exported_at": exported_at,
        "records": [[seq, record_hash] for seq, record_hash in records],
        "approvals": list(approvals),
        "checkpoints": list(checkpoints),
        "keys": list(keys),
    }


# --- statements and assembly (the control plane's side) ------------------------------------------


def key_statement(
    *, key_id: str, public_key: str, login: str, pep_id: str, registered_at: str
) -> dict[str, Any]:
    """A key certificate's statement — spec 12 §3.2."""
    return {
        "key_id": key_id,
        "public_key": public_key,
        "login": login,
        "pep_id": pep_id,
        "registered_at": registered_at,
    }


def checkpoint_statement(
    *, checkpoint_id: int, leaves: Sequence[tuple[int, str]], prev: str | None, signed_at: str
) -> dict[str, Any]:
    """A checkpoint over `leaves`, the `(seq, record_hash)` of every record it seals — §4.1.

    Raises:
        ValueError: `leaves` is empty; a checkpoint seals at least one record.
    """
    if not leaves:
        raise ValueError("a checkpoint seals at least one record")
    root = merkle_root([leaf_hash(seq, h) for seq, h in leaves])
    return {
        "id": checkpoint_id,
        "seq_from": leaves[0][0],
        "seq_to": leaves[-1][0],
        "count": len(leaves),
        "head_hash": leaves[-1][1],
        "root": root.hex(),
        "prev": prev,
        "signed_at": signed_at,
    }


def approval_statement(
    *,
    escalation_id: str,
    decision_id: str,
    task_id: str,
    agent_id: str,
    principal_id: str,
    approver: str,
    resolved_at: str,
    scopes: Sequence[str],
    amount: str,
    elevated_root: str,
) -> dict[str, Any]:
    """An approval attestation's statement — spec 12 §5."""
    return {
        "escalation_id": escalation_id,
        "decision_id": decision_id,
        "task_id": task_id,
        "agent_id": agent_id,
        "principal_id": principal_id,
        "approver": approver,
        "resolved_at": resolved_at,
        "scopes": sorted(scopes),
        "amount": amount,
        "elevated_root": elevated_root,
    }


@dataclass(frozen=True, slots=True)
class SealedRange:
    """A signed checkpoint and the `(seq, record_hash)` leaves it sealed, in order."""

    signed: Mapping[str, Any]
    leaves: Sequence[tuple[int, str]]

    @property
    def id(self) -> int:
        """The checkpoint's id."""
        return int(self.signed["statement"]["id"])


def assemble_bundle(
    *,
    subject: Mapping[str, Any],
    exported_at: str,
    audit_key: Ed25519PrivateKey,
    keys: Sequence[Mapping[str, Any]],
    records: Sequence[Mapping[str, Any]],
    sealed: Sequence[SealedRange],
    approvals: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """The bundle of spec 12 §6: proofs computed, contents listed, the manifest signed.

    `records` are `{seq, prev_hash, record_hash, record, key_id, signature}` as stored. A record
    whose `(seq, record_hash)` is not among its checkpoint's leaves (it was changed after it
    was sealed) gets the proof for its position anyway, and verification says it fails: the
    exporter reports what the database holds and leaves judging it to the verifier.
    """
    ranges = sorted(sealed, key=lambda r: r.id)
    out_records: list[dict[str, Any]] = []
    used: dict[int, SealedRange] = {}
    for record in sorted(records, key=lambda r: int(r["seq"])):
        seq = int(record["seq"])
        entry: dict[str, Any] = {
            "seq": seq,
            "prev_hash": record["prev_hash"],
            "record_hash": record["record_hash"],
            "record": record["record"],
            "key_id": record.get("key_id"),
            "signature": record.get("signature"),
            "checkpoint": None,
            "leaf_index": None,
            "proof": [],
        }
        for sealed_range in ranges:
            statement = sealed_range.signed["statement"]
            if statement["seq_from"] <= seq <= statement["seq_to"]:
                seqs = [s for s, _ in sealed_range.leaves]
                if seq in seqs:
                    index = seqs.index(seq)
                    hashes = [leaf_hash(s, h) for s, h in sealed_range.leaves]
                    entry["checkpoint"] = sealed_range.id
                    entry["leaf_index"] = index
                    entry["proof"] = [p.hex() for p in inclusion_proof(hashes, index)]
                    used[sealed_range.id] = sealed_range
                break
        out_records.append(entry)

    checkpoints = [used[i].signed for i in sorted(used)]
    key_list = sorted(keys, key=lambda k: str(k["statement"]["key_id"]))
    approval_list = sorted(approvals, key=lambda a: str(a["statement"]["resolved_at"]))
    audit_key_id = key_id_for(public_key_hex(audit_key.public_key()))
    manifest = manifest_statement(
        subject=subject,
        exported_at=exported_at,
        records=[(r["seq"], r["record_hash"]) for r in out_records],
        approvals=[str(a["statement"]["escalation_id"]) for a in approval_list],
        checkpoints=[int(c["statement"]["id"]) for c in checkpoints],
        keys=[str(k["statement"]["key_id"]) for k in key_list],
    )
    return {
        "format": BUNDLE_FORMAT,
        "subject": dict(subject),
        "exported_at": exported_at,
        "audit_key_id": audit_key_id,
        "keys": [dict(k) for k in key_list],
        "records": out_records,
        "checkpoints": [dict(c) for c in checkpoints],
        "approvals": [dict(a) for a in approval_list],
        "manifest": sign_statement(audit_key, MANIFEST_TAG, manifest),
    }


# --- verification -------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Check:
    """One check `verify_bundle` ran — spec 12 §7.

    `kind` is the row of §7's table; `subject` is what it was about, in the words an auditor
    would look it up by (`seq 41`, `checkpoint 3`, `key 1a2b… (pep_1)`).
    """

    kind: str
    subject: str
    ok: bool
    detail: str


@dataclass(frozen=True, slots=True)
class BundleVerification:
    """Every check, in the order of spec 12 §7, and whether all of them passed."""

    checks: tuple[Check, ...]
    subject: Mapping[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        """Verification passes only if every check does."""
        return all(c.ok for c in self.checks)

    @property
    def failures(self) -> tuple[Check, ...]:
        """The checks that failed, in order."""
        return tuple(c for c in self.checks if not c.ok)


def _short(text: str) -> str:
    return text[:12] + "…" if len(text) > 12 else text


def verify_bundle(bundle: object, audit_key: Ed25519PublicKey) -> BundleVerification:
    """Run every check of spec 12 §7 against `bundle`, trusting only `audit_key`.

    Every check runs and every failure is listed: one changed byte usually breaks more than one
    thing, and an auditor should see each.

    Raises:
        BundleFormatError: `bundle` is not a custody bundle (missing fields, wrong types).
    """
    parsed = _parse(bundle)
    checks: list[Check] = []
    anchor_id = key_id_for(public_key_hex(audit_key))

    # 1. The manifest: signed by the anchor, and exactly what the bundle holds.
    checks.extend(_check_manifest(parsed, audit_key, anchor_id))

    # 2. Key certificates.
    keys: dict[str, Mapping[str, Any]] = {}
    for signed in parsed.keys:
        check, statement = _check_key(signed, audit_key)
        checks.append(check)
        if check.ok:
            keys[str(statement["key_id"])] = statement

    # 3. Checkpoints, and their own chain.
    checkpoints: dict[int, Mapping[str, Any]] = {}
    checks.extend(_check_checkpoints(parsed.checkpoints, audit_key, checkpoints))

    # 4 to 6. Records.
    for record in parsed.records:
        checks.extend(_check_record(record, keys, checkpoints))

    # 7 and 8. Approvals.
    for signed in parsed.approvals:
        checks.extend(_check_approval(signed, audit_key, parsed.records))

    return BundleVerification(checks=tuple(checks), subject=parsed.subject)


def _check_manifest(parsed: _Bundle, audit_key: Ed25519PublicKey, anchor_id: str) -> list[Check]:
    statement = parsed.manifest.statement
    if parsed.audit_key_id != anchor_id:
        return [
            Check(
                "manifest",
                "manifest",
                False,
                f"the bundle was signed by audit key {parsed.audit_key_id}; the key you trust "
                f"is {anchor_id}",
            )
        ]
    if not _verifies(audit_key, MANIFEST_TAG, statement, parsed.manifest.signature):
        return [
            Check(
                "manifest",
                "manifest",
                False,
                "the audit service's signature over the bundle's contents does not verify",
            )
        ]
    expected = manifest_statement(
        subject=parsed.subject,
        exported_at=parsed.exported_at,
        records=[(r.seq, r.record_hash) for r in parsed.records],
        approvals=[str(a.statement.get("escalation_id")) for a in parsed.approvals],
        checkpoints=[_int(c.statement.get("id")) for c in parsed.checkpoints],
        keys=[str(k.statement.get("key_id")) for k in parsed.keys],
    )
    problems = _manifest_differences(statement, expected)
    if problems:
        return [Check("manifest", "manifest", False, "; ".join(problems))]
    return [
        Check(
            "manifest",
            "manifest",
            True,
            f"signed by audit key {anchor_id}: {len(parsed.records)} record(s), "
            f"{len(parsed.approvals)} approval(s), {len(parsed.checkpoints)} checkpoint(s)",
        )
    ]


def _manifest_differences(signed: Mapping[str, Any], held: Mapping[str, Any]) -> list[str]:
    problems: list[str] = []
    try:
        signed_records = {(int(s), str(h)) for s, h in signed.get("records", [])}
    except (TypeError, ValueError):
        return ["the manifest's record list is malformed"]
    held_records = {(int(s), str(h)) for s, h in held["records"]}
    for seq, _ in sorted(held_records - signed_records):
        problems.append(f"the bundle holds record seq {seq} as the manifest does not list it")
    for seq, _ in sorted(signed_records - held_records):
        problems.append(f"the manifest lists record seq {seq}, which the bundle does not hold")
    for name in ("subject", "exported_at", "approvals", "checkpoints", "keys"):
        if _canonical(signed.get(name)) != _canonical(held[name]):
            problems.append(f"the bundle's {name} differs from what the manifest signed")
    return problems


def _canonical(value: object) -> bytes | None:
    try:
        return canonical_json(value)
    except CanonicalizationError:
        return None


def _int(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else -1


def _verifies(
    public_key: Ed25519PublicKey, tag: bytes, statement: Mapping[str, Any], signature: str
) -> bool:
    try:
        message = statement_message(tag, statement)
    except CanonicalizationError:
        return False
    return verify_signature(public_key, message, signature)


def _check_key(signed: _Signed, audit_key: Ed25519PublicKey) -> tuple[Check, Mapping[str, Any]]:
    s = signed.statement
    key_id = str(s.get("key_id", "?"))
    subject = f"key {key_id} ({s.get('login', '?')}, {s.get('pep_id', '?')})"
    if not _verifies(audit_key, KEY_TAG, s, signed.signature):
        return Check("key", subject, False, "the audit service's certificate does not verify"), s
    public = s.get("public_key")
    if not isinstance(public, str) or len(public) != 64:
        return Check("key", subject, False, "the certified public key is malformed"), s
    try:
        derived = key_id_for(public)
    except ValueError:
        return Check("key", subject, False, "the certified public key is not hex"), s
    if derived != key_id:
        return Check("key", subject, False, f"the key's id should be {derived}"), s
    return (
        Check("key", subject, True, f"certified: registered {s.get('registered_at', '?')}"),
        s,
    )


def _check_checkpoints(
    signed: Sequence[_Signed],
    audit_key: Ed25519PublicKey,
    verified: dict[int, Mapping[str, Any]],
) -> list[Check]:
    checks: list[Check] = []
    hashes: dict[int, str] = {}
    for item in signed:
        s = item.statement
        cid = _int(s.get("id"))
        subject = f"checkpoint {cid}"
        if not _verifies(audit_key, CHECKPOINT_TAG, s, item.signature):
            checks.append(
                Check("checkpoint", subject, False, "the audit service's signature does not verify")
            )
            continue
        if not _checkpoint_shape(s):
            checks.append(Check("checkpoint", subject, False, "the statement is malformed"))
            continue
        verified[cid] = s
        hashes[cid] = statement_hash(CHECKPOINT_TAG, s)
        checks.append(
            Check(
                "checkpoint",
                subject,
                True,
                f"seals seq {s['seq_from']}…{s['seq_to']} ({s['count']} record(s)), "
                f"signed {s.get('signed_at', '?')}",
            )
        )
    for cid, s in sorted(verified.items()):
        if cid - 1 in hashes and s.get("prev") != hashes[cid - 1]:
            checks.append(
                Check(
                    "checkpoint",
                    f"checkpoint {cid}",
                    False,
                    f"its prev does not name checkpoint {cid - 1}: the checkpoints were "
                    "replaced or reordered",
                )
            )
    return checks


def _checkpoint_shape(s: Mapping[str, Any]) -> bool:
    ints = all(_int(s.get(k)) >= 0 for k in ("id", "seq_from", "seq_to", "count"))
    return ints and isinstance(s.get("root"), str) and isinstance(s.get("head_hash"), str)


def _check_record(
    record: _Record,
    keys: Mapping[str, Mapping[str, Any]],
    checkpoints: Mapping[int, Mapping[str, Any]],
) -> list[Check]:
    decision = str(record.record.get("decision_id", "?"))
    subject = f"seq {record.seq} (decision {_short(decision)})"
    return [
        _check_record_signature(record, subject, keys),
        _check_record_hash(record, subject),
        _check_record_inclusion(record, subject, checkpoints),
    ]


def _check_record_signature(
    record: _Record, subject: str, keys: Mapping[str, Mapping[str, Any]]
) -> Check:
    if record.key_id is None or record.signature is None:
        return Check("record-signature", subject, False, "unsigned: no PEP signed this record")
    key = keys.get(record.key_id)
    if key is None:
        return Check(
            "record-signature",
            subject,
            False,
            f"signed by key {record.key_id}, which no verified certificate in the bundle names",
        )
    login = key.get("login", "?")
    try:
        message = record_message(record.record)
        public = Ed25519PublicKey.from_public_bytes(bytes.fromhex(str(key["public_key"])))
    except (CanonicalizationError, ValueError):
        return Check("record-signature", subject, False, "the record cannot be canonicalized")
    if not verify_signature(public, message, record.signature):
        return Check(
            "record-signature",
            subject,
            False,
            f"the PEP signature by {login} (key {record.key_id}) does not verify: the record "
            "was changed after the PEP signed it",
        )
    claimed = record.record.get("pep_id")
    if claimed != key.get("pep_id"):
        return Check(
            "record-signature",
            subject,
            False,
            f"the record claims PEP {claimed!r} but was signed by {login}, whose PEP is "
            f"{key.get('pep_id')!r}",
        )
    return Check("record-signature", subject, True, f"signed by {login} as {claimed}")


def _check_record_hash(record: _Record, subject: str) -> Check:
    try:
        recomputed = chain_hash(record.prev_hash, record.record)
    except CanonicalizationError:
        return Check("record-hash", subject, False, "the record cannot be canonicalized")
    if recomputed != record.record_hash:
        return Check(
            "record-hash",
            subject,
            False,
            "the record does not hash to its record_hash: it was changed after it was chained",
        )
    return Check("record-hash", subject, True, f"hashes to {_short(record.record_hash)}")


def _check_record_inclusion(
    record: _Record, subject: str, checkpoints: Mapping[int, Mapping[str, Any]]
) -> Check:
    if record.checkpoint is None or record.leaf_index is None:
        return Check("record-inclusion", subject, False, "not sealed in any checkpoint")
    cp = checkpoints.get(record.checkpoint)
    if cp is None:
        return Check(
            "record-inclusion",
            subject,
            False,
            f"names checkpoint {record.checkpoint}, which is not a verified checkpoint here",
        )
    if not cp["seq_from"] <= record.seq <= cp["seq_to"]:
        return Check(
            "record-inclusion",
            subject,
            False,
            f"seq {record.seq} is outside checkpoint {record.checkpoint}'s range",
        )
    try:
        proof = [bytes.fromhex(p) for p in record.proof]
        root = bytes.fromhex(str(cp["root"]))
        leaf = leaf_hash(record.seq, record.record_hash)
    except (ValueError, CanonicalizationError):
        return Check("record-inclusion", subject, False, "the proof is not hex")
    if not verify_inclusion(leaf, record.leaf_index, int(cp["count"]), proof, root):
        return Check(
            "record-inclusion",
            subject,
            False,
            f"the Merkle path does not reach checkpoint {record.checkpoint}'s signed root: this "
            "is not the record that was sealed",
        )
    return Check(
        "record-inclusion",
        subject,
        True,
        f"in checkpoint {record.checkpoint} ({len(proof)}-step Merkle path)",
    )


def _check_approval(
    signed: _Signed, audit_key: Ed25519PublicKey, records: Sequence[_Record]
) -> list[Check]:
    s = signed.statement
    escalation = str(s.get("escalation_id", "?"))
    subject = f"approval {_short(escalation)} by {s.get('approver', '?')}"
    if not _verifies(audit_key, APPROVAL_TAG, s, signed.signature):
        return [
            Check("approval", subject, False, "the audit service's attestation does not verify")
        ]
    checks = [
        Check(
            "approval",
            subject,
            True,
            f"{s.get('approver')} approved ৳{s.get('amount')} at {s.get('resolved_at')}",
        )
    ]
    asked = str(s.get("decision_id"))
    if not any(str(r.record.get("decision_id")) == asked for r in records):
        checks.append(
            Check(
                "approval-link",
                subject,
                False,
                f"the escalated decision {_short(asked)} is not in the bundle",
            )
        )
        return checks
    funded = _funded(s, records)
    detail = (
        f"funded seq {funded.seq}: its token's root block is the one the approval minted"
        if funded is not None
        else "no payment in this bundle has used the elevated token yet"
    )
    checks.append(Check("approval-link", subject, True, detail))
    return checks


def _funded(statement: Mapping[str, Any], records: Sequence[_Record]) -> _Record | None:
    root = statement.get("elevated_root")
    if not isinstance(root, str) or not root:
        return None
    for record in records:
        ids = record.record.get("token_chain_ids")
        if record.record.get("outcome") == "allow" and isinstance(ids, list) and ids[:1] == [root]:
            return record
    return None


# --- the graph ----------------------------------------------------------------------------------


def custody_graph(bundle: object, verification: BundleVerification) -> dict[str, Any]:
    """Nodes and edges for the console's custody view and the CLI — spec 12 §8.

    Every edge carries the checks behind it, so a failed check is a red edge into the node it
    is about rather than a line in a list.
    """
    parsed = _parse(bundle)
    by_subject: dict[str, list[Check]] = {}
    for check in verification.checks:
        by_subject.setdefault(check.subject, []).append(check)

    nodes: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, Any]] = []

    def node(nid: str, kind: str, label: str, **extra: Any) -> str:  # noqa: ANN401
        nodes.setdefault(nid, {"id": nid, "kind": kind, "label": label, **extra})
        return nid

    def edge(source: str, target: str, kind: str, checks: Sequence[Check]) -> None:
        edges.append(
            {
                "source": source,
                "target": target,
                "kind": kind,
                "ok": all(c.ok for c in checks),
                "checks": [
                    {"kind": c.kind, "subject": c.subject, "ok": c.ok, "detail": c.detail}
                    for c in checks
                ],
            }
        )

    anchor = node("audit-key", "audit-key", f"audit key {parsed.audit_key_id}")

    for signed in parsed.keys:
        s = signed.statement
        pep = node(
            f"pep:{s.get('key_id')}",
            "pep",
            f"{s.get('pep_id')} ({s.get('login')})",
            key_id=s.get("key_id"),
        )
        subject = f"key {s.get('key_id', '?')} ({s.get('login', '?')}, {s.get('pep_id', '?')})"
        edge(pep, anchor, "certified-by", by_subject.get(subject, []))

    for signed in parsed.checkpoints:
        s = signed.statement
        cp = node(
            f"checkpoint:{s.get('id')}",
            "checkpoint",
            f"checkpoint {s.get('id')}",
            seq_from=s.get("seq_from"),
            seq_to=s.get("seq_to"),
        )
        edge(cp, anchor, "signed-by", by_subject.get(f"checkpoint {_int(s.get('id'))}", []))

    roots = {str(a.statement.get("elevated_root")) for a in parsed.approvals}
    agents: dict[tuple[str, ...], str] = {}
    attested: dict[tuple[str, ...], list[Check]] = {}
    principal_of: dict[str, tuple[str, list[Check]]] = {}

    def agent(ids: tuple[str, ...], body: Mapping[str, Any] | None) -> str:
        """One node per delegation path; a child's ids extend its parent's (spec 12 §8)."""
        if ids in agents:
            return agents[ids]
        if body is not None:
            label, extra = str(body.get("agent_id")), {"role": body.get("role", "")}
        elif ids[0] in roots and len(ids) == 1:
            label, extra = "elevated mandate", {"role": "elevated"}
        elif ids[0] in roots:
            label, extra = "hop re-minted on approval", {"role": "elevated"}
        else:
            label, extra = "agent (no decision in this task)", {"role": ""}
        agents[ids] = node(f"agent:{ids[-1]}", "agent", label, depth=len(ids) - 1, **extra)
        return agents[ids]

    for record in parsed.records:
        body = record.record
        ids = tuple(str(i) for i in body.get("token_chain_ids") or ())
        decision_id = str(body.get("decision_id"))
        decision = node(
            f"decision:{decision_id}",
            "decision",
            f"#{record.seq} {body.get('scope')} {str(body.get('outcome', '')).upper()}",
            seq=record.seq,
            scope=body.get("scope"),
            outcome=body.get("outcome"),
            reason_code=body.get("reason_code"),
            agent_id=body.get("agent_id"),
            subject=decision_id == str(parsed.subject.get("decision_id")),
        )
        record_checks = by_subject.get(f"seq {record.seq} (decision {_short(decision_id)})", [])
        signature = [c for c in record_checks if c.kind == "record-signature"]
        if ids:
            edge(agent(ids, body), decision, "requested", signature)
            attested.setdefault(ids, signature)
            principal = node(
                f"principal:{body.get('principal_id')}",
                "principal",
                str(body.get("principal_id")),
            )
            principal_of.setdefault(ids[0], (principal, signature))
        if record.key_id is not None:
            node(f"pep:{record.key_id}", "pep", f"unknown key {record.key_id}")
            edge(f"pep:{record.key_id}", decision, "signed", signature)
        if record.checkpoint is not None:
            node(f"checkpoint:{record.checkpoint}", "checkpoint", f"checkpoint {record.checkpoint}")
            sealed = [c for c in record_checks if c.kind in {"record-hash", "record-inclusion"}]
            edge(decision, f"checkpoint:{record.checkpoint}", "sealed-in", sealed)

    # Delegation: every path hangs off its parent, down to a root under the principal. A
    # parent with no decision of its own in this task still gets a node, so no hop is hidden.
    for ids in sorted(attested, key=len):
        checks = attested[ids]
        child = agent(ids, None)
        for length in range(len(ids) - 1, 0, -1):
            parent = agent(ids[:length], None)
            edge(parent, child, "delegated", checks)
            if ids[:length] in attested:
                break
            child = parent
        else:
            if ids[0] in principal_of:
                principal, by = principal_of[ids[0]]
                edge(principal, agent(ids[:1], None), "mandate", by)

    for signed in parsed.approvals:
        s = signed.statement
        escalation = str(s.get("escalation_id", "?"))
        approver = node(f"person:{s.get('approver')}", "approver", str(s.get("approver")))
        checks = by_subject.get(f"approval {_short(escalation)} by {s.get('approver', '?')}", [])
        asked = f"decision:{s.get('decision_id')}"
        if asked in nodes:
            edge(asked, approver, "escalated-to", checks)
        root = str(s.get("elevated_root"))
        if (root,) in agents:
            edge(approver, agents[(root,)], "minted", checks)
        funded = _funded(s, parsed.records)
        if funded is not None:
            edge(approver, f"decision:{funded.record.get('decision_id')}", "approved", checks)

    for link in edges:
        for end in (link["source"], link["target"]):
            node(end, "unknown", end)
    return {
        "ok": verification.ok,
        "subject": dict(parsed.subject),
        "nodes": list(nodes.values()),
        "edges": _deduplicated(edges),
    }


def _deduplicated(edges: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """One edge per (source, target, kind); a delegation seen from two children is one hop."""
    seen: set[tuple[str, str, str]] = set()
    kept: list[dict[str, Any]] = []
    for link in edges:
        key = (link["source"], link["target"], link["kind"])
        if key not in seen:
            seen.add(key)
            kept.append(link)
    return kept
