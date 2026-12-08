"""Spend vouchers: the party that moves the money witnesses it — spec 14, ADR-096.

A compromised PEP that settled 1 % and released was granted 18 times its share in one window:
the share counted a closed lease at `settled`, the PEP's own number. For a budget marked
`witnessed`, this revision:

* issues each lease a random voucher, returned once by `ledger_acquire` as `o_voucher`, and
  stores only its SHA-256;
* lets a **witness** login (group `agentiam_witness`) claim a voucher, report what it redeemed
  against the lease, and finalize the lease once it has closed;
* holds a claimed lease's budget, after it closes, until its witness finalizes it, and then
  books `GREATEST(settled, redeemed)` and returns the rest;
* charges a login's share for a held lease at `granted`, and for a finalized one at
  `GREATEST(settled, redeemed)`.

A budget that is not witnessed issues no voucher; no lease of it can be claimed, `redeemed`
stays 0, and every function behaves exactly as at `0016`.

Revision ID: 0017
Revises: 0016
"""

from __future__ import annotations

import importlib

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | None = None
depends_on: str | None = None

_PEP_GROUP = "agentiam_pep"
_WITNESS_GROUP = "agentiam_witness"

_ACQUIRE_SIGNATURE = "public.ledger_acquire(uuid, text, numeric, text, interval, timestamptz, text)"
_RETIRE_SIGNATURE = "public.ledger_retire(uuid, text)"
_CLAIM_SIGNATURE = "public.ledger_voucher_claim(text)"
_REPORT_SIGNATURE = "public.ledger_witness_report(uuid[], numeric[], boolean[])"

_CLOCK = importlib.import_module(
    "agentiam_controlplane.db.migrations.versions.0016_ledger_clock_leases"
)
_SHARE = importlib.import_module(
    "agentiam_controlplane.db.migrations.versions.0012_login_share_cap"
)
_BOUNDARY = importlib.import_module(
    "agentiam_controlplane.db.migrations.versions.0011_pep_db_boundary"
)
_TRUSTED: str = _BOUNDARY._TRUSTED

#: The edits to `0016`'s `ledger_acquire`, each of which must apply exactly once.
_ACQUIRE_EDITS: tuple[tuple[str, str], ...] = (
    (
        "    OUT o_drawn numeric\n)",
        "    OUT o_drawn numeric,\n    OUT o_voucher text\n)",
    ),
    (
        "    v_stamp timestamptz;\nBEGIN",
        "    v_stamp timestamptz;\n    v_voucher text;\nBEGIN",
    ),
    (
        """\
    -- Spec 04 §18.3: what this login has drawn, on the ledger's clock. An active lease counts
    -- at `granted` — all of it can still be settled — and one closed inside the window at
    -- `settled`. Truncated, so a cap is never rounded up past `max_fraction * total`.""",
        """\
    -- Spec 04 §18.3, spec 14 §6.3: what this login has drawn, on the ledger's clock. A held
    -- lease (active, or claimed by a witness and not yet finalized) counts at `granted`: all
    -- of it can still be spent. A finalized one inside the window counts at what was spent,
    -- the larger of what the PEP settled and what the witness redeemed. Truncated, so a cap
    -- is never rounded up past `max_fraction * total`.""",
    ),
    (
        """\
                   SUM(CASE WHEN l.state = 'active' THEN l.granted ELSE l.settled END), 0)
          INTO o_drawn
          FROM public.leases l
         WHERE l.budget_id = v_budget.id
           AND l.holder = session_user
           AND (l.state = 'active'
                OR l.closed_at > clock_timestamp() - v_budget.share_window);""",
        """                   SUM(CASE WHEN l.state = 'active'
                                 OR (l.redeemer IS NOT NULL AND l.finalized_at IS NULL)
                            THEN l.granted
                            ELSE GREATEST(l.settled, l.redeemed) END), 0)
          INTO o_drawn
          FROM public.leases l
         WHERE l.budget_id = v_budget.id
           AND l.holder = session_user
           AND (l.state = 'active'
                OR (l.redeemer IS NOT NULL AND l.finalized_at IS NULL)
                OR l.closed_at > clock_timestamp() - v_budget.share_window);""",
    ),
    (
        "    UPDATE public.budgets SET leased = leased + v_grant WHERE id = v_budget.id;\n",
        """    UPDATE public.budgets SET leased = leased + v_grant WHERE id = v_budget.id;
    -- Spec 14 §3: a witnessed budget's lease gets a voucher, 244 random bits as 64 hex
    -- characters. Only its hash is kept; the plaintext is returned once, to the caller.
    IF v_budget.witnessed THEN
        v_voucher := replace(gen_random_uuid()::text || gen_random_uuid()::text, '-', '');
    END IF;
""",
    ),
    (
        "        (id, budget_id, pep_id, granted, settled, granted_at, expires_at, state, holder)",
        "        (id, budget_id, pep_id, granted, settled, granted_at, expires_at, state, holder,\n"
        "         voucher_hash)",
    ),
    (
        "         'active', session_user)",
        "         'active', session_user,\n"
        "         CASE WHEN v_voucher IS NULL THEN NULL\n"
        "              ELSE sha256(convert_to(v_voucher, 'UTF8')) END)",
    ),
    (
        "    o_status := 'granted';",
        "    o_voucher := v_voucher;\n    o_status := 'granted';",
    ),
)


