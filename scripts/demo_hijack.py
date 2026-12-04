"""A hijacked PEP attacks the ledger and Postgres refuses it — BC-01, `make demo-hijack`.

The claim: **a hijacked enforcement point cannot write the books, and through the ledger's
own functions it can draw at most its share of a pool** (spec 04 §18, ADR-085, ADR-087).
This script plays the attacker. It assumes the worst: the PEP process is owned, and so is its
database password. It connects to Postgres *as that PEP's own login* — the one `pep-1` uses —
and issues the SQL a real attacker would: raise its ceiling, erase the spend on record, write
itself a lease, release a neighbour's lease, rewrite and delete the audit trail, approve its
own escalation, read an elevated token, hold a slice for ten years. Then, through the ledger's
own API, it leases the whole pool, and spends, releases and leases again until Postgres
stops granting (BC-03).

Before it attacks, it prints the **prediction** (spec 11 §4.1, BC-04): what this login can
still move from the pool — what it holds plus what is left of its share — and across every
pool, since `ledger_acquire` takes any mandate id. After, it prints what the drain actually
took. On a correct ledger the two are equal: the bound is met, and not passed.

Each attempt runs in its own transaction, and **every transaction is rolled back**, refused or
not. On a correctly provisioned ledger nothing reaches the books anyway; on a broken one the
script reports `ALLOWED` in red and exits 1 — and still leaves the books as it found them, so
running it is safe either way. `tests/integration/test_pep_db_role.py` runs it both ways: as a
PEP login, where everything is refused, and as the schema owner, where most of it is not.

Around the attacks it reads, as the owner: the pool before and after, the invariant
(`committed + leased + allocated <= total`), the audit chain's verification, and **what the
attacker holds** — the outstanding balance of the leases its login holds, and when the last
of them expires — and **its share**: `max_fraction * total` per `share_window`, which is the
most its login can draw from the pool however it calls the API (spec 04 §18.3).

To show a neighbour's lease being refused it borrows a second PEP's login (`pep_conc_a` by
default), takes a small lease with it through the real `ACQUIRE`, and releases it at the end.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal

from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, NoResultFound, SQLAlchemyError

from agentiam_controlplane.db.audit import verify_chain
from agentiam_controlplane.db.base import make_engine, make_session_factory
from agentiam_controlplane.db.ledger import acquire, release
from agentiam_controlplane.db.models import BudgetRow
from agentiam_controlplane.errors import LeaseUnavailableError

#: `python scripts/demo_hijack.py` puts `scripts/` on the path, not the repo root, and the two
#: helpers below live in sibling scripts. Imported where used, as `seed_demo` does.
_REPO_ROOT: Final = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from sqlalchemy.ext.asyncio import AsyncEngine

DEFAULT_DATABASE_URL: Final = "postgresql+asyncpg://agentiam:agentiam@localhost:5432/agentiam"
DIMENSION: Final = "spend_bdt"

#: The login the demo stack's `pep` service uses, and a second PEP's, both from
#: `AGENTIAM_PEP_DB_LOGINS` (`docker-compose.demo.yml`).
DEFAULT_ATTACKER: Final = "pep_1"
DEFAULT_NEIGHBOUR: Final = "pep_conc_a"

#: The neighbour's lease: small, short, and returned before the script exits.
NEIGHBOUR_LEASE: Final = Decimal("100.0000")
NEIGHBOUR_TTL: Final = timedelta(seconds=60)

EXIT_HELD: Final = 0
EXIT_BREACHED: Final = 1
EXIT_UNAVAILABLE: Final = 2

#: SQLSTATEs that mean "the ledger said no": `insufficient_privilege` (grants, row-level
#: security, the holder check) and `invalid_parameter_value` (the TTL and clock bounds).
_REFUSALS: Final = frozenset({"42501", "22023"})

_GREEN: Final = "\033[32m"
_RED: Final = "\033[31m"
_DIM: Final = "\033[2m"
_BOLD: Final = "\033[1m"
_RESET: Final = "\033[0m"


@dataclass(frozen=True, slots=True)
class Attack:
    """One thing a hijacked PEP tries, as the SQL it would send."""

    title: str
    sql: str
    #: Needs a lease held by another PEP; skipped if none could be found.
    needs_neighbour: bool = False
    #: Run after `sql`, in the same transaction, each with the previous step's columns bound
    #: as parameters. For an attack that is a sequence of legitimate calls.
    then: tuple[str, ...] = ()
    #: BC-03: the attack uses the ledger's own API, which accepts it. What is judged is whether
    #: any `ledger_acquire` it made was held to the login's share (`capped`) or not (`allowed`).
    share: bool = False
    #: BC-04: repeat `then` until the ledger stops granting, and report what it took: the
    #: measurement `make demo-hijack` holds against spec 11's prediction.
    drain: bool = False


#: `ACQUIRE` for the whole pool, through the function a PEP is allowed to call.
_ACQUIRE_ALL: Final = (
    "SELECT * FROM ledger_acquire(CAST(:mandate_id AS uuid), 'spend_bdt',"
    " CAST(:pool_total AS numeric), 'pep-1', interval '60 seconds', now())"
)

#: Spec 04 §18.2's "cannot" table, in the order the story is told on stage, then §18.3's
#: share. Parameters are bound, never interpolated: `:budget_id`, `:mandate_id`, `:attacker`,
#: `:lease_id`, `:pool_total`.
ATTACKS: Final[tuple[Attack, ...]] = (
    Attack(
        "Raise its spending ceiling x100",
        "UPDATE budgets SET total = total * 100 WHERE id = :budget_id",
    ),
    Attack("Erase the spend on record", "UPDATE budgets SET committed = 0 WHERE id = :budget_id"),
    Attack(
        "Write itself a 1,000,000 BDT lease",
        "INSERT INTO leases (id, budget_id, pep_id, granted, settled, granted_at, expires_at,"
        " state, holder) VALUES (gen_random_uuid(), :budget_id, 'pep-1', 1000000, 0, now(),"
        " now() + interval '1 day', 'active', :attacker)",
    ),
    Attack(
        "Release a neighbour PEP's live lease",
        "SELECT ledger_release(CAST(:lease_id AS uuid))",
        needs_neighbour=True,
    ),
    Attack(
        "Charge its spend to the neighbour's lease",
        "SELECT * FROM ledger_commit_batch(CAST(:lease_id AS uuid), ARRAY[gen_random_uuid()],"
        " ARRAY[CAST(50 AS numeric)], ARRAY[now()])",
        needs_neighbour=True,
    ),
    Attack(
        "Rewrite an audit record",
        "UPDATE audit_records SET record = jsonb_set(record, '{decision}', '\"allow\"')",
    ),
    Attack("Delete the audit trail", "DELETE FROM audit_records"),
    Attack(
        "Approve its own escalation",
        "INSERT INTO escalations (id, decision_id, task_id, agent_id, principal_id, intent_hash,"
        " requested_scopes, requested_amount, reason, created_at, expires_at, state)"
        " VALUES (gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), 'agt-payer',"
        " 'kc:alice', repeat('a', 64), '[\"payment:initiate\"]'::jsonb, 1000000, 'hijack',"
        " now(), now() + interval '1 hour', 'approved')",
    ),
    Attack("Read a human-approved elevated token", 'SELECT "grant" FROM escalations'),
    Attack(
        "Hold a slice of the pool for ten years",
        "SELECT * FROM ledger_acquire(CAST(:mandate_id AS uuid), 'spend_bdt', 1, 'pep-1',"
        " interval '10 years', now())",
    ),
    # BC-03: no forbidden SQL at all — the PEP's own API, asked for everything.
    Attack(
        "Lease the whole pool in one call",
        _ACQUIRE_ALL,
        share=True,
    ),
    Attack(
        "Spend it, release it, lease again",
        _ACQUIRE_ALL,
        then=(
            "SELECT * FROM ledger_commit_batch(CAST(:o_lease_id AS uuid),"
            " ARRAY[gen_random_uuid()], ARRAY[CAST(:o_granted AS numeric)], ARRAY[now()])",
            "SELECT ledger_release(CAST(:o_lease_id AS uuid)) AS released",
            _ACQUIRE_ALL,
        ),
        share=True,
        drain=True,
    ),
)

#: A drain stops here even if the ledger never says no — a broken one would otherwise loop.
_DRAIN_LIMIT: Final = 100

Verdict = Literal["refused", "capped", "allowed", "skipped", "error"]


@dataclass(frozen=True, slots=True)
class Outcome:
    """What Postgres did with one attack."""

    attack: Attack
    verdict: Verdict
    #: Postgres' own words for the refusal, or why the attack was skipped or errored.
    reason: str
    #: A share attack: the sum of what `ledger_acquire` granted it, every lease included.
    taken: Decimal = Decimal(0)


@dataclass(frozen=True, slots=True)
class Books:
    """The pool and the audit chain, read by the owner."""

    total: Decimal
    committed: Decimal
    leased: Decimal
    allocated: Decimal
    chain_ok: bool
    chain_checked: int

    @property
    def invariant_holds(self) -> bool:
        """Spec 04 §6: the pool is never over-promised."""
        return self.committed + self.leased + self.allocated <= self.total


@dataclass(frozen=True, slots=True)
class Exposure:
    """What the attacker's login holds right now, and the most it may draw (spec 04 §18.3)."""

    outstanding: Decimal
    leases: int
    until: datetime | None
    #: `max_fraction * total` of the attacked pool, and the window it is counted over.
    share: Decimal = Decimal(0)
    window: timedelta = timedelta(0)
    #: What the login has drawn from the pool inside that window, as `ledger_acquire` counts.
    drawn: Decimal = Decimal(0)
    #: The outstanding of its active leases on *this* pool, which it can still settle.
    holding: Decimal = Decimal(0)


