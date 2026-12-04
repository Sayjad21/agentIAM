"""Signed custody in Postgres: keys, seals, attestations, export — spec 12, BC-06, ADR-091.

The pure half (statements, the Merkle tree, the verifier) is `agentiam_core.custody`. This half
reads and writes the tables migration `0014` adds:

* `register_key` — a PEP binds the public half of its boot-time key to its login.
* `seal` — the audit service certifies new keys and signs a Merkle checkpoint over every record
  since the last one. Under an advisory lock, so two sealers cannot both take checkpoint *n*;
  the head row is read, never locked, so appends are never blocked.
* `attest_approval` — signs an approval, in the transaction that resolves it.
* `export_bundle` — seals, then assembles one task's custody for an auditor.
* `verify_checkpoints`, `verify_signatures` — the operator's checks with the database in hand:
  what catches a rewrite in which every `record_hash` was recomputed (spec 12 §4.4).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from agentiam_controlplane.db.models import (
    ApprovalAttestationRow,
    AuditChainHeadRow,
    AuditCheckpointRow,
    AuditKeyRow,
    AuditRecordRow,
    EscalationRow,
)
from agentiam_core.custody import (
    APPROVAL_TAG,
    CHECKPOINT_TAG,
    KEY_TAG,
    SealedRange,
    approval_statement,
    assemble_bundle,
    checkpoint_statement,
    key_statement,
    leaf_hash,
    merkle_root,
    record_message,
    sign_statement,
    statement_hash,
    statement_message,
    verify_signature,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
        Ed25519PublicKey,
    )
    from sqlalchemy.ext.asyncio import AsyncSession

    from agentiam_core.escalation import ElevationGrant, Escalation

__all__ = [
    "SEAL_LOCK",
    "CustodyNotFoundError",
    "KeyRegistrationError",
    "SealVerification",
    "SignatureVerification",
    "attest_approval",
    "export_bundle",
    "iso",
    "register_key",
    "seal",
    "verify_checkpoints",
    "verify_signatures",
]

#: The advisory lock `seal` takes. Any constant; it only has to be the same in every sealer.
SEAL_LOCK: Final = 0x4147_4943_5553_54  # "AGICUST"


class KeyRegistrationError(Exception):
    """The ledger refused a record key: malformed, or a `pep_id` another login holds."""


class CustodyNotFoundError(LookupError):
    """No decision with this id is in the chain."""


def iso(instant: datetime) -> str:
    """An instant as the RFC 3339 UTC text every statement carries."""
    return instant.astimezone(UTC).isoformat().replace("+00:00", "Z")


async def register_key(session: AsyncSession, *, public_key: str, pep_id: str) -> str:
    """Register a PEP's record key under this session's login; return its key id.

    Idempotent for the same key, login and `pep_id`.

    Raises:
        KeyRegistrationError: The key is malformed, or `pep_id` (or the key) is registered to
            another login (spec 12 §3.2).
    """
    try:
        async with session.begin():
            key_id = await session.scalar(
                text("SELECT public.audit_register_key(:public_key, :pep_id)"),
                {"public_key": public_key, "pep_id": pep_id},
            )
    except DBAPIError as exc:
        raise KeyRegistrationError(str(exc.orig).splitlines()[0]) from exc
    return str(key_id)


async def _certify_keys(session: AsyncSession, audit_key: Ed25519PrivateKey) -> int:
    rows = (
        (await session.execute(select(AuditKeyRow).where(AuditKeyRow.certificate.is_(None))))
        .scalars()
        .all()
    )
    for row in rows:
        statement = key_statement(
            key_id=row.key_id,
            public_key=row.public_key,
            login=row.login,
            pep_id=row.pep_id,
            registered_at=iso(row.registered_at),
        )
        row.certificate = sign_statement(audit_key, KEY_TAG, statement)
    return len(rows)


async def seal(
    session: AsyncSession, audit_key: Ed25519PrivateKey, *, now: datetime | None = None
) -> AuditCheckpointRow | None:
    """Certify new keys and checkpoint every record since the last seal — spec 12 §4.3.

    Seals what the chain holds and does not judge it: refusing to seal a broken chain would let
    whoever broke it stop every later record being frozen. `verify_chain` judges.

    Returns:
        The new checkpoint, or `None` when there was nothing new to seal.
    """
    instant = now or datetime.now(UTC)
    async with session.begin():
        await session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": SEAL_LOCK})
        await _certify_keys(session, audit_key)
        last = (
            await session.execute(
                select(AuditCheckpointRow).order_by(AuditCheckpointRow.id.desc()).limit(1)
            )
        ).scalar_one_or_none()
        after = last.seq_to if last is not None else 0
        head = (
            await session.scalar(
                select(AuditChainHeadRow.last_seq).where(AuditChainHeadRow.id == 1)
            )
        ) or 0
        leaves = [
            (int(seq), str(record_hash))
            for seq, record_hash in (
                await session.execute(
                    select(AuditRecordRow.seq, AuditRecordRow.record_hash)
                    .where(AuditRecordRow.seq > after, AuditRecordRow.seq <= head)
                    .order_by(AuditRecordRow.seq)
                )
            ).all()
        ]
        if not leaves:
            return None
        statement = checkpoint_statement(
            checkpoint_id=(last.id + 1) if last is not None else 1,
            leaves=leaves,
            prev=last.statement_hash if last is not None else None,
            signed_at=iso(instant),
        )
        signed = sign_statement(audit_key, CHECKPOINT_TAG, statement)
        row = AuditCheckpointRow(
            id=statement["id"],
            seq_from=statement["seq_from"],
            seq_to=statement["seq_to"],
            count=statement["count"],
            head_hash=statement["head_hash"],
            root=statement["root"],
            prev=statement["prev"],
            signed_at=instant,
            statement=statement,
            statement_hash=statement_hash(CHECKPOINT_TAG, statement),
            signature=signed["signature"],
        )
        session.add(row)
    return row


async def attest_approval(
    session: AsyncSession,
    *,
    escalation: Escalation,
    grant: ElevationGrant,
    elevated_root: str,
    audit_key: Ed25519PrivateKey,
    now: datetime,
) -> dict[str, Any]:
    """Sign an approval and store it — spec 12 §5. Runs inside the caller's transaction.

    `elevated_root` is the elevated token's root block id (`tokens.root_block_id`): the value
    the payment it funds carries as `token_chain_ids[0]`, so the link from approval to payment
    is one only the root key could have made.
    """
    statement = approval_statement(
        escalation_id=str(escalation.id),
        decision_id=str(escalation.decision_id),
        task_id=str(escalation.task_id),
        agent_id=escalation.agent_id,
        principal_id=escalation.principal_id,
        approver=grant.approved_by,
        resolved_at=iso(escalation.resolved_at or now),
        scopes=sorted(grant.scopes),
        amount=str(grant.amount),
        elevated_root=elevated_root,
    )
    signed = sign_statement(audit_key, APPROVAL_TAG, statement)
    session.add(
        ApprovalAttestationRow(
            escalation_id=escalation.id,
            statement=signed["statement"],
            signature=signed["signature"],
            created_at=now,
        )
    )
    return signed


async def export_bundle(
    session: AsyncSession,
    *,
    decision_id: uuid.UUID,
    audit_key: Ed25519PrivateKey,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Seal, then the custody bundle of the task `decision_id` belongs to — spec 12 §6.

    The leaves of each checkpoint are read from the chain as it is *now*. A record changed
    since it was sealed therefore gets a proof that does not reach the signed root, and the
    verifier names it: the exporter reports what the database holds and leaves judging to the
    verifier.

    Raises:
        CustodyNotFoundError: No record with `decision_id` is in the chain.
    """
    instant = now or datetime.now(UTC)
    await seal(session, audit_key, now=instant)
    async with session.begin():
        subject = (
            await session.execute(
                select(AuditRecordRow).where(AuditRecordRow.decision_id == decision_id)
            )
        ).scalar_one_or_none()
        if subject is None:
            raise CustodyNotFoundError(f"no decision {decision_id} in the audit chain")
        task_id = str(subject.record.get("task_id"))
        rows = (
            (
                await session.execute(
                    select(AuditRecordRow)
                    .where(AuditRecordRow.record["task_id"].astext == task_id)
                    .order_by(AuditRecordRow.seq)
                )
            )
            .scalars()
            .all()
        )
        key_ids = {r.key_id for r in rows if r.key_id is not None}
        keys = (
            (await session.execute(select(AuditKeyRow).where(AuditKeyRow.key_id.in_(key_ids))))
            .scalars()
            .all()
        )
        sealed = await _ranges_for(session, [r.seq for r in rows])
        approvals = (
            (
                await session.execute(
                    select(ApprovalAttestationRow)
                    .join(EscalationRow, EscalationRow.id == ApprovalAttestationRow.escalation_id)
                    .where(EscalationRow.task_id == uuid.UUID(task_id))
                )
            )
            .scalars()
            .all()
        )
    return assemble_bundle(
        subject={"decision_id": str(decision_id), "task_id": task_id},
        exported_at=iso(instant),
        audit_key=audit_key,
        keys=[k.certificate for k in keys if k.certificate is not None],
        records=[
            {
                "seq": r.seq,
                "prev_hash": r.prev_hash,
                "record_hash": r.record_hash,
                "record": r.record,
                "key_id": r.key_id,
                "signature": r.signature,
            }
            for r in rows
        ],
        sealed=sealed,
        approvals=[{"statement": a.statement, "signature": a.signature} for a in approvals],
    )


