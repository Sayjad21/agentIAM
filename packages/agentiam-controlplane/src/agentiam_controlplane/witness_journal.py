"""The witness's journal: its per-voucher count, durable before money moves — spec 14 §5.1.

A witness that counts only in memory forgets, on a crash, what it accepted since its last
report, and honours the rest of each grant again (ADR-098). This keeps one row per voucher the
witness holds in a local SQLite database, in WAL mode with `synchronous = FULL`, so a commit
survives power loss as well as a crash. Each write is its own transaction, committed before the
call returns. SQLite is the standard library's; no dependency is added.

The witness decides what to write and when (`agentiam_controlplane.witness`); this only stores
it. The voucher itself, a bearer secret, is never stored: a row is keyed by its SHA-256, as the
ledger's `leases.voucher_hash` is.

The file must be on a local file system: SQLite's WAL uses shared memory beside it.
"""

from __future__ import annotations

import sqlite3
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["JournalEntry", "SqliteJournal"]

#: `PRAGMA synchronous` reads back as a number; FULL is 2.
_FULL: Final = 2

_SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS vouchers (
    key      BLOB PRIMARY KEY CHECK (typeof(key) = 'blob' AND length(key) = 32),
    lease_id TEXT NOT NULL,
    granted  TEXT NOT NULL,
    redeemed TEXT NOT NULL,
    closed   INTEGER NOT NULL CHECK (closed IN (0, 1))
)
"""

_UPSERT: Final = """
INSERT INTO vouchers (key, lease_id, granted, redeemed, closed) VALUES (?, ?, ?, ?, ?)
ON CONFLICT (key) DO UPDATE SET redeemed = excluded.redeemed, closed = excluded.closed
"""


@dataclass(frozen=True)
class JournalEntry:
    """What the witness holds for one voucher."""

    #: SHA-256 of the voucher.
    key: bytes
    lease_id: uuid.UUID
    granted: Decimal
    #: Every redemption the witness has accepted against the voucher, in total.
    redeemed: Decimal
    #: The ledger said the lease has closed: no more payments, and report it as final.
    closed: bool = False


class SqliteJournal:
    """A `WitnessJournal` in one SQLite file."""

    def __init__(self, path: str | Path) -> None:
        """Open (creating if need be) the journal at `path`, set to sync every commit.

        Raises:
            sqlite3.Error: The file cannot be opened or is not a journal.
            RuntimeError: SQLite would not use WAL there (a file system without shared memory).
        """
        # Autocommit: every statement is its own transaction, committed before it returns.
        self._db = sqlite3.connect(path, isolation_level=None)
        try:
            (mode,) = self._db.execute("PRAGMA journal_mode = WAL").fetchone()
            if mode != "wal":
                raise RuntimeError(f"the witness journal needs WAL, and {path} gave {mode!r}")
            self._db.execute("PRAGMA synchronous = FULL")
            self._db.execute(_SCHEMA)
        except BaseException:
            self._db.close()
            raise

    def settings(self) -> tuple[str, int]:
        """`(journal_mode, synchronous)` as SQLite reports them, for a health check."""
        (mode,) = self._db.execute("PRAGMA journal_mode").fetchone()
        (synchronous,) = self._db.execute("PRAGMA synchronous").fetchone()
        return str(mode), int(synchronous)

    def load(self) -> list[JournalEntry]:
        """Every voucher held, as last written."""
        rows = self._db.execute(
            "SELECT key, lease_id, granted, redeemed, closed FROM vouchers ORDER BY rowid"
        ).fetchall()
        return [
            JournalEntry(
                key=bytes(key),
                lease_id=uuid.UUID(lease_id),
                granted=Decimal(granted),
                redeemed=Decimal(redeemed),
                closed=bool(closed),
            )
            for key, lease_id, granted, redeemed, closed in rows
        ]

    def record(self, entry: JournalEntry) -> None:
        """Write `entry`, replacing the voucher's count and closed flag; durable on return."""
        self._db.execute(
            _UPSERT,
            (
                entry.key,
                str(entry.lease_id),
                str(entry.granted),
                str(entry.redeemed),
                int(entry.closed),
            ),
        )

    def forget(self, key: bytes) -> None:
        """Drop the voucher with SHA-256 `key`: its lease is finalized."""
        self._db.execute("DELETE FROM vouchers WHERE key = ?", (key,))

    def close(self) -> None:
        """Close the file. A closed journal refuses every call."""
        self._db.close()