def _acquire() -> str:
    source: str = _CLOCK._acquire()
    for old, new in _ACQUIRE_EDITS:
        if source.count(old) != 1:
            raise RuntimeError(f"0016's ledger_acquire no longer contains: {old.strip()[:70]}")
        source = source.replace(old, new, 1)
    return source


_RETIRE = """
CREATE OR REPLACE FUNCTION public.ledger_retire(p_lease_id uuid, p_next_state text)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $fn$
-- The shared body of RELEASE, REAP and REVOKE, spec 04 §3: lock the lease, no-op unless
-- active, and stamp when it closed on the ledger's clock (spec 04 §18.3). A lease no witness
-- has claimed returns `outstanding` to the pool now and is final. A claimed one is *held*
-- (spec 14 §6.2): its witness may still be redeeming, so its budget stays leased until the
-- witness finalizes it through `ledger_witness_report`.
DECLARE
    v_lease public.leases%ROWTYPE;
BEGIN
    IF p_next_state NOT IN ('released', 'expired', 'revoked') THEN
        RAISE EXCEPTION 'a lease cannot retire to %', p_next_state
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    SELECT * INTO v_lease FROM public.leases WHERE id = p_lease_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no lease %', p_lease_id USING ERRCODE = 'no_data_found';
    END IF;
    IF v_lease.state <> 'active' THEN
        RETURN false;
    END IF;
    IF v_lease.redeemer IS NULL THEN
        PERFORM 1 FROM public.budgets WHERE id = v_lease.budget_id FOR UPDATE;
        UPDATE public.budgets
           SET leased = leased - (v_lease.granted - v_lease.settled)
         WHERE id = v_lease.budget_id;
        UPDATE public.leases
           SET state = p_next_state, closed_at = clock_timestamp(),
               finalized_at = clock_timestamp()
         WHERE id = p_lease_id;
    ELSE
        UPDATE public.leases
           SET state = p_next_state, closed_at = clock_timestamp()
         WHERE id = p_lease_id;
    END IF;
    RETURN true;
END
$fn$
"""

