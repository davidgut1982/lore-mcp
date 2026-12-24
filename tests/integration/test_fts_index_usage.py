"""Live PostgreSQL test for migration 013: the real FTS query must use its indexes.

Starts from the index migration 004 created (wrong regex literal), shows that the
query cannot use it, applies migration 013 and checks plan and results. Sequential
scans are disabled for the session, so a remaining one means no index is usable.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from lore import search

pytestmark = [pytest.mark.slow, pytest.mark.integration]

psycopg2 = pytest.importorskip("psycopg2")

MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"
TOPIC = "fts-index-usage-test"


@pytest.fixture
def conn() -> Iterator[Any]:
    if os.getenv("DB_BACKEND", "").strip().lower() not in {"local", "postgres", "postgresql"}:
        pytest.skip("DB_BACKEND is not PostgreSQL")
    try:
        c = psycopg2.connect(
            host=os.getenv("DB_HOST", "localhost"),
            port=int(os.getenv("DB_PORT", "5432")),
            dbname=os.getenv("DB_NAME", "lore"),
            user=os.getenv("DB_USER", "lore_user"),
            password=os.getenv("DB_PASSWORD", ""),
            connect_timeout=3,
        )
    except psycopg2.OperationalError as exc:
        pytest.skip(f"Cannot connect to PostgreSQL: {exc}")
    c.autocommit = True
    with c.cursor() as cur:
        cur.execute("SELECT to_regclass('knowledge.kb_entries')")
        if cur.fetchone()[0] is None:
            c.close()
            pytest.skip("knowledge.kb_entries missing (schema not bootstrapped)")
        cur.execute("ALTER TABLE knowledge.kb_entries ADD COLUMN IF NOT EXISTS trust_score REAL")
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
        cur.execute("DROP INDEX IF EXISTS knowledge.idx_kb_search_simple_sep")
        _apply(cur, "004_dual_fts_index.sql")
        _apply(cur, "011_kb_fts_english_combined_index.sql")
        cur.execute("SET enable_seqscan = off")
        assert "Seq Scan on kb_entries" in _plan(conn, "asyncio gather")
        before = _search_ids(conn, "asyncio gather")

        _apply(cur, "013_kb_fts_simple_index_fix.sql")
        _apply(cur, "013_kb_fts_simple_index_fix.sql")  # idempotent

        plan = _plan(conn, "asyncio gather")
        assert "Seq Scan" not in plan, plan
        assert "idx_kb_search_simple_sep" in plan, plan
        assert "idx_kb_entries_fts_english_combined" in plan, plan
        assert _search_ids(conn, "asyncio gather") == before
        assert set(before) == {"fts-usage-1", "fts-usage-2"}
        cur.execute("SELECT to_regclass('knowledge.idx_kb_search_simple')")
        assert cur.fetchone()[0] is None
