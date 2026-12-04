"""The custody bundle and its graph over HTTP — spec 12 §6, §8, BC-06.

* `GET /v1/custody/key` — the audit service's public key and its id. Convenient, and not to be
  trusted on its own: an auditor compares it with the `audit_public_key.hex` the deployment
  published, because a key fetched from the server being audited proves nothing.
* `GET /v1/custody/{decision_id}` — seals, then returns the bundle for the decision's task.
  `?download=1` sends it as a file.
* `GET /v1/custody/{decision_id}/graph` — the same bundle verified here, with the same
  `verify_bundle` the offline CLI runs, and turned into the custody graph the console draws.
* `GET /v1/custody/payments` — the newest payment decisions, for the console's picker.

Every route answers 503 without a database or without an audit key: "not wired" is visible
rather than a boot failure, the shape `audit_api` uses.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse
from sqlalchemy import select

from agentiam_controlplane.db.custody import CustodyNotFoundError, export_bundle
from agentiam_controlplane.db.models import AuditRecordRow
from agentiam_core.custody import custody_graph, key_id_for, public_key_hex, verify_bundle

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy.ext.asyncio import AsyncSession

    from agentiam_controlplane.settings import AuditSigningSettings

__all__ = ["build_router", "recent_payments"]


async def recent_payments(session: AsyncSession, *, limit: int = 20) -> list[dict[str, Any]]:
    """The newest `payment:initiate` decisions of any outcome, newest first."""
    rows = (
        (
            await session.execute(
                select(AuditRecordRow)
                .where(AuditRecordRow.record["scope"].astext == "payment:initiate")
                .order_by(AuditRecordRow.seq.desc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return [
        {
            "seq": r.seq,
            "decision_id": str(r.decision_id),
            "task_id": r.record.get("task_id"),
            "agent_id": r.record.get("agent_id"),
            "outcome": r.record.get("outcome"),
            "reason_code": r.record.get("reason_code"),
            "timestamp": r.record.get("timestamp"),
            "signed": r.key_id is not None,
            # Made with a token re-minted on approval (`ELEVATED_ROLE`): the payment a human
            # signed off, which is the one the custody demo exports.
            "elevated": r.record.get("role") == "elevated",
        }
        for r in rows
    ]


def build_router(
    *,
    session_factory: Callable[[], AsyncSession] | None,
    audit: AuditSigningSettings | None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> APIRouter:
    """Wire `/v1/custody`."""
    router = APIRouter(prefix="/v1/custody", tags=["Custody"])

    def wired() -> tuple[Callable[[], AsyncSession], AuditSigningSettings]:
        if session_factory is None:
            raise HTTPException(status_code=503, detail="no database configured")
        if audit is None:
            raise HTTPException(
                status_code=503,
                detail="no audit signing key configured "
                "(AGENTIAM_CONTROLPLANE_AUDIT_SIGNING_KEY_PATH): nothing is sealed or attested",
            )
        return session_factory, audit

    async def bundle_for(decision_id: uuid.UUID) -> dict[str, Any]:
        factory, settings = wired()
        async with factory() as session:
            try:
                return await export_bundle(
                    session, decision_id=decision_id, audit_key=settings.signing_key, now=now()
                )
            except CustodyNotFoundError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/key")
    async def audit_key() -> JSONResponse:
        _, settings = wired()
        public = public_key_hex(settings.signing_key.public_key())
        return JSONResponse({"audit_key_id": key_id_for(public), "public_key": public})

    @router.get("/payments")
    async def payments(limit: int = Query(default=20, ge=1, le=200)) -> JSONResponse:
        factory, _ = wired()
        async with factory() as session:
            return JSONResponse(await recent_payments(session, limit=limit))

    @router.get("/{decision_id}")
    async def bundle(decision_id: uuid.UUID, download: bool = False) -> JSONResponse:
        exported = await bundle_for(decision_id)
        headers = (
            {"Content-Disposition": f'attachment; filename="custody-{str(decision_id)[:8]}.json"'}
            if download
            else None
        )
        return JSONResponse(exported, headers=headers)

    @router.get("/{decision_id}/graph")
    async def graph(decision_id: uuid.UUID) -> JSONResponse:
        exported = await bundle_for(decision_id)
        _, settings = wired()
        verification = verify_bundle(exported, settings.signing_key.public_key())
        body = custody_graph(exported, verification)
        body["checks"] = [
            {"kind": c.kind, "subject": c.subject, "ok": c.ok, "detail": c.detail}
            for c in verification.checks
        ]
        body["audit_key_id"] = exported["audit_key_id"]
        return JSONResponse(body)

    return router
