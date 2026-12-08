"""The witness: the service that moves the money counts it — spec 14 §5, ADR-096.

A payment rail (in the demo, the `tools` service) wraps each payment in `Witness.redeem`
before it moves money, and runs `Witness.run` beside it. The witness:

1. refuses a payment that carries no voucher;
2. claims a voucher it has not seen from the ledger (one round trip per lease) and refuses it
   if the ledger does not know it, another witness has it, or its lease has closed;
3. refuses a payment that would take what it has redeemed past the lease's grant;
4. otherwise writes the payment's new count to its journal, counts it, and only then lets the
   rail move the money.

Every `report_interval` it reports what it redeemed against each voucher. The ledger answers
which leases have closed; the witness stops honouring those vouchers at once and reports them
again as final, which lets the ledger book what was spent and release the rest (spec 14 §6.2).

**Durability (spec 14 W2, §5.1, ADR-098).** Given a journal, the witness writes each voucher
it claims, and each payment's new count, before it answers; writes `closed` before it reports a
voucher as final; and drops the row once the ledger has finalized the lease. A restarted
witness loads the journal and carries on from what it accepted. Without one (`journal=None`,
for tests) a crash forgets what it accepted since its last report: its next claim returns the
last *reported* total, and the rest of the grant is honoured again. A served rail always has one
(`scripts/serve_tools.py`).

Nothing here depends on clocks: a claimed lease stays held in the ledger until this witness
finalizes it, so a late report delays a release and loses nothing.
"""

from __future__ import annotations

import asyncio
import enum
import hashlib
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Final, Protocol

from agentiam_controlplane.db.voucher import (
    ClaimStatus,
    Redemption,
    VoucherClaim,
    claim_voucher,
    report_redemptions,
)
from agentiam_controlplane.witness_journal import JournalEntry
from agentiam_core.voucher import VOUCHER_HEADER

__all__ = [
    "VOUCHER_HEADER",
    "Refusal",
    "SessionWitnessLedger",
    "Verdict",
    "Witness",
    "WitnessJournal",
    "voucher_key",
]

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

logger = logging.getLogger(__name__)

#: Spec 14 §5: how often a witness reports. A released lease returns to the pool this late.
DEFAULT_REPORT_INTERVAL_S: Final = 1.0


class Refusal(enum.Enum):
    """Why a witness refused a payment. The value is what the rail tells the caller."""

    VOUCHER_REQUIRED = "voucher_required"
    VOUCHER_UNKNOWN = "voucher_unknown"
    VOUCHER_TAKEN = "voucher_taken"
    VOUCHER_CLOSED = "voucher_closed"
    VOUCHER_EXHAUSTED = "voucher_exhausted"
    INVALID_AMOUNT = "invalid_amount"
    LEDGER_UNAVAILABLE = "ledger_unavailable"
    #: The journal could not be written, so the payment could not be counted durably (W2).
    WITNESS_UNAVAILABLE = "witness_unavailable"


def voucher_key(voucher: str) -> bytes:
    """The SHA-256 a voucher is held under, here and in the ledger (`leases.voucher_hash`)."""
    return hashlib.sha256(voucher.encode()).digest()


@dataclass(frozen=True)
class Verdict:
    """`Witness.redeem`'s answer. The rail moves money only when `accepted`."""

    accepted: bool
    refusal: Refusal | None = None
    lease_id: uuid.UUID | None = None

    @property
    def reason(self) -> str | None:
        """The refusal's wire value, for a rail's error response."""
        return None if self.refusal is None else self.refusal.value


class WitnessLedger(Protocol):
    """The two ledger calls a witness makes."""

    async def claim(self, voucher: str) -> VoucherClaim:
        """`ledger_voucher_claim` for this witness's login."""
        ...

    async def report(self, redemptions: Sequence[Redemption]) -> list[bool]:
        """`ledger_witness_report`; returns, per redemption, whether its lease has closed."""
        ...


class WitnessJournal(Protocol):
    """Where a witness keeps its counts across a crash (spec 14 §5.1).

    Each call is durable when it returns, or raises. `SqliteJournal` is the one in use.
    """

    def load(self) -> list[JournalEntry]:
        """Every voucher held, as last written."""
        ...

    def record(self, entry: JournalEntry) -> None:
        """Write `entry` over whatever was held for its voucher."""
        ...

    def forget(self, key: bytes) -> None:
        """Drop a voucher whose lease the ledger has finalized."""
        ...