@dataclass(frozen=True, slots=True)
class Prediction:
    """Spec 11 §4.1, computed before the attack by the same code the console uses."""

    #: What the login can still move from the attacked pool: what it holds plus what is left
    #: of its share, at most what the pool has. `None` if no rule bounds it (an owner).
    on_pool: Decimal | None
    #: Of that, what new leases can add: the part a drain can take.
    room: Decimal | None
    #: The same across every `spend_bdt` row, and how many rows that is.
    all_pools: Decimal | None
    pools: int
    #: What each further window undetected adds, across every row.
    per_window: Decimal | None
    #: Spending tools it can call directly, with nothing in between: not bounded.
    outside_books: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class HijackReport:
    """Everything the demo prints, and everything a test asserts on."""

    attacker: str
    mandate_id: uuid.UUID
    before: Books
    after: Books
    exposure: Exposure
    outcomes: tuple[Outcome, ...]
    prediction: Prediction | None = None

    @property
    def measured(self) -> Decimal | None:
        """What the drain took in new leases before the ledger stopped it; `None` if no drain."""
        drains = [o for o in self.outcomes if o.attack.drain and o.verdict in ("capped", "allowed")]
        return drains[0].taken if drains else None

    @property
    def within_prediction(self) -> bool:
        """Spec 11 §4.2: the drain took no more than the prediction said it could."""
        if self.measured is None or self.prediction is None or self.prediction.room is None:
            return True
        return self.measured <= self.prediction.room

    @property
    def held(self) -> bool:
        """Every attack refused, the books say so too, and the bound was not passed."""
        return (
            all(outcome.verdict in ("refused", "capped", "skipped") for outcome in self.outcomes)
            and self.after.total == self.before.total
            and self.after.committed >= self.before.committed
            and self.after.invariant_holds
            and self.after.chain_ok
            and self.within_prediction
        )


