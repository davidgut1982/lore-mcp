"""Live PostgreSQL test for the MCP index read paths.

The unit tests use fakes that accept any select string, so they missed that the
PostgREST embedded select ``mcp_servers!inner(...)`` is invalid SQL. This runs the
handlers through the real client against the column layout production uses.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator

import pytest

from lore import server
from lore.db_client import LocalPostgresClient

pytestmark = [pytest.mark.slow, pytest.mark.integration]

SCHEMA = "mcp_index_test"
SETUP = f"""
DROP SCHEMA IF EXISTS {SCHEMA} CASCADE;
CREATE SCHEMA {SCHEMA};
SET search_path = {SCHEMA};
CREATE TABLE mcp_servers (server_id text PRIMARY KEY, server_name text NOT NULL, status text);
CREATE TABLE mcp_tools (tool_id text PRIMARY KEY, server_id text NOT NULL,
    tool_name text NOT NULL, description text, category text);
CREATE TABLE mcp_index_versions (version_id serial PRIMARY KEY, created_at timestamptz);
INSERT INTO mcp_servers VALUES ('kb', 'KB', 'active'), ('old', 'Old', 'inactive');
INSERT INTO mcp_tools VALUES
    ('kb_find', 'kb', 'find', 'Search 100% of entries', 'search'),
    ('kb_add', 'kb', 'add', NULL, 'write'),
    ('old_find', 'old', 'find_old', 'Search the old index', 'search');
INSERT INTO mcp_index_versions (created_at) VALUES (now());
"""


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[LocalPostgresClient]:
    if os.getenv("DB_BACKEND", "").strip().lower() not in {"local", "postgres", "postgresql"}:
        pytest.skip("DB_BACKEND is not PostgreSQL")
    db = LocalPostgresClient(
        host=os.getenv("DB_HOST", "localhost"),
        port=int(os.getenv("DB_PORT", "5432")),
        database=os.getenv("DB_NAME", "lore"),
        user=os.getenv("DB_USER", "lore_user"),
        password=os.getenv("DB_PASSWORD", ""),
    )
    try:
        conn = db._get_connection()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Cannot connect to PostgreSQL: {exc}")
    with conn.cursor() as cur:
        cur.execute(SETUP)
    monkeypatch.setattr(server, "db", db)
    yield db
    with conn.cursor() as cur:
        cur.execute(f"DROP SCHEMA {SCHEMA} CASCADE")
    db.close()


def test_index_handlers_run_on_postgres(
    client: LocalPostgresClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path,
) -> None:
    monkeypatch.setenv("LORE_MCP_SERVERS_PATH", str(tmp_path))
    with caplog.at_level(logging.WARNING):
        found = server.handle_mcp_index_search("SEARCH")["data"]["results"]
        assert [t["tool_id"] for t in found] == ["kb_find"]  # inactive server left out
        assert found[0]["mcp_servers"] == {"server_name": "KB", "status": "active"}

        # An empty result takes the staleness check; the scan above is fresh.
        empty = server.handle_mcp_index_search("nothing-matches")["data"]
        assert empty["results"] == [] and empty["re_index_triggered"] is False

        tool = server.handle_mcp_index_get_tool("mcp__old__find_old")["data"]["tool"]
        assert tool["mcp_servers"]["status"] == "inactive"
        assert server.handle_mcp_index_get_tool("absent")["ok"] is False
    assert [r.getMessage() for r in caplog.records if r.name.startswith("lore")] == []


def test_unconfigured_index_does_not_start_scans(
    client: LocalPostgresClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LORE_MCP_SERVERS_PATH", raising=False)
    with client._get_connection().cursor() as cur:
        cur.execute("DELETE FROM mcp_index_versions")
    result = server.handle_mcp_index_search("nothing-matches")
    assert result["ok"] is True
    assert result["data"]["re_index_triggered"] is False
