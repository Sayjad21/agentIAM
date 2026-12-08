"""A compromised PEP that over-acquires, replays and under-reports — the experiment, pinned.

`scripts/run_compromised_pep_experiment.py` measures these against its own Postgres and writes
`docs/benchmarks/compromised-pep.md`. This runs the same functions as real PEP logins against
the suite's container and pins what each behaviour moves, including the one the ledger cannot
bound unwitnessed (under-reported spend never reaches it) and what a witness on the payment
rail changes (spec 14, ADR-096): the money that moves is bounded by the share.
"""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest

from scripts.run_compromised_pep_experiment import (
    CYCLES,
    HONEST_LEASE,
    HONEST_PAYMENTS,
    HONEST_SPEND,
    RENEWALS,
    provision,
    render,
)
from scripts.run_compromised_pep_experiment import measure as run_experiment

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

pytestmark = pytest.mark.integration


@pytest.fixture
async def measured(migrated_engine: AsyncEngine, postgres_url: str) -> dict[str, Any]:
    """`migrated_engine` is only here to migrate; the experiment opens its own engines."""
    logins = await provision(postgres_url)
    return await run_experiment(postgres_url, *logins)


async def test_over_acquiring_stops_at_the_share(measured: dict[str, Any]) -> None:
    result = measured["over_acquire"]
    assert result["stopped_by"] == "capped"
    assert result["granted"] == result["cap"] == Decimal("125000.0000")


async def test_replays_move_nothing(measured: dict[str, Any]) -> None:
    result = measured["replay"]
    assert result["own_replays_applied"] == 0
    assert result["committed_after_own_replays"] == Decimal(100)
    assert result["neighbours_reservation_applied"] == 0
    assert result["committed_change_from_neighbours_reservation"] == 0
    assert result["batch_on_neighbours_lease_refused"] is True
    assert result["committed_change_from_foreign_batch"] == 0


async def test_under_reporting_is_invisible_to_the_books_and_the_share(
    measured: dict[str, Any],
) -> None:
    """The gap, pinned so it cannot quietly change: the share counts what was settled."""
    result = measured["under_report"]
    assert result["committed"] == result["reported"]
    assert result["granted_in_one_window"] > 3 * result["cap"]


async def test_what_it_keeps_from_honest_peps_is_still_bounded(measured: dict[str, Any]) -> None:
    result = measured["under_report"]
    assert result["peak_leased_while_attacking"] <= result["cap"] + Decimal(5000)
    assert result["neighbour_leases_short"] == 0
    assert result["cycles"] == CYCLES


async def test_the_write_up_renders_from_the_measurements(measured: dict[str, Any]) -> None:
    def jsonable(value: object) -> object:
        if isinstance(value, dict):
            return {k: jsonable(v) for k, v in value.items()}
        return str(value) if isinstance(value, Decimal) else value

    text = render({"measured_at": "2026-12-05T00:00:00+00:00", **jsonable(measured)})  # type: ignore[dict-item]
    assert "Over-acquiring stops at the share" in text
    assert "With a witness, the money is bounded" in text


async def test_a_witness_bounds_the_money_an_under_reporting_login_moves(
    measured: dict[str, Any],
) -> None:
    """Spec 14 §7: one share per window, against 18 unwitnessed, and the ledger sees the gap."""
    result = measured["witnessed_under_report"]
    assert result["stopped_by"] == "capped"
    assert result["acquires"] == 1
    assert result["moved_through_witness"] == result["cap"] == Decimal("125000.0000")
    assert result["committed"] == result["moved_through_witness"]
    assert result["leased_after"] == 0
    assert result["unreported_seen_by_ledger"] == result["cap"] - result["reported"]
    assert result["neighbour_leases_short"] == 0
    assert result["peak_leased_while_attacking"] <= result["cap"]


async def test_the_witness_refuses_what_the_voucher_does_not_cover(
    measured: dict[str, Any],
) -> None:
    result = measured["witnessed_under_report"]
    assert result["payment_without_voucher"] == "voucher_required"
    assert result["payment_after_release"] == "voucher_closed"
    assert result["payments_past_grant_accepted"] == 0
    assert result["spent_vouchers_replayed_accepted"] == 0


async def test_an_honest_pep_is_charged_what_it_spent(measured: dict[str, Any]) -> None:
    result = measured["honest_renewals"]
    assert result["renewals_refused"] == 0
    assert result["leases_short"] == 0
    assert result["unfinalized_after_wait"] == 0
    assert result["charged_to_share"] == RENEWALS * HONEST_SPEND
    assert result["charged_if_counted_at_granted"] == RENEWALS * HONEST_LEASE
    assert result["committed"] == RENEWALS * HONEST_SPEND
    assert result["leased_after"] == 0
    assert result["report_failures"] == 0


async def test_the_rail_calls_the_ledger_once_per_lease_not_per_payment(
    measured: dict[str, Any],
) -> None:
    result = measured["honest_renewals"]
    assert result["payments"] == RENEWALS * HONEST_PAYMENTS
    assert result["ledger_claims"] == RENEWALS
    # The claim's round trip is the only ledger cost on the payment path.
    ms = result["redeem_ms_p50"]
    assert ms["first_payment_of_a_lease"] > ms["later_payments"]


async def test_a_released_lease_is_held_about_one_report_interval(
    measured: dict[str, Any],
) -> None:
    result = measured["honest_renewals"]
    held = result["held_after_release_s"]
    assert held["max"] is not None
    assert held["max"] <= 2 * result["report_interval_s"] + 1
