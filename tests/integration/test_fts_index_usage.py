"""Live PostgreSQL test for migration 013: the real FTS query must use its indexes.

Starts from the index migration 004 created (wrong regex literal), shows that the
query cannot use it, applies migration 013 and checks plan and results. Sequential
scans are disabled for the session, so a remaining one means no index is usable.
Also covers interrupted builds, which leave an INVALID index behind. Migration 013
uses psql meta-commands, so it runs through psql like in a real deployment.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from lore import search
from lore.db_client import LocalPostgresClient

pytestmark = [pytest.mark.slow, pytest.mark.integration]

psycopg2 = pytest.importorskip("psycopg2")

MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"
MIGRATION_013 = MIGRATIONS / "013_kb_fts_simple_index_fix.sql"
TOPIC = "fts-index-usage-test"
OLD_INDEX = "idx_kb_search_simple"
NEW_INDEX = "idx_kb_search_simple_sep"


def _db() -> dict[str, str]:
    return {
        "host": os.getenv("DB_HOST", "localhost"),
        "port": os.getenv("DB_PORT", "5432"),
        "dbname": os.getenv("DB_NAME", "lore"),
        "user": os.getenv("DB_USER", "lore_user"),
        "password": os.getenv("DB_PASSWORD", ""),
    }


@pytest.fixture
def conn() -> Iterator[Any]:
    """Connection to a database in the state migrations 004 and 011 leave."""
    if os.getenv("DB_BACKEND", "").strip().lower() not in {"local", "postgres", "postgresql"}:
        pytest.skip("DB_BACKEND is not PostgreSQL")
    if shutil.which("psql") is None:
        pytest.skip("psql is not installed")
    try:
        c = psycopg2.connect(**_db(), connect_timeout=3)
    except psycopg2.OperationalError as exc:
        pytest.skip(f"Cannot connect to PostgreSQL: {exc}")
    c.autocommit = True
    with c.cursor() as cur:
        cur.execute("SELECT to_regclass('knowledge.kb_entries')")
        if cur.fetchone()[0] is None:
            c.close()
            pytest.skip("knowledge.kb_entries missing (schema not bootstrapped)")
        cur.execute("ALTER TABLE knowledge.kb_entries ADD COLUMN IF NOT EXISTS trust_score REAL")
        cur.execute(f"DROP INDEX IF EXISTS knowledge.{NEW_INDEX}, knowledge.{OLD_INDEX}")
        _apply(cur, "004_dual_fts_index.sql")
        _apply(cur, "011_kb_fts_english_combined_index.sql")
    yield c
    with c.cursor() as cur:
        cur.execute("DELETE FROM knowledge.kb_entries WHERE topic = %s", (TOPIC,))
    c.close()


def _apply(cur: Any, name: str) -> None:
    # One statement per call: CONCURRENTLY cannot run in a multi-statement string.
    lines = (MIGRATIONS / name).read_text().splitlines()
    sql = "\n".join(line for line in lines if not line.startswith("--"))
    for statement in filter(str.strip, sql.split(";")):
        cur.execute(statement)


def _run_013(path: Path = MIGRATION_013, options: str = "") -> subprocess.CompletedProcess[str]:
    """Run the migration through psql, deliberately without ON_ERROR_STOP."""
    db = _db()
    return subprocess.run(
        ["psql", "-X", "-h", db["host"], "-p", db["port"], "-U", db["user"]]
        + ["-d", db["dbname"], "-f", str(path)],
        env={**os.environ, "PGPASSWORD": db["password"], "PGOPTIONS": options},
        capture_output=True,
        text=True,
        timeout=25,
        check=False,
    )


def _run_013_interrupted(path: Path = MIGRATION_013) -> subprocess.CompletedProcess[str]:
    """Run it while an open write transaction makes CONCURRENTLY wait until it times out."""
    writer = psycopg2.connect(**_db())
    try:
        with writer.cursor() as cur:
            cur.execute(
                "INSERT INTO knowledge.kb_entries (kb_id, topic, title, content) "
                "VALUES ('fts-usage-open', %s, 't', 'c')",
                (TOPIC,),
            )
        return _run_013(path, "-c statement_timeout=500ms")
    finally:
        writer.rollback()
        writer.close()


def _index_valid(conn: Any, name: str) -> bool | None:
    """``indisvalid`` of the index, or None when it does not exist."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(%s)",
            (f"knowledge.{name}",),
        )
        row = cur.fetchone()
    return row[0] if row else None


