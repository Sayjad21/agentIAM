"""The voucher model, the real ledger and the real witness agree, step by step (spec 14 §7).

`scripts/voucher_model.py` is checked exhaustively; that says something about the code only
if the model *is* the code. This plays random moves on the as-built model and sends each to
the real thing: `ACQUIRE`, `LEDGER_COMMIT` and `RELEASE` as a PEP login, payments through
`agentiam_controlplane.witness.Witness` as a witness login, the witness's `report_once`, and
**crashes**: the witness is dropped without reporting and a new one opened on its journal
(spec 14 §5.1). As built a crash changes nothing in the model, so after it the new witness must
hold exactly the counts the old one had. After every move the budget row, every lease's ledger
columns, the witness's counts and the money it let move must be what the model says.

Moves the model refuses are sent too: an `ACQUIRE` past the share or the pool must be refused,
and a payment the model's witness refuses (past the grant, on a closed voucher) must be refused
by the real one. The real witness finalizes a lease in the same `report_once` that learns it
has closed; the model allows payments between the two, so these traces are a subset of the
model's, the ones the code can take. Model time does not advance (`max_time=0`), so every
closed lease is inside the share window, as it is in the hour-long window here.
"""

from __future__ import annotations

import random
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Final

import pytest
from sqlalchemy import select, update
from sqlalchemy.engine import make_url

from agentiam_controlplane.db.base import make_engine, make_session_factory
from agentiam_controlplane.db.ledger import acquire, ledger_commit_batch, release
from agentiam_controlplane.db.models import BudgetRow, LeaseRow
from agentiam_controlplane.db.roles import provision_pep_login, provision_witness_login
from agentiam_controlplane.errors import LeaseCappedError, LeaseUnavailableError
from agentiam_controlplane.witness import SessionWitnessLedger, Witness
from agentiam_controlplane.witness_journal import SqliteJournal
from scripts.voucher_model import INITIAL, Config, State, successors, violations
from tests.integration.conftest import make_budget

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from sqlalchemy.ext.asyncio import AsyncEngine

pytestmark = pytest.mark.integration

#: Pool 40, a share of 16 (`max_fraction` 0.4), up to sixteen leases; time does not advance.
CONFIG: Final = Config(total=40, cap=16, window=1, max_time=0, max_leases=16)
#: Requests of 1 to 4 and payments of 1 to 5, so a payment can exceed its lease's grant and
#: the share binds only after several leases.
REQUEST: Final = 4
PAYMENT: Final = 5
SEEDS: Final = range(8)
LENGTH: Final = 100
_PEP, _RAIL = "voucher_model_pep", "voucher_model_rail"
#: Throwaway credentials for a container that lives for one test module.
_PASSWORDS: Final = {_PEP: "voucher-model-pep", _RAIL: "voucher-model-rail"}
#: Payments dominate, as they do on a rail; reports come often enough to finalize, and the
#: witness crashes now and then, often with counts it has not reported.
_KINDS: Final = ("acquire", "settle", "release", "pay", "report", "crash")
_WEIGHTS: Final = (1.0, 1.0, 0.6, 3.0, 0.8, 0.4)


@dataclass(frozen=True)
class Move:
    """One move and what the model says it does: `after == before` if it is refused."""

    kind: str
    lease: int
    amount: int
    before: State
    after: State


def plan(seed: int, length: int = LENGTH) -> list[Move]:
    """A random sequence of moves on the as-built model, refused ones included."""
    rng = random.Random(seed)  # noqa: S311 - a reproducible trace
    state, moves = INITIAL, []
    for _ in range(length):
        offered = dict(successors(state, CONFIG))
        kind = rng.choices(_KINDS, weights=_WEIGHTS)[0]
        lease, amount, after = -1, 0, state
        if kind == "acquire":
            if len(state.leases) >= CONFIG.max_leases:
                continue
            amount = rng.randint(1, REQUEST)
            label = next((o for o in offered if o.startswith(f"acquire {amount} -> ")), None)
            after = offered[label] if label else state
        elif kind == "pay":
            if not state.leases:
                continue
            lease, amount = rng.randrange(len(state.leases)), rng.randint(1, PAYMENT)
            after = offered.get(f"pay {lease} {amount}", state)
        elif kind == "crash":
            after = offered.get("crash", state)  # as built, none: the journal keeps the counts
        elif kind == "report":
            if "report" not in offered:
                continue
            after = offered["report"]
            # The real witness finalizes what it has just learned is closed, in the same cycle.
            for i, held in enumerate(after.leases):
                if held.known_closed and not held.finalized:
                    after = dict(successors(after, CONFIG))[f"finalize {i}"]
        else:
            options = [o for o in offered if o.startswith(f"{kind} ")]
            if not options:
                continue
            label = rng.choice(options)
            _, index, *rest = label.split()
            lease, amount, after = int(index), int(rest[0]) if rest else 0, offered[label]
        assert not violations(after, CONFIG), f"the as-built model broke at {kind} {lease}"
        moves.append(Move(kind, lease, amount, state, after))
        state = after
    return moves


