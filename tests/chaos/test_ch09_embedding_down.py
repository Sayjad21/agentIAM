"""CH-9 — the embedding service is down, on a strict route and a log-only one (`PLAN.md` §13.2).

*Expected (`PLAN.md`): strict scopes escalate, log-only allows.*

The shipped design does not meet the first half, by decision: drift is advisory, and spec 09 §5
fails it **open** when the model cannot be reached, on every route, because an outage of a
heuristic must not stop payments (CH-8 measured the strict side). This scenario adds the
log-only side and records both, so the gap between the plan and the decision is a measurement
rather than an assumption. Drift work is deferred; nothing here changes it.
"""

from __future__ import annotations

import copy
import uuid
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from agentiam_pep.drift import RuleBasedDriftOracle
from tests.chaos.harness import chaos_run, drive_load
from tests.chaos.pepstack import _ROUTES, a_mandate, build_stack, make_pool_budget
from tests.chaos.test_ch08_ollama_down import (
    EMBED_TIMEOUT_S,
    STALL_MARGIN_MS,
    TASK_INTENT,
    _dead_port,
    _intents,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

pytestmark = pytest.mark.chaos

POOL_TOTAL = Decimal("100000.0000")
LEASE_SIZE = Decimal("5000.0000")
PAYMENT = Decimal("10.0000")


def _routes() -> dict[str, object]:
    """Invoice reads `log_only`, payments `strict` (the default)."""
    routes = copy.deepcopy(_ROUTES)
    routes["routes"][0]["drift_mode"] = "log_only"
    routes["routes"][1]["drift_mode"] = "strict"
    return routes


async def test_ch09_embedding_down(migrated_engine: AsyncEngine, postgres_url: str) -> None:
    mandate = a_mandate(uuid.uuid4(), total=POOL_TOTAL, task_intent_text=TASK_INTENT)
    await make_pool_budget(migrated_engine, mandate_id=mandate.mandate_id, total=POOL_TOTAL)
    oracle = RuleBasedDriftOracle(
        base_url=f"http://127.0.0.1:{_dead_port()}", timeout=EMBED_TIMEOUT_S
    )
    stack = await build_stack(
        ledger_url=postgres_url,
        mandate=mandate,
        pep_id="pep-ch09",
        lease_size=LEASE_SIZE,
        drift_oracle=oracle,
        routes=_routes(),
    )
    try:
        async with chaos_run(
            "CH-09",
            title="Embedding service down",
            expected="strict scopes escalate, log-only allows",
            engine=migrated_engine,
        ) as run:
            strict = await drive_load(
                lambda i: stack.pay(PAYMENT, **_intents(i)),
                label="strict route (payments)",
                total=8,
                concurrency=2,
            )
            run.load(strict)

            async def read(i: int) -> tuple[int, str | None]:
                response = await stack.client.get(
                    "/proxy/invoices/inv_001", headers={**stack.auth, **_intents(100 + i)}
                )
                reason = None if response.status_code == 200 else response.json()["reason_code"]
                return response.status_code, reason

            log_only = await drive_load(
                read, label="log_only route (invoices)", total=8, concurrency=2
            )
            run.load(log_only)
            run.measure("strict_allowed", strict.ok)
            run.measure("strict_escalated", strict.by_reason.get("DRIFT_ESCALATION", 0))
            run.measure("log_only_allowed", log_only.ok)
            run.measure("strict_p99_ms", strict.percentile(99))
            run.measure("log_only_p99_ms", log_only.percentile(99))
            run.note(
                "PLAN.md expected strict scopes to escalate while the embedding service is "
                "down. The shipped design fails drift open on every route (spec 09 §5): an "
                "outage of an advisory heuristic must not stop payments, and an escalation per "
                "payment for the length of an outage would. Measured here: every request on "
                "both routes allowed, drift unassessed. Drift work is deferred; this records "
                "the gap rather than closing it."
            )

        assert strict.dropped == 0 and log_only.dropped == 0
        assert (strict.ok, log_only.ok) == (8, 8), "the shipped design fails drift open"
        assert strict.percentile(99) < STALL_MARGIN_MS + 300
        assert log_only.percentile(99) < STALL_MARGIN_MS + 300
        assert run.sidecar.clean
    finally:
        await stack.aclose()
        await oracle.embeddings.aclose()
