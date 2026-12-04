"""The exposure graph's facts, read from Postgres — spec 11, BC-04, ADR-088.

`agentiam_core.exposure` does the reasoning; this module only gathers what it reasons over:

- the task's agents, from the identity tree (T-045) and each chain's newest folded authority;
- the task's pool, through `mandates.task_id`;
- every `spend_bdt` row, because a PEP login may call `ledger_acquire` on any of them;
- the PEP logins (members of `agentiam_pep`), and each login's draw on each row, counted
  exactly as `ledger_acquire` counts it, on the ledger's clock.

Four queries; no graph database.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import desc, select, text

from agentiam_controlplane.db.models import AuditRecordRow
from agentiam_controlplane.db.roles import PEP_GROUP_ROLE
from agentiam_controlplane.db.tree import build_tree, decimal_field
from agentiam_core.exposure import (
    Agent,
    Draw,
    Exposure,
    ExposureGraph,
    Login,
    Pool,
    ToolRoute,
    build_graph,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from agentiam_controlplane.db.tree import TreeNode

__all__ = ["login_exposure", "task_exposure"]

#: Every `spend_bdt` row, its draw by each holder inside its window, and whether an uncapped
#: login (the owner or a superuser) is among them. The draw is `ledger_acquire`'s own sum
#: (migration `0012`): active leases at `granted`, closed ones in the window at `settled`.
_ROWS = text(
    """
    SELECT b.id, b.mandate_id, b.agent_id, b.total, b.committed, b.allocated,
           b.max_fraction, b.share_window,
           coalesce(m.expires_at <= clock_timestamp(), false) AS expired
      FROM budgets b
      LEFT JOIN mandates m ON m.mandate_id = b.mandate_id
     WHERE b.dimension = 'spend_bdt'
     ORDER BY b.mandate_id, b.agent_id NULLS FIRST
    """
)
_DRAWS = text(
    """
    SELECT l.budget_id, l.holder,
           array_agg(DISTINCT l.pep_id) AS pep_ids,
           coalesce(sum(l.granted - l.settled) FILTER (WHERE l.state = 'active'), 0) AS holding,
           coalesce(sum(CASE WHEN l.state = 'active' THEN l.granted ELSE l.settled END), 0)
             AS drawn,
           l.holder = current_user
             OR coalesce((SELECT r.rolsuper FROM pg_catalog.pg_roles r
                          WHERE r.rolname = l.holder), false) AS exempt
      FROM leases l
      JOIN budgets b ON b.id = l.budget_id
     WHERE b.dimension = 'spend_bdt'
       AND (l.state = 'active' OR l.closed_at > clock_timestamp() - b.share_window)
     GROUP BY l.budget_id, l.holder
    """
)
_LOGINS = text(
    """
    SELECT m.rolname AS name
      FROM pg_catalog.pg_auth_members a
      JOIN pg_catalog.pg_roles g ON g.oid = a.roleid
      JOIN pg_catalog.pg_roles m ON m.oid = a.member
     WHERE g.rolname = :group AND m.rolcanlogin
     ORDER BY m.rolname
    """
)
_EXEMPT = text(
    """
    SELECT :login = current_user
        OR coalesce((SELECT r.rolsuper FROM pg_catalog.pg_roles r WHERE r.rolname = :login), false)
    """
)
_TASK_POOL = text(
    """
    SELECT b.id
      FROM mandates m
      JOIN budgets b ON b.mandate_id = m.mandate_id
     WHERE m.task_id = :task_id
       AND b.dimension = 'spend_bdt'
       AND b.parent_budget_id IS NULL
     ORDER BY m.created_at DESC
     LIMIT 1
    """
)


async def task_exposure(
    session: AsyncSession,
    *,
    task_id: uuid.UUID,
    routes: Sequence[ToolRoute] | None,
    now: datetime,
) -> ExposureGraph:
    """The exposure graph for one task, as of `now` (spec 11).

    `routes` is the PEPs' route table, reduced by `routes_from_table`; `None` treats every
    scope as spending, which over-states and never under-states.
    """
    nodes = await build_tree(session, task_id=task_id, now=now)
    authorities = await _authorities(session, task_id)
    agents = _agents(nodes, authorities)
    facts = await _ledger_facts(session)
    task_pool_id = (await session.execute(_TASK_POOL, {"task_id": task_id})).scalar_one_or_none()
    task_pool = next((p for p in facts.pools if p.budget_id == str(task_pool_id)), None)
    return build_graph(
        agents=agents,
        routes=routes,
        task_pool=task_pool,
        pools=facts.pools,
        logins=facts.logins,
        draws=facts.draws,
        now=now,
    )


async def login_exposure(
    session: AsyncSession,
    *,
    login: str,
    routes: Sequence[ToolRoute] | None,
    now: datetime,
    budget_id: uuid.UUID | None = None,
) -> Exposure:
    """One login's exposure in the books (spec 11 §4.1): across every row, or on one.

    `make demo-hijack` prints this before it attacks, then measures the attack against it.
    A login outside the `agentiam_pep` group is still answered: as uncapped if it is the
    owner or a superuser, as a capped login otherwise.
    """
    facts = await _ledger_facts(session)
    pools = [p for p in facts.pools if budget_id is None or p.budget_id == str(budget_id)]
    logins = [entry for entry in facts.logins if entry.name == login]
    if not logins:
        exempt = await session.scalar(_EXEMPT, {"login": login})
        logins = [Login(login, exempt=bool(exempt))]
    graph = build_graph(
        agents=(),
        routes=routes,
        task_pool=None,
        pools=pools,
        logins=logins,
        draws=facts.draws,
        now=now,
    )
    return graph.exposures[f"pep:{login}"]


@dataclass(frozen=True, slots=True)
class _LedgerFacts:
    pools: list[Pool]
    draws: list[Draw]
    logins: list[Login]


async def _ledger_facts(session: AsyncSession) -> _LedgerFacts:
    """Every `spend_bdt` row, every login's draw on each, and the PEP logins."""
    pool_rows = (await session.execute(_ROWS)).all()
    draw_rows = (await session.execute(_DRAWS)).all()
    uncapped = {row.budget_id for row in draw_rows if row.exempt}
    pools = [
        Pool(
            budget_id=str(row.id),
            mandate_id=str(row.mandate_id),
            total=Decimal(row.total),
            committed=Decimal(row.committed),
            allocated=Decimal(row.allocated),
            max_fraction=Decimal(row.max_fraction),
            share_window=row.share_window,
            agent_id=row.agent_id,
            uncapped_drawer=row.id in uncapped,
            expired=bool(row.expired),
        )
        for row in pool_rows
    ]
    draws = [
        Draw(
            holder=row.holder,
            budget_id=str(row.budget_id),
            holding=Decimal(row.holding),
            drawn=Decimal(row.drawn),
        )
        for row in draw_rows
    ]
    pep_ids: dict[str, set[str]] = {}
    for row in draw_rows:
        pep_ids.setdefault(row.holder, set()).update(str(p) for p in row.pep_ids)
    members = (await session.execute(_LOGINS, {"group": PEP_GROUP_ROLE})).scalars().all()
    logins = [Login(name, pep_ids=tuple(sorted(pep_ids.get(name, ())))) for name in members]
    # An uncapped login that drew in a window is shown too: if a PEP still connects as the
    # owner, that is the most important node on the page.
    for holder in sorted({row.holder for row in draw_rows if row.exempt}):
        logins.append(Login(holder, exempt=True, pep_ids=tuple(sorted(pep_ids[holder]))))
    return _LedgerFacts(pools, draws, logins)


