"""ADR-095: every statement on a PEP's ledger connection is bounded.

CH-6 found PEP ledger calls (a `RELEASE`, an audit write, an `ACQUIRE`) waiting for ever on a
connection that would never answer, because nothing bounded a statement. A real network makes
such connections too: a NAT entry that expires, a host that vanishes without a reset. The
engine every PEP-side ledger client is built from now carries asyncpg's `command_timeout`.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import create_async_engine

from agentiam_controlplane.db import base


@pytest.fixture
def built(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    def fake(database_url: str, **engine_kwargs: Any) -> Any:
        seen.update(url=database_url, **engine_kwargs)
        seen["engine"] = create_async_engine(database_url)
        return seen["engine"]

    monkeypatch.setattr(base, "make_engine", fake)
    return seen


def test_a_ledger_engine_bounds_every_statement_by_default(built: dict[str, Any]) -> None:
    assert base.make_ledger_engine("postgresql+asyncpg://pep@ledger/db") is built["engine"]
    assert built["url"] == "postgresql+asyncpg://pep@ledger/db"
    bound = base.DEFAULT_LEDGER_COMMAND_TIMEOUT_S
    # A statement and a new connection are both bounded: a top-up drained at shutdown opens a
    # connection, and behind a black hole asyncpg's own connect timeout is 60 s.
    assert built["connect_args"] == {"command_timeout": bound, "timeout": bound}


def test_the_bound_is_configurable(built: dict[str, Any]) -> None:
    base.make_ledger_engine("postgresql+asyncpg://x/db", command_timeout_s=1.5)
    assert built["connect_args"] == {"command_timeout": 1.5, "timeout": 1.5}


def test_other_connection_arguments_and_engine_options_pass_through(
    built: dict[str, Any],
) -> None:
    base.make_ledger_engine(
        "postgresql+asyncpg://x/db",
        connect_args={"server_settings": {"application_name": "pep-1"}},
        pool_size=3,
    )
    assert built["connect_args"] == {
        "server_settings": {"application_name": "pep-1"},
        "command_timeout": base.DEFAULT_LEDGER_COMMAND_TIMEOUT_S,
        "timeout": base.DEFAULT_LEDGER_COMMAND_TIMEOUT_S,
    }
    assert built["pool_size"] == 3


def test_a_timed_out_connection_is_treated_as_lost(built: dict[str, Any]) -> None:
    engine = base.make_ledger_engine("postgresql+asyncpg://x/db")
    assert event.contains(engine.sync_engine, "handle_error", base.discard_timed_out_connection)


@pytest.mark.parametrize(
    ("raised", "lost"),
    [(TimeoutError(), True), (ConnectionResetError(), False), (ValueError(), False)],
)
def test_only_a_timeout_marks_the_connection_lost(raised: BaseException, lost: bool) -> None:
    driver = _Driver()
    context = _context(raised, driver)
    base.discard_timed_out_connection(context)
    assert context.is_disconnect is lost
    assert driver.terminated == int(lost)


def test_a_timed_out_connection_is_aborted_before_the_pool_closes_it() -> None:
    """A timed-out connection is aborted, not closed gracefully.

    The pool's own close tries a graceful close first, and asyncpg's waits for the
    unanswered cancel; only an abort ends a connection behind a black hole.
    """
    driver = _Driver()
    base.discard_timed_out_connection(_context(TimeoutError(), driver))
    assert driver.terminated == 1


def test_an_already_invalidated_or_absent_connection_is_left_alone() -> None:
    driver = _Driver()
    invalidated = _context(TimeoutError(), driver)
    invalidated.connection.invalidated = True
    base.discard_timed_out_connection(invalidated)
    absent = SimpleNamespace(
        original_exception=TimeoutError(), is_disconnect=False, connection=None
    )
    base.discard_timed_out_connection(absent)  # type: ignore[arg-type]
    assert driver.terminated == 0
    assert invalidated.is_disconnect and absent.is_disconnect


def test_a_connection_with_no_driver_left_is_still_marked_lost() -> None:
    context = _context(TimeoutError(), None)
    base.discard_timed_out_connection(context)
    assert context.is_disconnect


def test_an_abort_that_fails_is_logged_and_the_connection_still_discarded(
    caplog: pytest.LogCaptureFixture,
) -> None:
    driver = _BrokenDriver()
    context = _context(TimeoutError(), driver)
    with caplog.at_level(logging.WARNING, logger=base.__name__):
        base.discard_timed_out_connection(context)
    assert context.is_disconnect
    assert driver.terminated == 1
    assert "could not abort a timed-out ledger connection" in caplog.text


class _Driver:
    def __init__(self) -> None:
        self.terminated = 0

    def terminate(self) -> None:
        self.terminated += 1


class _BrokenDriver(_Driver):
    def terminate(self) -> None:
        super().terminate()
        raise OSError("the socket is already gone")


def _context(raised: BaseException, driver: _Driver | None) -> Any:
    return SimpleNamespace(
        original_exception=raised,
        is_disconnect=False,
        connection=SimpleNamespace(
            invalidated=False, connection=SimpleNamespace(driver_connection=driver)
        ),
    )


@pytest.mark.parametrize("bad", [0.0, -1.0])
def test_an_unbounded_or_negative_bound_is_refused(built: dict[str, Any], bad: float) -> None:
    with pytest.raises(ValueError, match="command_timeout_s"):
        base.make_ledger_engine("postgresql+asyncpg://x/db", command_timeout_s=bad)