class SessionWitnessLedger:
    """`WitnessLedger` over a witness login's sessions."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        """Use `sessions`, bound to an engine that connects as a witness login."""
        self._sessions = sessions

    async def claim(self, voucher: str) -> VoucherClaim:
        """Claim `voucher` (`claim_voucher`)."""
        async with self._sessions() as session:
            return await claim_voucher(session, voucher)

    async def report(self, redemptions: Sequence[Redemption]) -> list[bool]:
        """Report redemptions (`report_redemptions`)."""
        async with self._sessions() as session:
            return await report_redemptions(session, redemptions)


@dataclass
class _Held:
    """One voucher this witness has claimed."""

    lease_id: uuid.UUID
    granted: Decimal
    redeemed: Decimal
    #: The ledger said the lease has closed: no more payments, and report it as final.
    closed: bool = False


@dataclass(frozen=True)
class ReportOutcome:
    """What one report cycle did."""

    reported: int
    closed: int
    finalized: int


class Witness:
    """Counts payments against vouchers and reports them to the ledger (spec 14 §5)."""

    def __init__(
        self,
        ledger: WitnessLedger,
        *,
        report_interval_s: float = DEFAULT_REPORT_INTERVAL_S,
        journal: WitnessJournal | None = None,
    ) -> None:
        """Count against `ledger`, reporting every `report_interval_s` seconds once running.

        With a `journal`, start from every voucher it holds, and keep it current (§5.1).
        """
        if not report_interval_s > 0:
            raise ValueError(f"report_interval_s must be positive, got {report_interval_s!r}")
        self._ledger = ledger
        self._interval = report_interval_s
        self._journal = journal
        #: Keyed by the voucher's SHA-256 (`voucher_key`): the voucher itself is not kept.
        self._held: dict[bytes, _Held] = {}
        for entry in journal.load() if journal is not None else ():
            self._held[entry.key] = _Held(
                lease_id=entry.lease_id,
                granted=entry.granted,
                redeemed=entry.redeemed,
                closed=entry.closed,
            )
        self._claiming = asyncio.Lock()
        self._reporting = asyncio.Lock()
        #: Counters for an operator, and for the experiment.
        self.claims = 0
        self.accepted = 0
        self.refused: dict[Refusal, int] = dict.fromkeys(Refusal, 0)
        self.finalized = 0
        self.report_failures = 0

    @property
    def held(self) -> int:
        """Vouchers claimed and not yet finalized."""
        return len(self._held)

    @property
    def durable(self) -> bool:
        """Whether a crash keeps what this witness accepted (it has a journal, W2)."""
        return self._journal is not None

    def redeemed(self, lease_id: uuid.UUID) -> Decimal:
        """What this witness has counted against `lease_id` (0 if it holds no such voucher)."""
        for held in self._held.values():
            if held.lease_id == lease_id:
                return held.redeemed
        return Decimal(0)

    async def redeem(self, voucher: str | None, amount: Decimal) -> Verdict:
        """Count `amount` against `voucher`, or refuse. Call before moving any money.

        `amount` is the rail's own reading of the payment, never a figure the PEP supplies.
        """
        if not amount > 0:
            return self._refuse(Refusal.INVALID_AMOUNT)
        if not voucher:
            return self._refuse(Refusal.VOUCHER_REQUIRED)
        key = voucher_key(voucher)
        held = self._held.get(key)
        if held is None:
            outcome = await self._claim(voucher, key)
            if isinstance(outcome, Refusal):
                return self._refuse(outcome)
            held = outcome
        # From here to the increment nothing awaits (the journal's write is synchronous), so
        # two payments against one voucher cannot both pass the check below.
        if held.closed:
            return self._refuse(Refusal.VOUCHER_CLOSED, held.lease_id)
        counted = held.redeemed + amount
        if counted > held.granted:
            return self._refuse(Refusal.VOUCHER_EXHAUSTED, held.lease_id)
        if not self._write(key, held, redeemed=counted):
            return self._refuse(Refusal.WITNESS_UNAVAILABLE, held.lease_id)
        held.redeemed = counted
        self.accepted += 1
        return Verdict(accepted=True, lease_id=held.lease_id)

    async def report_once(self) -> ReportOutcome:
        """Report every held voucher; finalize those whose lease has closed (spec 14 §5).

        A failed call changes nothing here and is retried on the next cycle; the ledger keeps
        the lease held meanwhile, so a late report costs availability, not money.
        """
        async with self._reporting:
            keys = list(self._held)
            if not keys:
                return ReportOutcome(reported=0, closed=0, finalized=0)
            closed = await self._ledger.report([self._redemption(k) for k in keys])
            newly_closed = []
            finalized = 0
            for key, is_closed in zip(keys, closed, strict=True):
                held = self._held[key]
                if held.closed:
                    # Reported as final, and the lease had closed: the ledger finalized it.
                    self._drop(key)
                    finalized += 1
                elif is_closed:
                    # Written first (§5.1 rule 2): a failed write raises here, before any final
                    # report, and the next cycle tries again. Then refuse, then report final.
                    if self._journal is not None:
                        self._journal.record(self._entry(key, held, closed=True))
                    held.closed = True
                    newly_closed.append(key)
            if newly_closed:
                await self._ledger.report([self._redemption(k) for k in newly_closed])
                for key in newly_closed:
                    self._drop(key)
                finalized += len(newly_closed)
            self.finalized += finalized
            return ReportOutcome(reported=len(keys), closed=len(newly_closed), finalized=finalized)

    async def run(self) -> None:
        """Report every `report_interval_s` until cancelled. Failures are logged and retried."""
        while True:
            await asyncio.sleep(self._interval)
            try:
                await self.report_once()
            except asyncio.CancelledError:
                raise
            except Exception:  # every failure is retried next cycle; the ledger holds meanwhile
                self.report_failures += 1
                logger.warning("witness report failed; retrying next cycle", exc_info=True)

    # -- internals ------------------------------------------------------------------

    async def _claim(self, voucher: str, key: bytes) -> _Held | Refusal:
        async with self._claiming:
            held = self._held.get(key)
            if held is not None:  # claimed by a concurrent payment while this one waited
                return held
            try:
                claim = await self._ledger.claim(voucher)
            except Exception:  # fail closed: no claim, no payment
                logger.warning("could not claim a voucher", exc_info=True)
                return Refusal.LEDGER_UNAVAILABLE
            self.claims += 1
            if claim.status is ClaimStatus.UNKNOWN:
                return Refusal.VOUCHER_UNKNOWN
            if claim.status is ClaimStatus.TAKEN:
                return Refusal.VOUCHER_TAKEN
            if claim.lease_id is None or claim.granted is None:
                # Closed before anyone claimed it: nothing to finalize, nothing to pay.
                return Refusal.VOUCHER_CLOSED
            held = _Held(
                lease_id=claim.lease_id,
                granted=claim.granted,
                redeemed=claim.redeemed or Decimal(0),
                closed=claim.status is ClaimStatus.CLOSED,
            )
            self._held[key] = held
            # The claim holds the lease in the ledger, so a restart must know to finalize it.
            # A failed write is only logged: the payment's own write, next, refuses if the
            # journal is still failing, and nothing moves.
            self._write(key, held, redeemed=held.redeemed)
            return held

    def _redemption(self, key: bytes) -> Redemption:
        held = self._held[key]
        return Redemption(lease_id=held.lease_id, total=held.redeemed, final=held.closed)

    @staticmethod
    def _entry(key: bytes, held: _Held, *, closed: bool) -> JournalEntry:
        return JournalEntry(
            key=key,
            lease_id=held.lease_id,
            granted=held.granted,
            redeemed=held.redeemed,
            closed=closed,
        )

    def _write(self, key: bytes, held: _Held, *, redeemed: Decimal) -> bool:
        """Journal `redeemed` for `key` (§5.1 rule 1); `False` if it could not be written."""
        if self._journal is None:
            return True
        entry = JournalEntry(
            key=key,
            lease_id=held.lease_id,
            granted=held.granted,
            redeemed=redeemed,
            closed=held.closed,
        )
        try:
            self._journal.record(entry)
        except Exception:  # fail closed: not durable, not counted, not paid
            logger.warning("could not write the witness journal", exc_info=True)
            return False
        return True

    def _drop(self, key: bytes) -> None:
        """Forget a voucher whose lease the ledger has finalized."""
        del self._held[key]
        if self._journal is None:
            return
        try:
            self._journal.forget(key)
        except Exception:  # a row left behind says closed: refused, and dropped next time
            logger.warning("could not drop a finalized voucher from the journal", exc_info=True)

    def _refuse(self, refusal: Refusal, lease_id: uuid.UUID | None = None) -> Verdict:
        self.refused[refusal] += 1
        return Verdict(accepted=False, refusal=refusal, lease_id=lease_id)