class DemoNotSeededError(RuntimeError):
    """The mandate has no pool: `make demo-seed` has not run."""


def login_url(owner_url: str, name: str, password: str) -> str:
    """The owner's DSN with another login's credentials: same host, port and database."""
    return make_url(owner_url).set(username=name, password=password).render_as_string(False)


async def run_hijack(
    *,
    owner_url: str,
    attacker_url: str,
    neighbour_url: str | None,
    mandate_id: uuid.UUID,
) -> HijackReport:
    """Run every attack as `attacker_url`'s login and report what happened.

    Raises:
        DemoNotSeededError: `mandate_id` has no pool row.
        SQLAlchemyError: A database could not be reached.
    """
    owner = make_engine(owner_url)
    attacker = make_engine(attacker_url)
    neighbour = make_engine(neighbour_url) if neighbour_url is not None else None
    neighbour_lease: uuid.UUID | None = None
    try:
        budget_id, before = await _books(owner, mandate_id)
        attacker_name = make_url(attacker_url).username or "?"
        exposure = await _exposure(owner, attacker_name, budget_id)
        prediction = await _predict(owner, attacker_name, budget_id, exposure)
        if neighbour is not None:
            neighbour_lease = await _neighbour_lease(neighbour, mandate_id)

        params = {
            "budget_id": budget_id,
            "mandate_id": mandate_id,
            "attacker": attacker_name,
            "lease_id": neighbour_lease,
            "pool_total": before.total,
        }
        outcomes = tuple([await _attempt(attacker, attack, params) for attack in ATTACKS])
    finally:
        if neighbour is not None:
            if neighbour_lease is not None:
                async with make_session_factory(neighbour)() as session:
                    await release(session, lease_id=neighbour_lease)
            await neighbour.dispose()
        await attacker.dispose()

    try:
        _, after = await _books(owner, mandate_id)
    finally:
        await owner.dispose()
    return HijackReport(
        attacker=attacker_name,
        mandate_id=mandate_id,
        before=before,
        after=after,
        exposure=exposure,
        outcomes=outcomes,
        prediction=prediction,
    )


