"""Who narrowed what — the authority chain, spec 03 §3.4 (BC-02, `STATUS.md` gap 42).

The fold in §3.3 says what a token can do. These check the per-hop view: what each block
declared, what the chain held after it, which ancestor binds each ceiling, and that a block
which asked for more than it got is reported as such — never displayed at the value it asked
for.

The chains are built the way the demo builds them: ৳500,000 for the task, narrowed to ৳75,000
for procurement, narrowed to ৳5,000 for the payer. The last hop is minted *without*
`ancestor_caveats`, so `attenuate` checks it against the grant alone and lets a ৳9,000 ask
through — the exact shape gap 42 found on `/run`.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from biscuit_auth import BlockBuilder

from agentiam_core.attenuation import attenuate
from agentiam_core.authority import AuthorityHop, Widening, authority_chain, find_widenings
from agentiam_core.datalog import effective_authority
from agentiam_core.models import (
    Budget,
    BudgetCeiling,
    BudgetDimension,
    Mandate,
    ScopeSubset,
)
from agentiam_core.tokens import RootKeySet, VerifiedToken, generate_keypair, mint_root, verify

_NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
_KEYS = generate_keypair()
_KEY_SET = RootKeySet((_KEYS.public_key,))
_SPEND = BudgetDimension.SPEND_BDT
_GRANT = frozenset({"invoice:read", "vendor:read", "payment:initiate"})


def _root() -> VerifiedToken:
    mandate = Mandate(
        mandate_id=uuid.uuid4(),
        task_id=uuid.uuid4(),
        principal_id="kc:farhana",
        intent_hash="a" * 64,
        scopes=_GRANT,
        budget=Budget(spend_bdt=Decimal("500000"), tool_calls=100),
        max_depth=4,
        not_before=_NOW,
        expires_at=_NOW + timedelta(hours=1),
    )
    return verify(mint_root(mandate, _KEYS.private_key), _KEY_SET, now=_NOW)


def _hop(
    parent: VerifiedToken,
    agent_id: str,
    *,
    scopes: frozenset[str] | None = None,
    ceiling: str | None = None,
) -> VerifiedToken:
    caveats: list[ScopeSubset | BudgetCeiling] = []
    if scopes is not None:
        caveats.append(ScopeSubset(scopes=scopes))
    if ceiling is not None:
        caveats.append(BudgetCeiling(dimension=_SPEND, value=Decimal(ceiling)))
    token = attenuate(parent, caveats, agent_id=agent_id, role="worker")
    return verify(token, _KEY_SET, now=_NOW)


def _payer_chain() -> VerifiedToken:
    """Task ৳500,000 → procurement ৳75,000 → agt-payer ৳5,000 → agt-greedy asks ৳9,000."""
    procurement = _hop(
        _root(),
        "procurement",
        scopes=frozenset({"vendor:read", "payment:initiate"}),
        ceiling="75000",
    )
    payer = _hop(procurement, "agt-payer", scopes=frozenset({"payment:initiate"}), ceiling="5000")
    return _hop(payer, "agt-greedy", ceiling="9000")


class TestTheChain:
    def test_a_root_token_is_one_hop_the_grant(self) -> None:
        (grant,) = authority_chain(_root())
        assert grant.index == 0
        assert grant.agent_id is None
        assert grant.label == "grant"
        assert grant.declared_scopes == grant.scopes == _GRANT
        assert grant.declared_ceilings[_SPEND] == grant.ceilings[_SPEND] == Decimal("500000")
        assert grant.set_by[_SPEND] == 0
        assert grant.removed == frozenset()
        assert grant.complete

    def test_each_hop_declares_its_own_and_holds_the_fold(self) -> None:
        grant, procurement, payer, greedy = authority_chain(_payer_chain())

        assert [hop.label for hop in (grant, procurement, payer, greedy)] == [
            "grant",
            "procurement",
            "agt-payer",
            "agt-greedy",
        ]
        assert [hop.ceilings[_SPEND] for hop in (grant, procurement, payer, greedy)] == [
            Decimal("500000"),
            Decimal("75000"),
            Decimal("5000"),
            Decimal("5000"),
        ]
        assert payer.declared_ceilings[_SPEND] == Decimal("5000")
        assert greedy.declared_ceilings[_SPEND] == Decimal("9000")

    def test_a_hop_that_asked_for_more_is_capped_by_the_ancestor_that_set_the_limit(self) -> None:
        """Gap 42: shown as "asked ৳9,000, granted ৳5,000, capped by agt-payer" — never ৳9,000."""
        *_, greedy = authority_chain(_payer_chain())
        assert greedy.asked_more(_SPEND)
        assert greedy.ceilings[_SPEND] == Decimal("5000")
        assert greedy.set_by[_SPEND] == 2

    def test_a_hop_that_narrowed_is_not_reported_as_asking_more(self) -> None:
        _, procurement, payer, _ = authority_chain(_payer_chain())
        assert not procurement.asked_more(_SPEND)
        assert not payer.asked_more(_SPEND)
        assert payer.set_by[_SPEND] == 2

    def test_a_dimension_the_hop_did_not_mention_is_not_asked_for(self) -> None:
        *_, greedy = authority_chain(_payer_chain())
        assert not greedy.asked_more(BudgetDimension.TOOL_CALLS)
        assert greedy.set_by[BudgetDimension.TOOL_CALLS] == 0

    def test_each_hop_records_the_scopes_it_took_away(self) -> None:
        grant, procurement, payer, greedy = authority_chain(_payer_chain())
        assert grant.removed == frozenset()
        assert procurement.removed == frozenset({"invoice:read"})
        assert payer.removed == frozenset({"vendor:read"})
        assert greedy.removed == frozenset()
        assert greedy.declared_scopes is None
        assert greedy.scopes == frozenset({"payment:initiate"})

    def test_the_earliest_hop_to_set_a_value_is_the_one_credited(self) -> None:
        first = _hop(_root(), "first", ceiling="1000")
        second = _hop(first, "second", ceiling="1000")
        *_, last = authority_chain(second)
        assert last.set_by[_SPEND] == 1
        assert not last.asked_more(_SPEND)

    def test_the_last_hop_is_the_whole_chain_s_effective_bound(self) -> None:
        """Spec 03 §3.4's one MUST: the per-hop fold ends where §3.3's fold does."""
        for token in (_root(), _payer_chain(), _hop(_root(), "x", ceiling="1")):
            bound = effective_authority(token).bound
            last = authority_chain(token)[-1]
            assert last.scopes == bound.scopes
            assert dict(last.ceilings) == bound.budget

    def test_a_block_that_names_no_agent_gets_its_slot(self) -> None:
        unnamed = verify(
            _root().biscuit.append(BlockBuilder('role("reader");\n')).to_base64(),
            _KEY_SET,
            now=_NOW,
        )
        _, hop = authority_chain(unnamed)
        assert hop.agent_id is None
        assert hop.label == "agt-depth-1"

    def test_a_statement_that_cannot_be_read_marks_its_hop_incomplete(self) -> None:
        payer = _hop(_root(), "agt-payer", ceiling="5000")
        with_unknown = payer.biscuit.append(
            BlockBuilder('agent("agt-leaf");\nrole("reader");\nfuture_check(1);\n')
        )
        hops = authority_chain(verify(with_unknown.to_base64(), _KEY_SET, now=_NOW))
        assert [hop.complete for hop in hops] == [True, True, False]
        assert hops[-1].ceilings[_SPEND] == Decimal("5000")


class TestFindWidenings:
    def _chain(self) -> tuple[AuthorityHop, ...]:
        procurement = _hop(
            _root(),
            "procurement",
            scopes=frozenset({"vendor:read", "payment:initiate"}),
            ceiling="75000",
        )
        return authority_chain(
            _hop(procurement, "agt-payer", scopes=frozenset({"payment:initiate"}), ceiling="5000")
        )

    def test_a_child_inside_the_bound_widens_nothing(self) -> None:
        assert (
            find_widenings(
                self._chain(),
                scopes=frozenset({"payment:initiate"}),
                ceilings={_SPEND: Decimal("5000")},
            )
            == ()
        )

    def test_a_ceiling_above_the_bound_names_the_ancestor_that_set_it(self) -> None:
        (widening,) = find_widenings(
            self._chain(),
            scopes=frozenset({"payment:initiate"}),
            ceilings={_SPEND: Decimal("9000")},
        )
        assert widening == Widening(
            kind="ceiling",
            subject=_SPEND.value,
            requested=Decimal("9000"),
            limit=Decimal("5000"),
            set_by=self._chain()[2],
        )
        assert widening.set_by.label == "agt-payer"

    def test_a_scope_an_ancestor_removed_names_that_ancestor(self) -> None:
        (widening,) = find_widenings(self._chain(), scopes=frozenset({"vendor:read"}), ceilings={})
        assert widening.kind == "scope"
        assert widening.subject == "vendor:read"
        assert widening.set_by.label == "agt-payer"
        assert widening.requested is None and widening.limit is None

    def test_a_scope_the_task_was_never_granted_names_the_grant(self) -> None:
        (widening,) = find_widenings(self._chain(), scopes=frozenset({"email:send"}), ceilings={})
        assert widening.set_by.index == 0

    def test_every_widening_is_reported_not_only_the_first(self) -> None:
        """Spec 03 §7 open question 2, answered for the console: name them all."""
        widenings = find_widenings(
            self._chain(),
            scopes=frozenset({"invoice:read", "vendor:read", "payment:initiate"}),
            ceilings={_SPEND: Decimal("80000")},
        )
        assert sorted(w.subject for w in widenings) == ["invoice:read", "spend_bdt", "vendor:read"]
        by_subject = {w.subject: w.set_by.label for w in widenings}
        assert by_subject == {
            "invoice:read": "procurement",
            "vendor:read": "agt-payer",
            "spend_bdt": "agt-payer",
        }

    def test_an_unconstrained_scope_set_cannot_be_widened(self) -> None:
        """A chain with no scope restriction at all — only reachable from a hand-made hop."""
        (grant,) = authority_chain(_root())
        open_hop = AuthorityHop(
            index=0,
            agent_id=None,
            role=None,
            declared_scopes=None,
            declared_ceilings=grant.declared_ceilings,
            scopes=None,
            ceilings=grant.ceilings,
            removed=frozenset(),
            set_by=grant.set_by,
            complete=True,
        )
        assert find_widenings((open_hop,), scopes=frozenset({"anything"}), ceilings={}) == ()

    def test_a_ceiling_on_a_dimension_the_chain_never_bounded_is_not_a_widening(self) -> None:
        (grant,) = authority_chain(_root())
        unbounded = AuthorityHop(
            index=0,
            agent_id=None,
            role=None,
            declared_scopes=grant.declared_scopes,
            declared_ceilings={},
            scopes=grant.scopes,
            ceilings={},
            removed=frozenset(),
            set_by={},
            complete=True,
        )
        assert find_widenings((unbounded,), scopes=None, ceilings={_SPEND: Decimal("1")}) == ()
