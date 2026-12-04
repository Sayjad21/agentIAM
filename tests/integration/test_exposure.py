"""The exposure graph read from Postgres, and its PEP bound met exactly — spec 11, BC-04.

The unit tests pin the rules on plain facts. These pin that the facts are read right — a
task's pool through its mandate, each login's draw as `ledger_acquire` counts it, the logins
from the `agentiam_pep` group — and spec 11 §4.2's claim: a hijacked PEP that drives the
ledger's own API as hard as it can moves exactly the predicted amount, and no more.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine

from agentiam_controlplane.app import create_app
from agentiam_controlplane.db.base import make_engine, make_session_factory
from agentiam_controlplane.db.exposure import task_exposure
from agentiam_controlplane.db.ledger import acquire, ledger_commit_batch, release
from agentiam_controlplane.db.mandates import ensure_row
from agentiam_controlplane.db.models import AuditRecordRow, BudgetRow, LeaseRow
from agentiam_controlplane.db.roles import provision_pep_login
from agentiam_controlplane.errors import LeaseCappedError
from agentiam_core.exposure import ExposureGraph, routes_from_table
from scripts.serve_pep import ROUTES

pytestmark = pytest.mark.integration

_PASSWORDS = {"pep_x": "pep-x-exposure", "pep_y": "pep-y-exposure"}
TTL = timedelta(seconds=60)
POOL_TOTAL = Decimal("100000.0000")
OTHER_TOTAL = Decimal("40000.0000")


@dataclass(frozen=True)
class Task:
    task_id: uuid.UUID
    mandate_id: uuid.UUID
    other_mandate_id: uuid.UUID


@dataclass(frozen=True)
class Logins:
    owner: AsyncEngine
    pep_x: AsyncEngine
    pep_y: AsyncEngine


@pytest.fixture
async def logins(migrated_engine: AsyncEngine, postgres_url: str) -> AsyncIterator[Logins]:
    async with make_session_factory(migrated_engine)() as session:
        for name, password in _PASSWORDS.items():
            await provision_pep_login(session, name=name, password=password)
    url = make_url(postgres_url)
    engines = {
        name: make_engine(url.set(username=name, password=pw).render_as_string(False))
        for name, pw in _PASSWORDS.items()
    }
    try:
        yield Logins(migrated_engine, engines["pep_x"], engines["pep_y"])
    finally:
        for engine in engines.values():
            await engine.dispose()


def _record(
    task_id: uuid.UUID, seq: int, agent_id: str, chain: list[str], authority: dict[str, object]
) -> AuditRecordRow:
    return AuditRecordRow(
        seq=seq,
        decision_id=uuid.uuid4(),
        record={
            "task_id": str(task_id),
            "agent_id": agent_id,
            "depth": len(chain) - 1,
            "principal_id": "kc:alice",
            "token_chain_ids": chain,
            "scope": "invoice:read",
            "outcome": "allow",
            "reason_code": "OK",
            "authority": authority,
        },
        record_hash=f"{seq:064x}",
        # Only the genesis row may have no predecessor (`ck_audit_records_genesis_only_seq_one`).
        prev_hash=None if seq == 1 else f"{seq - 1:064x}",
        created_at=datetime.now(UTC),
    )


@pytest.fixture
async def task(migrated_engine: AsyncEngine) -> Task:
    """A task's three agents, its mandate's pool, and a second mandate's pool.

    The root has no scope limit; the reader holds no payment scope; the payer's token ends in
    40 minutes. The second pool belongs to another mandate the task has nothing to do with.
    """
    task_id, mandate_id, other = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    expiry = (datetime.now(UTC) + timedelta(minutes=40)).isoformat()
    async with make_session_factory(migrated_engine)() as s, s.begin():
        await ensure_row(s, mandate_id, now=datetime.now(UTC), task_id=task_id)
        await ensure_row(s, other, now=datetime.now(UTC))
        s.add(BudgetRow(mandate_id=mandate_id, dimension="spend_bdt", total=POOL_TOTAL))
        s.add(BudgetRow(mandate_id=other, dimension="spend_bdt", total=OTHER_TOTAL))
        s.add_all(
            [
                _record(task_id, 1, "agt-root", ["r"], {"scopes": None, "ceilings": {}}),
                _record(
                    task_id,
                    2,
                    "agt-doc-reader",
                    ["r", "d"],
                    {"scopes": ["invoice:read", "email:send"], "ceilings": {"spend_bdt": "0"}},
                ),
                _record(
                    task_id,
                    3,
                    "agt-payer",
                    ["r", "p"],
                    {
                        "scopes": ["payment:initiate"],
                        "ceilings": {"spend_bdt": "5000"},
                        "not_after": expiry,
                    },
                ),
            ]
        )
    return Task(task_id, mandate_id, other)


async def _graph(engine: AsyncEngine, task: Task) -> ExposureGraph:
    async with make_session_factory(engine)() as session:
        return await task_exposure(
            session,
            task_id=task.task_id,
            routes=routes_from_table(ROUTES),
            now=datetime.now(UTC),
        )


def _capped_logins(graph: ExposureGraph) -> int:
    return sum(
        1
        for node in graph.nodes
        if node.kind == "pep" and graph.exposures[node.id].binding != "uncapped"
    )


async def _acquire(
    engine: AsyncEngine, mandate_id: uuid.UUID, amount: Decimal, pep_id: str
) -> LeaseRow:
    async with make_session_factory(engine)() as session:
        return await acquire(
            session,
            mandate_id=mandate_id,
            dimension="spend_bdt",
            requested=amount,
            pep_id=pep_id,
            ttl=TTL,
            now=datetime.now(UTC),
        )


async def _settle(engine: AsyncEngine, lease_id: uuid.UUID, amount: Decimal) -> None:
    async with make_session_factory(engine)() as session:
        await ledger_commit_batch(
            session, lease_id=lease_id, items=[(uuid.uuid4(), amount, datetime.now(UTC))]
        )


async def _release(engine: AsyncEngine, lease_id: uuid.UUID) -> None:
    async with make_session_factory(engine)() as session:
        await release(session, lease_id=lease_id)


class TestTheFactsAreReadRight:
    async def test_the_reader_is_worth_nothing_and_the_payer_is_held_to_the_shares(
        self, logins: Logins, task: Task
    ) -> None:
        graph = await _graph(logins.owner, task)
        assert graph.exposures["agt-doc-reader"].worst_case == 0
        assert graph.exposures["agt-doc-reader"].binding == "A1"

        payer = graph.exposures["agt-payer"]
        k = _capped_logins(graph)
        assert k >= 2
        # 40 minutes is one window: each login a quarter of 100,000.
        assert payer.worst_case == min(POOL_TOTAL, k * Decimal(25_000))

    async def test_the_root_with_no_scope_limit_can_spend_the_pool(
        self, logins: Logins, task: Task
    ) -> None:
        graph = await _graph(logins.owner, task)
        assert graph.exposures["agt-root"].worst_case == POOL_TOTAL
        assert graph.exposures["agt-root"].binding == "pool"

    async def test_a_fresh_pep_login_reaches_every_pool(self, logins: Logins, task: Task) -> None:
        graph = await _graph(logins.owner, task)
        pep = graph.exposures["pep:pep_x"]
        assert pep.worst_case == Decimal(25_000) + Decimal(10_000)
        assert pep.outside_books == ("payment_api",)

    async def test_what_a_login_holds_and_settled_moves_its_figure(
        self, logins: Logins, task: Task
    ) -> None:
        lease = await _acquire(logins.pep_x, task.mandate_id, Decimal(10_000), "pep-x")
        await _settle(logins.pep_x, lease.id, Decimal(4_000))

        graph = await _graph(logins.owner, task)
        # Holds 6,000 it can still settle, and 15,000 of its share is left; the other pool
        # is untouched.
        assert graph.exposures["pep:pep_x"].worst_case == Decimal(21_000) + Decimal(10_000)
        assert graph.exposures["pep:pep_y"].worst_case == Decimal(25_000) + Decimal(10_000)

    async def test_an_expired_mandates_pool_adds_only_what_a_login_holds_there(
        self, logins: Logins, task: Task
    ) -> None:
        # Migration 0013: no new lease from an expired mandate, so pep_x's figure is its share
        # of the task's pool and nothing from the other one.
        async with make_session_factory(logins.owner)() as s, s.begin():
            await s.execute(
                text(
                    "UPDATE mandates SET expires_at = clock_timestamp() - interval '1 day'"
                    " WHERE mandate_id = :m"
                ),
                {"m": task.other_mandate_id},
            )
        graph = await _graph(logins.owner, task)
        assert graph.exposures["pep:pep_x"].worst_case == Decimal(25_000)
        assert graph.exposures["pep:pep_x"].per_window == Decimal(25_000)

    async def test_an_owner_drawing_from_the_pool_voids_the_rate_bound(
        self, logins: Logins, task: Task
    ) -> None:
        await _acquire(logins.owner, task.mandate_id, Decimal(1_000), "pep-as-owner")
        graph = await _graph(logins.owner, task)
        assert graph.exposures["agt-payer"].worst_case == POOL_TOTAL
        uncapped = [
            n
            for n in graph.nodes
            if n.kind == "pep" and graph.exposures[n.id].binding == "uncapped"
        ]
        assert len(uncapped) == 1


class TestTheBoundIsMetExactly:
    """Spec 11 §4.2: drive the ledger's API as a hijacker would, until Postgres says `capped`."""

    async def test_a_hijacked_pep_moves_exactly_its_predicted_share_and_no_more(
        self, logins: Logins, task: Task
    ) -> None:
        # The honest PEP has already drawn part of its share this window.
        lease = await _acquire(logins.pep_x, task.mandate_id, Decimal(3_000), "pep-x")
        await _settle(logins.pep_x, lease.id, Decimal(1_000))

        graph = await _graph(logins.owner, task)
        predicted = graph.exposures["pep:pep_x"].worst_case
        assert predicted is not None
        on_task_pool = predicted - Decimal(10_000)  # the other pool's share, untouched

        # From here on, everything it can still move: settle what it holds, release, and lease
        # again for as long as Postgres grants anything.
        await _settle(logins.pep_x, lease.id, Decimal(2_000))
        moved = Decimal(2_000)
        await _release(logins.pep_x, lease.id)
        while True:
            try:
                taken = await _acquire(logins.pep_x, task.mandate_id, POOL_TOTAL, "pep-x")
            except LeaseCappedError:
                break
            await _settle(logins.pep_x, taken.id, taken.granted)
            moved += taken.granted
            await _release(logins.pep_x, taken.id)

        assert moved == on_task_pool


class TestTheEndpoint:
    async def test_it_serves_the_graph_with_amounts_as_strings(
        self, logins: Logins, task: Task
    ) -> None:
        app = create_app(
            session_factory=make_session_factory(logins.owner),
            routes=routes_from_table(ROUTES),
        )
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get(f"/v1/exposure/{task.task_id}")
        assert resp.status_code == 200
        body = resp.json()
        assert body["routes_known"] is True
        reader = body["exposures"]["agt-doc-reader"]
        assert (reader["worst_case"], reader["binding"]) == ("0", "A1")
        payer = body["exposures"]["agt-payer"]
        assert isinstance(payer["worst_case"], str)
        path = [body["edges"][i] for i in payer["reach"]]
        assert (path[0]["source"], path[0]["target"]) == ("agt-payer", "tool:payment_api")
        assert path[-1]["kind"] == "draws"
        assert any(e["unbounded"] for e in body["edges"] if e["kind"] == "proxies")

    async def test_without_a_database_it_reports_503(self) -> None:
        app = create_app(session_factory=None)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.get(f"/v1/exposure/{uuid.uuid4()}")).status_code == 503