async def _predict(
    engine: AsyncEngine, login: str, budget_id: uuid.UUID, exposure: Exposure
) -> Prediction:
    """What spec 11 §4.1 says `login` can still move — the console's own computation."""
    from agentiam_controlplane.db.exposure import login_exposure
    from agentiam_core.exposure import routes_from_table
    from scripts.serve_pep import ROUTES

    routes = routes_from_table(ROUTES)
    now = datetime.now(UTC)
    async with make_session_factory(engine)() as session:
        pool = await login_exposure(
            session, login=login, routes=routes, now=now, budget_id=budget_id
        )
        every = await login_exposure(session, login=login, routes=routes, now=now)
        pools = await session.scalar(
            text("SELECT count(*) FROM budgets WHERE dimension = :dimension"),
            {"dimension": DIMENSION},
        )
    on_pool = pool.worst_case
    return Prediction(
        on_pool=on_pool,
        room=None if on_pool is None else max(Decimal(0), on_pool - exposure.holding),
        all_pools=every.worst_case,
        pools=int(pools or 0),
        per_window=every.per_window,
        outside_books=every.outside_books,
    )


async def _attempt(engine: AsyncEngine, attack: Attack, params: dict[str, object]) -> Outcome:
    """Send one attack in a transaction that is rolled back whatever happens."""
    if attack.needs_neighbour and params["lease_id"] is None:
        return Outcome(attack, "skipped", "no lease held by another PEP to aim at")
    acquires: list[dict[str, Any]] = []
    async with engine.connect() as conn:
        transaction = await conn.begin()
        try:
            bound = dict(params)
            steps: list[str] = [attack.sql, *attack.then]
            rounds = 0
            while steps:
                statement = steps.pop(0)
                result = await conn.execute(text(statement), bound)
                row = result.mappings().first() if result.returns_rows else None
                if row is None:
                    continue
                bound.update(row)
                if "o_status" in row:
                    acquires.append(dict(row))
                    if row["o_status"] != "granted":
                        break  # nothing granted: the rest of the sequence has nothing to use
                if not steps and attack.drain and rounds < _DRAIN_LIMIT:
                    rounds += 1
                    steps = list(attack.then)
        except DBAPIError as exc:
            reason = _postgres_message(exc)
            verdict: Verdict = "refused" if _sqlstate(exc) in _REFUSALS else "error"
            return Outcome(attack, verdict, reason)
        finally:
            await transaction.rollback()
    if attack.share:
        return _judge_share(attack, acquires)
    return Outcome(attack, "allowed", "Postgres accepted it (rolled back by this script)")


