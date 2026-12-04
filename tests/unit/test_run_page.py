"""`/run` shows what each agent's token enforces, and says why a spawn was refused — BC-02.

`STATUS.md` gap 42, as a judge met it: a child spawned at ৳9,000 under a ৳5,000 parent was
accepted with no word, and listed at ৳9,000 while its token enforced ৳5,000. These drive the
page over HTTP, as the browser does, with no database (the task falls back to the demo
mandate, which is all the spawn path needs).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

import httpx
import pytest

from agentiam_controlplane.app import create_app
from agentiam_controlplane.settings import ControlPlaneSettings
from agentiam_core.tokens import generate_keypair

_KEYS = generate_keypair()
_SETTINGS = ControlPlaneSettings(
    root_private_key=_KEYS.private_key,
    root_public_key=_KEYS.public_key,
    approvers=frozenset({"kc:farhana"}),
    session_secret_key="test-session-secret",  # noqa: S106 — throwaway test signing key
    pep_url="http://pep",
)


@pytest.fixture
async def console() -> httpx.AsyncClient:
    app = create_app(
        session_factory=None,
        escalation_settings=_SETTINGS,
        now=lambda: datetime.now(UTC),
    )
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://cp")


async def _task(console: httpx.AsyncClient) -> str:
    page = await console.post(
        "/run/task",
        data={
            "description": "Buy packaging stock",
            "budget": "500000",
            "scopes": ["invoice:read", "vendor:read", "payment:initiate"],
        },
    )
    match = re.search(r"task ([0-9a-f-]{36})", page.text)
    assert match, page.text
    return match.group(1)


async def _spawn(
    console: httpx.AsyncClient,
    task_id: str,
    *,
    parent: str,
    agent: str,
    ceiling: str,
    scopes: list[str],
) -> str:
    page = await console.post(
        "/run/agent",
        data={
            "task_id": task_id,
            "parent_id": parent,
            "agent_id": agent,
            "role": "worker",
            "ceiling": ceiling,
            "scopes": scopes,
        },
    )
    assert page.status_code == 200
    return page.text


async def _procurement(console: httpx.AsyncClient) -> str:
    task_id = await _task(console)
    await _spawn(
        console,
        task_id,
        parent="root",
        agent="procurement",
        ceiling="75000",
        scopes=["vendor:read", "payment:initiate"],
    )
    return task_id


async def test_a_spawn_is_confirmed_with_the_chain_the_token_carries(
    console: httpx.AsyncClient,
) -> None:
    task_id = await _procurement(console)
    page = await _spawn(
        console,
        task_id,
        parent="procurement",
        agent="agt-payer",
        ceiling="5000",
        scopes=["payment:initiate"],
    )
    assert "Spawned agt-payer under procurement" in page
    assert "৳500,000 (task) → ৳75,000 (procurement) → ৳5,000 (agt-payer)" in page
    assert 'aria-label="authority chain"' in page


async def test_a_child_wider_than_an_ancestor_is_refused_naming_the_ancestor(
    console: httpx.AsyncClient,
) -> None:
    task_id = await _procurement(console)
    await _spawn(
        console,
        task_id,
        parent="procurement",
        agent="agt-payer",
        ceiling="5000",
        scopes=["payment:initiate"],
    )
    page = await _spawn(
        console,
        task_id,
        parent="agt-payer",
        agent="agt-greedy",
        ceiling="9000",
        scopes=["payment:initiate"],
    )
    assert "Refused at spawn" in page
    assert "a ceiling of ৳9,000 is above ৳5,000, set by agt-payer" in page
    assert "Spawned" not in page
    # The refused agent is not listed anywhere, at ৳9,000 or otherwise.
    assert ">agt-greedy<" not in page
