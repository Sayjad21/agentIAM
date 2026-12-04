"""The authority chain: who narrowed what, hop by hop — spec 03 §3.4 (BC-02).

`datalog.effective_authority` folds a whole chain into one bound (spec 03 §3.3). That answers
*what may this agent do*. It does not answer the question an operator asks next: *who decided
that?* An agent spawned asking for ৳9,000 under a ৳5,000 parent holds ৳5,000 — the biscuit
chain enforces the minimum — and the console listed it at ৳9,000 (`STATUS.md` gap 42) because
nothing kept the per-hop view.

`authority_chain` keeps it. One `AuthorityHop` per block, root first: what that block
declared, what the chain held after it, which scopes it took away, and for every budget
dimension the hop whose ceiling is the binding one. `find_widenings` uses the same chain to
explain a refusal at spawn by naming the ancestor that set the limit, rather than reporting
two Datalog atoms.

Display only, like everything read back from block source: `agent_id` and `role` are the
delegating parent's labels (spec 01 §6.1). Authorization is the biscuit chain's, unchanged.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Literal

from agentiam_core.attenuation import effective_bound, grant_caveats
from agentiam_core.datalog import parse_token

if TYPE_CHECKING:
    from agentiam_core.models import BudgetDimension, Caveat
    from agentiam_core.tokens import VerifiedToken

__all__ = ["AuthorityHop", "Widening", "authority_chain", "find_widenings"]


@dataclass(frozen=True, slots=True)
class AuthorityHop:
    """One block of a chain, and the authority the chain holds once it is applied."""

    #: The block index: 0 is the authority block (the grant), 1 the first attenuation.
    index: int
    #: The block's `agent` fact. `None` for the grant, and for a block that names no agent.
    agent_id: str | None
    role: str | None
    #: What this block alone declared. For the grant, the grant itself. `None` scopes: the
    #: block declared no scope set.
    declared_scopes: frozenset[str] | None
    declared_ceilings: Mapping[BudgetDimension, Decimal]
    #: The chain's effective authority after this block (spec 03 §3.3, hops 0…index).
    #: `None` scopes: unconstrained.
    scopes: frozenset[str] | None
    ceilings: Mapping[BudgetDimension, Decimal]
    #: Scopes the chain held before this block and not after it.
    removed: frozenset[str]
    #: Per dimension, the index of the earliest hop whose declared ceiling is the binding one.
    set_by: Mapping[BudgetDimension, int]
    #: `False` when this block holds a statement this build could not read. The effective
    #: values are then an upper bound, and a renderer must say so (spec 03 §3.3).
    complete: bool

    @property
    def label(self) -> str:
        """How to name this hop on screen: `grant`, the block's agent, or its slot."""
        if self.index == 0:
            return "grant"
        return self.agent_id or f"agt-depth-{self.index}"

    def asked_more(self, dimension: BudgetDimension) -> bool:
        """True if this block declared a higher ceiling than the chain let it have."""
        declared = self.declared_ceilings.get(dimension)
        held = self.ceilings.get(dimension)
        return declared is not None and held is not None and declared > held


@dataclass(frozen=True, slots=True)
class Widening:
    """One way a proposed child would hold more than its parent, and which hop set the limit."""

    kind: Literal["scope", "ceiling"]
    #: The scope, or the budget dimension's value.
    subject: str
    #: For a ceiling: what was asked for, and the limit it is above. `None` for a scope.
    requested: Decimal | None
    limit: Decimal | None
    #: The ancestor responsible: the hop that set the ceiling or removed the scope, or the
    #: grant for a scope the task never held.
    set_by: AuthorityHop


def authority_chain(token: VerifiedToken) -> tuple[AuthorityHop, ...]:
    """Fold `token`'s chain one block at a time — spec 03 §3.4.

    The last hop's `scopes` and `ceilings` equal `datalog.effective_authority(token).bound`'s
    (`tests/unit/test_authority_chain.py` checks it), so a console may render either.
    """
    blocks = parse_token(token)
    running: list[Caveat] = grant_caveats(token)
    bound = effective_bound(running)
    set_by = dict.fromkeys(bound.budget, 0)
    hops = [
        AuthorityHop(
            index=0,
            agent_id=None,
            role=None,
            declared_scopes=bound.scopes,
            declared_ceilings=dict(bound.budget),
            scopes=bound.scopes,
            ceilings=dict(bound.budget),
            removed=frozenset(),
            set_by=dict(set_by),
            complete=blocks[0].complete,
        )
    ]
    for block in blocks[1:]:
        before = bound
        own = effective_bound(block.caveats)
        running.extend(block.caveats)
        bound = effective_bound(running)
        for dimension, value in own.budget.items():
            previous = before.budget.get(dimension)
            # Strictly lower: an equal value restates the limit, and the hop that set it
            # first keeps the credit.
            if previous is None or value < previous:
                set_by[dimension] = block.index
        removed = (
            before.scopes - bound.scopes
            if before.scopes is not None and bound.scopes is not None
            else frozenset()
        )
        hops.append(
            AuthorityHop(
                index=block.index,
                agent_id=block.identity.agent_id,
                role=block.identity.role,
                declared_scopes=own.scopes,
                declared_ceilings=dict(own.budget),
                scopes=bound.scopes,
                ceilings=dict(bound.budget),
                removed=removed,
                set_by=dict(set_by),
                complete=block.complete,
            )
        )
    return tuple(hops)


def find_widenings(
    chain: tuple[AuthorityHop, ...],
    *,
    scopes: frozenset[str] | None,
    ceilings: Mapping[BudgetDimension, Decimal],
) -> tuple[Widening, ...]:
    """Every way a child declaring `scopes` and `ceilings` would exceed `chain`'s last hop.

    All of them, not the first (spec 03 §7 open question 2): an operator fixing a refused
    spawn should see the whole list at once. Empty means the child narrows the chain.

    A scope the chain never constrained, or a dimension it never bounded, cannot be widened;
    `attenuate`'s own check is the authority on that, and this only explains its refusals.
    """
    last = chain[-1]
    found: list[Widening] = []
    if scopes is not None and last.scopes is not None:
        for scope in sorted(scopes - last.scopes):
            remover = next((hop for hop in chain if scope in hop.removed), chain[0])
            found.append(
                Widening(kind="scope", subject=scope, requested=None, limit=None, set_by=remover)
            )
    for dimension, requested in ceilings.items():
        limit = last.ceilings.get(dimension)
        if limit is not None and requested > limit:
            found.append(
                Widening(
                    kind="ceiling",
                    subject=dimension.value,
                    requested=requested,
                    limit=limit,
                    set_by=chain[last.set_by[dimension]],
                )
            )
    return tuple(found)
