"""Serve the stub upstream on its own port — T-053's baseline.

NFR-2 is *proxy overhead*, which is a subtraction: what a request costs through the PEP
minus what the same request costs without it. That second number needs the upstream
reachable on its own, over the same transport, in its own process — otherwise the baseline
and the measurement differ in more ways than the one being measured.

The stub tools (T-004) are deliberately trivial: they exist so that a load test of the PEP
measures the PEP. If the upstream had real work to do, both numbers would grow by the same
amount and the *difference* would still be right, but the ratio a reader takes away from
the table would be meaningless.

**`--workers N`** (APICTA-08) runs N uvicorn processes, for a two-machine run where the stub
must keep up with a generator on another host. Measured on the Fedora development host it
changes nothing at the rates NFR-2 names: one worker served 490 RPS of a 500 RPS target at
p50 1.2 ms, and at a 1,000 RPS target one worker and four both stalled near 410-460 RPS with
the *generator's* scheduling lag at 5-7 s p99 — the limit was the single-process load
generator, not this. The August results' 138 RPS came from a run that recorded no host,
which is why `run_load_test.py` now records one.

**A witnessed rail** (spec 14, ADR-096). With `AGENTIAM_TOOLS_WITNESS_DATABASE_URL` set to a
witness login's database URL (`provision_db_roles` makes one), every payment is counted against
the voucher the PEP sent with it before any money moves, and refused without one. The witness
reports to the ledger every second while the app serves, and once more at shutdown, so a
graceful restart loses nothing. The URL is read from the environment, not the command line,
because it carries the login's password. A witnessed rail runs **one worker**: each worker
would keep its own count, and two would each honour a voucher's whole grant.

It also needs **a journal** (spec 14 §5.1, ADR-098): `AGENTIAM_TOOLS_WITNESS_JOURNAL` names a
file on a local disk where the witness writes each payment before it answers, so a crash
forgets nothing. Without one the rail refuses to start: a crashed in-memory witness honours the
rest of each open grant again.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from contextlib import asynccontextmanager, suppress
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
    from pathlib import Path

    from fastapi import FastAPI

    from agentiam_controlplane.witness import Witness

logger = logging.getLogger(__name__)

#: The app, as uvicorn's `factory` import string: with `workers > 1` every worker process
#: imports and builds its own copy, which an app object cannot be passed for.
APP: Final = "agentiam_demo.tools:create_tools_app"
#: A witness login's database URL. Set, the rail is witnessed (spec 14 §5).
WITNESS_URL_ENV: Final = "AGENTIAM_TOOLS_WITNESS_DATABASE_URL"
#: The witness's journal, a file on a local disk; required with the URL (spec 14 §5.1).
JOURNAL_ENV: Final = "AGENTIAM_TOOLS_WITNESS_JOURNAL"


def _workers(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"--workers must be at least 1, got {value}")
    return value


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI. Separate from `main` so it can be tested without binding a port."""
    parser = argparse.ArgumentParser(
        prog="serve_tools", description="Serve the M4 stub tools for load-test baselines."
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8081)
    parser.add_argument(
        "--workers", type=_workers, default=1, help="uvicorn worker processes (default 1)."
    )
    return parser


def witnessed_app(
    witness: Witness, *, on_close: Callable[[], Awaitable[None]] | None = None
) -> FastAPI:
    """The tools app with `witness` counting every payment, reporting while the app serves.

    At shutdown the witness reports once more, so what it accepted since its last cycle reaches
    the ledger; then `on_close` runs. A failed last report is logged: the ledger holds the
    leases it covers until a witness on the same login reports them.
    """
    from agentiam_demo.tools import create_tools_app

    app = create_tools_app(witness=witness)
    app.state.witness = witness

    @asynccontextmanager
    async def lifespan(_app: object) -> AsyncIterator[None]:
        reporting = asyncio.create_task(witness.run())
        try:
            yield
        finally:
            reporting.cancel()
            with suppress(asyncio.CancelledError):
                await reporting
            try:
                await witness.report_once()
            except Exception:  # the ledger holds the leases until a witness returns
                logger.warning("the witness's last report failed", exc_info=True)
            if on_close is not None:
                await on_close()

    app.router.lifespan_context = lifespan
    return app


def create_witnessed_app(database_url: str, journal_path: str | Path) -> FastAPI:
    """`witnessed_app` with a journaled witness on `database_url`'s login.

    Every ledger statement is bounded (ADR-095); the journal at `journal_path` is opened now,
    so a bad path fails at start, and closed after the witness's last report.
    """
    from agentiam_controlplane.db.base import make_ledger_engine, make_session_factory
    from agentiam_controlplane.witness import SessionWitnessLedger, Witness
    from agentiam_controlplane.witness_journal import SqliteJournal

    journal = SqliteJournal(journal_path)
    engine = make_ledger_engine(database_url)
    witness = Witness(SessionWitnessLedger(make_session_factory(engine)), journal=journal)

    async def close() -> None:
        try:
            await engine.dispose()
        finally:
            journal.close()

    app = witnessed_app(witness, on_close=close)
    app.state.journal = journal
    return app


def main(argv: Sequence[str] | None = None) -> int:
    """Serve until interrupted. Returns the process exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    witness_url = os.environ.get(WITNESS_URL_ENV)
    journal_path = os.environ.get(JOURNAL_ENV)
    if witness_url and args.workers != 1:
        parser.error(
            f"a witnessed rail runs one worker ({WITNESS_URL_ENV} is set): each worker "
            "keeps its own count, so two would each honour a voucher's whole grant"
        )

    import uvicorn

    if witness_url:
        if not journal_path:
            parser.error(
                f"a witnessed rail needs a journal: set {JOURNAL_ENV} to a file on a local "
                "disk (spec 14 §5.1); without one a crash lets each open grant be spent again"
            )
        print(f"stub tools on http://{args.host}:{args.port}, witnessed (spec 14)")
        uvicorn.run(
            create_witnessed_app(witness_url, journal_path),
            host=args.host,
            port=args.port,
            log_level="warning",
            access_log=False,
        )
        return 0
    print(f"stub tools on http://{args.host}:{args.port} ({args.workers} worker(s))")
    uvicorn.run(
        APP,
        factory=True,
        host=args.host,
        port=args.port,
        workers=args.workers,
        log_level="warning",
        access_log=False,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
