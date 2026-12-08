"""`scripts/serve_tools.py` — the NFR-2 baseline upstream and the witnessed rail.

`--workers` is APICTA-08's; the witnessed rail is spec 14's (ADR-096). Nothing binds a port
here: `uvicorn.run` is replaced, and what is asserted is what it was asked to do. The witnessed
app runs its lifespan in-process against a fake ledger;
`tests/integration/test_witnessed_rail.py` runs it against Postgres.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import uuid
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from agentiam_controlplane.db.voucher import ClaimStatus, Redemption, VoucherClaim
from agentiam_controlplane.witness import Witness
from agentiam_core.voucher import VOUCHER_HEADER
from scripts import serve_tools

#: Nothing listens on port 1, so a claim against it fails.
_URL = "postgresql+asyncpg://witness:not-printed@127.0.0.1:1/agentiam"
_PAYMENT = {"amount": "250.5000", "recipient": {"account_id": "acct_1"}}


class Recorder:
    def __init__(self) -> None:
        """Record nothing yet."""
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def __call__(self, *args: Any, **kwargs: Any) -> None:
        self.calls.append((args, kwargs))


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> Recorder:
    import uvicorn

    recorder = Recorder()
    monkeypatch.setattr(uvicorn, "run", recorder)
    return recorder


class TestWorkers:
    def test_one_worker_by_default(self) -> None:
        assert serve_tools.build_parser().parse_args([]).workers == 1

    def test_the_count_reaches_uvicorn(self, recorder: Recorder) -> None:
        serve_tools.main(["--workers", "4", "--port", "9"])
        (_args, kwargs) = recorder.calls[0]
        assert kwargs["workers"] == 4

    def test_the_app_is_passed_as_a_factory_import_string(self, recorder: Recorder) -> None:
        """Uvicorn refuses `workers > 1` for an app object: each worker must import it."""
        serve_tools.main(["--workers", "2"])
        (args, kwargs) = recorder.calls[0]
        assert args[0] == "agentiam_demo.tools:create_tools_app"
        assert kwargs["factory"] is True

    def test_the_import_string_names_a_real_factory(self) -> None:
        import importlib

        module, _, name = serve_tools.APP.partition(":")
        assert callable(getattr(importlib.import_module(module), name))

    @pytest.mark.parametrize("value", ["0", "-1"])
    def test_fewer_than_one_worker_is_refused(
        self, value: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit):
            serve_tools.build_parser().parse_args(["--workers", value])
        assert "at least 1" in capsys.readouterr().err

    def test_host_and_port_still_reach_uvicorn(self, recorder: Recorder) -> None:
        serve_tools.main(["--host", "0.0.0.0", "--port", "18081"])  # noqa: S104
        (_args, kwargs) = recorder.calls[0]
        assert (kwargs["host"], kwargs["port"]) == ("0.0.0.0", 18081)  # noqa: S104


class FakeLedger:
    """Grants every voucher one ৳1,000 lease and records each report."""

    def __init__(self, *, fail_reports: bool = False) -> None:
        """Answer every report, or raise on each when `fail_reports`."""
        self.lease_id = uuid.uuid4()
        self.fail_reports = fail_reports
        self.reports: list[list[Redemption]] = []

    async def claim(self, voucher: str) -> VoucherClaim:
        return VoucherClaim(
            status=ClaimStatus.CLAIMED,
            lease_id=self.lease_id,
            granted=Decimal(1000),
            redeemed=Decimal(0),
        )

    async def report(self, redemptions: Sequence[Redemption]) -> list[bool]:
        if self.fail_reports:
            raise ConnectionError("ledger unreachable")
        self.reports.append(list(redemptions))
        return [False] * len(redemptions)


def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://tools")


class TestAWitnessedRail:
    """With a witness login's URL in the environment, every payment is counted first."""

    def test_without_the_variable_the_rail_is_not_witnessed(
        self, recorder: Recorder, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(serve_tools.WITNESS_URL_ENV, raising=False)
        serve_tools.main([])
        (args, _kwargs) = recorder.calls[0]
        assert args[0] == serve_tools.APP

    def test_with_it_the_rail_is_one_app_with_a_journaled_witness(
        self, recorder: Recorder, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv(serve_tools.WITNESS_URL_ENV, _URL)
        monkeypatch.setenv(serve_tools.JOURNAL_ENV, str(tmp_path / "witness.journal"))
        serve_tools.main(["--port", "9"])
        (args, kwargs) = recorder.calls[0]
        assert isinstance(args[0], FastAPI)
        assert isinstance(args[0].state.witness, Witness)
        assert args[0].state.witness.durable
        assert "factory" not in kwargs
        assert kwargs["port"] == 9

    def test_a_witnessed_rail_refuses_to_start_without_a_journal(
        self,
        recorder: Recorder,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Spec 14 §5.1: without one, a crash lets each open lease's grant be spent again."""
        monkeypatch.setenv(serve_tools.WITNESS_URL_ENV, _URL)
        monkeypatch.delenv(serve_tools.JOURNAL_ENV, raising=False)
        with pytest.raises(SystemExit):
            serve_tools.main([])
        assert serve_tools.JOURNAL_ENV in capsys.readouterr().err
        assert recorder.calls == []

    def test_a_witnessed_rail_refuses_more_than_one_worker(
        self,
        recorder: Recorder,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Each worker keeps its own count: two would each honour a voucher's grant."""
        monkeypatch.setenv(serve_tools.WITNESS_URL_ENV, _URL)
        monkeypatch.setenv(serve_tools.JOURNAL_ENV, "witness.journal")
        with pytest.raises(SystemExit):
            serve_tools.main(["--workers", "2"])
        assert "one worker" in capsys.readouterr().err
        assert recorder.calls == []

    def test_the_url_and_its_password_are_never_printed(
        self,
        recorder: Recorder,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
    ) -> None:
        monkeypatch.setenv(serve_tools.WITNESS_URL_ENV, _URL)
        monkeypatch.setenv(serve_tools.JOURNAL_ENV, str(tmp_path / "witness.journal"))
        serve_tools.main([])
        out = capsys.readouterr()
        assert "not-printed" not in out.out + out.err
        assert "witnessed" in out.out

    async def test_a_payment_without_a_voucher_is_refused(self) -> None:
        app = serve_tools.witnessed_app(Witness(FakeLedger()))
        async with app.router.lifespan_context(app), _client(app) as client:
            response = await client.post("/payments", json=_PAYMENT)
        assert response.status_code == 402
        assert response.json()["detail"]["reason"] == "voucher_required"

    async def test_the_witness_reports_while_the_app_serves(self) -> None:
        ledger = FakeLedger()
        app = serve_tools.witnessed_app(Witness(ledger, report_interval_s=0.01))
        async with app.router.lifespan_context(app), _client(app) as client:
            response = await client.post(
                "/payments", json=_PAYMENT, headers={VOUCHER_HEADER: "v" * 64}
            )
            for _ in range(200):
                if ledger.reports:
                    break
                await asyncio.sleep(0.01)
        assert response.status_code == 200
        assert ledger.reports[0] == [Redemption(ledger.lease_id, Decimal("250.5000"))]

    async def test_what_it_accepted_is_reported_once_more_at_shutdown(self) -> None:
        """So a graceful restart loses nothing: the next claim returns the ledger's total."""
        ledger = FakeLedger()
        app = serve_tools.witnessed_app(Witness(ledger, report_interval_s=3600))
        async with app.router.lifespan_context(app), _client(app) as client:
            await client.post("/payments", json=_PAYMENT, headers={VOUCHER_HEADER: "v" * 64})
            assert ledger.reports == []
        assert ledger.reports == [[Redemption(ledger.lease_id, Decimal("250.5000"))]]

    async def test_a_failed_last_report_is_logged_and_shutdown_carries_on(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        closed: list[bool] = []

        async def close() -> None:
            closed.append(True)

        ledger = FakeLedger(fail_reports=True)
        app = serve_tools.witnessed_app(Witness(ledger, report_interval_s=3600), on_close=close)
        with caplog.at_level(logging.WARNING):
            async with app.router.lifespan_context(app), _client(app) as client:
                await client.post("/payments", json=_PAYMENT, headers={VOUCHER_HEADER: "v" * 64})
        assert closed == [True]
        assert "last report" in caplog.text

    async def test_with_the_ledger_unreachable_a_payment_is_refused(self, tmp_path: Path) -> None:
        """Fail closed: no claim, no payment."""
        app = serve_tools.create_witnessed_app(_URL, tmp_path / "witness.journal")
        async with app.router.lifespan_context(app), _client(app) as client:
            response = await client.post(
                "/payments", json=_PAYMENT, headers={VOUCHER_HEADER: "v" * 64}
            )
        assert response.status_code == 402
        assert response.json()["detail"]["reason"] == "ledger_unavailable"

    async def test_the_journal_is_closed_when_the_rail_stops(self, tmp_path: Path) -> None:
        app = serve_tools.create_witnessed_app(_URL, tmp_path / "witness.journal")
        async with app.router.lifespan_context(app):
            assert app.state.journal.settings() == ("wal", 2)
        with pytest.raises(sqlite3.ProgrammingError):
            app.state.journal.load()
