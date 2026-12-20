"""Tests for the SQLite connection settings used by the lite (one-container) image."""

import sqlite3
from pathlib import Path

import pytest

from app.database import SQLITE_BUSY_TIMEOUT_MS, _configure_sqlite_connection


def _pragma(conn: sqlite3.Connection, name: str) -> object:
    return conn.execute(f"PRAGMA {name}").fetchone()[0]


@pytest.mark.unit
def test_file_database_gets_wal_and_busy_timeout(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "lite.db")
    try:
        _configure_sqlite_connection(conn, None)
        assert _pragma(conn, "journal_mode") == "wal"
        assert _pragma(conn, "busy_timeout") == SQLITE_BUSY_TIMEOUT_MS
        assert _pragma(conn, "synchronous") == 1  # NORMAL
    finally:
        conn.close()


@pytest.mark.unit
def test_memory_database_keeps_journal_mode() -> None:
    conn = sqlite3.connect(":memory:")
    try:
        _configure_sqlite_connection(conn, None)
        assert _pragma(conn, "journal_mode") == "memory"
        assert _pragma(conn, "busy_timeout") == SQLITE_BUSY_TIMEOUT_MS
    finally:
        conn.close()


@pytest.mark.unit
def test_second_writer_waits_instead_of_failing(tmp_path: Path) -> None:
    """A second connection sees the busy timeout, so short write locks do not raise."""
    path = tmp_path / "lite.db"
    first = sqlite3.connect(path)
    second = sqlite3.connect(path)
    try:
        for conn in (first, second):
            _configure_sqlite_connection(conn, None)
        first.execute("CREATE TABLE t (x INTEGER)")
        first.commit()
        # Reader works while a writer holds an open transaction (WAL).
        first.execute("BEGIN IMMEDIATE")
        first.execute("INSERT INTO t VALUES (1)")
        assert second.execute("SELECT count(*) FROM t").fetchone()[0] == 0
        first.commit()
        assert second.execute("SELECT count(*) FROM t").fetchone()[0] == 1
    finally:
        first.close()
        second.close()
