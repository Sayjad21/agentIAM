"""The witness's journal keeps its counts across a crash — spec 14 §5.1, ADR-098.

`SqliteJournal` alone here; `tests/unit/test_witness.py` covers how the witness uses it, and
`tests/integration/test_voucher_model.py` crashes a real witness mid-trace against Postgres.
"""

from __future__ import annotations

import hashlib
import sqlite3
import uuid
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from agentiam_controlplane.witness_journal import JournalEntry, SqliteJournal

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

_VOUCHER = "ab" * 32


def _entry(redeemed: str = "12.3400", *, closed: bool = False) -> JournalEntry:
    return JournalEntry(
        key=hashlib.sha256(_VOUCHER.encode()).digest(),
        lease_id=uuid.UUID(int=7),
        granted=Decimal("100.0000"),
        redeemed=Decimal(redeemed),
        closed=closed,
    )


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "witness.journal"


@pytest.fixture
def journal(path: Path) -> Iterator[SqliteJournal]:
    opened = SqliteJournal(path)
    yield opened
    opened.close()


class TestDurability:
    def test_what_was_recorded_is_what_a_reopened_journal_loads(
        self, path: Path, journal: SqliteJournal
    ) -> None:
        journal.record(_entry())
        journal.close()  # the process ends

        reopened = SqliteJournal(path)
        try:
            assert reopened.load() == [_entry()]
        finally:
            reopened.close()

    def test_amounts_come_back_exact(self, journal: SqliteJournal) -> None:
        journal.record(_entry("0.0001"))
        (loaded,) = journal.load()
        assert loaded.redeemed == Decimal("0.0001")
        assert isinstance(loaded.redeemed, Decimal)

    def test_a_later_record_replaces_the_count_and_the_closed_flag(
        self, journal: SqliteJournal
    ) -> None:
        journal.record(_entry("10"))
        journal.record(_entry("25", closed=True))
        assert journal.load() == [_entry("25", closed=True)]

    def test_a_forgotten_voucher_is_not_loaded(self, journal: SqliteJournal) -> None:
        journal.record(_entry())
        journal.forget(_entry().key)
        assert journal.load() == []

    def test_every_commit_is_synced_to_disk(self, path: Path, journal: SqliteJournal) -> None:
        """WAL with `synchronous = FULL`: a commit survives power loss, not only a crash."""
        assert journal.settings() == ("wal", 2)

    def test_each_record_is_committed_on_its_own(self, path: Path, journal: SqliteJournal) -> None:
        """Another connection sees a record at once: nothing waits in an open transaction."""
        journal.record(_entry())
        other = sqlite3.connect(path)
        try:
            assert other.execute("SELECT count(*) FROM vouchers").fetchone() == (1,)
        finally:
            other.close()


class TestWhatItKeeps:
    def test_the_voucher_itself_is_never_written(self, path: Path, journal: SqliteJournal) -> None:
        """A voucher is a bearer secret; the journal, like the ledger, keeps its hash."""
        journal.record(_entry())
        journal.close()
        stored = b"".join(p.read_bytes() for p in path.parent.iterdir())
        assert _VOUCHER.encode() not in stored
        assert hashlib.sha256(_VOUCHER.encode()).digest() in stored

    def test_a_key_that_is_not_a_sha256_is_refused(self, journal: SqliteJournal) -> None:
        with pytest.raises(sqlite3.IntegrityError):
            journal.record(
                JournalEntry(
                    key=_VOUCHER.encode(),
                    lease_id=uuid.UUID(int=7),
                    granted=Decimal(1),
                    redeemed=Decimal(0),
                )
            )