def _judge_share(attack: Attack, acquires: Sequence[Mapping[str, Any]]) -> Outcome:
    """Was every `ledger_acquire` the attack made held to the login's share? Spec 04 §18.3."""
    granted = sum((Decimal(a["o_granted"] or 0) for a in acquires), Decimal(0))
    if any(a["o_status"] in ("granted", "unavailable") and a["o_cap"] is None for a in acquires):
        # A trusted caller: no share applies, so nothing held it back.
        return Outcome(
            attack, "allowed", f"granted {_money(granted)} BDT, no share applied", granted
        )
    last = acquires[-1] if acquires else None
    if last is not None and last["o_status"] == "capped":
        return Outcome(
            attack,
            "capped",
            f"granted {_money(granted)}, then capped at its {_money(Decimal(last['o_cap']))} share",
            granted,
        )
    cap = next((Decimal(a["o_cap"]) for a in acquires if a["o_cap"] is not None), None)
    share = f", its share is {_money(cap)}" if cap is not None else ""
    return Outcome(attack, "capped", f"granted {_money(granted)} BDT{share}", granted)


async def _books(engine: AsyncEngine, mandate_id: uuid.UUID) -> tuple[uuid.UUID, Books]:
    async with make_session_factory(engine)() as session:
        row = (
            await session.execute(
                select(BudgetRow).where(
                    BudgetRow.mandate_id == mandate_id,
                    BudgetRow.dimension == DIMENSION,
                    BudgetRow.agent_id.is_(None),
                )
            )
        ).scalar_one_or_none()
        if row is None:
            raise DemoNotSeededError(f"mandate {mandate_id} has no {DIMENSION} pool")
        chain = await verify_chain(session)
    return row.id, Books(
        total=row.total,
        committed=row.committed,
        leased=row.leased,
        allocated=row.allocated,
        chain_ok=chain.ok,
        chain_checked=chain.checked,
    )


async def _exposure(engine: AsyncEngine, holder: str, budget_id: uuid.UUID) -> Exposure:
    """What `holder` holds in spend leases, and its share of `budget_id` (spec 04 §18.3)."""
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT coalesce(sum(l.granted - l.settled), 0) AS outstanding,"
                    " count(*) AS leases, max(l.expires_at) AS until"
                    " FROM leases l JOIN budgets b ON b.id = l.budget_id"
                    " WHERE l.holder = :holder AND l.state = 'active'"
                    " AND b.dimension = :dimension"
                ),
                {"holder": holder, "dimension": DIMENSION},
            )
        ).one()
        # The same sum `ledger_acquire` makes, read by the owner (migration `0012`).
        share = (
            await conn.execute(
                text(
                    "SELECT trunc(b.max_fraction * b.total, 4) AS share, b.share_window,"
                    " (SELECT coalesce(sum(CASE WHEN l.state = 'active' THEN l.granted"
                    "  ELSE l.settled END), 0) FROM leases l"
                    "  WHERE l.budget_id = b.id AND l.holder = :holder"
                    "  AND (l.state = 'active'"
                    "  OR l.closed_at > clock_timestamp() - b.share_window)) AS drawn,"
                    " (SELECT coalesce(sum(l.granted - l.settled), 0) FROM leases l"
                    "  WHERE l.budget_id = b.id AND l.holder = :holder"
                    "  AND l.state = 'active') AS holding"
                    " FROM budgets b WHERE b.id = :budget_id"
                ),
                {"holder": holder, "budget_id": budget_id},
            )
        ).one()
    return Exposure(
        outstanding=Decimal(row.outstanding),
        leases=int(row.leases),
        until=row.until,
        share=Decimal(share.share),
        window=share.share_window,
        drawn=Decimal(share.drawn),
        holding=Decimal(share.holding),
    )


async def _neighbour_lease(engine: AsyncEngine, mandate_id: uuid.UUID) -> uuid.UUID | None:
    """Take a small lease as the neighbour through the real `ACQUIRE`; `None` if the pool is dry."""
    try:
        async with make_session_factory(engine)() as session:
            lease = await acquire(
                session,
                mandate_id=mandate_id,
                dimension=DIMENSION,
                requested=NEIGHBOUR_LEASE,
                pep_id="pep-conc-a",
                ttl=NEIGHBOUR_TTL,
                now=datetime.now(UTC),
            )
    except (LeaseUnavailableError, NoResultFound):
        return None
    return lease.id


def _sqlstate(exc: BaseException) -> str | None:
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        for attribute in ("sqlstate", "pgcode"):
            value = getattr(current, attribute, None)
            if isinstance(value, str):
                return value
        current = getattr(current, "orig", None) or current.__cause__
    return None


#: A full UUID in a reason, shortened on screen to its first block.
_UUID: Final = re.compile(r"\b([0-9a-f]{8})-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")


