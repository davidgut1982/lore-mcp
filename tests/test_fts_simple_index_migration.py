"""The simple-config FTS index must repeat the search query's expression exactly.

Migration 004 used a different regex literal than ``fts_search_postgres``, so
PostgreSQL could not use its index and scanned the whole table on every search.
No live PostgreSQL needed; tests/integration/test_fts_index_usage.py checks plans.
"""

from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import MagicMock

from lore import db_client, search

MIGRATION = (
    Path(__file__).resolve().parents[1] / "migrations" / "013_kb_fts_simple_index_fix.sql"
).read_text()
STATEMENTS = re.sub(r"^--.*$", "", MIGRATION, flags=re.MULTILINE)


def _squash(sql: str) -> str:
    return re.sub(r"\s+", "", sql)


def test_query_index_ddl_and_migration_share_one_expression() -> None:
    client = MagicMock()
    cursor = client._get_connection.return_value.cursor.return_value
    cursor.description = [("kb_id",)]
    cursor.fetchall.return_value = []
    search.fts_search_postgres(client, "q", None, 10)
    query = cursor.execute.call_args.args[0]

    expression = _squash(search.KB_FTS_SIMPLE_EXPR)
    assert r"'[.,/\\:_-]'" in expression
    for sql in (query, db_client.KB_FTS_SIMPLE_INDEX_DDL, STATEMENTS):
        assert expression in _squash(sql)


def test_migration_is_safe_on_a_live_database() -> None:
    assert "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_kb_search_simple_sep" in STATEMENTS
    assert "DROP INDEX CONCURRENTLY IF EXISTS knowledge.idx_kb_search_simple;" in STATEMENTS
    assert not re.search(r"^\s*(BEGIN|COMMIT)\s*;", STATEMENTS, flags=re.MULTILINE)
