"""Declarative base and async engine/session construction.

Kept deliberately thin: a base class and two factory functions. Connection pooling
policy, retry, and settings loading belong to whichever ticket first needs them
(T-013 onward) — this ticket only needs a metadata target for Alembic and something
tests can connect with.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Final

from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

if TYPE_CHECKING:
    from sqlalchemy.engine import ExceptionContext


logger = logging.getLogger(__name__)


class Base(DeclarativeBase):
    """Declarative base for every control-plane ORM model."""


def make_engine(database_url: str, **engine_kwargs: object) -> AsyncEngine:
    """Build an async engine for `database_url` (a `postgresql+asyncpg://...` DSN).

    `engine_kwargs` passes through to `create_async_engine` — e.g. `poolclass=NullPool` for
    a test that needs more concurrent connections than the default pool allows.
    """
    return create_async_engine(database_url, **engine_kwargs)


#: ADR-095. How long one statement on a PEP's ledger connection may wait for its answer.
#: Long enough for a top-up across CH-5's 500 ms ledger (a few round trips), short against a
#: lease's 60 s TTL, so a call on a dead connection fails while the lease can still be topped
#: up from a fresh one.
DEFAULT_LEDGER_COMMAND_TIMEOUT_S: Final = 5.0


def make_ledger_engine(
    database_url: str,
    *,
    command_timeout_s: float = DEFAULT_LEDGER_COMMAND_TIMEOUT_S,
    connect_args: dict[str, object] | None = None,
    **engine_kwargs: object,
) -> AsyncEngine:
    """An engine for a PEP's ledger calls: every statement and every connect bounded (ADR-095).

    **Why a bound, and why the driver's.** CH-6 found a `RELEASE`, an audit write and an
    `ACQUIRE` each waiting for ever on a connection that would never answer, because nothing
    bounded a statement; a real network makes such connections too (an expired NAT entry, a
    host gone without a reset), and TCP keepalive notices them after hours. asyncpg's
    `command_timeout` raises at the bound and leaves the connection for the pool to discard,
    which `asyncio.wait_for` around a session does not (CH-4: the cancellation lands in
    SQLAlchemy's greenlet bridge, and the driver's own cleanup needs the dead socket).

    Raises:
        ValueError: `command_timeout_s` is not positive; an unbounded PEP is what this exists
            to prevent.
    """
    if not command_timeout_s > 0:
        raise ValueError(f"command_timeout_s must be positive, got {command_timeout_s!r}")
    args = dict(connect_args or {})
    args.setdefault("command_timeout", command_timeout_s)
    # Opening a connection is bounded too: a top-up drained at shutdown opens one, and behind
    # a black hole asyncpg's own default waits 60 s for it (CH-4-shutdown).
    args.setdefault("timeout", command_timeout_s)
    engine = make_engine(database_url, connect_args=args, **engine_kwargs)
    event.listen(engine.sync_engine, "handle_error", discard_timed_out_connection)
    return engine


def discard_timed_out_connection(context: ExceptionContext) -> None:
    """Treat a statement that hit the bound as a lost connection, so the pool discards it.

    **A timeout alone is not enough** (ADR-095, CH-4-shutdown). asyncpg answers one by sending
    a cancel request on a *new* connection and waiting, unbounded, for the server to close it,
    and every later statement on the timed-out connection waits for that cancel: its
    ROLLBACK, and its graceful close. Behind a black hole that accepts connections and never
    answers, the cancel never ends, and the connection, and any session on it, is stuck for
    good, the partition's heal included.

    So the driver connection is **aborted here**, and the error is marked a disconnect so the
    pool discards it and the next statement gets a new one. Marking alone is not enough: the
    pool's own close tries a graceful close first, and asyncpg's graceful close waits for the
    unanswered cancel before its timeout applies. An abort needs no network and cancels the
    pending cancel. A connection's state after a timeout is unknown anyway; nothing of value
    is lost by not reusing it.
    """
    if not isinstance(context.original_exception, TimeoutError):
        return
    # Documented as writable from `handle_error`; the stub declares the attribute read-only.
    context.is_disconnect = True  # type: ignore[misc]
    connection = context.connection
    if connection is None or connection.invalidated:
        return
    driver = connection.connection.driver_connection
    if driver is None:
        return
    try:
        driver.terminate()
    except Exception:  # the pool discards the connection either way
        logger.warning("could not abort a timed-out ledger connection", exc_info=True)


def make_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Build a session factory bound to `engine`."""
    return async_sessionmaker(engine, expire_on_commit=False)