_CLAIM = """
CREATE FUNCTION public.ledger_voucher_claim(
    p_voucher text,
    OUT o_status text,
    OUT o_lease_id uuid,
    OUT o_granted numeric,
    OUT o_redeemed numeric
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $fn$
-- Spec 14 §5 step 2. o_status is 'claimed' (the lease is active and redeemed by the caller,
-- bound now if it was not already), 'closed' (the lease has closed: no new payment), 'taken'
-- (another witness claimed it) or 'unknown'. The lease's id, grant and what the ledger holds
-- as redeemed are returned only to the witness that claimed it, so a restarted witness can
-- carry on and finalize.
DECLARE
    v_lease public.leases%ROWTYPE;
BEGIN
    SELECT * INTO v_lease FROM public.leases
     WHERE voucher_hash = sha256(convert_to(COALESCE(p_voucher, ''), 'UTF8'))
     FOR UPDATE;
    IF NOT FOUND OR p_voucher IS NULL THEN
        o_status := 'unknown';
        RETURN;
    END IF;
    IF v_lease.redeemer IS NOT NULL AND v_lease.redeemer <> session_user THEN
        o_status := 'taken';
        RETURN;
    END IF;
    IF v_lease.redeemer IS NULL THEN
        IF v_lease.state <> 'active' THEN
            o_status := 'closed';
            RETURN;
        END IF;
        UPDATE public.leases SET redeemer = session_user WHERE id = v_lease.id;
    END IF;
    o_lease_id := v_lease.id;
    o_granted := v_lease.granted;
    o_redeemed := v_lease.redeemed;
    IF v_lease.state = 'active' THEN
        o_status := 'claimed';
    ELSE
        o_status := 'closed';
    END IF;
END
$fn$
"""

_REPORT = f"""
CREATE FUNCTION public.ledger_witness_report(
    p_lease_ids uuid[],
    p_totals numeric[],
    p_finals boolean[],
    OUT o_closed boolean[]
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $fn$
-- Spec 14 §5 and §6.2. For each lease, in order: raise `redeemed` to the witness's total
-- (never lower it, never past `granted`); if `final` and the lease has closed, finalize it —
-- book the larger of what the PEP settled and what the witness redeemed, and return the rest
-- of the grant to the pool. A finalized lease changes no more. o_closed[i] says whether
-- lease i is no longer active, so the witness stops honouring its voucher.
DECLARE
    v_lease public.leases%ROWTYPE;
    v_spent numeric;
    i integer;
BEGIN
    IF p_lease_ids IS NULL OR p_totals IS NULL OR p_finals IS NULL
       OR cardinality(p_lease_ids) <> cardinality(p_totals)
       OR cardinality(p_lease_ids) <> cardinality(p_finals) THEN
        RAISE EXCEPTION 'a report needs one total and one final flag per lease'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    o_closed := ARRAY[]::boolean[];
    FOR i IN 1 .. cardinality(p_lease_ids) LOOP
        SELECT * INTO v_lease FROM public.leases WHERE id = p_lease_ids[i] FOR UPDATE;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'no lease %', p_lease_ids[i] USING ERRCODE = 'no_data_found';
        END IF;
        IF v_lease.redeemer IS DISTINCT FROM session_user AND NOT {_TRUSTED} THEN
            RAISE EXCEPTION 'lease % is not redeemed by %', v_lease.id, session_user
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        IF p_totals[i] IS NULL OR p_totals[i] < 0 OR p_totals[i] > v_lease.granted THEN
            RAISE EXCEPTION 'a redeemed total of % is outside [0, %] for lease %',
                p_totals[i], v_lease.granted, v_lease.id
                USING ERRCODE = 'invalid_parameter_value';
        END IF;
        IF v_lease.finalized_at IS NULL THEN
            IF p_totals[i] > v_lease.redeemed THEN
                UPDATE public.leases SET redeemed = p_totals[i] WHERE id = v_lease.id;
                v_lease.redeemed := p_totals[i];
            END IF;
            IF COALESCE(p_finals[i], false) AND v_lease.state <> 'active' THEN
                v_spent := GREATEST(v_lease.settled, v_lease.redeemed);
                PERFORM 1 FROM public.budgets WHERE id = v_lease.budget_id FOR UPDATE;
                UPDATE public.budgets
                   SET committed = committed + (v_spent - v_lease.settled),
                       leased = leased - (v_lease.granted - v_lease.settled)
                 WHERE id = v_lease.budget_id;
                UPDATE public.leases SET finalized_at = clock_timestamp() WHERE id = v_lease.id;
            END IF;
        END IF;
        o_closed := o_closed || (v_lease.state <> 'active');
    END LOOP;
END
$fn$
"""  # noqa: S608 — module constants only


