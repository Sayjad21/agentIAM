"""Exposure: the worst case if a node is hijacked — spec 11, BC-04, ADR-088.

A graph over what the system already holds — agents and their effective scopes, the route
table, the `spend_bdt` budget rows, the PEP logins and what each has drawn — and, for every
agent and every login, the most money a hijacker could move, as an **upper bound** that names
the rule setting it and the assumptions it rests on. Spec 11 proves each rule.

Pure: no I/O and no clock. The control plane reads Postgres and the route table and passes the
facts in, so the same function serves the console, the hijack demo and the tests.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from typing import Any, Final, Literal

__all__ = [
    "SPEND_ARGUMENT",
    "Agent",
    "Bound",
    "Draw",
    "Edge",
    "Exposure",
    "ExposureGraph",
    "Login",
    "Node",
    "Pool",
    "ToolRoute",
    "build_graph",
    "routes_from_table",
]

#: The one argument label the PEP turns into a `spend_bdt` request (spec 10 §4.3). A route that
#: does not extract it moves no money, which is what spec 11's rule A1 rests on.
SPEND_ARGUMENT: Final = "payment.amount"

_PLACES: Final = Decimal("0.0001")
_ZERO: Final = Decimal(0)

ASSUME_SETTLE: Final = (
    "Honest PEPs settle what they allow before releasing a lease (ADR-049); a crash mid-lease "
    "leaves its unsettled amount uncounted (spec 04 §11)."
)
ASSUME_LOGINS: Final = (
    "Every PEP connects as its own database login (BC-01); the logins are those provisioned now."
)
ASSUME_SCOPES: Final = (
    "Scopes as the PEP recorded them, an upper bound on the token: an unread caveat only "
    "narrows it."
)
ASSUME_ROUTES: Final = "The route table is the one the PEPs load."
ASSUME_NO_ROUTES: Final = (
    "No route table was given, so every scope is treated as spending: an over-statement."
)
ASSUME_REVOCATION: Final = "A revocation reaches every PEP within its pull interval (spec 07 §6)."
ASSUME_NO_POOL: Final = "The task's pool was not found, so the pool bound is unknown."
OUTSIDE_BOOKS: Final = (
    "Not bounded: direct calls to the spending tools whose credentials this PEP holds "
    "(spec 11 §4.3)."
)

Rule = Literal["A1", "A2", "A3", "A4", "pool", "rate", "share", "uncapped"]
NodeKind = Literal["agent", "tool", "pool", "pep"]
EdgeKind = Literal["delegates", "calls", "draws", "acquires", "proxies"]


@dataclass(frozen=True, slots=True)
class ToolRoute:
    """One scope routed to one tool, and whether calling it can move money."""

    scope: str
    tool: str
    spends: bool


def routes_from_table(table: Mapping[str, Any]) -> tuple[ToolRoute, ...]:
    """The route table a PEP loads (spec 10 §3), reduced to scope → tool → spends.

    A REST rule and its MCP twin share a scope and a tool, and become one route. Sorted, so
    the same table always gives the same graph.
    """
    spends: dict[tuple[str, str], bool] = {}
    for rule in table.get("routes", ()):
        key = (str(rule["scope"]), str(rule["tool"]))
        args = rule.get("args") or {}
        spends[key] = spends.get(key, False) or SPEND_ARGUMENT in args
    return tuple(ToolRoute(scope, tool, spend) for (scope, tool), spend in sorted(spends.items()))


@dataclass(frozen=True, slots=True)
class Pool:
    """A `spend_bdt` budget row: a mandate's pool, or a per-agent row split from one."""

    budget_id: str
    mandate_id: str
    total: Decimal
    committed: Decimal
    allocated: Decimal = _ZERO
    max_fraction: Decimal = Decimal("0.25")
    share_window: timedelta = timedelta(hours=1)
    #: Set for a per-agent row (proportional split); `None` for a mandate's pool.
    agent_id: str | None = None
    #: An owner or superuser drew from this row inside the window: the share bounds nothing.
    uncapped_drawer: bool = False
    #: Its mandate has expired: `ledger_acquire` refuses it (migration `0013`), so a login can
    #: only settle what it already holds there.
    expired: bool = False

    @property
    def unspent(self) -> Decimal:
        """What this row can still pay out. `allocated` is counted on the rows it moved to."""
        return max(_ZERO, self.total - self.committed - self.allocated)

    @property
    def cap(self) -> Decimal:
        """One login's share per window, truncated as `ledger_acquire` truncates it."""
        return (self.max_fraction * self.total).quantize(_PLACES, rounding=ROUND_DOWN)


