"""`lease-sizing.md` is rendered from its JSON, and its verdicts are computed — BC-03, T-015.

The page says whether adaptive sizing beats the deployed default. That sentence decides a
default, so it is pinned two ways: the committed page is exactly what the committed numbers
render, and "better on all three" is said only when no metric got worse.
"""

from __future__ import annotations

import json
from typing import Any

from scripts import run_lease_sizing_benchmark as bench


def run(name: str, *, acquires: int, idle: str, refused: int) -> dict[str, Any]:
    return {
        "sizing": {"name": name},
        "acquires": acquires,
        "idle_held_mean": idle,
        "refused_retryable": refused,
    }


def test_the_committed_document_is_what_the_committed_numbers_render() -> None:
    results = json.loads(bench.RESULTS.read_text(encoding="utf-8"))
    assert bench.OUTPUT.read_text(encoding="utf-8") == bench.render(results)


class TestTheVerdict:
    def test_better_only_when_no_metric_is_worse(self) -> None:
        lines = bench._against_baseline(
            [
                run(bench.BASELINE, acquires=30, idle="10000", refused=0),
                run("smaller and as fast", acquires=30, idle="5000", refused=0),
                run("fewer trips, more idle", acquires=6, idle="110000", refused=0),
                run("less idle, more refused", acquires=20, idle="500", refused=3),
            ]
        )
        verdicts = {line.split(":")[0][2:]: line for line in lines if line.startswith("- ")}
        assert verdicts["smaller and as fast"].endswith("better on all three.")
        assert "not better" not in verdicts["smaller and as fast"]
        assert verdicts["fewer trips, more idle"].endswith("not better on all three.")
        assert "11.0x the idle budget" in verdicts["fewer trips, more idle"]
        assert verdicts["less idle, more refused"].endswith("not better on all three.")

    def test_no_baseline_means_no_comparison(self) -> None:
        assert bench._against_baseline([run("adaptive", acquires=1, idle="1", refused=0)]) == []
