"""CH-2 — Redis is stopped for 30 s (`PLAN.md` §13.2).

*Expected: revocation falls back to pull; leases unaffected.*

The PEP's revocation set is the deployed `RedisRevocationSet`: pushes over Redis, and a pull of
`GET /v1/revocations` from the control plane every second as the backstop (spec 07 §5). Redis is
stopped for 30 s. Payments keep being decided from the lease, which never touches Redis. A child
token is revoked *during* the outage, in the control plane's database, with nothing published;
the PEP must refuse it on the next pull all the same, and keep serving the root token.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Generator
from datetime import timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

import httpx
import pytest
from fastapi import FastAPI
from redis import asyncio as redis_asyncio
from testcontainers.community.redis import RedisContainer

from agentiam_controlplane.db.base import make_session_factory
from agentiam_controlplane.db.revocations import revoke
from agentiam_controlplane.revocations_api import build_router
from agentiam_controlplane.settings import ControlPlaneSettings
from agentiam_core.attenuation import attenuate
from agentiam_core.errors import ReasonCode
from agentiam_core.tokens import generate_keypair, verify
from agentiam_pep.revocation import RedisRevocationSet
from tests.chaos.conftest import _free_port
from tests.chaos.harness import LoadReport, chaos_run
from tests.chaos.pepstack import KEY_SET, NOW, a_mandate, available, build_stack, make_pool_budget

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

pytestmark = pytest.mark.chaos

POOL_TOTAL = Decimal("100000.0000")
LEASE_SIZE = Decimal("2000.0000")
PAYMENT = Decimal("10.0000")
OUTAGE_S = 30.0
PULL_INTERVAL_S = 1.0


@pytest.fixture(scope="module")
def redis_container() -> Generator[RedisContainer]:
    """Redis on a pinned host port, so it comes back where the PEP is looking."""
    with RedisContainer(image="redis:7-alpine").with_bind_ports(6379, _free_port()) as container:
        yield container


def _control_plane(engine: AsyncEngine) -> FastAPI:
    keys = generate_keypair()
    settings = ControlPlaneSettings(
        root_private_key=keys.private_key,
        root_public_key=keys.public_key,
        approvers=frozenset({"kc:ops"}),
        session_secret_key="ch02-session-secret",  # noqa: S106 - throwaway
    )
    app = FastAPI()
    app.include_router(
        build_router(session_factory=make_session_factory(engine), settings=settings)
    )
    return app


async def _paced(send: object, n: int, label: str) -> LoadReport:
    report = LoadReport(label=label)
    for _ in range(n):
        started = time.perf_counter()
        try:
            status, reason = await send()  # type: ignore[operator]
        except Exception as exc:
            report.record_error(exc)
        else:
            report.record(status, (time.perf_counter() - started) * 1000, reason)
        await asyncio.sleep(0.25)
    return report


async def test_ch02_redis_down(
    migrated_engine: AsyncEngine, postgres_url: str, redis_container: RedisContainer
) -> None:
    host = redis_container.get_container_host_ip()
    port = redis_container.get_exposed_port(redis_container.port)
    redis_client = redis_asyncio.Redis.from_url(f"redis://{host}:{port}")
    cp_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_control_plane(migrated_engine)), base_url="http://cp"
    )
    revocation = RedisRevocationSet(
        redis_client=redis_client,
        control_plane_client=cp_client,
        pull_interval_s=PULL_INTERVAL_S,
        staleness_limit_s=3 * PULL_INTERVAL_S,
    )
    await revocation.start()

    mandate = a_mandate(uuid.uuid4(), total=POOL_TOTAL)
    await make_pool_budget(migrated_engine, mandate_id=mandate.mandate_id, total=POOL_TOTAL)
    stack = await build_stack(
        ledger_url=postgres_url,
        mandate=mandate,
        pep_id="pep-ch02",
        lease_size=LEASE_SIZE,
        revocation=revocation,
    )
    child = attenuate(
        verify(stack.token, KEY_SET, now=NOW), [], agent_id="agt-child", role="worker"
    )
    child_block = verify(child, KEY_SET, now=NOW).revocation_ids[-1]

    async def pay_as(token: str) -> tuple[int, str | None]:
        response = await stack.client.post(
            "/proxy/payments",
            headers={"authorization": f"Bearer {token}"},
            json={"amount": str(PAYMENT), "recipient": {"account_id": "acct_1001"}},
        )
        reason = None if response.status_code == 200 else response.json().get("reason_code")
        return response.status_code, reason

    try:
        async with chaos_run(
            "CH-02",
            title="Kill Redis for 30 s",
            expected="revocation falls back to pull; leases unaffected",
            engine=migrated_engine,
        ) as run:
            run.note(
                "RedisRevocationSet as deployed, pulling GET /v1/revocations every 1 s with a 3 s "
                "staleness limit. A child token revoked in the database during the outage, with "
                "no publisher: only the pull can carry it."
            )
            before = await _paced(lambda: pay_as(stack.token), 4, "before")
            child_before = await _paced(lambda: pay_as(child), 2, "child before")
            run.load(before)

            run.event("stopping Redis")
            await asyncio.to_thread(redis_container.get_wrapped_container().stop, timeout=10)
            outage_started = time.perf_counter()
            async with make_session_factory(migrated_engine)() as session:
                await revoke(
                    session,
                    block_id=child_block,
                    scope="subtree",
                    reason="CH-2: revoked while Redis is down",
                    revoked_by="kc:ops",
                    expires_at=NOW + timedelta(days=1),
                    now=NOW,
                )
            run.event("child revoked in the database")
            refused_after: float | None = None
            #: Allowed before the pull carried the revocation: real spend, in the books.
            child_paid_before_refusal = 0
            for _ in range(40):
                status, reason = await pay_as(child)
                child_paid_before_refusal += status == 200
                if reason in {
                    ReasonCode.TOKEN_REVOKED.value,
                    ReasonCode.ANCESTOR_REVOKED.value,
                }:
                    refused_after = time.perf_counter() - outage_started
                    break
                await asyncio.sleep(0.25)
            root_during = await _paced(
                lambda: pay_as(stack.token),
                int((OUTAGE_S - (time.perf_counter() - outage_started)) / 0.25),
                "root during the outage",
            )
            run.load(root_during)

            run.event("starting Redis")
            await asyncio.to_thread(redis_container.get_wrapped_container().start)
            await asyncio.sleep(2)
            after = await _paced(lambda: pay_as(stack.token), 4, "after")
            run.load(after)
            await stack.settlement.drain()

            committed, _, _ = await available(migrated_engine, mandate.mandate_id)
            served = (
                before.ok + child_before.ok + child_paid_before_refusal + root_during.ok + after.ok
            )
            run.measure("child_paid_before_the_pull", child_paid_before_refusal)
            run.measure("child_refused_after_s", refused_after)
            run.measure("root_served_during_outage", root_during.ok)
            run.measure("root_refused_during_outage", sum(root_during.by_reason.values()))
            run.measure("served", served)
            run.measure("committed", committed)

        assert refused_after is not None, "the revocation never reached the PEP without Redis"
        assert refused_after < 3 * PULL_INTERVAL_S + 2
        assert root_during.ok > 0
        assert root_during.dropped == 0 and sum(root_during.by_reason.values()) == 0
        assert after.ok == 4
        assert committed == PAYMENT * served
        assert run.sidecar.clean
    finally:
        await stack.aclose(graceful=True, timeout=20)
        await revocation.aclose()
        await cp_client.aclose()
        await redis_client.aclose()
