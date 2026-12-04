"""Pinned arguments on escalations — spec 13 §6, ADR-092.

`escalations.pinned_args` holds the escalated request's sink arguments, label to value, which
the approval writes into the elevated token's authority block as `pinned_arg` facts. The PEP
opens the escalation, so its group gets `INSERT` and `SELECT` on the new column: 0011 granted a
column list, and a column the ORM names that is not on it is refused.

Revision ID: 0015
Revises: 0014
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | None = None
depends_on: str | None = None

#: The PEP group's privileges on the new column, written out rather than formatted.
_GRANT = "GRANT INSERT (pinned_args), SELECT (pinned_args) ON escalations TO agentiam_pep"
_REVOKE = "REVOKE INSERT (pinned_args), SELECT (pinned_args) ON escalations FROM agentiam_pep"


def upgrade() -> None:
    """Add the column and grant the PEP group what `create()` needs on it."""
    op.add_column("escalations", sa.Column("pinned_args", postgresql.JSONB(), nullable=True))
    op.execute(_GRANT)


def downgrade() -> None:
    """Back to `0014`."""
    op.execute(_REVOKE)
    op.drop_column("escalations", "pinned_args")