@dataclass(frozen=True)
class Logins:
    owner: AsyncEngine
    pep: AsyncEngine
    rail: AsyncEngine


@pytest.fixture
async def logins(migrated_engine: AsyncEngine, postgres_url: str) -> AsyncIterator[Logins]:
    """A PEP login and a witness login, provisioned the way a deployment does."""
    async with make_session_factory(migrated_engine)() as session:
        await provision_pep_login(session, name=_PEP, password=_PASSWORDS[_PEP])
        await provision_witness_login(session, name=_RAIL, password=_PASSWORDS[_RAIL])
    url = make_url(postgres_url)
    engines = {
        name: make_engine(url.set(username=name, password=password).render_as_string(False))
        for name, password in _PASSWORDS.items()
    }
    try:
        yield Logins(owner=migrated_engine, pep=engines[_PEP], rail=engines[_RAIL])
    finally:
        for engine in engines.values():
            await engine.dispose()


class Replay:
    """The real ledger and witness for one witnessed pool, addressed by the model's indices."""

    def __init__(
        self, logins: Logins, mandate_id: uuid.UUID, budget_id: uuid.UUID, journal: Path
    ) -> None:
        """Bind to one funded pool, with a fresh witness journaling to `journal`."""
        self.logins = logins
        self.mandate_id = mandate_id
        self.budget_id = budget_id
        self.pep = make_session_factory(logins.pep)
        self.journal_path = journal
        self.journal = SqliteJournal(journal)
        self.witness = self._open_witness()
        self.leases: list[LeaseRow] = []
        #: What the witness let move against each lease: the money the rail sent.
        self.paid: list[Decimal] = []

    def _open_witness(self) -> Witness:
        ledger = SessionWitnessLedger(make_session_factory(self.logins.rail))
        return Witness(ledger, journal=self.journal)

    def crash(self) -> None:
        """The witness's process dies between reports; a new one starts on the same journal."""
        self.journal.close()  # every write was already committed; nothing is flushed here
        self.journal = SqliteJournal(self.journal_path)
        self.witness = self._open_witness()

    async def play(self, move: Move) -> None:
        """Send `move` to the real thing and check its answer against the model's."""
        refused = move.after == move.before
        if move.kind == "acquire":
            try:
                async with self.pep() as session:
                    lease = await acquire(
                        session,
                        mandate_id=self.mandate_id,
                        dimension="spend_bdt",
                        requested=Decimal(move.amount),
                        pep_id="model",
                        ttl=timedelta(hours=1),
                        now=datetime.now(UTC),
                    )
            except (LeaseCappedError, LeaseUnavailableError):
                assert refused, f"ACQUIRE {move.amount} refused; the model grants it"
                return
            assert not refused, f"ACQUIRE {move.amount} granted {lease.granted}; model refuses"
            assert lease.voucher is not None
            self.leases.append(lease)
            self.paid.append(Decimal(0))
        elif move.kind == "pay":
            amount = Decimal(move.amount)
            verdict = await self.witness.redeem(self.leases[move.lease].voucher, amount)
            moved = move.after.leases[move.lease].moved - move.before.leases[move.lease].moved
            assert verdict.accepted is (moved > 0), f"pay {move.lease} {move.amount}: {verdict}"
            if verdict.accepted:
                self.paid[move.lease] += amount
        elif move.kind == "settle":
            async with self.pep() as session:
                await ledger_commit_batch(
                    session,
                    lease_id=self.leases[move.lease].id,
                    items=[(uuid.uuid4(), Decimal(move.amount), datetime.now(UTC))],
                )
        elif move.kind == "release":
            async with self.pep() as session:
                assert await release(session, lease_id=self.leases[move.lease].id) is True
        elif move.kind == "crash":
            self.crash()
        else:
            await self.witness.report_once()

    async def agrees(self, state: State) -> None:
        """The budget row, every lease, the witness's counts and the money match `state`."""
        async with make_session_factory(self.logins.owner)() as session:
            budget = (
                await session.execute(select(BudgetRow).where(BudgetRow.id == self.budget_id))
            ).scalar_one()
            rows = {
                row.id: row
                for row in (
                    await session.execute(
                        select(LeaseRow).where(LeaseRow.budget_id == self.budget_id)
                    )
                ).scalars()
            }
        assert (budget.committed, budget.leased) == (
            Decimal(state.committed),
            Decimal(state.leased),
        )
        assert len(rows) == len(state.leases) == len(self.leases)
        for i, (model, issued) in enumerate(zip(state.leases, self.leases, strict=True)):
            row = rows[issued.id]
            assert (
                row.granted,
                row.settled,
                row.state == "active",
                row.redeemer,
                row.redeemed,
                row.finalized_at is not None,
            ) == (
                Decimal(model.granted),
                Decimal(model.settled),
                model.active,
                _RAIL if model.claimed else None,
                Decimal(model.redeemed),
                model.finalized,
            ), f"lease {i}"
            assert self.paid[i] == Decimal(model.moved), f"money moved against lease {i}"
            if model.claimed and not model.finalized:
                assert self.witness.redeemed(issued.id) == Decimal(model.moved), f"lease {i}"


