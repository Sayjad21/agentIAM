"""A lease is not released while settlements against it are still queued — CH-6, spec 04 §4.5.

`LeasePool._release` drains the settlement queue first (gap 38), but `drain()` stops at the
first batch the ledger does not take. Under CH-6's 10 % response loss one failure is ordinary,
and the pool then released a lease with settlements still queued: `RELEASE` returned spent
money to the pool and the settlements, arriving at a closed lease, were refused. Measured in the
first CH-6 run: ৳3,000 paid, ৳2,340 in the books. With `owes`, the pool drains again until
nothing is owed, bounded as `_settled` is; and keeps the lease to expire, rather than release it
owing.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from agentiam_core.models import BudgetDimension
from agentiam_pep.lease import CommitOutcome
from agentiam_pep.pool import LeasePool, PoolSettings
from agentiam_pep.settlement import SettlementQueue
from tests.unit.test_pep_pool import MANDATE, NOW, FakeLedger

SPEND = BudgetDimension.SPEND_BDT


def _pool(ledger: FakeLedger, owes: object, drains: list[int], **over: object) -> LeasePool:
    async def before_release() -> None:
        drains.append(1)

    settings = PoolSettings(
        pep_id="pep-1",
        lease_size=Decimal(100),
        ttl=timedelta(seconds=60),
        skew=timedelta(seconds=5),
        retire_wait=over.pop("retire_wait", timedelta(seconds=30)),  # type: ignore[arg-type]
    )
    return LeasePool(
        ledger,
        settings,
        mandate_id=MANDATE,
        now=lambda: NOW,
        before_release=before_release,
        owes=owes,  # type: ignore[arg-type]
    )


async def test_the_release_waits_until_nothing_is_owed() -> None:
    ledger = FakeLedger()
    owed = {"left": 3}

    def owes(_lease_id: uuid.UUID) -> bool:
        owed["left"] -= 1
        return owed["left"] >= 0

    drains: list[int] = []
    pool = _pool(ledger, owes, drains)
    await pool.prime(SPEND)
    await pool.aclose()

    assert len(ledger.released) == 1
    assert len(drains) == 4  # the first drain, then once more for each time something was owed
    assert (pool.owed_at_release, pool.kept_owing) == (1, 0)


async def test_a_lease_still_owed_at_the_bound_is_kept_not_released() -> None:
    ledger = FakeLedger()
    drains: list[int] = []
    pool = _pool(ledger, lambda _lease_id: True, drains, retire_wait=timedelta(milliseconds=50))
    await pool.prime(SPEND)
    await pool.aclose()

    assert ledger.released == [], "released with settlements still queued against it"
    assert (pool.owed_at_release, pool.kept_owing) == (1, 1)


async def test_without_owes_the_release_follows_the_drain_as_before() -> None:
    ledger = FakeLedger()
    drains: list[int] = []
    pool = _pool(ledger, None, drains)
    await pool.prime(SPEND)
    await pool.aclose()

    assert (len(drains), len(ledger.released)) == (1, 1)
    assert pool.owed_at_release == 0


class _Sink:
    def __init__(self) -> None:
        self.fail = True

    async def commit(self, batch: object) -> list[bool]:
        if self.fail:
            raise ConnectionError("the response was lost")
        return [True] * len(batch)  # type: ignore[arg-type]


@pytest.mark.parametrize("fails_first", [True, False])
async def test_the_queue_says_what_it_owes_per_lease(fails_first: bool) -> None:
    sink = _Sink()
    sink.fail = fails_first
    queue = SettlementQueue(sink, now=lambda: datetime.now(UTC))
    owed, other = uuid.uuid4(), uuid.uuid4()
    queue.enqueue(
        CommitOutcome(
            reservation_id=uuid.uuid4(), lease_id=owed, amount=Decimal(10), escalated=False
        ),
        now=NOW,
    )
    assert queue.owes(owed)
    assert not queue.owes(other)
    await queue.flush()
    assert queue.owes(owed) is fails_first
