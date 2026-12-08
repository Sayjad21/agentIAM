"""`scripts/bench_witness_journal.py`: what the witness's journal costs a payment (ADR-098).

The timings are the host's; what is pinned here is that the page is what its JSON renders, that
the variants measure what they say, and that the committed result keeps the ordering the ADR's
argument rests on.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from scripts.bench_witness_journal import OUTPUT, RESULTS, VARIANTS, _journal, render

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(scope="module")
def results() -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(RESULTS.read_text(encoding="utf-8"))
    return loaded


def test_the_committed_page_is_what_the_results_render(results: dict[str, Any]) -> None:
    assert OUTPUT.read_text(encoding="utf-8") == render(results)


def test_every_variant_was_measured(results: dict[str, Any]) -> None:
    assert [row["variant"] for row in results["variants"]] == list(VARIANTS)


def test_the_journal_costs_a_sync_and_full_costs_more_than_normal(
    results: dict[str, Any],
) -> None:
    by = {row["variant"]: row for row in results["variants"]}
    assert by["none"]["later_ms_p50"] < by["normal"]["later_ms_p50"] < by["full"]["later_ms_p50"]


class TestTheVariants:
    def test_none_has_no_journal(self, tmp_path: Path) -> None:
        assert _journal("none", tmp_path) is None

    @pytest.mark.parametrize(("variant", "synchronous"), [("full", 2), ("normal", 1)])
    def test_each_journal_syncs_as_its_name_says(
        self, tmp_path: Path, variant: str, synchronous: int
    ) -> None:
        journal = _journal(variant, tmp_path)
        assert journal is not None
        try:
            assert journal.settings() == ("wal", synchronous)
        finally:
            journal.close()
