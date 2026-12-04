"""The identity tree's exposure overlay, and where the control plane gets its routes — BC-04.

The page only draws what `/v1/exposure` proves (spec 11), so what is pinned here is that it is
offered where there is something to show, that it asks the right endpoint, and that the route
table the bounds rest on is read the way a deployment sets it.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from agentiam_controlplane import app as app_module
from agentiam_controlplane.app import create_app
from agentiam_controlplane.db.base import make_engine, make_session_factory
from agentiam_core.exposure import ToolRoute
from scripts.serve_pep import ROUTES

_TASK = "d0d0d0d0-0000-4000-8000-000000000004"


async def _page(params: dict[str, str]) -> str:
    engine = make_engine("postgresql+asyncpg://unused:unused@127.0.0.1:1/unused")
    app = create_app(session_factory=make_session_factory(engine))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://cp") as c:
        response = await c.get("/identity-tree", params=params)
    assert response.status_code == 200
    return response.text


class TestTheOverlay:
    async def test_a_task_page_offers_the_worst_case_and_asks_the_exposure_endpoint(self) -> None:
        page = await _page({"task_id": _TASK})
        assert 'id="exposure-toggle"' in page
        assert "/v1/exposure/${taskId}" in page

    async def test_with_no_task_there_is_nothing_to_offer(self) -> None:
        assert 'id="exposure-toggle"' not in await _page({})


class TestTheRouteTable:
    def test_unset_means_no_route_table(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(app_module._ROUTES_PATH_ENV, raising=False)
        assert app_module._routes() is None

    def test_the_peps_own_file_is_read(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        path = tmp_path / "routes.json"
        path.write_text(json.dumps(ROUTES), encoding="utf-8")
        monkeypatch.setenv(app_module._ROUTES_PATH_ENV, str(path))
        routes = app_module._routes()
        assert routes is not None
        assert ToolRoute("payment:initiate", "payment_api", spends=True) in routes
        assert ToolRoute("invoice:read", "invoice_api", spends=False) in routes

    def test_a_path_that_cannot_be_read_refuses_to_start(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # Silently over-stating every agent's exposure would read as a finding.
        monkeypatch.setenv(app_module._ROUTES_PATH_ENV, str(tmp_path / "missing.json"))
        with pytest.raises(ValueError, match="route table"):
            app_module._routes()
