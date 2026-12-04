"""An expired mandate is not leased — spec 04 §18.5, ADR-090.

BC-04 found that `ledger_acquire` took any mandate id and never looked at the mandate's
expiry, so a hijacked PEP's login could lease from every pool on the ledger, the expired ones
included (spec 11 §4.1). Nothing honest leases from an expired mandate: every token issued
under it has expired with it. This revision refuses it, for every caller, on the ledger's
clock, and answers `expired`. `LEDGER_COMMIT` and `RELEASE` are unchanged, so what was leased
before expiry can still be settled and returned.

The signature and the OUT parameters are `0012`'s, so the function is replaced in place and
keeps its grants.

Revision ID: 0013
Revises: 0012
"""

from __future__ import annotations

import importlib

from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | None = None
depends_on: str | None = None

#: Frozen here rather than imported, as in `0011` and `0012`.
_SKEW = "5 seconds"
_MAX_TTL = "1 hour"
_TRUSTED = (
    "(session_user = current_user"
    " OR (SELECT r.rolsuper FROM pg_catalog.pg_roles r WHERE r.rolname = session_user))"
)

_ACQUIRE = f"""
CREATE OR REPLACE FUNCTION public.ledger_acquire(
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
-- ACQUIRE, spec 04 §4.1, §18.3 and §18.5. o_status is 'granted', 'unavailable' (the pool has
-- nothing left), 'capped' (the pool has budget, this login has drawn its share), 'expired'
-- (the mandate is past its expiry) or 'unknown' (no budget row for this mandate and
-- dimension). o_cap and o_drawn are NULL for a trusted caller.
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

    -- Spec 04 §18.5: nothing honest leases from an expired mandate, since every token under it
    -- has expired too. Refused for every caller, on the ledger's clock. What is already leased
    -- can still be settled: LEDGER_COMMIT does not look here.
    IF EXISTS (SELECT 1 FROM public.mandates m
                WHERE m.mandate_id = p_mandate_id
                  AND m.expires_at <= clock_timestamp()) THEN
        o_status := 'expired';
        RETURN;
    END IF;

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


def upgrade() -> None:
    """Refuse `ACQUIRE` on a mandate past its expiry."""
    op.execute(_ACQUIRE)


def downgrade() -> None:
    """Restore `0012`'s `ledger_acquire`, which does not look at the mandate."""
    previous = importlib.import_module(
        "agentiam_controlplane.db.migrations.versions.0012_login_share_cap"
    )
    op.execute(previous._ACQUIRE.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1))