async def _ranges_for(session: AsyncSession, seqs: Sequence[int]) -> list[SealedRange]:
    if not seqs:
        return []
    checkpoints = (
        (
            await session.execute(
                select(AuditCheckpointRow)
                .where(AuditCheckpointRow.seq_to >= min(seqs))
                .where(AuditCheckpointRow.seq_from <= max(seqs))
                .order_by(AuditCheckpointRow.id)
            )
        )
        .scalars()
        .all()
    )
    ranges: list[SealedRange] = []
    for cp in checkpoints:
        if not any(cp.seq_from <= s <= cp.seq_to for s in seqs):
            continue
        leaves = await _leaves(session, cp.seq_from, cp.seq_to)
        ranges.append(SealedRange({"statement": cp.statement, "signature": cp.signature}, leaves))
    return ranges


async def _leaves(session: AsyncSession, seq_from: int, seq_to: int) -> list[tuple[int, str]]:
    return [
        (int(seq), str(record_hash))
        for seq, record_hash in (
            await session.execute(
                select(AuditRecordRow.seq, AuditRecordRow.record_hash)
                .where(AuditRecordRow.seq >= seq_from, AuditRecordRow.seq <= seq_to)
                .order_by(AuditRecordRow.seq)
            )
        ).all()
    ]


