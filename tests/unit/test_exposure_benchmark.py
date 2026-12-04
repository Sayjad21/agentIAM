"""`docs/benchmarks/exposure.md` and its figure are what the committed results render — BC-05.

Every finding on the page is computed from `exposure.json`, so the page cannot drift from
the numbers; these pin that the committed page and figure are exactly that rendering, and
that the findings say what the numbers say.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from scripts.run_exposure_benchmark import FIGURE, OUTPUT, RESULTS, figure, render


@pytest.fixture(scope="module")
def results() -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(RESULTS.read_text(encoding="utf-8"))
    return loaded


def test_the_committed_page_is_what_the_results_render(results: dict[str, Any]) -> None:
    assert OUTPUT.read_text(encoding="utf-8") == render(results)


def test_the_committed_figure_is_what_the_results_render(results: dict[str, Any]) -> None:
    assert FIGURE.read_text(encoding="utf-8") == figure(results)


class TestTheFindings:
    def test_a_capped_pep_loses_its_share_in_the_first_hour_and_no_more(
        self, results: dict[str, Any]
    ) -> None:
        for profile, rows in results["results"].items():
            for design in results["designs"]:
                if design["share"] is None:
                    continue
                loss = rows[design["key"]]["loss_3600"]
                assert loss["max"] <= float(design["share"]), (profile, design["key"])

    def test_every_uncapped_shared_design_loses_most_of_the_pool(
        self, results: dict[str, Any]
    ) -> None:
        for rows in results["results"].values():
            for key in ("b1", "doorman", "b3"):
                assert rows[key]["loss_3600"]["min"] > 0.5

    def test_the_page_says_where_the_share_loses_to_the_static_split(
        self, results: dict[str, Any]
    ) -> None:
        page = render(results)
        assert "Burst demand: no share loses less than the static split" in page
        assert "Skewed demand: a 5% share loses less than the static split" in page

    def test_only_the_central_check_makes_a_request_wait_on_the_ledger(
        self, results: dict[str, Any]
    ) -> None:
        waits = {d["key"] for d in results["designs"] if d["waits_on_ledger"]}
        assert waits == {"b1"}
