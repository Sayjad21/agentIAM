"""A login's share of a pool is capped in the ledger — BC-03, spec 04 §18.3, ADR-087.

BC-01 (migration `0011`) confined a PEP's login to its own leases, but `ledger_acquire` still
granted `min(requested, available)`: a compromised login could keep acquiring until the pool was
empty, or lease, settle, release and lease again. This revision caps what one login **draws**:

* `budgets.max_fraction` and `budgets.share_window` — the owner's per-pool parameters (spec 04
  §12). A PEP cannot write `budgets`, so it cannot raise its own share.
* `leases.closed_at` — when a lease left `active`, on the ledger's clock. `ledger_retire`, which
  release, reap and revoke all pass through, stamps it.
* `ledger_acquire` grants `min(requested, available, max_fraction * total - draw)` to a login
  that is not the owner or a superuser, where `draw` is the login's active leases at `granted`
  plus its leases closed inside the window at `settled`. A login with no room is `capped`.

Leases closed before this revision have no `closed_at` and are never counted: after one
`share_window` that is the same as counting them.

Revision ID: 0012
Revises: 0011
"""

from __future__ import annotations

import importlib

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | None = None
depends_on: str | None = None

#: Frozen here rather than imported, as in `0011`: changing either is a new revision.
_SKEW = "5 seconds"
_MAX_TTL = "1 hour"
_GROUP = "agentiam_pep"
_TRUSTED = (
    "(session_user = current_user"
    " OR (SELECT r.rolsuper FROM pg_catalog.pg_roles r WHERE r.rolname = session_user))"
)

_ACQUIRE_SIGNATURE = "public.ledger_acquire(uuid, text, numeric, text, interval, timestamptz, text)"
_RETIRE_SIGNATURE = "public.ledger_retire(uuid, text)"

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
    OUT o_holder text,
    OUT o_cap numeric,
    OUT o_drawn numeric
)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $fn$
-- ACQUIRE, spec 04 §4.1 and §18.3. o_status is 'granted', 'unavailable' (the pool has nothing
-- left), 'capped' (the pool has budget, this login has drawn its share) or 'unknown' (no
-- budget row for this mandate and dimension). o_cap and o_drawn are NULL for a trusted caller.
DECLARE
    v_budget public.budgets%ROWTYPE;
    v_available numeric;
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

    -- G1: the budget row is locked for the whole decision, the share check included, so two
    -- acquires by one login cannot both see the same room.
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
    o_budget_id := v_budget.id;

    v_available := v_budget.total - v_budget.committed - v_budget.leased - v_budget.allocated;
    IF v_available <= 0 THEN
        o_status := 'unavailable';
        RETURN;
    END IF;
    v_grant := LEAST(p_requested, v_available);

    -- Spec 04 §18.3: what this login has drawn, on the ledger's clock. An active lease counts
    -- at `granted` — all of it can still be settled — and one closed inside the window at
    -- `settled`. Truncated, so a cap is never rounded up past `max_fraction * total`.
    IF NOT {_TRUSTED} THEN
        o_cap := trunc(v_budget.max_fraction * v_budget.total, 4);
        SELECT COALESCE(
                   SUM(CASE WHEN l.state = 'active' THEN l.granted ELSE l.settled END), 0)
          INTO o_drawn
          FROM public.leases l
         WHERE l.budget_id = v_budget.id
           AND l.holder = session_user
           AND (l.state = 'active'
                OR l.closed_at > clock_timestamp() - v_budget.share_window);
        IF o_drawn >= o_cap THEN
            o_status := 'capped';
            RETURN;
        END IF;
        v_grant := LEAST(v_grant, o_cap - o_drawn);
    END IF;

    IF v_grant IS NULL OR v_grant <= 0 THEN
        o_status := 'unavailable';
        RETURN;
    END IF;

    UPDATE public.budgets SET leased = leased + v_grant WHERE id = v_budget.id;
    INSERT INTO public.leases
        (id, budget_id, pep_id, granted, settled, granted_at, expires_at, state, holder)
    VALUES
        (gen_random_uuid(), v_budget.id, p_pep_id, v_grant, 0, p_now, p_now + p_ttl,
         'active', session_user)
    RETURNING id, granted, granted_at, expires_at, holder
         INTO o_lease_id, o_granted, o_granted_at, o_expires_at, o_holder;
    o_drawn := o_drawn + o_granted;
    o_status := 'granted';
END
$fn$
"""  # noqa: S608 — module constants only

_RETIRE = """
CREATE OR REPLACE FUNCTION public.ledger_retire(p_lease_id uuid, p_next_state text)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $fn$
-- The shared body of RELEASE, REAP and REVOKE, spec 04 §3: lock the lease, no-op unless
-- active, return `outstanding` to the pool in the same transaction as the transition, and
-- stamp when the lease closed on the ledger's clock (spec 04 §18.3).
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
    UPDATE public.leases
       SET state = p_next_state, closed_at = clock_timestamp()
     WHERE id = p_lease_id;
    RETURN true;
END
$fn$
"""


def _grant_acquire() -> None:
    op.execute(f"REVOKE ALL ON FUNCTION {_ACQUIRE_SIGNATURE} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {_ACQUIRE_SIGNATURE} TO {_GROUP}")


def upgrade() -> None:
    """Add the share parameters and `closed_at`, and cap `ledger_acquire` by them."""
    op.add_column(
        "budgets",
        sa.Column(
            "max_fraction",
            sa.Numeric(5, 4),
            nullable=False,
            server_default=sa.text("0.25"),
        ),
    )
    op.add_column(
        "budgets",
        sa.Column(
            "share_window",
            postgresql.INTERVAL(),
            nullable=False,
            server_default=sa.text("interval '1 hour'"),
        ),
    )
    op.create_check_constraint(
        "ck_budgets_max_fraction", "budgets", "max_fraction > 0 AND max_fraction <= 1"
    )
    op.create_check_constraint("ck_budgets_share_window", "budgets", "share_window > interval '0'")
    op.add_column("leases", sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index(
        "ix_leases_budget_holder_closed", "leases", ["budget_id", "holder", "closed_at"]
    )

    # The OUT parameters change, which `CREATE OR REPLACE` cannot do; the grants go with the
    # old function and are made again.
    op.execute(f"DROP FUNCTION {_ACQUIRE_SIGNATURE}")
    op.execute(_ACQUIRE)
    _grant_acquire()
    # Same signature: replaced in place, and its grants (none but the owner's) are kept.
    op.execute(_RETIRE)


def downgrade() -> None:
    """Restore `0011`'s functions, then drop the index, columns and constraints."""
    previous = importlib.import_module(
        "agentiam_controlplane.db.migrations.versions.0011_pep_db_boundary"
    )
    op.execute(f"DROP FUNCTION {_ACQUIRE_SIGNATURE}")
    op.execute(previous._ACQUIRE)
    _grant_acquire()
    op.execute(f"DROP FUNCTION {_RETIRE_SIGNATURE}")
    op.execute(previous._RETIRE)
    op.execute(f"REVOKE ALL ON FUNCTION {_RETIRE_SIGNATURE} FROM PUBLIC")

    op.drop_index("ix_leases_budget_holder_closed", table_name="leases")
    op.drop_column("leases", "closed_at")
    op.drop_constraint("ck_budgets_share_window", "budgets", type_="check")
    op.drop_constraint("ck_budgets_max_fraction", "budgets", type_="check")
    op.drop_column("budgets", "share_window")
    op.drop_column("budgets", "max_fraction")
