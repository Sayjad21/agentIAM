"""A PEP login's lease runs on the ledger's clock — spec 04 §9.4, ADR-093, GAP-C.

`ledger_acquire` stamped `expires_at = p_now + ttl` from the caller's clock, and the reaper
compared it with another clock. A PEP whose clock lagged by more than `2S` therefore held a
lease the reaper could reclaim, and re-issue, while the PEP was still spending it. This
revision stamps `granted_at` and `expires_at` on the ledger's own clock for a PEP login, and
drops the refusal of a caller clock more than `S` ahead, which existed only to stop a
far-ahead clock from extending a lease and now has nothing to stop. The PEP counts the lease
from the moment it asked, on its own clock (`LeaseGrant.on_local_clock`).

The schema owner keeps the caller's clock: tests place leases in time with it, and the owner
writes `leases` directly anyway (spec 04 §18.2).

The signature and the OUT parameters are `0013`'s, so the function is replaced in place and
keeps its grants.

Revision ID: 0016
Revises: 0015
"""

from __future__ import annotations

import importlib

from alembic import op

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | None = None
depends_on: str | None = None

_PREVIOUS = importlib.import_module(
    "agentiam_controlplane.db.migrations.versions.0013_expired_mandate"
)

_OLD_CLOCK_CHECK = """    IF p_now IS NULL OR p_now > clock_timestamp() + interval '5 seconds' THEN
        RAISE EXCEPTION 'caller clock % is more than 5 seconds ahead of the ledger', p_now
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
"""
_NEW_CLOCK_CHECK = """    IF p_now IS NULL THEN
        RAISE EXCEPTION 'a caller clock is required' USING ERRCODE = 'invalid_parameter_value';
    END IF;
    -- Spec 04 §9.4: a PEP login's lease is stamped on the ledger's clock, so no caller clock,
    -- ahead or behind, moves when the reaper may take it back. The owner keeps its own.
    IF {trusted} THEN
        v_stamp := p_now;
    ELSE
        v_stamp := clock_timestamp();
    END IF;
"""
_OLD_DECLARE = """    v_grant numeric;
BEGIN"""
_NEW_DECLARE = """    v_grant numeric;
    v_stamp timestamptz;
BEGIN"""
_OLD_INSERT = "        (gen_random_uuid(), v_budget.id, p_pep_id, v_grant, 0, p_now, p_now + p_ttl,"
_NEW_INSERT = (
    "        (gen_random_uuid(), v_budget.id, p_pep_id, v_grant, 0, v_stamp, v_stamp + p_ttl,"
)


def _acquire() -> str:
    source: str = _PREVIOUS._ACQUIRE
    for old, new in (
        (_OLD_CLOCK_CHECK, _NEW_CLOCK_CHECK.format(trusted=_PREVIOUS._TRUSTED)),
        (_OLD_DECLARE, _NEW_DECLARE),
        (_OLD_INSERT, _NEW_INSERT),
    ):
        if source.count(old) != 1:
            raise RuntimeError(f"0013's ledger_acquire no longer contains: {old.strip()[:60]}")
        source = source.replace(old, new, 1)
    return source


def upgrade() -> None:
    """Stamp a PEP login's lease on the ledger's clock."""
    op.execute(_acquire())


def downgrade() -> None:
    """Restore `0013`'s `ledger_acquire`, which stamps the caller's clock."""
    op.execute(_PREVIOUS._ACQUIRE)