def _grant(signature: str, group: str) -> None:
    op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {group}")


def upgrade() -> None:
    """Add the voucher columns and the witness role, and the functions that use them."""
    op.add_column(
        "budgets",
        sa.Column("witnessed", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column("leases", sa.Column("voucher_hash", postgresql.BYTEA(), nullable=True))
    op.add_column("leases", sa.Column("redeemer", sa.String(), nullable=True))
    op.add_column(
        "leases",
        sa.Column("redeemed", sa.Numeric(20, 4), nullable=False, server_default=sa.text("0")),
    )
    op.add_column("leases", sa.Column("finalized_at", sa.DateTime(timezone=True), nullable=True))
    op.create_unique_constraint("uq_leases_voucher_hash", "leases", ["voucher_hash"])
    op.create_check_constraint(
        "ck_leases_redeemed", "leases", "redeemed >= 0 AND redeemed <= granted"
    )
    # Every lease closed before this revision is final: none was ever claimed.
    op.execute(
        "UPDATE leases SET finalized_at = COALESCE(closed_at, expires_at) WHERE state <> 'active'"
    )

    op.execute(
        f"""
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles
                            WHERE rolname = '{_WITNESS_GROUP}') THEN
                CREATE ROLE {_WITNESS_GROUP} NOLOGIN;
            END IF;
        END
        $$
        """,  # noqa: S608 — module constants only
    )

    # The OUT parameters change, which `CREATE OR REPLACE` cannot do; the grants go with the
    # old function and are made again.
    op.execute(f"DROP FUNCTION {_ACQUIRE_SIGNATURE}")
    op.execute(_acquire())
    _grant(_ACQUIRE_SIGNATURE, _PEP_GROUP)
    # Same signature: replaced in place, keeping its grants (none but the owner's).
    op.execute(_RETIRE)
    op.execute(_CLAIM)
    op.execute(_REPORT)
    _grant(_CLAIM_SIGNATURE, _WITNESS_GROUP)
    _grant(_REPORT_SIGNATURE, _WITNESS_GROUP)


def downgrade() -> None:
    """Restore `0016`'s functions, then drop the witness role and the columns.

    A lease held for a witness at the time loses its hold with its columns: its budget stays
    `leased` until the reaper's next retire of an *active* lease, which it no longer is. Run a
    downgrade with no witnessed budget in use.
    """
    op.execute(f"DROP FUNCTION IF EXISTS {_REPORT_SIGNATURE}")
    op.execute(f"DROP FUNCTION IF EXISTS {_CLAIM_SIGNATURE}")
    op.execute(f"DROP FUNCTION {_ACQUIRE_SIGNATURE}")
    op.execute(_CLOCK._acquire())
    _grant(_ACQUIRE_SIGNATURE, _PEP_GROUP)
    op.execute(_SHARE._RETIRE)
    op.execute(f"DROP ROLE IF EXISTS {_WITNESS_GROUP}")

    op.drop_constraint("ck_leases_redeemed", "leases", type_="check")
    op.drop_constraint("uq_leases_voucher_hash", "leases", type_="unique")
    op.drop_column("leases", "finalized_at")
    op.drop_column("leases", "redeemed")
    op.drop_column("leases", "redeemer")
    op.drop_column("leases", "voucher_hash")
    op.drop_column("budgets", "witnessed")