async def _replay(logins: Logins, seed: int, journal: Path) -> int:
    mandate_id = uuid.uuid4()
    budget_id = await make_budget(
        logins.owner,
        mandate_id=mandate_id,
        total=Decimal(CONFIG.total),
        max_fraction=Decimal(CONFIG.cap) / Decimal(CONFIG.total),
    )
    async with make_session_factory(logins.owner)() as session, session.begin():
        await session.execute(
            update(BudgetRow).where(BudgetRow.id == budget_id).values(witnessed=True)
        )
    replay = Replay(logins, mandate_id, budget_id, journal)
    moves = plan(seed)
    try:
        for move in moves:
            await replay.play(move)
            await replay.agrees(move.after)
    finally:
        replay.journal.close()
    return len(moves)


@pytest.mark.parametrize("seed", SEEDS)
async def test_the_model_the_ledger_and_the_witness_agree_after_every_move(
    logins: Logins, seed: int, tmp_path: Path
) -> None:
    assert await _replay(logins, seed, tmp_path / "witness.journal") >= LENGTH // 2


def _kinds(move: Move) -> set[str]:
    """What a move exercised, for the coverage check below."""
    before, after = move.before, move.after
    if move.kind == "acquire":
        if after == before:
            return {"acquire refused"}
        granted = after.leases[-1].granted
        return {"acquire", "acquire cut to the share"} if granted < move.amount else {"acquire"}
    if move.kind == "pay":
        old, new = before.leases[move.lease], after.leases[move.lease]
        seen = {"pay accepted"} if new.moved > old.moved else set()
        if not old.claimed and new.claimed:
            seen.add("claim")
        if new.moved == old.moved:
            if old.known_closed or (not old.claimed and not old.active):
                seen.add("pay refused: voucher closed")
            elif new.claimed:
                seen.add("pay refused: past the grant")
        return seen
    if move.kind == "release":
        return {"release held" if before.leases[move.lease].claimed else "release returned"}
    if move.kind == "report":
        finalized = [
            new
            for old, new in zip(before.leases, after.leases, strict=False)
            if new.finalized and not old.finalized
        ]
        seen = {"report"}
        if any(lease.moved > lease.settled for lease in finalized):
            seen.add("finalize booked past what was settled")
        return seen
    if move.kind == "crash":
        unreported = any(
            lease.claimed and not lease.finalized and lease.counted > lease.redeemed
            for lease in before.leases
        )
        return {"crash", "crash with counts not yet reported"} if unreported else {"crash"}
    return {move.kind}


def test_the_traces_reach_every_path() -> None:
    """The agreement above means something only if the traces reach each path.

    Counted on the model alone, over the same seeds: share cuts and refusals, claims, both
    payment refusals, held and plain releases, a finalize that books what the PEP did not
    settle (the case the voucher exists for), and a crash while the witness held counts it had
    not reported (the case the journal exists for).
    """
    seen: Counter[str] = Counter()
    for seed in SEEDS:
        for move in plan(seed):
            seen.update(_kinds(move))
    assert set(seen) == {
        "acquire",
        "acquire cut to the share",
        "acquire refused",
        "settle",
        "release held",
        "release returned",
        "claim",
        "pay accepted",
        "pay refused: past the grant",
        "pay refused: voucher closed",
        "report",
        "finalize booked past what was settled",
        "crash",
        "crash with counts not yet reported",
    }, seen
