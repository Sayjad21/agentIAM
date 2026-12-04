"""The PEP's database boundary — BC-01, spec 04 §18, ADR-085.

Until this migration every PEP connected as the schema owner, so the ledger's guards (spec 04
§5) ran in the PEP's own process and a compromised PEP could skip them. Here they move inside
Postgres:

* `ledger_acquire`, `ledger_release` and `ledger_commit_batch` — spec 04 §4.1, §4.5, §4.4 —
  as `SECURITY DEFINER` functions owned by the schema owner. `ledger_retire` is the shared
  body of `RELEASE`, `REAP` and `REVOKE`, and only the owner may call it.
* `leases.holder`: the login that acquired the lease. Release and settle refuse a lease another
  PEP login holds.
* The group role `agentiam_pep`, which gets `EXECUTE` on those three functions, insert-only
  access to the audit chain, and an escalation insert restricted by row-level security.
  Nothing else. Per-PEP logins join it through `agentiam_controlplane.db.roles`.

The functions are the Python ledger's logic, line for line; `db/ledger.py` now calls them, so
every existing ledger, property and chaos test exercises this SQL.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-03
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Frozen here rather than imported, as a migration must be: changing either is a new revision.
#: `S` is `agentiam_controlplane.db.ledger.SKEW_ALLOWANCE` (spec 04 §9); `MAX_TTL` is spec 04
#: §18.1 rule 4's bound on how long one `ACQUIRE` may hold budget away from the pool.
_SKEW = "5 seconds"
_MAX_TTL = "1 hour"

_GROUP = "agentiam_pep"

#: "Is the caller the schema owner or a superuser?" Evaluated inside a `SECURITY DEFINER`
#: function, where `current_user` is the owner and `session_user` is whoever connected. Those
#: callers run the reaper, revocation and the tests, and may act on any lease.
_TRUSTED = (
    "(session_user = current_user"
    " OR (SELECT r.rolsuper FROM pg_catalog.pg_roles r WHERE r.rolname = session_user))"
)

_ACQUIRE = f"""
CREATE FUNCTION public.ledger_acquire(
    p_mandate_id uuid,
    p_dimension text,
    p_requested numeric,
    p_pep_id text,
    p_ttl interval,
    p_now timestamptz,
    p_agent_id text DEFAULT NULL,
    OUT o_status text,
    OUT o_lease_id uuid,
    OUT o_budget_id uuid,
    OUT o_granted numeric,
    OUT o_granted_at timestamptz,
    OUT o_expires_at timestamptz,
    OUT o_holder text
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $fn$
-- ACQUIRE, spec 04 §4.1. o_status is 'granted', 'unavailable' (grant <= 0) or 'unknown'
-- (no budget row for this mandate and dimension).
DECLARE
    v_budget public.budgets%ROWTYPE;
    v_grant numeric;
BEGIN
    -- Spec 04 §18.1 rule 4: a held slice is bounded in time, by the ledger's clock.
    IF p_ttl IS NULL OR p_ttl <= interval '0' OR p_ttl > interval '{_MAX_TTL}' THEN
        RAISE EXCEPTION 'lease ttl % is outside (0, {_MAX_TTL}]', p_ttl
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF p_now IS NULL OR p_now > clock_timestamp() + interval '{_SKEW}' THEN
        RAISE EXCEPTION 'caller clock % is more than {_SKEW} ahead of the ledger', p_now
            USING ERRCODE = 'invalid_parameter_value';
    END IF;

    -- G1: the budget row is locked for the whole decision.
    IF p_agent_id IS NULL THEN
        SELECT * INTO v_budget FROM public.budgets b
         WHERE b.mandate_id = p_mandate_id AND b.dimension = p_dimension
           AND b.parent_budget_id IS NULL
         FOR UPDATE;
    ELSE
        SELECT * INTO v_budget FROM public.budgets b
         WHERE b.mandate_id = p_mandate_id AND b.dimension = p_dimension
           AND b.agent_id = p_agent_id
         FOR UPDATE;
    END IF;
    IF NOT FOUND THEN
        o_status := 'unknown';
        RETURN;
    END IF;

    v_grant := LEAST(
        p_requested,
        v_budget.total - v_budget.committed - v_budget.leased - v_budget.allocated
    );
    IF v_grant IS NULL OR v_grant <= 0 THEN
        o_status := 'unavailable';
        o_budget_id := v_budget.id;
        RETURN;
    END IF;

    UPDATE public.budgets SET leased = leased + v_grant WHERE id = v_budget.id;
    INSERT INTO public.leases
        (id, budget_id, pep_id, granted, settled, granted_at, expires_at, state, holder)
    VALUES
        (gen_random_uuid(), v_budget.id, p_pep_id, v_grant, 0, p_now, p_now + p_ttl,
         'active', session_user)
    RETURNING id, budget_id, granted, granted_at, expires_at, holder
         INTO o_lease_id, o_budget_id, o_granted, o_granted_at, o_expires_at, o_holder;
    o_status := 'granted';
END
$fn$
"""  # noqa: S608 — module constants only

_RETIRE = """
CREATE FUNCTION public.ledger_retire(p_lease_id uuid, p_next_state text)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $fn$
-- The shared body of RELEASE, REAP and REVOKE, spec 04 §3: lock the lease, no-op unless
-- active, return `outstanding` to the pool in the same transaction as the transition.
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
    PERFORM 1 FROM public.budgets WHERE id = v_lease.budget_id FOR UPDATE;
    UPDATE public.budgets
       SET leased = leased - (v_lease.granted - v_lease.settled)
     WHERE id = v_lease.budget_id;
    UPDATE public.leases SET state = p_next_state WHERE id = p_lease_id;
    RETURN true;
END
$fn$
"""

_RELEASE = f"""
CREATE FUNCTION public.ledger_release(p_lease_id uuid)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $fn$
-- RELEASE, spec 04 §4.5, for the login that holds the lease (spec 04 §18.1 rule 3).
DECLARE
    v_holder text;
BEGIN
    SELECT holder INTO v_holder FROM public.leases WHERE id = p_lease_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no lease %', p_lease_id USING ERRCODE = 'no_data_found';
    END IF;
    IF v_holder IS DISTINCT FROM session_user AND NOT {_TRUSTED} THEN
        RAISE EXCEPTION 'lease % is held by another login', p_lease_id
            USING ERRCODE = 'insufficient_privilege';
    END IF;
    RETURN public.ledger_retire(p_lease_id, 'released');
END
$fn$
"""  # noqa: S608 — module constants only

_COMMIT_BATCH = f"""
CREATE FUNCTION public.ledger_commit_batch(
    p_lease_id uuid,
    p_reservation_ids uuid[],
    p_amounts numeric[],
    p_nows timestamptz[],
    OUT o_applied boolean[],
    OUT o_rejected_state text
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $fn$
-- LEDGER_COMMIT for a batch against one lease, spec 04 §4.4 and T-053. Per item: G4 dedups
-- the reservation id (across batches and within this one), G2 clamps the amount to what is
-- still outstanding *after* the items before it, G3 refuses the whole batch on a lease that
-- left `active` — recording each item as a reconciliation anomaly and returning the state
-- rather than raising, so the anomalies commit (TM-21).
DECLARE
    v_lease public.leases%ROWTYPE;
    v_n integer := COALESCE(cardinality(p_reservation_ids), 0);
    v_seen uuid[];
    v_outstanding numeric;
    v_amount numeric;
    v_delta numeric := 0;
    i integer;
BEGIN
    IF COALESCE(cardinality(p_amounts), 0) <> v_n
       OR COALESCE(cardinality(p_nows), 0) <> v_n THEN
        RAISE EXCEPTION 'reservation ids, amounts and times must be the same length'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF v_n = 0 THEN
        o_applied := '{{}}';
        RETURN;
    END IF;
    IF array_position(p_reservation_ids, NULL) IS NOT NULL
       OR array_position(p_amounts, NULL) IS NOT NULL
       OR array_position(p_nows, NULL) IS NOT NULL THEN
        RAISE EXCEPTION 'a settlement item has a null field'
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    o_applied := array_fill(false, ARRAY[v_n]);

    SELECT * INTO v_lease FROM public.leases WHERE id = p_lease_id FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no lease %', p_lease_id USING ERRCODE = 'no_data_found';
    END IF;
    IF v_lease.holder IS DISTINCT FROM session_user AND NOT {_TRUSTED} THEN
        RAISE EXCEPTION 'lease % is held by another login', p_lease_id
            USING ERRCODE = 'insufficient_privilege';
    END IF;

    -- Checked after the lock, not before: ADR-016.
    SELECT COALESCE(array_agg(r.id), '{{}}') INTO v_seen
      FROM public.reservations r WHERE r.id = ANY (p_reservation_ids);

    IF v_lease.state <> 'active' THEN
        FOR i IN 1 .. v_n LOOP
            INSERT INTO public.reconciliation_anomalies
                (id, lease_id, reservation_id, reported_amount, lease_state, created_at)
            VALUES
                (gen_random_uuid(), p_lease_id, p_reservation_ids[i], p_amounts[i],
                 v_lease.state, p_nows[i]);
        END LOOP;
        o_rejected_state := v_lease.state;
        RETURN;
    END IF;

    v_outstanding := v_lease.granted - v_lease.settled;
    FOR i IN 1 .. v_n LOOP
        CONTINUE WHEN p_reservation_ids[i] = ANY (v_seen);
        v_seen := array_append(v_seen, p_reservation_ids[i]);
        v_amount := LEAST(p_amounts[i], v_outstanding);
        CONTINUE WHEN v_amount <= 0;
        v_outstanding := v_outstanding - v_amount;
        v_delta := v_delta + v_amount;
        INSERT INTO public.reservations (id, lease_id, amount, created_at)
        VALUES (p_reservation_ids[i], p_lease_id, v_amount, p_nows[i]);
        o_applied[i] := true;
    END LOOP;

    IF v_delta > 0 THEN
        UPDATE public.budgets
           SET committed = committed + v_delta, leased = leased - v_delta
         WHERE id = v_lease.budget_id;
        UPDATE public.leases SET settled = settled + v_delta WHERE id = p_lease_id;
    END IF;
END
$fn$
"""  # noqa: S608 — module constants only

_ACQUIRE_SIGNATURE = "public.ledger_acquire(uuid, text, numeric, text, interval, timestamptz, text)"
_RELEASE_SIGNATURE = "public.ledger_release(uuid)"
_COMMIT_SIGNATURE = "public.ledger_commit_batch(uuid, uuid[], numeric[], timestamptz[])"
_RETIRE_SIGNATURE = "public.ledger_retire(uuid, text)"

#: Every `escalations` column a PEP's `create()` writes and may read back: all but `grant`,
#: which holds elevated bearer tokens (TM-28). The ORM's INSERT names the resolution columns
#: too (as NULL), so they are granted, and `pep_opens_pending` is what keeps them NULL:
#: deciding is the console's job.
_ESCALATION_COLUMNS = (
    "id, decision_id, task_id, agent_id, principal_id, intent_hash, requested_scopes, "
    "requested_amount, reason, created_at, expires_at, state, mandate_id, agent_path, "
    "resolved_by, resolved_at, resolution_reason"
)


def upgrade() -> None:
    """Add `leases.holder`, the ledger functions, the PEP group role and its grants."""
    # The login that acquired the lease. Existing rows were all taken by the owner.
    op.add_column(
        "leases",
        sa.Column("holder", sa.String(), nullable=False, server_default=sa.text("session_user")),
    )
    # The head row exists from the start, so a PEP never needs INSERT on it.
    op.execute(
        "INSERT INTO audit_chain_head (id, last_seq, last_hash) VALUES (1, 0, NULL) "
        "ON CONFLICT (id) DO NOTHING"
    )

    op.execute(
        f"""
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{_GROUP}') THEN
                CREATE ROLE {_GROUP} NOLOGIN;
            END IF;
        END
        $$
        """,  # noqa: S608 — module constants only
    )

    for ddl in (_ACQUIRE, _RETIRE, _RELEASE, _COMMIT_BATCH):
        op.execute(ddl)
    # Functions are executable by PUBLIC by default. None of these may be.
    for signature in (_ACQUIRE_SIGNATURE, _RELEASE_SIGNATURE, _COMMIT_SIGNATURE, _RETIRE_SIGNATURE):
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
    for signature in (_ACQUIRE_SIGNATURE, _RELEASE_SIGNATURE, _COMMIT_SIGNATURE):
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {_GROUP}")

    # The audit chain (spec 08): append, never rewrite. `append()` reads `decision_id` to skip
    # a retried record and locks and advances the head.
    op.execute(f"GRANT SELECT (decision_id), INSERT ON audit_records TO {_GROUP}")
    op.execute(f"GRANT SELECT, UPDATE (last_seq, last_hash) ON audit_chain_head TO {_GROUP}")

    # Escalations: open a pending one; read back what `create()`'s duplicate path needs.
    op.execute(f"GRANT INSERT ({_ESCALATION_COLUMNS}) ON escalations TO {_GROUP}")
    op.execute(f"GRANT SELECT ({_ESCALATION_COLUMNS}) ON escalations TO {_GROUP}")
    op.execute("ALTER TABLE escalations ENABLE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY pep_opens_pending ON escalations FOR INSERT TO {_GROUP}
        WITH CHECK (
            state = 'pending' AND resolved_by IS NULL AND resolved_at IS NULL
            AND resolution_reason IS NULL AND "grant" IS NULL
        )
        """
    )
    op.execute(f"CREATE POLICY pep_reads ON escalations FOR SELECT TO {_GROUP} USING (true)")


def downgrade() -> None:
    """Remove the policies, grants, functions, group role and `leases.holder`."""
    op.execute("DROP POLICY IF EXISTS pep_reads ON escalations")
    op.execute("DROP POLICY IF EXISTS pep_opens_pending ON escalations")
    op.execute("ALTER TABLE escalations DISABLE ROW LEVEL SECURITY")
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{_GROUP}') THEN
                REVOKE ALL ON escalations, audit_records, audit_chain_head FROM {_GROUP};
            END IF;
        END
        $$
        """,  # noqa: S608 — module constants only
    )
    for signature in (_COMMIT_SIGNATURE, _RELEASE_SIGNATURE, _RETIRE_SIGNATURE, _ACQUIRE_SIGNATURE):
        op.execute(f"DROP FUNCTION IF EXISTS {signature}")
    op.execute(f"DROP ROLE IF EXISTS {_GROUP}")
    op.drop_column("leases", "holder")
