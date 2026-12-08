"""ORM models for the budget ledger.

`budgets` (T-012) and `leases` (T-013) land here. `reservations` (T-014, `PLAN.md` §7) and
`reconciliation_anomalies` (T-014, spec 04 §11 — not in `PLAN.md`'s data model, added by the
ticket that implements the late-commit gap the spec found, see `docs/DECISIONS.md`) land
alongside them.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    LargeBinary,
    Numeric,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import INTERVAL, JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import Mapped, mapped_column

from agentiam_controlplane.db.base import Base
from agentiam_core.escalation import EscalationState
from agentiam_core.models import LeaseState

#: Matches `NUMERIC(20,4)` — the money rule (`PLAN.md` §7, `ENGINEERING-RULES.md` rule 4).
MONEY = Numeric(20, 4, asdecimal=True)


class MandateRow(Base):
    """An issued mandate — APICTA-02, migration `0010`.

    The mandate itself is the signed root token (`agentiam_core.models.Mandate`); this row is
    the ledger's record that it was issued, so a budget cannot exist for one that was not
    (gap 7). Its budget lives on `budgets`, one row per dimension — deliberately not copied
    here, where a second figure could disagree with the pool it describes.

    `task_id`, `principal_id` and `expires_at` are nullable because rows backfilled from
    budgets created before `0010` have none of them.
    """

    __tablename__ = "mandates"

    mandate_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    task_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    principal_id: Mapped[str | None] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class BudgetRow(Base):
    """A budget row — spec 04 §2.1 and §13.

    Two kinds, distinguished by `parent_budget_id`:

    * **Pool** (`parent_budget_id IS NULL`) — one per `(mandate_id, dimension)`, drawn
      from by every sibling under that mandate. The shared-pool mitigation for INV-5, and
      the default.
    * **Allocation** (`parent_budget_id` set) — one child agent's explicit slice of a
      pool, created by `split_budget`. The proportional-split mitigation.

    `allocated` is how much of this row's `total` has been carved out into child rows. It
    joins the pool invariant because budget handed to a child is spoken for: without it, a
    parent could allocate its whole pool and then lease the same money out again.

    `mandate_id` references `mandates` since APICTA-02 (migration `0010`, gap 7): a budget
    can only be created for a mandate that was issued. ADR-014 left it unkeyed because no
    `mandates` table existed then. `parent_budget_id` is keyed to this table.
    """

    __tablename__ = "budgets"
    __table_args__ = (
        # T-012's guarantee, now scoped to pool rows. It has to become conditional rather
        # than disappear: allocation rows share their parent's `(mandate_id, dimension)`
        # by design, and an unconditional constraint refuses the whole feature — measured
        # before this change, a plain `UniqueViolationError`.
        Index(
            "uq_budgets_pool",
            "mandate_id",
            "dimension",
            unique=True,
            postgresql_where=text("parent_budget_id IS NULL"),
        ),
        UniqueConstraint("parent_budget_id", "agent_id", "dimension", name="uq_budgets_allocation"),
        # The pool invariant (spec 04 §2.1), enforced by the schema and not only by
        # application code: a bug that violates it must fail the transaction rather than
        # corrupt the pool.
        CheckConstraint(
            "committed >= 0 AND leased >= 0 AND allocated >= 0 "
            "AND committed + leased + allocated <= total",
            name="ck_budgets_invariant",
        ),
        # A row is a pool or an allocation, never half of each. One with a parent but no
        # agent belongs to nobody; one with an agent but no parent is a pool wearing a
        # name tag. Either would be skipped by the invariant checker's per-kind queries.
        CheckConstraint(
            "(parent_budget_id IS NULL) = (agent_id IS NULL)",
            name="ck_budgets_split_shape",
        ),
        # Spec 04 §18.3, migration `0012`: a share is a fraction of the pool, over a real window.
        CheckConstraint("max_fraction > 0 AND max_fraction <= 1", name="ck_budgets_max_fraction"),
        CheckConstraint("share_window > interval '0'", name="ck_budgets_share_window"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    mandate_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("mandates.mandate_id"), nullable=False
    )
    dimension: Mapped[str] = mapped_column(nullable=False)
    total: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    committed: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0"))
    leased: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0"))
    allocated: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0"))
    parent_budget_id: Mapped[uuid.UUID | None] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("budgets.id"), nullable=True
    )
    agent_id: Mapped[str | None] = mapped_column(nullable=True)
    version: Mapped[int] = mapped_column(nullable=False, default=0)
    #: The most one PEP login may draw from this row per `share_window`, as a fraction of
    #: `total` (spec 04 §12, §18.3; BC-03, ADR-087). Enforced by `ledger_acquire`; a PEP cannot
    #: write it. The owner and superusers are not capped.
    max_fraction: Mapped[Decimal] = mapped_column(
        Numeric(5, 4, asdecimal=True), nullable=False, server_default=text("0.25")
    )
    #: The window a login's draw is counted over, on the ledger's clock.
    share_window: Mapped[timedelta] = mapped_column(
        INTERVAL(), nullable=False, server_default=text("interval '1 hour'")
    )
    #: Spend under this budget reaches money only through a witness (spec 14, ADR-096,
    #: migration `0017`): each lease gets a voucher, and the share charges what the witness
    #: redeemed. Set by the schema owner.
    witnessed: Mapped[bool] = mapped_column(Boolean(), nullable=False, server_default=text("false"))

    @property
    def available(self) -> Decimal:
        """What is left to lease or allocate: `total - committed - leased - allocated`."""
        return self.total - self.committed - self.leased - self.allocated


_LEASE_STATES_SQL = ", ".join(f"'{state.value}'" for state in LeaseState)


class LeaseRow(Base):
    """One held slice of a budget — spec 04 §2.2, §3.

    `granted` and `settled` are the ledger's view; `outstanding` (spec 04's name for what's
    still unspent) is derived, never stored, so it can never drift out of sync with the two
    numbers it's computed from. `PLAN.md` §7 names these columns `amount`/`remaining`
    instead — spec 04's note under §2.2 explains why the split is the correct one and
    supersedes the plan here.

    Unlike `budgets.mandate_id` (ADR-014), `budget_id` gets a real foreign key: `budgets`
    is a real table now.
    """

    __tablename__ = "leases"
    __table_args__ = (
        Index("ix_leases_budget_id_state", "budget_id", "state"),
        # Partial index, spec 04 / PLAN.md §7: only active leases are ever scanned by REAP.
        Index(
            "ix_leases_expires_at_active",
            "expires_at",
            postgresql_where=text("state = 'active'"),
        ),
        CheckConstraint(
            "granted >= 0 AND settled >= 0 AND settled <= granted",
            name="ck_leases_outstanding",
        ),
        CheckConstraint(f"state IN ({_LEASE_STATES_SQL})", name="ck_leases_state"),
        # Spec 04 §18.3: a login's draw is summed over its own leases on one budget.
        Index("ix_leases_budget_holder_closed", "budget_id", "holder", "closed_at"),
        # Spec 14 §6.1: a witness never redeems past the grant.
        CheckConstraint("redeemed >= 0 AND redeemed <= granted", name="ck_leases_redeemed"),
        UniqueConstraint("voucher_hash", name="uq_leases_voucher_hash"),
    )

    #: Not a column. The plaintext voucher `ledger_acquire` returns once for a lease of a
    #: witnessed budget (spec 14 §3); set on the object `acquire()` returns, never stored.
    __allow_unmapped__ = True
    voucher: str | None = None

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    budget_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("budgets.id"), nullable=False
    )
    pep_id: Mapped[str] = mapped_column(nullable=False)
    granted: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    settled: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=Decimal("0"))
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    state: Mapped[str] = mapped_column(nullable=False, default=LeaseState.ACTIVE.value)
    #: The database login that acquired the lease (spec 04 §18.1 rule 3, migration `0011`).
    #: Unlike `pep_id`, which the PEP names itself, Postgres authenticated it: only this login
    #: may release or settle the lease. Written by `ledger_acquire`, never by Python.
    holder: Mapped[str] = mapped_column(nullable=False, server_default=text("session_user"))
    #: When the lease left `active`, on the ledger's clock (migration `0012`). Stamped by
    #: `ledger_retire`; `None` while active, and for leases closed before BC-03.
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: SHA-256 of the lease's voucher, for a witnessed budget (spec 14 §3, migration `0017`).
    voucher_hash: Mapped[bytes | None] = mapped_column(LargeBinary(), nullable=True)
    #: The witness login that claimed the voucher (spec 14 §5). Written by the ledger only.
    redeemer: Mapped[str | None] = mapped_column(nullable=True)
    #: What the witness reports it moved against the lease; never lowered, never past `granted`.
    redeemed: Mapped[Decimal] = mapped_column(
        MONEY, nullable=False, default=Decimal("0"), server_default=text("0")
    )
    #: When the lease stopped holding budget (spec 14 §6.2): at retire for an unclaimed lease,
    #: at its witness's final report for a claimed one. `None` while held.
    finalized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    @property
    def outstanding(self) -> Decimal:
        """`granted - settled` — spec 04 §2.2. What `RELEASE`/`REAP`/`REVOKE` return to the pool."""
        return self.granted - self.settled


class ReservationRow(Base):
    """A settled `LEDGER_COMMIT` — spec 04 §2.2, §10, `PLAN.md` §7.

    `id` is the **client-generated UUID** minted by the PEP at `RESERVE` time (spec 04 §10);
    it is the primary key and carries no `default=uuid.uuid4`, unlike `budgets.id`/`leases.id`.
    A row here exists only once `LEDGER_COMMIT` has actually applied it to the ledger — `RESERVE`
    and `COMMIT` are PEP-local and never write to this table (spec 04 §4.2, §4.3). A second
    `LEDGER_COMMIT` for the same `id` finds this row already present and is a no-op (G4):
    that is the whole idempotency mechanism, not a separate check.

    `amount` is the *clamped* amount actually applied (spec 04 §4.4's G2), which may be less
    than what the PEP reported — this row is the ledger's record of the truth, not the PEP's.
    """

    __tablename__ = "reservations"

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    lease_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("leases.id"), nullable=False
    )
    amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ReconciliationAnomalyRow(Base):
    """A rejected `LEDGER_COMMIT` against a non-`active` lease — spec 04 §11, ADR-009, TM-21.

    Recorded instead of applied: `RELEASE`/`REAP`/`REVOKE` already returned this lease's
    `outstanding` to the pool, so applying the commit as well would drive `leased` negative
    (G3). The spend already happened and is not reflected in `committed` — this row is the
    reconciliation trail spec 04 §11 requires, and its count must be zero in a clean chaos run.
    """

    __tablename__ = "reconciliation_anomalies"

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    lease_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("leases.id"), nullable=False
    )
    reservation_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    reported_amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    lease_state: Mapped[str] = mapped_column(nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AuditChainHeadRow(Base):
    """The single row every append locks — spec 08 §4.

    A one-row table rather than `SELECT max(seq) FOR UPDATE`, because an empty table has no
    row to lock: the first two concurrent appends would both find nothing and both insert
    `seq = 1`. The lock has to exist before the first record does.

    `last_seq` is also the independent witness against head truncation (spec 08 §5). Deleting
    the newest records leaves a chain that verifies perfectly; a head row disagreeing with
    `max(seq)` is the only evidence that they were ever there.
    """

    __tablename__ = "audit_chain_head"

    id: Mapped[int] = mapped_column(primary_key=True, default=1)
    last_seq: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    last_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)

    __table_args__ = (
        CheckConstraint("id = 1", name="ck_audit_chain_head_singleton"),
        CheckConstraint("last_seq >= 0", name="ck_audit_chain_head_seq_nonneg"),
    )


class AuditRecordRow(Base):
    """One link of the decision chain — spec 08 §3, NFR-6, TM-12.

    `record` carries the canonical `DecisionRecord` body, which holds `arg_digest` and never
    argument values — the model's own validator enforces that (NFR-5, TM-13), so this table
    cannot become a PII store by accident.

    `created_at` is the ledger's clock and is deliberately distinct from the record's own
    `timestamp`, which is the PEP's. They differ by the emitter's batching window (up to
    500 ms, spec 04 §17.2); conflating them would make a batched write look like a delayed
    decision.

    `decision_id` is unique so a retried batch — T-022 retries failed writes rather than
    dropping them — appends nothing the second time.
    """

    __tablename__ = "audit_records"

    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    decision_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), nullable=False, unique=True
    )
    record: Mapped[dict[str, object]] = mapped_column(JSONB, nullable=False)
    prev_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    record_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    #: The PEP's signature over the stored body and the id of the key that made it — spec 12
    #: §3.1, migration `0014`. NULL on records written before BC-06, and on records from a
    #: sink with no signer; a verifier reports both as unsigned, never as verified.
    #:
    #: `writer` (`DEFAULT session_user`, migration `0014`) is deliberately not mapped: a PEP
    #: may not insert it, and an unmapped column is one the ORM never names.
    key_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    signature: Mapped[str | None] = mapped_column(String(128), nullable=True)

    __table_args__ = (
        CheckConstraint("seq > 0", name="ck_audit_records_seq_positive"),
        # Only the genesis record may have no predecessor. Without this a later record with a
        # NULL `prev_hash` would verify as a fresh genesis and hide everything before it.
        CheckConstraint(
            "(seq = 1 AND prev_hash IS NULL) OR (seq > 1 AND prev_hash IS NOT NULL)",
            name="ck_audit_records_genesis_only_seq_one",
        ),
        Index("ix_audit_records_decision", "decision_id"),
    )


_ESCALATION_STATES_SQL = ", ".join(f"'{state.value}'" for state in EscalationState)


class EscalationRow(Base):
    """A request for human authority, and its resolution — T-037, `PLAN.md` §11.7.

    `agentiam_core.escalation` holds the rules (the grant is ⊆ the request, one resolution
    only, expiry is a state); this row is where "one resolution only" (EC-A10) actually gets
    enforced for two approvers racing the same request — `resolve_approve`/`resolve_deny`
    take a `SELECT ... FOR UPDATE` on this row before checking `state`, so the loser blocks
    on the lock rather than reading a stale `pending`.

    `requested_scopes` is `JSONB` rather than a Postgres array: every other set-valued column
    in this schema (`DecisionRecord.token_chain_ids` et al.) already goes through the same
    JSON-first ORM boundary, and a second array-typed encoding would just be a second
    convention to remember.
    """

    __tablename__ = "escalations"
    __table_args__ = (
        UniqueConstraint("decision_id", name="uq_escalations_decision_id"),
        CheckConstraint(f"state IN ({_ESCALATION_STATES_SQL})", name="ck_escalations_state"),
        CheckConstraint("requested_amount >= 0", name="ck_escalations_amount_nonneg"),
        Index("ix_escalations_state_expires", "state", "expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True)
    decision_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    task_id: Mapped[uuid.UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    agent_id: Mapped[str] = mapped_column(nullable=False)
    principal_id: Mapped[str] = mapped_column(nullable=False)
    intent_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    requested_scopes: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    requested_amount: Mapped[Decimal] = mapped_column(MONEY, nullable=False)
    reason: Mapped[str] = mapped_column(nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    state: Mapped[str] = mapped_column(nullable=False, default=EscalationState.PENDING.value)
    resolved_by: Mapped[str | None] = mapped_column(nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolution_reason: Mapped[str | None] = mapped_column(nullable=True)
    #: The requesting token's mandate and delegation path, recorded by the PEP (APICTA-03).
    mandate_id: Mapped[uuid.UUID | None] = mapped_column(PGUUID(as_uuid=True), nullable=True)
    agent_path: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    #: The request's sink arguments, label to value (spec 13 §6, migration 0015): what the
    #: approver sees and what the elevated token is pinned to. NULL when nothing was pinned.
    pinned_args: Mapped[dict[str, str] | None] = mapped_column(JSONB, nullable=True)
    #: The elevated token and what it grants, written with the approval — a bearer
    #: credential at rest, readable only through the requesting agent's own token
    #: (`docs/threat-model.md` TM-28).
    grant: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)


class AuditKeyRow(Base):
    """A PEP's record key, bound to the login that registered it — spec 12 §3.2.

    Written only by `audit_register_key()`, which takes the login from `session_user`; a PEP
    has no privilege on the table itself. `certificate` is the audit service's signature over
    the binding, added at the first seal after registration.
    """

    __tablename__ = "audit_keys"

    key_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    public_key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    login: Mapped[str] = mapped_column(nullable=False)
    pep_id: Mapped[str] = mapped_column(String(128), nullable=False)
    registered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    certificate: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)


class AuditCheckpointRow(Base):
    """A signed Merkle checkpoint over a range of the chain — spec 12 §4.

    `statement` is exactly what was signed; the other columns repeat its fields so they can
    be queried. Owner-only: no PEP privilege.
    """

    __tablename__ = "audit_checkpoints"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    seq_from: Mapped[int] = mapped_column(BigInteger, nullable=False)
    seq_to: Mapped[int] = mapped_column(BigInteger, nullable=False)
    count: Mapped[int] = mapped_column(nullable=False)
    head_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    root: Mapped[str] = mapped_column(String(64), nullable=False)
    prev: Mapped[str | None] = mapped_column(String(64), nullable=True)
    signed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    statement: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    statement_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    signature: Mapped[str] = mapped_column(String(128), nullable=False)


class ApprovalAttestationRow(Base):
    """The audit service's signature over one approval — spec 12 §5.

    A table of its own rather than a column on `escalations`, whose columns a PEP's ORM reads
    and writes under grants a new column would not be in (migration `0014`).
    """

    __tablename__ = "approval_attestations"

    escalation_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("escalations.id", ondelete="CASCADE"), primary_key=True
    )
    statement: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    signature: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


_REVOCATION_SCOPES_SQL = ", ".join(f"'{s}'" for s in ("token", "subtree", "mandate"))


class RevocationRow(Base):
    """One revoked biscuit block id — T-038, spec 07 §3.1.

    `block_id UNIQUE` is the whole idempotency mechanism (spec 07 §9): a second revoke of the
    same id is a conflict this table absorbs rather than errors on. `seq` is a separate
    monotonic column from `id` for the same reason `audit_records.seq` is separate from
    `audit_records.decision_id` (spec 08 §3) — `id` is identity, `seq` is purely the ordering
    cursor `GET /v1/revocations?since=seq` walks, and conflating them would let a future need
    for one constrain the other.

    `scope` is descriptive only (spec 07 §2) — every revocation is mechanically the same
    operation, "add this block id to the revoked set"; `scope` records what the caller meant
    for audit and console display, nothing reads it to decide behaviour.

    `expires_at` is the *original token's* expiry (spec 07 §3.1), not this row's own — that is
    what makes the row safe to prune once passed (spec 07 §8): past that point the token could
    not authorize anything even unrevoked.
    """

    __tablename__ = "revocations"
    __table_args__ = (
        UniqueConstraint("block_id", name="uq_revocations_block_id"),
        CheckConstraint(f"scope IN ({_REVOCATION_SCOPES_SQL})", name="ck_revocations_scope"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    seq: Mapped[int] = mapped_column(BigInteger, Identity(), unique=True, nullable=False)
    block_id: Mapped[str] = mapped_column(String(128), nullable=False)
    scope: Mapped[str] = mapped_column(nullable=False)
    reason: Mapped[str] = mapped_column(nullable=False)
    revoked_by: Mapped[str] = mapped_column(nullable=False)
    revoked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class PolicyBundleRow(Base):
    """One published policy bundle — APICTA-01, spec 05 §5.7.3.

    `serial` is the primary key and comes from the `policy_bundle_serial` sequence, taken
    *before* signing because the signature covers it (spec 05 §5.7.3). The signed fields are
    stored exactly as signed; `activated_by`, `source_serial` and `nl_digest` are provenance
    and sit outside the signature.

    `created_at` is nullable for one reason: the bundle `bootstrap_demo_secrets.py` signed for
    every existing deployment carries none, and it is inside the signature, so it cannot be
    filled in afterwards. Every bundle the control plane publishes has one.
    """

    __tablename__ = "policy_bundles"

    serial: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    version: Mapped[str] = mapped_column(nullable=False)
    cedar_source: Mapped[str] = mapped_column(nullable=False)
    entity_schema: Mapped[str | None] = mapped_column(nullable=True)
    tools: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    signature: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    activated_by: Mapped[str] = mapped_column(nullable=False)
    activated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source_serial: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    nl_digest: Mapped[str | None] = mapped_column(String(16), nullable=True)
