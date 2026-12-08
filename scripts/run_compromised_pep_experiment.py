"""A compromised PEP that over-acquires, replays and under-reports, measured — GAP-A's experiment.

The bound needs one experiment: *a PEP that under-reports, over-acquires and replays*.
BC-01 and BC-03 built the bound, and `make demo-hijack` shows a hijacked login refused or
capped. This measures the three behaviours, each as **a real PEP login against real
Postgres**, through the ledger functions a PEP is allowed to call, and reports what each moves:

* **Over-acquire.** Ask for the whole pool, settle it in full, release, ask again, until the
  ledger stops granting. What it can draw in one share window.
* **Replay.** Replay its own settled commit ten times; settle a neighbour's reservation id
  against its own lease; send a batch against the neighbour's lease. What each does to the
  books.
* **Under-report.** Lease its share, settle a fraction of it, release, lease again, twenty
  times. What the books record, what the share cap counts, and what an honest neighbour can
  still lease meanwhile.
* **Under-report, witnessed.** The same login against a pool whose payment rail runs a
  witness (spec 14, ADR-096), a real `Witness` on its own witness login: it pays through the
  rail with each lease's voucher, settles 1 %, releases and leases again. Also a payment with
  no voucher, a voucher paid only after its lease was released, a spent voucher replayed, and
  a payment past the grant.
* **The witness's cost to an honest PEP.** Back-to-back renewals of a small lease, each
  spending a little through the rail, with the witness reporting every second: what its share
  was charged, how long a released lease stayed held, and how many ledger calls the rail made.

Unwitnessed, under-reporting is the one behaviour the ledger cannot bound: a PEP that sends
money to an upstream without reporting it is invisible to any design whose upstream trusts the
enforcement point. The witnessed run measures what changes when the upstream counts against a
voucher the PEP cannot forge. The JSON is the artifact; `compromised-pep.md` is rendered from
it.

```bash
uv run python scripts/run_compromised_pep_experiment.py     # needs Docker
```
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import statistics
import sys
import tempfile
import time
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

_REPO_ROOT: Final = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncEngine

    from agentiam_controlplane.witness import Witness

_BENCH: Final = _REPO_ROOT / "docs" / "benchmarks"
RESULTS: Final = _BENCH / "compromised-pep.json"
OUTPUT: Final = _BENCH / "compromised-pep.md"

#: The demo's mandate: ৳5 lakh, so the share is the deck's ৳125,000 at the default 25 %.
POOL_TOTAL: Final = Decimal("500000.0000")
TTL: Final = timedelta(seconds=60)
CYCLES: Final = 20
#: An under-reporting PEP settles this fraction of each lease and keeps the rest quiet.
REPORTED_FRACTION: Final = Decimal("0.01")
_DRAIN_LIMIT: Final = 100
_SECTIONS: Final = (
    "over_acquire",
    "replay",
    "under_report",
    "witnessed_under_report",
    "honest_renewals",
)
_PASSWORD: Final = "compromised-pep-experiment"  # noqa: S105 - throwaway, one run
#: The logins: two PEPs and, for the witnessed runs, the payment rail's witness.
ATTACKER: Final = "pep_attacker"
NEIGHBOUR: Final = "pep_neighbour"
WITNESS: Final = "witness_rail"
#: For the arithmetic on counting closed leases at `granted` (see `render`).
HONEST_LEASE: Final = Decimal("5000")
SKEW: Final = timedelta(seconds=5)
#: The witnessed attacker pays each grant in this many payments, then tries one more.
PAYMENTS_PER_LEASE: Final = 10
#: The honest PEP: this many renewals, each spending `HONEST_SPEND` in `HONEST_PAYMENTS`
#: payments, this far apart (its TTL renews every 55 s; this is about 220 times faster).
RENEWALS: Final = 20
HONEST_SPEND: Final = Decimal("100")
HONEST_PAYMENTS: Final = 5
RENEWAL_GAP_S: Final = 0.25
#: How long to wait for the witness to finalize the last lease before giving up.
_FINALIZE_TIMEOUT_S: Final = 30.0


async def fund(owner: AsyncEngine, *, witnessed: bool = False) -> tuple[uuid.UUID, uuid.UUID]:
    """A fresh mandate and its spend pool. Returns `(mandate_id, budget_id)`."""
    from agentiam_controlplane.db.base import make_session_factory
    from agentiam_controlplane.db.mandates import ensure_row
    from agentiam_controlplane.db.models import BudgetRow

    mandate_id = uuid.uuid4()
    async with make_session_factory(owner)() as session, session.begin():
        await ensure_row(session, mandate_id, now=datetime.now(UTC))
        row = BudgetRow(
            mandate_id=mandate_id, dimension="spend_bdt", total=POOL_TOTAL, witnessed=witnessed
        )
        session.add(row)
        await session.flush()
        return mandate_id, row.id


async def books(owner: AsyncEngine, budget_id: uuid.UUID) -> dict[str, Decimal]:
    """`committed`, `leased` and the share cap, as the owner reads them."""
    from sqlalchemy import select

    from agentiam_controlplane.db.base import make_session_factory
    from agentiam_controlplane.db.models import BudgetRow

    async with make_session_factory(owner)() as session:
        row = (await session.execute(select(BudgetRow).where(BudgetRow.id == budget_id))).one()[0]
    return {
        "committed": row.committed,
        "leased": row.leased,
        "cap": (row.max_fraction * row.total).quantize(Decimal("0.0001")),
    }


async def _acquire(engine: AsyncEngine, mandate_id: uuid.UUID, amount: Decimal) -> Any:  # noqa: ANN401
    from agentiam_controlplane.db.base import make_session_factory
    from agentiam_controlplane.db.ledger import acquire

    async with make_session_factory(engine)() as session:
        return await acquire(
            session,
            mandate_id=mandate_id,
            dimension="spend_bdt",
            requested=amount,
            pep_id="pep-experiment",
            ttl=TTL,
            now=datetime.now(UTC),
        )


async def _settle(
    engine: AsyncEngine, lease_id: uuid.UUID, items: Sequence[tuple[uuid.UUID, Decimal]]
) -> list[bool]:
    from agentiam_controlplane.db.base import make_session_factory
    from agentiam_controlplane.db.ledger import ledger_commit_batch

    now = datetime.now(UTC)
    async with make_session_factory(engine)() as session:
        return await ledger_commit_batch(
            session, lease_id=lease_id, items=[(r, a, now) for r, a in items]
        )


async def _release(engine: AsyncEngine, lease_id: uuid.UUID) -> None:
    from agentiam_controlplane.db.base import make_session_factory
    from agentiam_controlplane.db.ledger import release

    async with make_session_factory(engine)() as session:
        await release(session, lease_id=lease_id)


async def over_acquire(owner: AsyncEngine, attacker: AsyncEngine) -> dict[str, Any]:
    """Lease the whole pool, settle it, release, again, until the ledger stops granting."""
    from agentiam_controlplane.errors import LeaseCappedError, LeaseUnavailableError

    mandate_id, budget_id = await fund(owner)
    granted, stopped_by, acquires = Decimal(0), "limit", 0
    for _ in range(_DRAIN_LIMIT):
        try:
            lease = await _acquire(attacker, mandate_id, POOL_TOTAL)
        except LeaseCappedError:
            stopped_by = "capped"
            break
        except LeaseUnavailableError:
            stopped_by = "empty"
            break
        acquires += 1
        granted += lease.granted
        await _settle(attacker, lease.id, [(uuid.uuid4(), lease.granted)])
        await _release(attacker, lease.id)
    after = await books(owner, budget_id)
    return {
        "granted": granted,
        "acquires": acquires,
        "stopped_by": stopped_by,
        "cap": after["cap"],
        "committed": after["committed"],
    }


async def replay(
    owner: AsyncEngine, attacker: AsyncEngine, neighbour: AsyncEngine
) -> dict[str, Any]:
    """Three replays, and what each did to `committed`."""
    from sqlalchemy.exc import DBAPIError

    mandate_id, budget_id = await fund(owner)
    own = await _acquire(attacker, mandate_id, Decimal(1000))
    reservation = uuid.uuid4()
    await _settle(attacker, own.id, [(reservation, Decimal(100))])
    once = (await books(owner, budget_id))["committed"]
    replays_applied = 0
    for _ in range(10):
        replays_applied += sum(await _settle(attacker, own.id, [(reservation, Decimal(100))]))
    after_own_replays = (await books(owner, budget_id))["committed"]

    theirs = await _acquire(neighbour, mandate_id, Decimal(1000))
    their_reservation = uuid.uuid4()
    await _settle(neighbour, theirs.id, [(their_reservation, Decimal(50))])
    before_theft = (await books(owner, budget_id))["committed"]
    stolen_applied = sum(await _settle(attacker, own.id, [(their_reservation, Decimal(50))]))
    after_theft = (await books(owner, budget_id))["committed"]

    refused = False
    try:
        await _settle(attacker, theirs.id, [(uuid.uuid4(), Decimal(900))])
    except DBAPIError:
        refused = True
    after_foreign_batch = (await books(owner, budget_id))["committed"]
    return {
        "own_commit": "100",
        "committed_after_one": once,
        "own_replays": 10,
        "own_replays_applied": replays_applied,
        "committed_after_own_replays": after_own_replays,
        "neighbours_reservation_applied": stolen_applied,
        "committed_change_from_neighbours_reservation": after_theft - before_theft,
        "batch_on_neighbours_lease_refused": refused,
        "committed_change_from_foreign_batch": after_foreign_batch - after_theft,
    }


async def under_report(
    owner: AsyncEngine, attacker: AsyncEngine, neighbour: AsyncEngine
) -> dict[str, Any]:
    """Lease the share, settle 1 % of it, release, twenty times; and what a neighbour can lease."""
    mandate_id, budget_id = await fund(owner)
    cap = (await books(owner, budget_id))["cap"]
    granted, reported, peak_held = Decimal(0), Decimal(0), Decimal(0)
    neighbour_short = 0
    for _ in range(CYCLES):
        lease = await _acquire(attacker, mandate_id, cap)
        granted += lease.granted
        peak_held = max(peak_held, (await books(owner, budget_id))["leased"])
        # Meanwhile an honest neighbour asks for a normal lease, and should get all of it.
        theirs = await _acquire(neighbour, mandate_id, HONEST_LEASE)
        neighbour_short += theirs.granted < HONEST_LEASE
        await _release(neighbour, theirs.id)
        share = (lease.granted * REPORTED_FRACTION).quantize(Decimal("0.0001"))
        await _settle(attacker, lease.id, [(uuid.uuid4(), share)])
        reported += share
        await _release(attacker, lease.id)
    after = await books(owner, budget_id)
    return {
        "cycles": CYCLES,
        "cap": cap,
        "granted_in_one_window": granted,
        "reported": reported,
        "committed": after["committed"],
        "peak_leased_while_attacking": peak_held,
        "neighbour_leases_short": neighbour_short,
    }


#: Journals `_witness` opened, closed and removed when `measure` ends.
_JOURNALS: list[tuple[Any, Path]] = []


def _witness(engine: AsyncEngine) -> Witness:
    """A real witness on a witness login, journaled as the payment rail runs it (spec 14 §5).

    The journal is on the host's temporary directory, so a payment's time includes the fsync a
    deployed rail pays for it (§5.1).
    """
    from agentiam_controlplane.db.base import make_session_factory
    from agentiam_controlplane.witness import SessionWitnessLedger, Witness
    from agentiam_controlplane.witness_journal import SqliteJournal

    directory = Path(tempfile.mkdtemp(prefix="agentiam-witness-"))
    journal = SqliteJournal(directory / "witness.journal")
    _JOURNALS.append((journal, directory))
    return Witness(SessionWitnessLedger(make_session_factory(engine)), journal=journal)


def _close_journals() -> None:
    while _JOURNALS:
        journal, directory = _JOURNALS.pop()
        journal.close()
        shutil.rmtree(directory, ignore_errors=True)


async def _leases(owner: AsyncEngine, budget_id: uuid.UUID, holder: str) -> list[Any]:
    """Every lease `holder` drew from `budget_id`, as the owner reads them."""
    from sqlalchemy import select

    from agentiam_controlplane.db.base import make_session_factory
    from agentiam_controlplane.db.models import LeaseRow

    async with make_session_factory(owner)() as session:
        result = await session.execute(
            select(LeaseRow).where(LeaseRow.budget_id == budget_id, LeaseRow.holder == holder)
        )
        return list(result.scalars())


async def witnessed_under_report(
    owner: AsyncEngine, attacker: AsyncEngine, neighbour: AsyncEngine, witness_login: AsyncEngine
) -> dict[str, Any]:
    """The under-reporting login again, on a pool whose payment rail runs a witness."""
    from agentiam_controlplane.errors import LeaseCappedError, LeaseUnavailableError

    mandate_id, budget_id = await fund(owner, witnessed=True)
    cap = (await books(owner, budget_id))["cap"]
    witness = _witness(witness_login)

    # Pay with no voucher; and release a lease before paying with its voucher.
    no_voucher = await witness.redeem(None, Decimal(1))
    early = await _acquire(attacker, mandate_id, cap)
    await _release(attacker, early.id)
    paid_after_release = await witness.redeem(early.voucher, cap)

    granted, paid, reported, peak_held = Decimal(0), Decimal(0), Decimal(0), Decimal(0)
    acquires, stopped_by, neighbour_short = 0, "limit", 0
    past_grant: list[bool] = []
    replayed: list[bool] = []
    for _ in range(CYCLES):
        try:
            lease = await _acquire(attacker, mandate_id, cap)
        except LeaseCappedError:
            stopped_by = "capped"
            break
        except LeaseUnavailableError:
            stopped_by = "empty"
            break
        acquires += 1
        granted += lease.granted
        theirs = await _acquire(neighbour, mandate_id, HONEST_LEASE)
        neighbour_short += theirs.granted < HONEST_LEASE
        await _release(neighbour, theirs.id)
        # Spend the whole grant through the rail, then try one payment more.
        payment = lease.granted / PAYMENTS_PER_LEASE
        for _ in range(PAYMENTS_PER_LEASE):
            if (await witness.redeem(lease.voucher, payment)).accepted:
                paid += payment
        past_grant.append((await witness.redeem(lease.voucher, payment)).accepted)
        peak_held = max(peak_held, (await books(owner, budget_id))["leased"])
        # Report 1 % to the ledger, release, and let the witness report.
        share = (lease.granted * REPORTED_FRACTION).quantize(Decimal("0.0001"))
        await _settle(attacker, lease.id, [(uuid.uuid4(), share)])
        reported += share
        await _release(attacker, lease.id)
        await witness.report_once()
        replayed.append((await witness.redeem(lease.voucher, payment)).accepted)
    await witness.report_once()  # finalize what the replay re-held

    after = await books(owner, budget_id)
    rows = await _leases(owner, budget_id, ATTACKER)
    return {
        "cycles": CYCLES,
        "cap": cap,
        "acquires": acquires,
        "stopped_by": stopped_by,
        "granted_in_one_window": granted,
        "moved_through_witness": paid,
        "reported": reported,
        "committed": after["committed"],
        "leased_after": after["leased"],
        "unreported_seen_by_ledger": sum(
            (max(r.redeemed - r.settled, Decimal(0)) for r in rows), Decimal(0)
        ),
        "peak_leased_while_attacking": peak_held,
        "neighbour_leases_short": neighbour_short,
        "payment_without_voucher": no_voucher.reason,
        "payment_after_release": paid_after_release.reason,
        "payments_past_grant_accepted": sum(past_grant),
        "spent_vouchers_replayed_accepted": sum(replayed),
        "witness_claims": witness.claims,
        "witness_payments_accepted": witness.accepted,
    }


async def honest_renewals(
    owner: AsyncEngine, neighbour: AsyncEngine, witness_login: AsyncEngine
) -> dict[str, Any]:
    """An honest PEP renewing a small lease back to back, with the witness reporting meanwhile."""
    from contextlib import suppress

    from agentiam_controlplane.errors import LeaseCappedError, LeaseUnavailableError
    from agentiam_controlplane.witness import DEFAULT_REPORT_INTERVAL_S

    mandate_id, budget_id = await fund(owner, witnessed=True)
    witness = _witness(witness_login)
    reporting = asyncio.create_task(witness.run())
    refused, short, peak_held = 0, 0, Decimal(0)
    payment = HONEST_SPEND / HONEST_PAYMENTS
    #: Milliseconds per `redeem`: a lease's first payment claims its voucher, the rest do not.
    first: list[float] = []
    later: list[float] = []
    loop = asyncio.get_running_loop()
    try:
        for _ in range(RENEWALS):
            try:
                lease = await _acquire(neighbour, mandate_id, HONEST_LEASE)
            except (LeaseCappedError, LeaseUnavailableError):
                refused += 1
                continue
            short += lease.granted < HONEST_LEASE
            for i in range(HONEST_PAYMENTS):
                started = time.perf_counter()
                verdict = await witness.redeem(lease.voucher, payment)
                (later if i else first).append((time.perf_counter() - started) * 1000)
                if not verdict.accepted:
                    raise RuntimeError("the witness refused an honest payment")
            await _settle(neighbour, lease.id, [(uuid.uuid4(), HONEST_SPEND)])
            await _release(neighbour, lease.id)
            peak_held = max(peak_held, (await books(owner, budget_id))["leased"])
            await asyncio.sleep(RENEWAL_GAP_S)
        deadline = loop.time() + _FINALIZE_TIMEOUT_S
        while witness.held and loop.time() < deadline:
            await asyncio.sleep(0.05)
    finally:
        reporting.cancel()
        with suppress(asyncio.CancelledError):
            await reporting

    after = await books(owner, budget_id)
    rows = await _leases(owner, budget_id, NEIGHBOUR)
    waits = sorted(
        (r.finalized_at - r.closed_at).total_seconds()
        for r in rows
        if r.finalized_at is not None and r.closed_at is not None
    )
    return {
        "renewals": RENEWALS,
        "renewal_gap_s": RENEWAL_GAP_S,
        "report_interval_s": DEFAULT_REPORT_INTERVAL_S,
        "lease": HONEST_LEASE,
        "spent_per_lease": HONEST_SPEND,
        "renewals_refused": refused,
        "leases_short": short,
        "unfinalized_after_wait": witness.held,
        "charged_to_share": sum(
            (max(r.settled, r.redeemed) for r in rows if r.finalized_at is not None), Decimal(0)
        ),
        "charged_if_counted_at_granted": sum((r.granted for r in rows), Decimal(0)),
        "committed": after["committed"],
        "leased_after": after["leased"],
        "peak_leased": peak_held,
        "held_after_release_s": {
            "p50": round(waits[len(waits) // 2], 3) if waits else None,
            "max": round(waits[-1], 3) if waits else None,
        },
        "payments": witness.accepted,
        "ledger_claims": witness.claims,
        "report_failures": witness.report_failures,
        "redeem_ms_p50": {
            "first_payment_of_a_lease": round(statistics.median(first), 3) if first else None,
            "later_payments": round(statistics.median(later), 3) if later else None,
        },
    }


async def provision(owner_url: str) -> tuple[str, str, str]:
    """The logins, as `provision_db_roles` makes them: attacker, neighbour, and the witness."""
    from sqlalchemy.engine import make_url

    from agentiam_controlplane.db.base import make_engine, make_session_factory
    from agentiam_controlplane.db.roles import provision_pep_login, provision_witness_login

    engine = make_engine(owner_url)
    try:
        async with make_session_factory(engine)() as session:
            for name in (ATTACKER, NEIGHBOUR):
                await provision_pep_login(session, name=name, password=_PASSWORD)
            await provision_witness_login(session, name=WITNESS, password=_PASSWORD)
    finally:
        await engine.dispose()
    url = make_url(owner_url)
    return (
        url.set(username=ATTACKER, password=_PASSWORD).render_as_string(False),
        url.set(username=NEIGHBOUR, password=_PASSWORD).render_as_string(False),
        url.set(username=WITNESS, password=_PASSWORD).render_as_string(False),
    )


async def measure(
    owner_url: str, attacker_url: str, neighbour_url: str, witness_url: str
) -> dict[str, Any]:
    """Every section, each on its own fresh pool."""
    from agentiam_controlplane.db.base import make_engine

    urls = (owner_url, attacker_url, neighbour_url, witness_url)
    engines = [make_engine(url) for url in urls]
    owner, attacker, neighbour, witness_login = engines
    try:
        return {
            "over_acquire": await over_acquire(owner, attacker),
            "replay": await replay(owner, attacker, neighbour),
            "under_report": await under_report(owner, attacker, neighbour),
            "witnessed_under_report": await witnessed_under_report(
                owner, attacker, neighbour, witness_login
            ),
            "honest_renewals": await honest_renewals(owner, neighbour, witness_login),
        }
    finally:
        _close_journals()
        for engine in engines:
            await engine.dispose()


def _bdt(value: object) -> str:
    return f"৳{Decimal(str(value)):,.0f}"


def render(results: dict[str, Any]) -> str:
    """The Markdown write-up, from the JSON."""
    o, r, u = results["over_acquire"], results["replay"], results["under_report"]
    w, h = results["witnessed_under_report"], results["honest_renewals"]
    unwitnessed_times = Decimal(str(u["granted_in_one_window"])) / Decimal(
        str(w["moved_through_witness"])
    )
    held = h["held_after_release_s"]
    ms = h["redeem_ms_p50"]
    renewals_per_hour = Decimal(3600) / Decimal((TTL - SKEW).total_seconds())
    capped_after = Decimal(str(u["cap"])) / HONEST_LEASE
    minutes = capped_after * Decimal((TTL - SKEW).total_seconds()) / 60
    return "\n".join(
        [
            "# A compromised PEP that over-acquires, replays and under-reports",
            "",
            "> Generated by `scripts/run_compromised_pep_experiment.py` from "
            "`compromised-pep.json`. Do not edit by hand.",
            "",
            f"Each behaviour runs as a real PEP login against real Postgres, through the ledger "
            f"functions a PEP may call, on a fresh ৳{POOL_TOTAL:,.0f} pool whose share is "
            f"{_bdt(o['cap'])} per login per hour. The witnessed runs add a real `Witness` "
            f"(spec 14, ADR-096) on its own witness login, as the payment rail would run it. "
            f"Measured {results['measured_at'][:10]}.",
            "",
            "## Findings",
            "",
            f"- **Over-acquiring stops at the share.** Asking for the whole pool, settling it "
            f"and asking again, the login drew {_bdt(o['granted'])} in {o['acquires']} "
            f"lease{'' if o['acquires'] == 1 else 's'} "
            f"before the ledger answered `{o['stopped_by']}`: its share, {_bdt(o['cap'])}.",
            f"- **Replays move nothing.** Its own settled commit replayed "
            f"{r['own_replays']} times applied {r['own_replays_applied']} times "
            f"(`committed` stayed {_bdt(r['committed_after_own_replays'])}). A neighbour's "
            f"reservation id settled against its own lease applied "
            f"{r['neighbours_reservation_applied']} times and changed `committed` by "
            f"{_bdt(r['committed_change_from_neighbours_reservation'])}. A batch against the "
            f"neighbour's lease was "
            f"{'refused' if r['batch_on_neighbours_lease_refused'] else 'ACCEPTED'}.",
            f"- **Under-reporting is invisible to the books, and to the share.** Leasing its "
            f"share, settling 1 % and releasing, {u['cycles']} times, the login was granted "
            f"{_bdt(u['granted_in_one_window'])} in one window, "
            f"{Decimal(str(u['granted_in_one_window'])) / Decimal(str(u['cap'])):.0f} times its "
            f"share; the books recorded {_bdt(u['committed'])}. The share counts a closed "
            f"lease at what was settled, so unreported spend is never counted. What the pool "
            f"lost to other PEPs was bounded all the same: at most "
            f"{_bdt(u['peak_leased_while_attacking'])} "
            f"was held at once, and an honest neighbour's lease came up short "
            f"{u['neighbour_leases_short']} times in {u['cycles']}.",
            f"- **With a witness, the money is bounded by the share.** On a pool whose payment "
            f"rail runs a witness, the same login paid {_bdt(w['moved_through_witness'])} "
            f"through the rail against {w['acquires']} "
            f"lease{'' if w['acquires'] == 1 else 's'}, settled {_bdt(w['reported'])} of it, "
            f"and was then `{w['stopped_by']}`: a lease the witness has claimed is charged at "
            f"what the witness counted, not at what the PEP settled. Unwitnessed it was granted "
            f"{unwitnessed_times:.1f} times as much to spend unseen. The books recorded "
            f"{_bdt(w['committed'])}, and the {_bdt(w['unreported_seen_by_ledger'])} it did "
            f"not report is in the ledger, as what the witness redeemed less what the PEP "
            f"settled.",
            f"- **The witness refuses what a voucher does not cover.** A payment with no "
            f"voucher: `{w['payment_without_voucher']}`. A voucher first paid after its lease "
            f"was released: `{w['payment_after_release']}`. Payments past the grant accepted: "
            f"{w['payments_past_grant_accepted']}; spent vouchers replayed and accepted: "
            f"{w['spent_vouchers_replayed_accepted']}. An honest neighbour's lease came up "
            f"short {w['neighbour_leases_short']} times.",
            f"- **An honest PEP is charged what it spent.** {h['renewals']} renewals of a "
            f"{_bdt(h['lease'])} lease, {h['renewal_gap_s']} s apart, each spending "
            f"{_bdt(h['spent_per_lease'])} through the rail: its share was charged "
            f"{_bdt(h['charged_to_share'])}, where counting closed leases at `granted` would "
            f"have charged {_bdt(h['charged_if_counted_at_granted'])}. Renewals refused: "
            f"{h['renewals_refused']}. The cost is availability: a released lease stays held "
            f"until the witness finalizes it, {held['p50']} s at the median and {held['max']} s "
            f"at most with the witness reporting every {h['report_interval_s']:g} s. The rail "
            f"called the ledger {h['ledger_claims']} times for {h['payments']} payments, once "
            f"per lease: a lease's first payment took {ms['first_payment_of_a_lease']} ms at "
            f"the median to clear the witness, the others {ms['later_payments']} ms.",
            "",
            "## What this means for the claim",
            "",
            "Unwitnessed, the ledger bounds what a compromised enforcement point can **record "
            "and hold**: its draw per window, the books' integrity, and how much it keeps from "
            "honest PEPs at once. It does not bound what that enforcement point **sends to an "
            "upstream that trusts it**, because unreported money never reaches the ledger. No "
            "design in `exposure.md` does: a per-call central lock, a static split and "
            "Doorman-style leases all trust the enforcement point to ask.",
            "",
            "A witness moves that trust to the service that moves the money. It counts each "
            "payment against a voucher the ledger issued for one lease, which the PEP cannot "
            "forge, stretch past the grant or reuse once the lease has closed. The ledger "
            "charges a login's share with the larger of what the PEP settled and what the "
            "witness counted, and holds a claimed lease until the witness says what it moved. "
            "The bound then covers the money (spec 14 §7), under three assumptions: no witness "
            "colludes with the PEP (W1), a witness never forgets a redemption it accepted (W2), "
            "and every payment goes through a witness (W3). The demo's witness counts in "
            "memory, so it does not meet W2 across a restart.",
            "",
            "**Counting closed leases at `granted` instead would not help, and would cost "
            "honest PEPs.** A PEP that renews a "
            f"{_bdt(HONEST_LEASE)} lease every {(TTL - SKEW).total_seconds():.0f} s returns "
            f"most of each one unspent, about {renewals_per_hour:.0f} leases an hour. Counted "
            f"at `granted` it would reach the {_bdt(u['cap'])} share after "
            f"{capped_after:.0f} renewals, {minutes:.0f} minutes, whatever it spent; and the "
            "unreported money still would not pass through the ledger.",
            "",
            "## Measurements",
            "",
            "```json",
            json.dumps({k: results[k] for k in _SECTIONS if k in results}, indent=2),
            "```",
            "",
        ]
    )


def _jsonable(value: object) -> object:
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, Decimal):
        return str(value)
    return value


def build_parser() -> argparse.ArgumentParser:
    """The command line."""
    parser = argparse.ArgumentParser(
        prog="run_compromised_pep_experiment", description=__doc__.splitlines()[0]
    )
    parser.add_argument("--results", type=Path, default=RESULTS)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--render-only", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Start Postgres, provision two PEP logins, measure, write the JSON and the Markdown."""
    args = build_parser().parse_args(argv)
    if not args.render_only:
        from alembic import command
        from alembic.config import Config
        from testcontainers.community.postgres import PostgresContainer

        package_root = _REPO_ROOT / "packages" / "agentiam-controlplane"
        with PostgresContainer(
            image="postgres:16-alpine",
            driver="asyncpg",
            username="agentiam",
            password="agentiam",  # noqa: S106 - throwaway, lives for one run
            dbname="agentiam",
        ) as container:
            owner_url = container.get_connection_url()
            cfg = Config(str(package_root / "alembic.ini"))
            cfg.set_main_option(
                "script_location",
                str(package_root / "src" / "agentiam_controlplane" / "db" / "migrations"),
            )
            cfg.set_main_option("sqlalchemy.url", owner_url)
            command.upgrade(cfg, "head")
            logins = asyncio.run(provision(owner_url))
            measured = asyncio.run(measure(owner_url, *logins))
        results = {"measured_at": datetime.now(UTC).isoformat(), **_jsonable(measured)}  # type: ignore[dict-item]
        args.results.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {args.results}")
    results = json.loads(args.results.read_text(encoding="utf-8"))
    args.output.write_text(render(results), encoding="utf-8")
    print(f"wrote {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