# --- the operator's checks, with the database ---------------------------------------------------


@dataclass(frozen=True, slots=True)
class SealVerification:
    """What `verify_checkpoints` found: every checkpoint good, or the first one that is not."""

    ok: bool
    checked: int
    first_bad: int | None = None
    detail: str = ""


async def verify_checkpoints(
    session: AsyncSession, audit_public_key: Ed25519PublicKey
) -> SealVerification:
    """Check every checkpoint against the chain as it is now — spec 12 §4.4.

    Signature, `prev` link, the root recomputed from the stored records, and the head hash.
    This is what catches a rewrite in which every `record_hash` was recomputed so that
    `verify_chain` passes: the root the audit service signed no longer recomputes.
    """
    checkpoints = (
        (await session.execute(select(AuditCheckpointRow).order_by(AuditCheckpointRow.id)))
        .scalars()
        .all()
    )
    previous: AuditCheckpointRow | None = None
    for cp in checkpoints:
        problem = await _checkpoint_problem(session, cp, previous, audit_public_key)
        if problem:
            return SealVerification(ok=False, checked=cp.id - 1, first_bad=cp.id, detail=problem)
        previous = cp
    return SealVerification(ok=True, checked=len(checkpoints))


async def _checkpoint_problem(
    session: AsyncSession,
    cp: AuditCheckpointRow,
    previous: AuditCheckpointRow | None,
    audit_public_key: Ed25519PublicKey,
) -> str:
    message = statement_message(CHECKPOINT_TAG, cp.statement)
    if not verify_signature(audit_public_key, message, cp.signature):
        return "the audit service's signature does not verify"
    expected_id = previous.id + 1 if previous is not None else 1
    if cp.id != expected_id:
        return f"checkpoint {expected_id} is missing"
    expected_prev = previous.statement_hash if previous is not None else None
    if cp.statement.get("prev") != expected_prev:
        return "its prev does not name the checkpoint before it"
    leaves = await _leaves(session, int(cp.statement["seq_from"]), int(cp.statement["seq_to"]))
    if len(leaves) != cp.statement["count"]:
        return (
            f"it sealed {cp.statement['count']} record(s) in seq {cp.statement['seq_from']}…"
            f"{cp.statement['seq_to']}; {len(leaves)} are there now"
        )
    root = merkle_root([leaf_hash(seq, h) for seq, h in leaves]).hex()
    if root != cp.statement["root"]:
        changed = await _first_changed(cp, leaves)
        return (
            f"the records in seq {cp.statement['seq_from']}…{cp.statement['seq_to']} no longer "
            f"hash to the root it signed{changed}"
        )
    return ""


