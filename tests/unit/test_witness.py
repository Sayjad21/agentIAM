"""The witness counts what it pays, reports it, and keeps it across a crash — spec 14 §5, §5.1.

ADR-096 and ADR-098.

Against a fake ledger that answers the way `ledger_voucher_claim` and `ledger_witness_report`
do, and a real `SqliteJournal` in a temporary directory. `test_spend_vouchers.py` covers the
real functions, `scripts/run_compromised_pep_experiment.py` the two together, and
`tests/integration/test_voucher_model.py` crashes a witness mid-trace against Postgres.
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

import pytest

from agentiam_controlplane.db.voucher import ClaimStatus, Redemption, VoucherClaim
from agentiam_controlplane.witness import (
    DEFAULT_REPORT_INTERVAL_S,
    Refusal,
    SessionWitnessLedger,
    Witness,
)
from agentiam_controlplane.witness_journal import JournalEntry, SqliteJournal

_GRANT = Decimal(100)


@dataclass
class _Lease:
    id: uuid.UUID
    granted: Decimal
    redeemer: str | None = None
    redeemed: Decimal = Decimal(0)
    active: bool = True
    finalized: bool = False


@dataclass
class FakeLedger:
    """The two witness functions over an in-memory table, for one witness named `me`."""

    leases: dict[str, _Lease] = field(default_factory=dict)
    claims: int = 0
    reports: list[list[Redemption]] = field(default_factory=list)
    fail_claims: bool = False
    fail_reports: int = 0
    #: Fail this many reports that finalize something, after the ones that do not succeed.
    fail_final_reports: int = 0
    claim_delay: float = 0.0

    def issue(
        self, voucher: str, granted: Decimal = _GRANT, *, redeemer: str | None = None
    ) -> _Lease:
        lease = _Lease(id=uuid.uuid4(), granted=granted, redeemer=redeemer)
        self.leases[voucher] = lease
        return lease

    async def claim(self, voucher: str) -> VoucherClaim:
        self.claims += 1
        if self.claim_delay:
            await asyncio.sleep(self.claim_delay)
        if self.fail_claims:
            raise ConnectionError("ledger down")
        lease = self.leases.get(voucher)
        if lease is None:
            return VoucherClaim(status=ClaimStatus.UNKNOWN)
        if lease.redeemer not in (None, "me"):
            return VoucherClaim(status=ClaimStatus.TAKEN)
        if lease.redeemer is None:
            if not lease.active:
                return VoucherClaim(status=ClaimStatus.CLOSED)
            lease.redeemer = "me"
        status = ClaimStatus.CLAIMED if lease.active else ClaimStatus.CLOSED
        return VoucherClaim(
            status=status, lease_id=lease.id, granted=lease.granted, redeemed=lease.redeemed
        )

    async def report(self, redemptions: Sequence[Redemption]) -> list[bool]:
        if self.fail_reports:
            self.fail_reports -= 1
            raise ConnectionError("ledger down")
        if self.fail_final_reports and any(r.final for r in redemptions):
            self.fail_final_reports -= 1
            raise ConnectionError("ledger down")
        self.reports.append(list(redemptions))
        by_id = {lease.id: lease for lease in self.leases.values()}
        closed = []
        for item in redemptions:
            lease = by_id[item.lease_id]
            assert item.total <= lease.granted, "a witness must never report past the grant"
            if not lease.finalized:
                lease.redeemed = max(lease.redeemed, item.total)
                if item.final and not lease.active:
                    lease.finalized = True
            closed.append(not lease.active)
        return closed


@pytest.fixture
def ledger() -> FakeLedger:
    return FakeLedger()


@pytest.fixture
def witness(ledger: FakeLedger) -> Witness:
    return Witness(ledger, report_interval_s=0.01)


class TestRedeem:
    async def test_a_payment_against_a_live_voucher_is_counted(
        self, ledger: FakeLedger, witness: Witness
    ) -> None:
        lease = ledger.issue("v1")
        verdict = await witness.redeem("v1", Decimal(30))
        assert verdict.accepted and verdict.lease_id == lease.id and verdict.reason is None
        assert witness.redeemed(lease.id) == Decimal(30)

    async def test_a_voucher_is_claimed_once_however_many_payments_use_it(
        self, ledger: FakeLedger, witness: Witness
    ) -> None:
        ledger.issue("v1")
        for _ in range(5):
            assert (await witness.redeem("v1", Decimal(1))).accepted
        assert ledger.claims == 1
        assert (witness.claims, witness.accepted, witness.held) == (1, 5, 1)

    async def test_concurrent_first_payments_claim_once(
        self, ledger: FakeLedger, witness: Witness
    ) -> None:
        ledger.issue("v1")
        ledger.claim_delay = 0.01
        verdicts = await asyncio.gather(*(witness.redeem("v1", Decimal(10)) for _ in range(5)))
        assert all(v.accepted for v in verdicts)
        assert ledger.claims == 1

    async def test_concurrent_payments_never_pass_the_grant_together(
        self, ledger: FakeLedger, witness: Witness
    ) -> None:
        lease = ledger.issue("v1")
        ledger.claim_delay = 0.01
        verdicts = await asyncio.gather(*(witness.redeem("v1", Decimal(30)) for _ in range(5)))
        assert sum(v.accepted for v in verdicts) == 3
        assert witness.redeemed(lease.id) == Decimal(90)

    @pytest.mark.parametrize("voucher", [None, ""])
    async def test_no_voucher_is_refused(self, witness: Witness, voucher: str | None) -> None:
        verdict = await witness.redeem(voucher, Decimal(1))
        assert (verdict.accepted, verdict.refusal) == (False, Refusal.VOUCHER_REQUIRED)
        assert verdict.reason == "voucher_required"

    @pytest.mark.parametrize("amount", [Decimal(0), Decimal(-5)])
    async def test_a_non_positive_amount_is_refused(
        self, ledger: FakeLedger, witness: Witness, amount: Decimal
    ) -> None:
        ledger.issue("v1")
        verdict = await witness.redeem("v1", amount)
        assert verdict.refusal is Refusal.INVALID_AMOUNT
        assert ledger.claims == 0

    async def test_an_unknown_voucher_is_refused_and_not_remembered(
        self, ledger: FakeLedger, witness: Witness
    ) -> None:
        assert (await witness.redeem("nope", Decimal(1))).refusal is Refusal.VOUCHER_UNKNOWN
        assert witness.held == 0

    async def test_a_voucher_another_witness_claimed_is_refused(
        self, ledger: FakeLedger, witness: Witness
    ) -> None:
        ledger.issue("v1", redeemer="other")
        assert (await witness.redeem("v1", Decimal(1))).refusal is Refusal.VOUCHER_TAKEN

    async def test_a_lease_closed_before_any_claim_is_refused(
        self, ledger: FakeLedger, witness: Witness
    ) -> None:
        ledger.issue("v1").active = False
        assert (await witness.redeem("v1", Decimal(1))).refusal is Refusal.VOUCHER_CLOSED
        assert witness.held == 0

    async def test_a_payment_past_the_grant_is_refused_and_not_counted(
        self, ledger: FakeLedger, witness: Witness
    ) -> None:
        lease = ledger.issue("v1")
        assert (await witness.redeem("v1", Decimal(80))).accepted
        verdict = await witness.redeem("v1", Decimal(21))
        assert (verdict.refusal, verdict.lease_id) == (Refusal.VOUCHER_EXHAUSTED, lease.id)
        assert witness.redeemed(lease.id) == Decimal(80)
        assert (await witness.redeem("v1", Decimal(20))).accepted

    async def test_a_ledger_that_cannot_be_reached_refuses_the_payment(
        self, ledger: FakeLedger, witness: Witness
    ) -> None:
        ledger.issue("v1")
        ledger.fail_claims = True
        assert (await witness.redeem("v1", Decimal(1))).refusal is Refusal.LEDGER_UNAVAILABLE
        ledger.fail_claims = False
        assert (await witness.redeem("v1", Decimal(1))).accepted

    async def test_refusals_are_counted_by_reason(
        self, ledger: FakeLedger, witness: Witness
    ) -> None:
        await witness.redeem(None, Decimal(1))
        await witness.redeem("nope", Decimal(1))
        await witness.redeem("nope", Decimal(1))
        assert witness.refused[Refusal.VOUCHER_REQUIRED] == 1
        assert witness.refused[Refusal.VOUCHER_UNKNOWN] == 2

    def test_redeemed_is_zero_for_a_lease_it_does_not_hold(self, witness: Witness) -> None:
        assert witness.redeemed(uuid.uuid4()) == Decimal(0)


class TestReport:
    async def test_nothing_held_reports_nothing(self, ledger: FakeLedger, witness: Witness) -> None:
        outcome = await witness.report_once()
        assert (outcome.reported, outcome.closed, outcome.finalized) == (0, 0, 0)
        assert ledger.reports == []

    async def test_an_open_lease_is_reported_and_kept(
        self, ledger: FakeLedger, witness: Witness
    ) -> None:
        lease = ledger.issue("v1")
        await witness.redeem("v1", Decimal(40))
        outcome = await witness.report_once()
        assert (outcome.reported, outcome.closed, outcome.finalized) == (1, 0, 0)
        assert lease.redeemed == Decimal(40) and not lease.finalized
        assert witness.held == 1

    async def test_a_closed_lease_is_refused_then_finalized_in_the_same_cycle(
        self, ledger: FakeLedger, witness: Witness
    ) -> None:
        lease = ledger.issue("v1")
        await witness.redeem("v1", Decimal(40))
        lease.active = False

        outcome = await witness.report_once()
        assert (outcome.closed, outcome.finalized) == (1, 1)
        assert lease.finalized and lease.redeemed == Decimal(40)
        assert [r.final for r in ledger.reports[-1]] == [True]
        assert witness.held == 0
        assert witness.finalized == 1

    async def test_a_payment_after_the_lease_closed_is_refused(
        self, ledger: FakeLedger, witness: Witness
    ) -> None:
        lease = ledger.issue("v1")
        await witness.redeem("v1", Decimal(40))
        lease.active = False
        await witness.report_once()
        verdict = await witness.redeem("v1", Decimal(1))
        assert verdict.refusal is Refusal.VOUCHER_CLOSED
        assert lease.redeemed == Decimal(40)

    async def test_a_failed_final_report_is_retried_as_final(
        self, ledger: FakeLedger, witness: Witness
    ) -> None:
        lease = ledger.issue("v1")
        await witness.redeem("v1", Decimal(40))
        lease.active = False
        ledger.fail_final_reports = 1

        with pytest.raises(ConnectionError):
            await witness.report_once()
        assert not lease.finalized
        assert (await witness.redeem("v1", Decimal(1))).refusal is Refusal.VOUCHER_CLOSED

        outcome = await witness.report_once()
        assert (outcome.closed, outcome.finalized) == (0, 1)  # final on the first call
        assert ledger.leases["v1"].finalized  # re-read: mypy narrowed `lease` above
        assert witness.held == 0

    async def test_a_restarted_witness_carries_on_from_what_the_ledger_holds(
        self, ledger: FakeLedger
    ) -> None:
        lease = ledger.issue("v1")
        first = Witness(ledger)
        await first.redeem("v1", Decimal(60))
        await first.report_once()

        restarted = Witness(ledger)
        assert (await restarted.redeem("v1", Decimal(41))).refusal is Refusal.VOUCHER_EXHAUSTED
        assert (await restarted.redeem("v1", Decimal(40))).accepted
        assert restarted.redeemed(lease.id) == Decimal(100)

    async def test_a_restarted_witness_finalizes_a_lease_that_closed_meanwhile(
        self, ledger: FakeLedger
    ) -> None:
        lease = ledger.issue("v1")
        first = Witness(ledger)
        await first.redeem("v1", Decimal(60))
        await first.report_once()
        lease.active = False

        restarted = Witness(ledger)
        assert (await restarted.redeem("v1", Decimal(1))).refusal is Refusal.VOUCHER_CLOSED
        await restarted.report_once()
        assert lease.finalized and lease.redeemed == Decimal(60)


class TestRun:
    async def test_it_reports_on_its_own_and_survives_a_failure(
        self, ledger: FakeLedger, witness: Witness
    ) -> None:
        lease = ledger.issue("v1")
        await witness.redeem("v1", Decimal(10))
        ledger.fail_reports = 1
        task = asyncio.create_task(witness.run())
        try:
            for _ in range(200):
                await asyncio.sleep(0.01)
                if lease.redeemed == Decimal(10):
                    break
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert lease.redeemed == Decimal(10)
        assert witness.report_failures == 1

    @pytest.mark.parametrize("interval", [0.0, -1.0])
    def test_an_unusable_interval_is_refused(self, ledger: FakeLedger, interval: float) -> None:
        with pytest.raises(ValueError, match="report_interval_s"):
            Witness(ledger, report_interval_s=interval)

    def test_the_default_interval_is_a_second(self, ledger: FakeLedger) -> None:
        assert DEFAULT_REPORT_INTERVAL_S == 1.0
        assert Witness(ledger).held == 0


class TestSessionWitnessLedger:
    async def test_it_calls_the_ledger_functions_through_a_session(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from agentiam_controlplane import witness as module

        seen: list[object] = []

        async def fake_claim(session: object, voucher: str) -> VoucherClaim:
            seen.append(("claim", session, voucher))
            return VoucherClaim(status=ClaimStatus.UNKNOWN)

        async def fake_report(session: object, items: Sequence[Redemption]) -> list[bool]:
            seen.append(("report", session, list(items)))
            return [False]

        monkeypatch.setattr(module, "claim_voucher", fake_claim)
        monkeypatch.setattr(module, "report_redemptions", fake_report)

        class _Session:
            async def __aenter__(self) -> _Session:
                return self

            async def __aexit__(self, *exc: object) -> None:
                return None

        session = _Session()
        ledger = SessionWitnessLedger(lambda: session)  # type: ignore[arg-type]
        assert (await ledger.claim("v")).status is ClaimStatus.UNKNOWN
        item = Redemption(lease_id=uuid.uuid4(), total=Decimal(1))
        assert await ledger.report([item]) == [False]
        assert seen == [("claim", session, "v"), ("report", session, [item])]


# ---------------------------------------------------------------------------
# The journal (spec 14 §5.1, ADR-098)
# ---------------------------------------------------------------------------


class _Journal:
    """A `SqliteJournal` that can fail on demand, and notes what the witness had counted."""

    def __init__(self, path: Path) -> None:
        self.inner = SqliteJournal(path)
        self.witness: Witness | None = None
        #: Fail every write, as a full or failed disk does; or only the writes that close.
        self.fail = False
        self.fail_closing = False
        #: (what was written, what the witness had counted in memory at that moment)
        self.writes: list[tuple[Decimal, Decimal]] = []

    def load(self) -> list[JournalEntry]:
        return self.inner.load()

    def record(self, entry: JournalEntry) -> None:
        if self.fail or (self.fail_closing and entry.closed):
            raise OSError("disk full")
        counted = self.witness.redeemed(entry.lease_id) if self.witness else Decimal(-1)
        self.writes.append((entry.redeemed, counted))
        self.inner.record(entry)

    def forget(self, key: bytes) -> None:
        self.inner.forget(key)


@pytest.fixture
def journal_path(tmp_path: Path) -> Path:
    return tmp_path / "witness.journal"


def _key(voucher: str) -> bytes:
    return hashlib.sha256(voucher.encode()).digest()


def _journaled(ledger: FakeLedger, path: Path) -> tuple[Witness, _Journal]:
    journal = _Journal(path)
    witness = Witness(ledger, journal=journal)
    journal.witness = witness
    return witness, journal


class TestTheJournal:
    def test_a_witness_without_one_says_it_is_not_durable(self, ledger: FakeLedger) -> None:
        assert Witness(ledger).durable is False

    async def test_a_payment_is_written_before_it_is_counted(
        self, ledger: FakeLedger, journal_path: Path
    ) -> None:
        lease = ledger.issue("v1")
        witness, journal = _journaled(ledger, journal_path)
        assert witness.durable

        assert (await witness.redeem("v1", Decimal(60))).accepted
        # The claim is written at 0, then the payment's 60 while memory still says 0.
        assert journal.writes == [(Decimal(0), Decimal(0)), (Decimal(60), Decimal(0))]
        (entry,) = journal.load()
        assert (entry.key, entry.lease_id, entry.redeemed, entry.closed) == (
            _key("v1"),
            lease.id,
            Decimal(60),
            False,
        )

    async def test_a_crashed_witness_carries_on_from_what_it_accepted(
        self, ledger: FakeLedger, journal_path: Path
    ) -> None:
        """Nothing was reported: the ledger holds 0, the journal holds 60."""
        lease = ledger.issue("v1")
        first, _ = _journaled(ledger, journal_path)
        await first.redeem("v1", Decimal(60))
        assert lease.redeemed == Decimal(0)

        restarted, _ = _journaled(ledger, journal_path)  # the first process is gone
        assert restarted.held == 1
        assert (await restarted.redeem("v1", Decimal(41))).refusal is Refusal.VOUCHER_EXHAUSTED
        assert (await restarted.redeem("v1", Decimal(40))).accepted
        assert ledger.claims == 1  # a journaled voucher is not claimed again

    async def test_without_one_a_crash_forgets_what_was_not_reported(
        self, ledger: FakeLedger
    ) -> None:
        """The exposure the journal closes: the grant is honoured again after the crash."""
        ledger.issue("v1")
        first = Witness(ledger)
        assert (await first.redeem("v1", Decimal(60))).accepted

        restarted = Witness(ledger)
        assert (await restarted.redeem("v1", Decimal(100))).accepted  # 160 against 100

    async def test_a_journal_that_cannot_be_written_refuses_the_payment(
        self, ledger: FakeLedger, journal_path: Path
    ) -> None:
        lease = ledger.issue("v1")
        witness, journal = _journaled(ledger, journal_path)
        journal.fail = True

        verdict = await witness.redeem("v1", Decimal(10))
        assert verdict.refusal is Refusal.WITNESS_UNAVAILABLE
        assert verdict.reason == "witness_unavailable"
        assert witness.redeemed(lease.id) == Decimal(0)
        assert witness.refused[Refusal.WITNESS_UNAVAILABLE] == 1

        journal.fail = False  # the disk recovers; so does the rail
        assert (await witness.redeem("v1", Decimal(10))).accepted

    async def test_closed_is_written_before_the_final_report_and_dropped_after(
        self, ledger: FakeLedger, journal_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        lease = ledger.issue("v1")
        witness, journal = _journaled(ledger, journal_path)
        await witness.redeem("v1", Decimal(60))
        lease.active = False

        at_final: list[list[bool]] = []
        report = ledger.report

        async def watching(redemptions: Sequence[Redemption]) -> list[bool]:
            if any(item.final for item in redemptions):
                at_final.append([entry.closed for entry in journal.load()])
            return await report(redemptions)

        monkeypatch.setattr(ledger, "report", watching)
        await witness.report_once()
        assert at_final == [[True]]
        assert lease.finalized
        assert journal.load() == []

    async def test_a_failed_closing_write_sends_no_final_report(
        self, ledger: FakeLedger, journal_path: Path
    ) -> None:
        lease = ledger.issue("v1")
        witness, journal = _journaled(ledger, journal_path)
        await witness.redeem("v1", Decimal(60))
        lease.active = False
        journal.fail_closing = True

        with pytest.raises(OSError, match="disk full"):
            await witness.report_once()
        assert not any(item.final for batch in ledger.reports for item in batch)
        assert not lease.finalized

        journal.fail_closing = False
        await witness.report_once()
        reread = ledger.leases["v1"]  # mypy narrowed `lease` above
        assert reread.finalized
        assert reread.redeemed == Decimal(60)

    async def test_a_restarted_witness_finalizes_what_closed_while_it_was_down(
        self, ledger: FakeLedger, journal_path: Path
    ) -> None:
        """Without a payment to touch it, which an in-memory witness would need."""
        lease = ledger.issue("v1")
        first, _ = _journaled(ledger, journal_path)
        await first.redeem("v1", Decimal(60))
        lease.active = False

        restarted, journal = _journaled(ledger, journal_path)
        await restarted.report_once()
        assert lease.finalized
        assert lease.redeemed == Decimal(60)
        assert journal.load() == []

    async def test_a_voucher_claimed_by_a_refused_payment_is_journaled_too(
        self, ledger: FakeLedger, journal_path: Path
    ) -> None:
        """The claim holds the lease, so a restarted witness must know to finalize it."""
        lease = ledger.issue("v1")
        first, _ = _journaled(ledger, journal_path)
        assert (await first.redeem("v1", Decimal(101))).refusal is Refusal.VOUCHER_EXHAUSTED
        lease.active = False

        restarted, _ = _journaled(ledger, journal_path)
        await restarted.report_once()
        assert lease.finalized
        assert lease.redeemed == Decimal(0)

    async def test_a_closed_row_left_after_finalizing_is_refused_and_cleared(
        self, ledger: FakeLedger, journal_path: Path
    ) -> None:
        """A crash between the final report and dropping the row leaves a closed row."""
        lease = ledger.issue("v1", redeemer="me")
        lease.active, lease.finalized, lease.redeemed = False, True, Decimal(60)
        stale = SqliteJournal(journal_path)
        stale.record(JournalEntry(_key("v1"), lease.id, lease.granted, Decimal(60), closed=True))
        stale.close()

        witness, journal = _journaled(ledger, journal_path)
        assert (await witness.redeem("v1", Decimal(1))).refusal is Refusal.VOUCHER_CLOSED
        await witness.report_once()
        assert journal.load() == []
        assert lease.redeemed == Decimal(60)
