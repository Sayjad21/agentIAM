"""The tree draws an ancestor that made no calls, instead of refusing to draw at all.

`/v1/tree/{task}` builds nodes from audit records, so a principal that only delegated has
no node, and the page used to stop at "No depth-0 node in this task's tree". Every node
carries its token's block chain, so each missing ancestor is known exactly; the page adds
it as a placeholder. This lifts that function out of the template and runs it under node.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

_PAGE = (
    Path(__file__).resolve().parents[2]
    / "packages/agentiam-controlplane/src/agentiam_controlplane/console/templates/identity_tree.html"
)


def _run(nodes: list[dict[str, object]]) -> list[dict[str, object]]:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    source = _PAGE.read_text(encoding="utf-8")
    match = re.search(r"    function withUnseenAncestors\(nodes\) \{.*?\n    \}\n", source, re.S)
    assert match is not None, "withUnseenAncestors is gone from the tree page"
    script = match.group(0) + f"\nconsole.log(JSON.stringify(withUnseenAncestors({json.dumps(nodes)})));"
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True)  # noqa: S603
    return json.loads(result.stdout)


def _agent(name: str, chain: list[str]) -> dict[str, object]:
    return {"agent_id": name, "depth": len(chain) - 1, "block_ids": chain, "principal_id": "kc:p"}


def test_a_principal_that_only_delegated_is_drawn_as_a_placeholder() -> None:
    out = _run([_agent("agt-buyer", ["b0", "b1"])])
    root = next(n for n in out if n["depth"] == 0)
    assert root["unseen"] is True
    assert root["is_principal"] is True
    assert root["block_ids"] == ["b0"]
    assert root["principal_id"] == "kc:p"


def test_every_missing_level_is_added_once_and_seen_nodes_are_untouched() -> None:
    out = _run([_agent("agt-a", ["b0", "b1", "b2"]), _agent("agt-b", ["b0", "b1", "b3"])])
    unseen = sorted((n["depth"], n["block_ids"][-1]) for n in out if n.get("unseen"))
    assert unseen == [(0, "b0"), (1, "b1")]
    assert [n["agent_id"] for n in out if not n.get("unseen")] == ["agt-a", "agt-b"]


def test_a_complete_tree_is_returned_as_it_came() -> None:
    nodes = [_agent("agt-depth-0", ["b0"]), _agent("agt-a", ["b0", "b1"])]
    assert _run(nodes) == nodes