async def _first_changed(cp: AuditCheckpointRow, leaves: Sequence[tuple[int, str]]) -> str:
    """Name the record whose hash moved, when the head hash pins it; otherwise nothing."""
    if leaves and leaves[-1][1] != cp.statement["head_hash"]:
        return f" (the record at seq {leaves[-1][0]} is not the one sealed)"
    return ""


@dataclass(frozen=True, slots=True)
class SignatureVerification:
    """What `verify_signatures` found."""

    ok: bool
    signed: int
    unsigned: int
    first_bad_seq: int | None = None
    detail: str = ""


async def verify_signatures(session: AsyncSession) -> SignatureVerification:
    """Check every signed record against its registered key — spec 12 §3.

    Unsigned records (before BC-06, or from a sink with no signer) are counted, not failed:
    they never claimed a signature. A record signed by an unknown key, by a key whose
    `pep_id` is not the record's, or whose signature does not verify, is the first bad seq.
    """
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    keys = {k.key_id: k for k in (await session.execute(select(AuditKeyRow))).scalars().all()}
    signed = unsigned = 0
    rows = (
        await session.execute(
            select(
                AuditRecordRow.seq,
                AuditRecordRow.record,
                AuditRecordRow.key_id,
                AuditRecordRow.signature,
            ).order_by(AuditRecordRow.seq)
        )
    ).all()
    for seq, record, key_id, signature in rows:
        if key_id is None or signature is None:
            unsigned += 1
            continue
        key = keys.get(key_id)
        detail = ""
        if key is None:
            detail = f"signed by key {key_id}, which is not registered"
        elif record.get("pep_id") != key.pep_id:
            detail = (
                f"claims PEP {record.get('pep_id')!r} but was signed by {key.login}, whose PEP "
                f"is {key.pep_id!r}"
            )
        else:
            public = Ed25519PublicKey.from_public_bytes(bytes.fromhex(key.public_key))
            if not verify_signature(public, record_message(record), signature):
                detail = f"the signature by {key.login} (key {key_id}) does not verify"
        if detail:
            return SignatureVerification(
                ok=False, signed=signed, unsigned=unsigned, first_bad_seq=seq, detail=detail
            )
        signed += 1
    return SignatureVerification(ok=True, signed=signed, unsigned=unsigned)