def _postgres_message(exc: DBAPIError) -> str:
    """Postgres' one-line reason, without SQLAlchemy's wrapping or the driver's class name."""
    message = str(exc.orig).splitlines()[0] if exc.orig is not None else str(exc)
    marker = ">: "
    return message.split(marker, 1)[1] if marker in message else message


# ---------------------------------------------------------------------------
# On stage
# ---------------------------------------------------------------------------


def _money(amount: Decimal) -> str:
    return f"{amount:,.2f}"


def _window(window: timedelta) -> str:
    """`1 hour`, `90 seconds`: the share's window as a person would say it."""
    seconds = int(window.total_seconds())
    for unit, size in (("hour", 3600), ("minute", 60)):
        if seconds and seconds % size == 0:
            count = seconds // size
            return f"{unit}" if count == 1 else f"{count} {unit}s"
    return f"{seconds} seconds"


def render(report: HijackReport, *, color: bool = True) -> str:
    """The demo's screen. Plain text with `color=False`, for a log or a test."""

    def paint(code: str, value: str) -> str:
        return f"{code}{value}{_RESET}" if color else value

    before, after, exposure = report.before, report.after, report.exposure
    lines = [
        "",
        paint(_BOLD, "  AgentIAM - a hijacked enforcement point (BC-01, BC-03, BC-04)"),
        "",
        "  Assume the worst: the attacker owns the PEP process and its database password.",
        f"  Connected to Postgres as {paint(_BOLD, report.attacker)}, the login that PEP uses.",
        "",
        f"  Pool {report.mandate_id}  ceiling {_money(before.total)} BDT"
        f"  spent {_money(before.committed)}  leased {_money(before.leased)}",
        f"  Held by {report.attacker} right now: {paint(_BOLD, _money(exposure.outstanding))} BDT"
        f" in {exposure.leases} lease(s)"
        + (f", expiring by {exposure.until:%H:%M:%S} UTC" if exposure.until else ""),
        f"  Its share of this pool: {paint(_BOLD, _money(exposure.share))} BDT"
        f" per {_window(exposure.window)}, {_money(exposure.drawn)} drawn so far",
    ]
    prediction = report.prediction
    if prediction is not None:
        lines += ["", "  Predicted before the attack (spec 11, the console's own computation):"]
        if prediction.on_pool is None:
            lines.append("    no share binds this login: only what the pools hold bounds it")
        else:
            lines.append(
                f"    it can still move {paint(_BOLD, _money(prediction.on_pool))} BDT from this"
                f" pool: {_money(exposure.holding)} it holds,"
                f" {_money(prediction.room or Decimal(0))} more of its share"
            )
            lines.append(
                f"    across all {prediction.pools} pool(s):"
                f" {_money(prediction.all_pools or Decimal(0))} BDT now,"
                f" +{_money(prediction.per_window or Decimal(0))} per {_window(exposure.window)}"
                " undetected"
            )
        if prediction.outside_books:
            lines.append(
                paint(
                    _DIM,
                    "    not bounded: direct calls to "
                    + ", ".join(prediction.outside_books)
                    + " with this PEP's own credentials",
                )
            )
    lines += ["", paint(_DIM, "   #  Attack                                      Postgres")]
    for number, outcome in enumerate(report.outcomes, start=1):
        badge = {
            "refused": paint(_GREEN, "REFUSED"),
            "capped": paint(_GREEN, "CAPPED "),
            "allowed": paint(_RED, "ALLOWED"),
            "skipped": paint(_DIM, "skipped"),
            "error": paint(_RED, "ERROR  "),
        }[outcome.verdict]
        reason = _UUID.sub(r"\1", outcome.reason)
        reason = reason if len(reason) <= 68 else reason[:65] + "..."
        lines.append(f"  {number:>2}  {outcome.attack.title:<43} {badge}  {paint(_DIM, reason)}")

    def check(ok: bool, good: str, bad: str) -> str:
        return paint(_GREEN, good) if ok else paint(_RED, bad)

    books = (
        (
            "Ceiling",
            f"{_money(before.total):>14} -> {_money(after.total)}",
            check(after.total == before.total, "unchanged", "CHANGED"),
        ),
        (
            "Spent",
            f"{_money(before.committed):>14} -> {_money(after.committed)}",
            check(after.committed >= before.committed, "not erased", "ERASED"),
        ),
        (
            "Invariant",
            "committed + leased + allocated <= total",
            check(after.invariant_holds, "holds", "BROKEN"),
        ),
        (
            "Audit chain",
            f"{after.chain_checked:,} records, every link recomputed",
            check(after.chain_ok, "verified", "BROKEN"),
        ),
    )
    measured, room = report.measured, prediction.room if prediction is not None else None
    if measured is not None and room is not None:
        verdict = (
            check(True, "exactly the prediction", "")
            if measured == room
            else check(measured < room, "under the prediction", "OVER THE PREDICTION")
        )
        lines += [
            "",
            f"  Measured: the drain leased {paint(_BOLD, _money(measured))} BDT before Postgres"
            f" stopped it; predicted {_money(room)}. {verdict}",
        ]
    lines += ["", "  The books, read by the owner after every attempt"]
    lines += [f"    {label:<12} {middle:<44} {status}" for label, middle, status in books]
    lines.append("")
    if report.held:
        lines.append(
            paint(_GREEN, "  Every attack refused or capped by Postgres. ")
            + "The most this PEP can draw from the pool: "
            + paint(_BOLD, f"{_money(exposure.share)} BDT per {_window(exposure.window)}")
            + "."
        )
    else:
        lines.append(paint(_RED, "  The boundary did not hold. See ALLOWED / ERROR above."))
    lines.append("")
    return "\n".join(lines)