def _search_ids(conn: Any, query: str) -> list[str]:
    client = MagicMock()
    client._get_connection.return_value = conn
    return [r["kb_id"] for r in search.fts_search_postgres(client, query, TOPIC, 50)]


def _plan(conn: Any, query: str) -> str:
    """EXPLAIN the statement fts_search_postgres really sends."""
    client = MagicMock()
    recorder = client._get_connection.return_value.cursor.return_value
    recorder.description, recorder.fetchall.return_value = [("kb_id",)], []
    search.fts_search_postgres(client, query, None, 50)
    sql, params = recorder.execute.call_args.args
    with conn.cursor() as cur:
        cur.execute("EXPLAIN " + sql, params)
        return "\n".join(row[0] for row in cur.fetchall())


def test_migration_013_makes_fts_indexes_usable(conn: Any) -> None:
    docs = {
        "fts-usage-1": "asyncio.gather runs awaitables",
        "fts-usage-2": r"path C:\srv\asyncio\gather on disk",
        "fts-usage-3": "nothing relevant here",
    }
    with conn.cursor() as cur:
        for kb_id, content in docs.items():
            cur.execute(
                "INSERT INTO knowledge.kb_entries (kb_id, topic, title, content) "
                "VALUES (%s, %s, %s, %s)",
                (kb_id, TOPIC, kb_id, content),
            )
        cur.execute("SET enable_seqscan = off")
        assert "Seq Scan on kb_entries" in _plan(conn, "asyncio gather")
        before = _search_ids(conn, "asyncio gather")

    for _ in range(2):  # the second run must be a harmless no-op
        result = _run_013()
        assert result.returncode == 0, result.stderr
        assert _index_valid(conn, NEW_INDEX) is True
        assert _index_valid(conn, OLD_INDEX) is None

    plan = _plan(conn, "asyncio gather")
    assert "Seq Scan" not in plan, plan
    assert NEW_INDEX in plan, plan
    assert "idx_kb_entries_fts_english_combined" in plan, plan
    # Compared as sets: rows with equal scores have no defined order.
    assert set(_search_ids(conn, "asyncio gather")) == set(before)
    assert set(before) == {"fts-usage-1", "fts-usage-2"}


def test_rerun_after_interrupted_build_recovers(conn: Any) -> None:
    interrupted = _run_013_interrupted()
    assert _index_valid(conn, NEW_INDEX) is False, interrupted.stderr
    assert interrupted.returncode != 0
    assert _index_valid(conn, OLD_INDEX) is True

    rerun = _run_013()
    assert rerun.returncode == 0, rerun.stderr
    assert _index_valid(conn, NEW_INDEX) is True
    assert _index_valid(conn, OLD_INDEX) is None


def test_old_index_survives_while_new_one_is_invalid(conn: Any, tmp_path: Path) -> None:
    _run_013_interrupted()
    # Interrupted again: the invalid index can be neither dropped nor rebuilt.
    assert _run_013_interrupted().returncode != 0
    assert _index_valid(conn, NEW_INDEX) is not True
    assert _index_valid(conn, OLD_INDEX) is True

    # Even when psql carries on after errors, the final check keeps the old index.
    careless = tmp_path / "013.sql"
    careless.write_text(MIGRATION_013.read_text().replace("\\set ON_ERROR_STOP on", ""))
    result = _run_013_interrupted(careless)
    assert "is missing or INVALID" in result.stderr
    assert _index_valid(conn, OLD_INDEX) is True


def test_startup_warns_about_invalid_index(conn: Any, caplog: pytest.LogCaptureFixture) -> None:
    _run_013_interrupted()
    db = _db()
    client = LocalPostgresClient(
        host=db["host"],
        port=int(db["port"]),
        database=db["dbname"],
        user=db["user"],
        password=db["password"],
    )
    with caplog.at_level(logging.WARNING, logger="lore.db_client"):
        client._get_connection()
        client.close()
    assert any(f"{NEW_INDEX} is INVALID" in r.getMessage() for r in caplog.records)
    assert _index_valid(conn, NEW_INDEX) is False  # reported, not rebuilt