@dataclass(frozen=True, slots=True)
class Draw:
    """One login's draw on one row, as `ledger_acquire` counts it (spec 04 §18.3)."""

    holder: str
    budget_id: str
    #: Outstanding on its active leases.
    holding: Decimal
    #: Active leases at `granted`, plus leases closed inside the window at `settled`.
    drawn: Decimal


@dataclass(frozen=True, slots=True)
class Login:
    """A database login a PEP connects as."""

    name: str
    #: The schema owner or a superuser: not capped, because it can write `budgets` anyway.
    exempt: bool = False
    #: The PEP ids its leases carry, for an operator who knows PEPs by name.
    pep_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Agent:
    """One token chain of the task, as its newest decision record describes it."""

    agent_id: str
    parent_id: str | None
    depth: int
    #: Effective scopes; `None` when unconstrained (a root token with no `ScopeSubset`).
    scopes: frozenset[str] | None
    #: The `spend_bdt` ceiling — per call (spec 02 §4.2), so it is not a bound on a total.
    ceiling: Decimal | None
    not_after: datetime | None
    revoked: bool = False
    role: str = ""


@dataclass(frozen=True, slots=True)
class Bound:
    """One rule's bound on a node, and why it holds. `value` is `None` when unbounded."""

    rule: Rule
    value: Decimal | None
    reason: str


@dataclass(frozen=True, slots=True)
class Exposure:
    """The most a hijacker of one node could move, and what sets it."""

    node_id: str
    #: `None` when no rule bounds it.
    worst_case: Decimal | None
    binding: Rule
    bounds: tuple[Bound, ...]
    assumptions: tuple[str, ...]
    #: A PEP login: what each further window it stays undetected adds, in the books.
    per_window: Decimal | None = None
    #: A PEP login: spending tools it can call directly, which no figure here bounds.
    outside_books: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Node:
    """A vertex of the graph."""

    id: str
    kind: NodeKind
    label: str


@dataclass(frozen=True, slots=True)
class Edge:
    """A directed edge. `unbounded` marks a way to move money that no figure covers."""

    source: str
    target: str
    kind: EdgeKind
    label: str = ""
    unbounded: bool = False


@dataclass(frozen=True, slots=True)
class ExposureGraph:
    """Nodes, edges, and an exposure for every agent and every PEP login."""

    nodes: tuple[Node, ...]
    edges: tuple[Edge, ...]
    exposures: Mapping[str, Exposure] = field(default_factory=dict)

    def reach(self, node_id: str) -> tuple[int, ...]:
        """The attack path from `node_id`, as indices into `edges` (spec 11 §1).

        An agent reaches the tools its scopes route to, and through each spending tool the
        pool it draws from. A PEP login reaches every row it may acquire from and every tool it
        proxies; a direct call to a tool does not pass through the ledger, so the path stops at
        the tool. Delegation is not reach: a child holds its own token.
        """
        own = [i for i, edge in enumerate(self.edges) if edge.source == node_id]
        own = [i for i in own if self.edges[i].kind != "delegates"]
        node = next((n for n in self.nodes if n.id == node_id), None)
        if node is None or node.kind != "agent":
            return tuple(own)
        tools = {self.edges[i].target for i in own}
        onward = [
            i for i, edge in enumerate(self.edges) if edge.kind == "draws" and edge.source in tools
        ]
        return tuple(own + onward)


def _tool_id(tool: str) -> str:
    return f"tool:{tool}"


def _pool_id(pool: Pool) -> str:
    return f"pool:{pool.budget_id}"


def _pep_id(login: Login) -> str:
    return f"pep:{login.name}"


