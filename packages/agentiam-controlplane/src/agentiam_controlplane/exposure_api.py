"""`GET /v1/exposure/{task_id}` — the worst case if a node is hijacked (spec 11, BC-04).

A snapshot, like `/v1/budgets/dashboard`: the figures are levels, and the next request
supersedes them. Every amount is a decimal string, `null` where no rule bounds it.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException, Path

from agentiam_controlplane.db.exposure import task_exposure

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from agentiam_core.exposure import Exposure, ExposureGraph, ToolRoute

__all__ = ["build_router", "graph_as_dict"]


def _amount(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def _exposure_as_dict(exposure: Exposure, reach: Sequence[int]) -> dict[str, Any]:
    return {
        "worst_case": _amount(exposure.worst_case),
        "binding": exposure.binding,
        "bounds": [
            {"rule": b.rule, "value": _amount(b.value), "reason": b.reason} for b in exposure.bounds
        ],
        "assumptions": list(exposure.assumptions),
        "per_window": _amount(exposure.per_window),
        "outside_books": list(exposure.outside_books),
        "reach": list(reach),
    }


def graph_as_dict(graph: ExposureGraph) -> dict[str, Any]:
    """The graph as JSON: nodes, edges, and each exposure with its attack path."""
    return {
        "nodes": [{"id": n.id, "kind": n.kind, "label": n.label} for n in graph.nodes],
        "edges": [
            {
                "source": e.source,
                "target": e.target,
                "kind": e.kind,
                "label": e.label,
                "unbounded": e.unbounded,
            }
            for e in graph.edges
        ],
        "exposures": {
            node_id: _exposure_as_dict(exposure, graph.reach(node_id))
            for node_id, exposure in graph.exposures.items()
        },
    }


def build_router(
    *,
    session_factory: Callable[[], AsyncSession] | None,
    routes: Sequence[ToolRoute] | None = None,
    now: Callable[[], datetime] | None = None,
) -> APIRouter:
    """Wire `/v1/exposure`. 503 without a database, like the tree and the budgets page."""
    router = APIRouter(prefix="/v1/exposure", tags=["Exposure"])

    async def get_session() -> AsyncGenerator[AsyncSession, None]:
        if session_factory is None:
            raise HTTPException(status_code=503, detail="no database configured")
        async with session_factory() as session:
            yield session

    @router.get("/{task_id}")
    async def get_exposure(
        task_id: uuid.UUID = Path(...),  # noqa: B008
        session: AsyncSession = Depends(get_session),  # noqa: B008
    ) -> dict[str, Any]:
        """Every agent's and every PEP login's worst case, the graph, and the attack paths."""
        at = now() if now else datetime.now(UTC)
        graph = await task_exposure(session, task_id=task_id, routes=routes, now=at)
        return {
            "task_id": str(task_id),
            "generated_at": at.isoformat(),
            "routes_known": routes is not None,
            **graph_as_dict(graph),
        }

    return router
