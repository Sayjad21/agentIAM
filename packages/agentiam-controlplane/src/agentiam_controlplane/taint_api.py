"""`GET /v1/taint/{task_id}`: where a sink value came from, as a graph (spec 13 §8, BC-07).

Read from the task's decision records, which carry `taint` since BC-07, and joined to the
escalations those records opened. Names agents, tools, reads and argument labels; never a
value. The approver sees the pinned payee on the escalation screen, not here (NFR-5).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException, Path

from agentiam_controlplane.db.audit import custody
from agentiam_controlplane.db.escalations import list_for_task

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Mapping, Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from agentiam_core.escalation import Escalation

__all__ = ["build_router", "taint_graph"]


def _resolution(escalation: Escalation | None, *, now: datetime) -> dict[str, Any] | None:
    if escalation is None:
        return None
    return {
        "id": str(escalation.id),
        "state": escalation.state_at(now).value,
        "resolved_by": escalation.resolved_by,
        # Labels only: the values are on the escalation screen, for the approver.
        "pinned": sorted(escalation.pinned_args),
    }


def taint_graph(
    records: Sequence[Mapping[str, Any]], escalations: Sequence[Escalation], *, now: datetime
) -> dict[str, Any]:
    """Spec 13 §8: the agents exposed, the flows, and how each flow's escalation ended.

    Args:
        records: The task's decision records as stored, oldest first.
        escalations: The escalations the task opened.
        now: For an escalation's state: a pending one past its TTL reads as expired.
    """
    by_decision = {str(e.decision_id): e for e in escalations}
    exposed: dict[str, list[dict[str, Any]]] = {}
    flows: list[dict[str, Any]] = []
    unknown: list[dict[str, Any]] = []
    for record in records:
        taint = record.get("taint") or {}
        agent = str(record.get("agent_id", ""))
        decision = str(record.get("decision_id", ""))
        if taint.get("exposure") == "untrusted":
            exposed.setdefault(agent, []).append(
                {
                    "decision_id": decision,
                    "tool": record.get("tool_id"),
                    "at": record.get("timestamp"),
                }
            )
        resolution = _resolution(by_decision.get(decision), now=now)
        flows.extend(
            {
                "from_agent": flow.get("from_agent"),
                "to_agent": agent,
                "arg": flow.get("arg"),
                "read": flow.get("from_decision"),
                "from_tool": flow.get("from_tool"),
                "decision_id": decision,
                "outcome": record.get("outcome"),
                "reason_code": record.get("reason_code"),
                "escalation": resolution,
            }
            for flow in taint.get("flows") or []
        )
        unknown.extend(
            {
                "agent": agent,
                "decision_id": decision,
                "read": read,
                "reason_code": record.get("reason_code"),
                "escalation": resolution,
            }
            for read in taint.get("unknown_from") or []
        )
    return {
        "exposed": [{"agent_id": agent, "reads": reads} for agent, reads in exposed.items()],
        "flows": flows,
        "unknown": unknown,
    }


def build_router(
    *,
    session_factory: Callable[[], AsyncSession] | None,
    now: Callable[[], datetime] | None = None,
) -> APIRouter:
    """Wire `/v1/taint`. 503 without a database, like the tree and the exposure graph."""
    router = APIRouter(prefix="/v1/taint", tags=["Taint"])

    async def get_session() -> AsyncGenerator[AsyncSession, None]:
        if session_factory is None:
            raise HTTPException(status_code=503, detail="no database configured")
        async with session_factory() as session:
            yield session

    @router.get("/{task_id}")
    async def get_taint(
        task_id: uuid.UUID = Path(...),  # noqa: B008
        session: AsyncSession = Depends(get_session),  # noqa: B008
    ) -> dict[str, Any]:
        """Who read outside content, whose request carried a value from it, and the outcome."""
        at = now() if now else datetime.now(UTC)
        entries = await custody(session, task_id=task_id)
        escalations = await list_for_task(session, task_id=task_id)
        return {
            "task_id": str(task_id),
            "generated_at": at.isoformat(),
            **taint_graph([e.record for e in entries], escalations, now=at),
        }

    return router