def _windows(horizon: timedelta, window: timedelta) -> int:
    """⌈horizon / window⌉, in whole microseconds so no float rounds a boundary."""
    span, unit = horizon // timedelta(microseconds=1), window // timedelta(microseconds=1)
    return -(-span // unit)


def _money(value: Decimal) -> str:
    return f"{value:,.0f}"


def build_graph(
    *,
    agents: Sequence[Agent],
    routes: Sequence[ToolRoute] | None,
    task_pool: Pool | None,
    pools: Sequence[Pool],
    logins: Sequence[Login],
    draws: Sequence[Draw],
    now: datetime,
) -> ExposureGraph:
    """Build the graph and every node's worst case (spec 11 §3, §4.1).

    Args:
        agents: The task's agents.
        routes: The route table, or `None` when it is not available — then every scope an
            agent holds is treated as spending, which over-states and never under-states.
        task_pool: The task's mandate pool, which its agents' spending draws from.
        pools: Every `spend_bdt` row, all mandates: a PEP login may draw from any of them.
        logins: The PEP logins, plus any uncapped login that has drawn in a window.
        draws: Each login's draw on each row.
        now: The instant the figures are for.
    """
    assumptions = [ASSUME_SCOPES, ASSUME_ROUTES if routes is not None else ASSUME_NO_ROUTES]
    if routes is None:
        scopes = sorted({s for a in agents if a.scopes is not None for s in a.scopes})
        routes = tuple(ToolRoute(scope, scope, spends=True) for scope in scopes)

    nodes: list[Node] = []
    edges: list[Edge] = []
    exposures: dict[str, Exposure] = {}

    for a in agents:
        nodes.append(Node(a.agent_id, "agent", a.agent_id + (f" ({a.role})" if a.role else "")))
    tools = sorted({r.tool for r in routes})
    spending_tools = sorted({r.tool for r in routes if r.spends})
    nodes += [Node(_tool_id(tool), "tool", tool) for tool in tools]
    all_pools = list(pools)
    if task_pool is not None and all(p.budget_id != task_pool.budget_id for p in all_pools):
        all_pools.append(task_pool)
    nodes += [
        Node(
            _pool_id(p),
            "pool",
            f"pool {p.mandate_id[:8]}" + (f" / {p.agent_id}" if p.agent_id else ""),
        )
        for p in all_pools
    ]
    nodes += [Node(_pep_id(login), "pep", login.name) for login in logins]

    known = {a.agent_id for a in agents}
    for a in agents:
        if a.parent_id is not None and a.parent_id in known:
            edges.append(Edge(a.parent_id, a.agent_id, "delegates"))
        for route in routes:
            if a.scopes is None or route.scope in a.scopes:
                edges.append(Edge(a.agent_id, _tool_id(route.tool), "calls", route.scope))
    if task_pool is not None:
        for tool in spending_tools:
            edges.append(Edge(_tool_id(tool), _pool_id(task_pool), "draws", "spend_bdt"))
    for login in logins:
        for p in all_pools:
            if p.expired:
                label = "mandate expired: settles only"
            else:
                label = "unlimited" if login.exempt else f"≤ {_money(p.cap)} per window"
            edges.append(Edge(_pep_id(login), _pool_id(p), "acquires", label))
        for tool in tools:
            spends = tool in spending_tools
            edges.append(
                Edge(
                    _pep_id(login),
                    _tool_id(tool),
                    "proxies",
                    "direct call, outside the books" if spends else "",
                    unbounded=spends,
                )
            )

    capped_logins = sum(1 for login in logins if not login.exempt)
    for a in agents:
        exposures[a.agent_id] = _agent_exposure(
            a, routes, task_pool, capped_logins, now, tuple(assumptions)
        )
    by_login: dict[str, dict[str, Draw]] = {}
    for draw in draws:
        by_login.setdefault(draw.holder, {})[draw.budget_id] = draw
    for login in logins:
        exposures[_pep_id(login)] = _login_exposure(
            login, all_pools, by_login.get(login.name, {}), spending_tools
        )
    return ExposureGraph(nodes=tuple(nodes), edges=tuple(edges), exposures=exposures)


def _agent_exposure(
    a: Agent,
    routes: Sequence[ToolRoute],
    pool: Pool | None,
    capped_logins: int,
    now: datetime,
    assumptions: tuple[str, ...],
) -> Exposure:
    """Spec 11 §3, rules A1 to A5, in that order: the first that gives zero wins."""

    def zero(rule: Rule, reason: str) -> Exposure:
        return Exposure(a.agent_id, _ZERO, rule, (Bound(rule, _ZERO, reason),), assumptions)

    spends = sorted(
        {r.tool for r in routes if r.spends and (a.scopes is None or r.scope in a.scopes)}
    )
    if not spends:
        return zero(
            "A1",
            "No scope it holds routes to a tool that moves money, and nothing it can mint "
            "holds more scopes than it does.",
        )
    if a.ceiling is not None and a.ceiling <= 0:
        return zero("A2", "Its spend ceiling is zero: every payment is refused by the caveat.")
    if a.revoked:
        reason = "A block in its chain is revoked: every PEP refuses it."
        return Exposure(
            a.agent_id,
            _ZERO,
            "A3",
            (Bound("A3", _ZERO, reason),),
            (*assumptions, ASSUME_REVOCATION),
        )
    if a.not_after is not None and a.not_after <= now:
        return zero("A4", "Its token has expired: verification refuses it.")

    if pool is None:
        return Exposure(
            a.agent_id,
            None,
            "pool",
            (Bound("pool", None, "The task's pool was not found."),),
            (*assumptions, ASSUME_NO_POOL),
        )
    tools = ", ".join(spends)
    pool_bound = Bound(
        "pool",
        pool.unspent,
        f"Every payment through {tools} is reserved from the pool, which has "
        f"{_money(pool.unspent)} left (spec 04 §6). The per-call ceiling caps each call, "
        "not the total.",
    )
    if a.not_after is None:
        rate = Bound("rate", None, "Its token has no expiry, so no rate bound applies.")
    elif pool.uncapped_drawer:
        rate = Bound("rate", None, "An uncapped login has drawn from this pool in the window.")
    elif capped_logins == 0:
        rate = Bound("rate", None, "No PEP logins are provisioned, so no share applies.")
    else:
        windows = _windows(a.not_after - now, pool.share_window)
        value = capped_logins * pool.cap * windows
        rate = Bound(
            "rate",
            value,
            f"Until its token expires ({windows} window(s)), each of {capped_logins} PEP "
            f"logins lets through at most its share, {_money(pool.cap)} per window "
            "(spec 11 §3).",
        )
    worst = pool.unspent if rate.value is None else min(pool.unspent, rate.value)
    binding: Rule = "rate" if rate.value is not None and rate.value < pool.unspent else "pool"
    return Exposure(
        a.agent_id,
        worst,
        binding,
        (pool_bound, rate),
        (*assumptions, ASSUME_SETTLE, ASSUME_LOGINS),
    )


def _login_exposure(
    login: Login,
    pools: Sequence[Pool],
    draws: Mapping[str, Draw],
    spending_tools: Sequence[str],
) -> Exposure:
    """Spec 11 §4.1: in the books, now and per window; §4.3: outside them, not bounded."""
    node_id = f"pep:{login.name}"
    outside = tuple(spending_tools)
    unspent = sum((p.unspent for p in pools), _ZERO)
    if login.exempt:
        bound = Bound(
            "uncapped",
            unspent,
            "The schema owner or a superuser: no share applies, and it can write the books "
            "directly. Only what the pools hold bounds it.",
        )
        return Exposure(node_id, unspent, "uncapped", (bound,), (OUTSIDE_BOOKS,), None, outside)

    now_total = _ZERO
    per_window = _ZERO
    share_binds = False
    for p in pools:
        draw = draws.get(p.budget_id)
        holding = draw.holding if draw else _ZERO
        drawn = draw.drawn if draw else _ZERO
        room = _ZERO if p.expired else max(_ZERO, p.cap - drawn)
        takeable = holding + room
        now_total += min(p.unspent, takeable)
        per_window += _ZERO if p.expired else min(p.unspent, p.cap)
        share_binds = share_binds or takeable < p.unspent
    rule: Rule = "share" if share_binds else "pool"
    bounds = (
        Bound(
            "share",
            now_total,
            f"Across all {len(pools)} pool(s), what it holds plus what is left of its share "
            "of each: ledger_acquire takes any mandate id that has not expired, so it is not "
            "limited to the pools it serves (spec 11 §4.1).",
        ),
        Bound("pool", unspent, "What every pool together still has."),
    )
    return Exposure(
        node_id,
        now_total,
        rule,
        bounds,
        (OUTSIDE_BOOKS,),
        per_window,
        outside,
    )