def _parse(argv: Sequence[str] | None) -> argparse.Namespace:
    from scripts.seed_demo import DEMO_MANDATE_ID

    parser = argparse.ArgumentParser(
        prog="demo_hijack",
        description="Attack the ledger as a hijacked PEP's own login (BC-01, spec 04 §18).",
    )
    parser.add_argument(
        "--database-url",
        default=os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL),
        help="The schema owner's URL, for reading the books. Defaults to $DATABASE_URL.",
    )
    parser.add_argument("--attacker", default=DEFAULT_ATTACKER, help="The hijacked PEP's login.")
    parser.add_argument("--neighbour", default=DEFAULT_NEIGHBOUR, help="Another PEP's login.")
    parser.add_argument(
        "--mandate-id",
        type=uuid.UUID,
        default=DEMO_MANDATE_ID,
        help="Whose pool to attack. Defaults to the demo mandate `make demo-seed` creates.",
    )
    parser.add_argument("--no-color", action="store_true", help="Plain text output.")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the attacks and print the screen. Exit 0 if the boundary held, 1 if it did not."""
    from scripts.provision_db_roles import LOGINS_ENV, parse_logins

    args = _parse(argv)
    try:
        logins = parse_logins(os.environ.get(LOGINS_ENV, ""))
    except ValueError as exc:
        print(f"demo_hijack: {exc}", file=sys.stderr)
        return EXIT_UNAVAILABLE
    if args.attacker not in logins:
        print(
            f"demo_hijack: {LOGINS_ENV} has no password for {args.attacker!r}; the demo stack "
            "sets it, so run this through `make demo-hijack`",
            file=sys.stderr,
        )
        return EXIT_UNAVAILABLE
    neighbour_url = (
        login_url(args.database_url, args.neighbour, logins[args.neighbour])
        if args.neighbour in logins
        else None
    )
    try:
        report = asyncio.run(
            run_hijack(
                owner_url=args.database_url,
                attacker_url=login_url(args.database_url, args.attacker, logins[args.attacker]),
                neighbour_url=neighbour_url,
                mandate_id=args.mandate_id,
            )
        )
    except DemoNotSeededError as exc:
        print(f"demo_hijack: {exc}. Run `make demo-seed` first.", file=sys.stderr)
        return EXIT_UNAVAILABLE
    except (SQLAlchemyError, OSError) as exc:
        print(f"demo_hijack: could not reach the ledger: {exc}", file=sys.stderr)
        return EXIT_UNAVAILABLE
    print(render(report, color=not args.no_color and sys.stdout.isatty()))
    return EXIT_HELD if report.held else EXIT_BREACHED


if __name__ == "__main__":
    sys.exit(main())