async def _authorities(
    session: AsyncSession, task_id: uuid.UUID
) -> dict[tuple[str, ...], Mapping[str, Any] | None]:
    """Each chain's newest folded authority; `None` for a chain none of whose records has one."""
    rows = (
        await session.execute(
            select(AuditRecordRow.record)
            .where(AuditRecordRow.record["task_id"].as_string() == str(task_id))
            .order_by(desc(AuditRecordRow.seq))
        )
    ).scalars()
    found: dict[tuple[str, ...], Mapping[str, Any] | None] = {}
    for record in rows:
        ids = record.get("token_chain_ids")
        if not isinstance(ids, list):
            continue
        chain = tuple(str(i) for i in ids)
        authority = record.get("authority")
        if found.get(chain) is None:
            found[chain] = authority if isinstance(authority, dict) else None
    return found


def _agents(
    nodes: Sequence[TreeNode], authorities: Mapping[tuple[str, ...], Mapping[str, Any] | None]
) -> list[Agent]:
    """The tree's nodes as the facts spec 11 §3 reasons over.

    A chain with no folded authority (recorded before the PEP folded one) is given
    unconstrained scopes and no ceiling or expiry: *not measured* must over-state, never read
    as "can do nothing".
    """
    by_chain = {tuple(n.block_ids): n.agent_id for n in nodes}
    agents = []
    for node in nodes:
        chain = tuple(node.block_ids)
        authority = authorities.get(chain)
        scopes: frozenset[str] | None = None
        ceiling: Decimal | None = None
        not_after: datetime | None = None
        if authority is not None:
            raw_scopes = authority.get("scopes")
            if isinstance(raw_scopes, list):
                scopes = frozenset(str(s) for s in raw_scopes)
            ceilings = authority.get("ceilings")
            if isinstance(ceilings, dict) and ceilings.get("spend_bdt") is not None:
                ceiling = decimal_field(ceilings["spend_bdt"])
            raw_expiry = authority.get("not_after")
            if isinstance(raw_expiry, str):
                not_after = datetime.fromisoformat(raw_expiry)
        agents.append(
            Agent(
                agent_id=node.agent_id,
                parent_id=by_chain.get(chain[:-1]) if len(chain) > 1 else None,
                depth=node.depth,
                scopes=scopes,
                ceiling=ceiling,
                not_after=not_after,
                revoked=node.revoked,
                role=node.role,
            )
        )
    return agents
