"""Signed custody: PEP record keys, signed records, checkpoints, attestations — spec 12, ADR-091.

Spec 08's chain proves integrity to anyone who cannot write the database, and nothing to
anyone who can. Since BC-01 a PEP's login can `INSERT` any audit record, naming any PEP. This
revision adds what BC-06 signs and seals:

* `audit_keys` and `audit_register_key()`: a PEP registers the public half of the key it
  generated at boot. The key is bound to `session_user`, and a `pep_id` belongs to the first
  login that registers it (spec 12 §3.2).
* `audit_records.key_id`, `.signature`: the PEP's signature over the stored body, and
  `.writer`, which defaults to `session_user`. The PEP group's `INSERT` becomes a column list
  that leaves `writer` out, so a PEP cannot choose it (§3.3). `writer` is added with no default
  and given one afterwards, so rows already in the chain stay NULL ("before attribution")
  instead of all being attributed to whoever ran this migration.
* `audit_checkpoints`: the audit service's signed Merkle checkpoints (§4).
* `approval_attestations`: the audit service's signature over each approval (§5). It is a
  table of its own and not a column on `escalations`: a PEP's ORM reads and writes
  `escalations` under column grants, and a new column there would be one it is refused.

Revision ID: 0014
Revises: 0013
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | None = None
depends_on: str | None = None

_GROUP = "agentiam_pep"

#: Every `audit_records` column a PEP's `append()` writes: all of them except `writer`.
_AUDIT_INSERT_COLUMNS = (
    "seq, decision_id, record, prev_hash, record_hash, created_at, key_id, signature"
)

_REGISTER = """
CREATE FUNCTION public.audit_register_key(p_public_key text, p_pep_id text)
RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $fn$
-- Spec 12 §3.2. The key belongs to session_user; a pep_id belongs to the first login that
-- registers it. Returns the key id: the first 16 hex characters of sha256(raw key).
DECLARE
    v_key_id text;
    v_existing public.audit_keys%ROWTYPE;
BEGIN
    IF p_public_key IS NULL OR p_public_key !~ '^[0-9a-f]{64}$' THEN
        RAISE EXCEPTION 'a record key is 64 lower-case hex characters'
            USING ERRCODE = '22023';
    END IF;
    IF p_pep_id IS NULL OR length(p_pep_id) = 0 OR length(p_pep_id) > 128 THEN
        RAISE EXCEPTION 'a pep_id is 1 to 128 characters' USING ERRCODE = '22023';
    END IF;
    -- One registration at a time, so two logins racing for one pep_id cannot both win.
    PERFORM pg_advisory_xact_lock(hashtext('agentiam.audit_register_key'));

    IF EXISTS (SELECT 1 FROM public.audit_keys k
                WHERE k.pep_id = p_pep_id AND k.login <> session_user) THEN
        RAISE EXCEPTION 'pep_id % is registered to another login', p_pep_id
            USING ERRCODE = '42501';
    END IF;

    v_key_id := substr(encode(sha256(decode(p_public_key, 'hex')), 'hex'), 1, 16);
    SELECT * INTO v_existing FROM public.audit_keys k WHERE k.key_id = v_key_id;
    IF FOUND THEN
        IF v_existing.login <> session_user OR v_existing.public_key <> p_public_key
           OR v_existing.pep_id <> p_pep_id THEN
            RAISE EXCEPTION 'key % is registered to another login or PEP', v_key_id
                USING ERRCODE = '42501';
        END IF;
        RETURN v_key_id;
    END IF;

    INSERT INTO public.audit_keys (key_id, public_key, login, pep_id, registered_at)
    VALUES (v_key_id, p_public_key, session_user, p_pep_id, clock_timestamp());
    RETURN v_key_id;
END
$fn$
"""
_REGISTER_SIGNATURE = "public.audit_register_key(text, text)"


def upgrade() -> None:
    """Add the key registry, the record signature columns, checkpoints and attestations."""
    op.create_table(
        "audit_keys",
        sa.Column("key_id", sa.String(16), primary_key=True),
        sa.Column("public_key", sa.String(64), nullable=False, unique=True),
        sa.Column("login", sa.String(), nullable=False),
        sa.Column("pep_id", sa.String(128), nullable=False),
        sa.Column("registered_at", sa.DateTime(timezone=True), nullable=False),
        #: The audit service's signed certificate, `{"statement", "signature"}`; NULL until
        #: the first seal after registration (spec 12 §3.2).
        sa.Column("certificate", postgresql.JSONB(), nullable=True),
    )
    op.create_index("ix_audit_keys_pep_id", "audit_keys", ["pep_id"])

    op.add_column("audit_records", sa.Column("key_id", sa.String(16), nullable=True))
    op.add_column("audit_records", sa.Column("signature", sa.String(128), nullable=True))
    op.add_column("audit_records", sa.Column("writer", sa.String(), nullable=True))
    op.execute("ALTER TABLE audit_records ALTER COLUMN writer SET DEFAULT session_user")
    op.create_check_constraint(
        "ck_audit_records_signed_together",
        "audit_records",
        "(key_id IS NULL) = (signature IS NULL)",
    )

    op.create_table(
        "audit_checkpoints",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("seq_from", sa.BigInteger(), nullable=False),
        sa.Column("seq_to", sa.BigInteger(), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.Column("head_hash", sa.String(64), nullable=False),
        sa.Column("root", sa.String(64), nullable=False),
        sa.Column("prev", sa.String(64), nullable=True),
        sa.Column("signed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("statement", postgresql.JSONB(), nullable=False),
        sa.Column("statement_hash", sa.String(64), nullable=False),
        sa.Column("signature", sa.String(128), nullable=False),
        sa.CheckConstraint("seq_from <= seq_to", name="ck_audit_checkpoints_range"),
        sa.CheckConstraint("count > 0", name="ck_audit_checkpoints_count"),
    )

    op.create_table(
        "approval_attestations",
        sa.Column(
            "escalation_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("escalations.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("statement", postgresql.JSONB(), nullable=False),
        sa.Column("signature", sa.String(128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.execute(_REGISTER)
    op.execute(f"REVOKE ALL ON FUNCTION {_REGISTER_SIGNATURE} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {_REGISTER_SIGNATURE} TO {_GROUP}")

    # `writer` out of the PEP's INSERT; SELECT (decision_id) is 0011's and unchanged.
    op.execute(f"REVOKE INSERT ON audit_records FROM {_GROUP}")
    op.execute(f"GRANT INSERT ({_AUDIT_INSERT_COLUMNS}) ON audit_records TO {_GROUP}")


def downgrade() -> None:
    """Back to `0013`: the PEP group's table-wide INSERT, no keys, checkpoints or signatures."""
    op.execute(f"REVOKE INSERT ({_AUDIT_INSERT_COLUMNS}) ON audit_records FROM {_GROUP}")
    op.execute(f"GRANT INSERT ON audit_records TO {_GROUP}")
    op.execute(f"DROP FUNCTION IF EXISTS {_REGISTER_SIGNATURE}")
    op.drop_table("approval_attestations")
    op.drop_table("audit_checkpoints")
    op.drop_constraint("ck_audit_records_signed_together", "audit_records", type_="check")
    op.drop_column("audit_records", "writer")
    op.drop_column("audit_records", "signature")
    op.drop_column("audit_records", "key_id")
    op.drop_index("ix_audit_keys_pep_id", table_name="audit_keys")
    op.drop_table("audit_keys")
