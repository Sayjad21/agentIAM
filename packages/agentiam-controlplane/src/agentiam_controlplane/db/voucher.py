"""The ledger calls a witness makes — spec 14 §5, ADR-096, migration `0017`.

A **witness** is the service that moves the money. It connects as its own login, a member of
`agentiam_witness`, which may call these two functions and nothing else. `claim_voucher` runs
once per lease, on the first payment the witness sees against it; `report_redemptions` runs
once per report interval for every voucher the witness holds, and finalizes the ones whose
lease has closed.

What a witness does with the answers, counting and refusing, is `agentiam_controlplane.witness`.
"""

from __future__ import annotations

import enum
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class ClaimStatus(enum.Enum):
    """`ledger_voucher_claim`'s answer (spec 14 §5 step 2)."""

    #: The lease is active and this witness redeems it.
    CLAIMED = "claimed"
    #: The lease has closed. If this witness had claimed it, the claim says how far it got,
    #: so it can finalize; no new payment may be redeemed either way.
    CLOSED = "closed"
    #: Another witness claimed the lease first.
    TAKEN = "taken"
    #: No lease has this voucher.
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class VoucherClaim:
    """A claim's answer. `lease_id`, `granted` and `redeemed` are set only for the claimant."""

    status: ClaimStatus
    lease_id: uuid.UUID | None = None
    granted: Decimal | None = None
    redeemed: Decimal | None = None


@dataclass(frozen=True)
class Redemption:
    """What a witness has redeemed against one lease so far, and whether that is final.

    `final` means the witness has stopped honouring the voucher, so `total` will never grow.
    The ledger finalizes the lease only if it has also closed (spec 14 §6.2).
    """

    lease_id: uuid.UUID
    total: Decimal
    final: bool = False


async def claim_voucher(session: AsyncSession, voucher: str) -> VoucherClaim:
    """Claim `voucher` for the calling witness login (spec 14 §5 step 2).

    Raises:
        DBAPIError: The login may not claim vouchers (`insufficient_privilege`), or the
            ledger is unreachable.
    """
    async with session.begin():
        row = (
            await session.execute(
                text("SELECT * FROM ledger_voucher_claim(CAST(:voucher AS text))"),
                {"voucher": voucher},
            )
        ).one()
    return VoucherClaim(
        status=ClaimStatus(row.o_status),
        lease_id=row.o_lease_id,
        granted=row.o_granted,
        redeemed=row.o_redeemed,
    )


async def report_redemptions(
    session: AsyncSession, redemptions: Sequence[Redemption]
) -> list[bool]:
    """Report each lease's redeemed total, finalizing closed ones marked final (spec 14 §5).

    One transaction for the batch: a refused item refuses the whole report, so a witness never
    believes it has finalized a lease the ledger has not.

    Returns:
        For each redemption, in order, whether its lease has closed: the witness refuses its
        voucher from then on and reports it once more with `final=True`.

    Raises:
        DBAPIError: A total past the lease's grant or below zero (`invalid_parameter_value`), a
            lease this login did not claim (`insufficient_privilege`), or an unknown lease.
    """
    if not redemptions:
        return []
    async with session.begin():
        closed = (
            await session.execute(
                text(
                    "SELECT o_closed FROM ledger_witness_report(CAST(:ids AS uuid[]), "
                    "CAST(:totals AS numeric[]), CAST(:finals AS boolean[]))"
                ),
                {
                    "ids": [r.lease_id for r in redemptions],
                    "totals": [r.total for r in redemptions],
                    "finals": [r.final for r in redemptions],
                },
            )
        ).scalar_one()
    return [bool(flag) for flag in closed]
