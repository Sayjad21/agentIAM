"""`_authority_view` — what the identity tree's node panel renders.

The panel is opened by clicking an agent, and it answered "what may this agent do" while
never answering "whose authority is it doing it under". `principal_id` was on every decision
record and on every tree node, and this projection dropped it — so the console could name the
human in the audit drawer and not on the screen an operator actually clicks.

These tests are unit, not integration: the function folds a sequence of rows and touches no
database, so a stub row carrying `.record` exercises it exactly.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from agentiam_controlplane.db.models import AuditRecordRow
from agentiam_controlplane.tree_api import _authority_view, authority_chain_view


def a_row(**over: Any) -> AuditRecordRow:
    """One unsaved `AuditRecordRow` carrying the JSON body the projection reads.

    A real row rather than a stand-in with the one attribute: declarative models construct
    fine without a session, so the fake bought nothing and cost the signature — mypy holds
    `_authority_view` to `Sequence[AuditRecordRow]` and a structural look-alike does not
    satisfy it.
    """
    base: dict[str, Any] = {
        "principal_id": "kc:alice",
        "role": "payer",
        "depth": 1,
        "budget_before": {"spend_bdt": "20000"},
        "budget_after": {"spend_bdt": "19000"},
        "authority": {
            "scopes": ["payment:initiate"],
            "ceilings": {"spend_bdt": "20000"},
            "not_after": "2026-09-19T01:06:53+00:00",
            "max_depth": 4,
        },
    }
    return AuditRecordRow(record=base | over)


class TestItNamesTheHuman:
    def test_the_panel_view_carries_the_principal(self) -> None:
        view = _authority_view([a_row()])
        assert view is not None
        assert view.principal_id == "kc:alice"

    def test_the_principal_comes_from_the_newest_record(self) -> None:
        """Rows arrive newest-first, and the panel describes the current state."""
        view = _authority_view([a_row(principal_id="kc:bob"), a_row(principal_id="kc:alice")])
        assert view is not None
        assert view.principal_id == "kc:bob"

    def test_a_record_without_a_principal_is_none_not_empty_string(self) -> None:
        """An absent principal must read as unknown, not as a blank name."""
        row = a_row()
        del row.record["principal_id"]
        view = _authority_view([row])
        assert view is not None
        assert view.principal_id is None

    def test_naming_the_human_did_not_disturb_the_rest_of_the_fold(self) -> None:
        view = _authority_view([a_row()])
        assert view is not None
        assert view.role == "payer"
        assert view.depth == 1
        assert view.scopes == ["payment:initiate"]
        assert view.ceilings == {"spend_bdt": Decimal("20000")}
        assert view.spent == Decimal("1000")
        assert view.decisions == 1


class TestTheAuthorityChain:
    """BC-02, spec 03 §3.4, on the identity tree: who narrowed this agent, hop by hop.

    The control plane holds records, not tokens, so the chain is read off the ancestors' own
    records: an ancestor is the agent whose `token_chain_ids` is a prefix of this one's. An
    ancestor that never made a call has no record, and is shown as unobserved rather than
    guessed at.
    """

    def _rows(self) -> list[AuditRecordRow]:
        """Newest first, as the endpoint reads them: task → procurement → agt-payer."""

        def at(chain: list[str], agent: str, depth: int, spend: str) -> AuditRecordRow:
            return a_row(
                token_chain_ids=chain,
                agent_id=agent,
                depth=depth,
                authority={"scopes": ["payment:initiate"], "ceilings": {"spend_bdt": spend}},
            )

        return [
            at(["b0", "b1", "b2"], "agt-payer", 2, "5000"),
            at(["b0", "b1"], "procurement", 1, "75000"),
            at(["b0"], "agt-depth-0", 0, "500000"),
            # An older record for the payer, from before a re-mint: the newest wins.
            at(["b0", "b1", "b2"], "agt-payer", 2, "9999"),
        ]

    def test_each_hop_is_an_ancestor_s_own_ceiling_root_first(self) -> None:
        chain = authority_chain_view(["b0", "b1", "b2"], self._rows())
        assert [(hop.depth, hop.agent_id, hop.ceiling) for hop in chain] == [
            (0, "agt-depth-0", Decimal(500000)),
            (1, "procurement", Decimal(75000)),
            (2, "agt-payer", Decimal(5000)),
        ]

    def test_the_hop_that_sets_the_effective_ceiling_is_marked(self) -> None:
        chain = authority_chain_view(["b0", "b1", "b2"], self._rows())
        assert [hop.binding for hop in chain] == [False, False, True]

    def test_the_earliest_hop_at_the_effective_value_is_the_binding_one(self) -> None:
        rows = self._rows()
        rows[0].record["authority"] = {"ceilings": {"spend_bdt": "75000"}}
        chain = authority_chain_view(["b0", "b1", "b2"], rows)
        assert [hop.binding for hop in chain] == [False, True, False]

    def test_an_ancestor_with_no_record_is_unobserved_not_guessed(self) -> None:
        rows = [r for r in self._rows() if r.record["agent_id"] != "procurement"]
        chain = authority_chain_view(["b0", "b1", "b2"], rows)
        assert chain[1].agent_id is None
        assert chain[1].ceiling is None
        assert chain[2].binding

    def test_a_record_without_a_folded_authority_has_no_ceiling(self) -> None:
        rows = self._rows()
        del rows[1].record["authority"]
        chain = authority_chain_view(["b0", "b1", "b2"], rows)
        assert chain[1].agent_id == "procurement"
        assert chain[1].ceiling is None

    def test_no_chain_ids_is_no_chain(self) -> None:
        assert authority_chain_view([], self._rows()) == []
