"""``expected_updated_at`` on kb_update / kb_delete, against a real SQLite file.

The PostgreSQL counterpart, including the lock-contention race, is in
tests/integration/test_conditional_update_postgres.py.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from datetime import datetime

import pytest

import lore.server as srv
import lore.server_fastmcp as fm
from lore.db_client import SqliteClient

STALE = "2001-02-03T04:05:06.000007Z"


@pytest.fixture
def embedded(monkeypatch):
    """Enable the embed-on-write path with a recorder instead of a model."""
    calls: list[str] = []

    def record(kb_id, title, content, *, expected_hash=None):
        calls.append(content)
        return True, "hash"

    monkeypatch.setattr(srv, "_semantic_write_enabled", lambda: True)
    monkeypatch.setattr(srv, "_get_embedding_meta", lambda _id: None)
    monkeypatch.setattr(srv, "_embed_kb_entry", record)
    monkeypatch.setattr(srv, "_delete_kb_embedding", lambda kb_id: calls.append(f"deleted {kb_id}"))
    return calls


@pytest.fixture
def db(tmp_path, monkeypatch, embedded):
    monkeypatch.setenv("DB_BACKEND", "sqlite")
    client = SqliteClient(db_path=str(tmp_path / "kb.db"))
    monkeypatch.setattr(srv, "db", client)
    # Other test modules reload lore.server, which would leave the FastMCP wrapper
    # holding the old "verified omitted" sentinel.
    monkeypatch.setattr(srv, "_VERIFIED_SENTINEL", fm._VERIFIED_SENTINEL)
    client.table("knowledge.kb_entries").insert(
        {"kb_id": "kb_1", "topic": "t", "title": "Title", "content": "original"}
    ).execute()
    yield client
    client.close()


def _call(tool: str, **arguments) -> dict:
    """Call a tool the way a client does: JSON in, JSON out."""
    result = asyncio.run(fm.mcp.call_tool(tool, json.loads(json.dumps(arguments))))
    return json.loads(result.content[0].text)


def _row(db) -> dict:
    return dict(db._get_connection().execute("SELECT * FROM knowledge_kb_entries").fetchone())


def _fts_hits(db, word: str) -> int:
    sql = "SELECT count(*) FROM knowledge_kb_entries_fts WHERE knowledge_kb_entries_fts MATCH ?"
    return db._get_connection().execute(sql, (word,)).fetchone()[0]


def test_match_updates_and_returns_the_next_token(db, embedded):
    token = _call("kb_get", kb_id="kb_1")["data"]["updated_at"]

    first = _call("kb_update", kb_id="kb_1", content="v2", expected_updated_at=token)
    assert first["ok"] is True
    assert first["data"]["entry"]["content"] == "v2"
    assert embedded == ["v2"]

    next_token = first["data"]["entry"]["updated_at"]
    assert next_token == _call("kb_get", kb_id="kb_1")["data"]["updated_at"] != token
    assert _call("kb_update", kb_id="kb_1", content="v3", expected_updated_at=next_token)["ok"]


def test_mismatch_changes_nothing_and_reports_the_current_value(db, embedded):
    before = _row(db)

    resp = _call("kb_update", kb_id="kb_1", content="stolen", expected_updated_at=STALE)

    assert resp["ok"] is False
    assert resp["error"] == "conflict"
    assert resp["data"] == {
        "kb_id": "kb_1",
        "expected_updated_at": STALE,
        "current_updated_at": before["updated_at"],
    }
    assert _row(db) == before
    assert embedded == []
    assert (_fts_hits(db, "original"), _fts_hits(db, "stolen")) == (1, 0)


def test_two_updates_within_one_second_are_told_apart(db):
    """SQLite used to store whole seconds, which would hide the first write."""
    token = _call("kb_get", kb_id="kb_1")["data"]["updated_at"]
    for i in range(20):
        resp = _call("kb_update", kb_id="kb_1", content=f"v{i}", expected_updated_at=token)
        assert resp["ok"] is True
        lost = _call("kb_update", kb_id="kb_1", content="lost", expected_updated_at=token)
        assert lost["error"] == "conflict"
        token = resp["data"]["entry"]["updated_at"]


@pytest.mark.parametrize("extra", [{}, {"expected_updated_at": None}])
def test_omitted_or_null_updates_unconditionally(db, embedded, extra):
    before = _row(db)["updated_at"]
    resp = _call("kb_update", kb_id="kb_1", content="v2", **extra)
    assert resp["ok"] is True
    assert set(resp["data"]) == {"kb_id", "updated_fields", "entry", "re_embedded"}
    assert _row(db)["content"] == "v2"
    assert _row(db)["updated_at"] != before
    assert embedded == ["v2"]


@pytest.mark.parametrize("value", ["", "yesterday", "2026-13-01T00:00:00Z", "1735000000"])
@pytest.mark.parametrize("tool", ["kb_update", "kb_delete"])
def test_malformed_value_is_invalid_input(db, embedded, tool, value):
    before = _row(db)
    arguments = {"content": "x"} if tool == "kb_update" else {"confirm": True}
    resp = _call(tool, kb_id="kb_1", expected_updated_at=value, **arguments)
    assert resp["error"] == "invalid_input"
    assert "expected_updated_at" in resp["message"]
    assert _row(db) == before
    assert embedded == []


def test_non_string_value_is_invalid_input(db):
    resp = srv.handle_kb_update(kb_id="kb_1", content="x", expected_updated_at=1735000000)
    assert resp["error"] == "invalid_input"


def test_missing_entry_is_not_found(db):
    update = _call("kb_update", kb_id="kb_nope", content="x", expected_updated_at=STALE)
    delete = _call("kb_delete", kb_id="kb_nope", confirm=True, expected_updated_at=STALE)
    assert (update["error"], delete["error"]) == ("not_found", "not_found")


def test_entry_deleted_before_the_write_is_not_found(db, monkeypatch):
    """The entry vanishes between the handler's existence check and its UPDATE."""
    token = _row(db)["updated_at"]
    real_table = db.table

    def table(name):
        query = real_table(name)
        real_update = query.update

        def update(data):
            real_table(name).delete().eq("kb_id", "kb_1").execute()
            return real_update(data)

        query.update = update
        return query

    monkeypatch.setattr(db, "table", table)
    resp = _call("kb_update", kb_id="kb_1", content="x", expected_updated_at=token)
    assert resp["error"] == "not_found"


def test_equivalent_spelling_of_the_timestamp_matches(db):
    """A client may parse and re-serialize the value: +00:00 instead of Z."""
    _call("kb_update", kb_id="kb_1", content="v2")
    respelled = datetime.fromisoformat(_row(db)["updated_at"]).isoformat()
    assert respelled.endswith("+00:00")
    assert _call("kb_update", kb_id="kb_1", content="v3", expected_updated_at=respelled)["ok"]


def test_delete_mismatch_keeps_the_entry_and_match_deletes_it(db, embedded):
    token = _row(db)["updated_at"]

    resp = _call("kb_delete", kb_id="kb_1", confirm=True, expected_updated_at=STALE)
    assert resp["error"] == "conflict"
    assert resp["data"]["current_updated_at"] == token
    assert _row(db)["content"] == "original"
    assert embedded == []

    resp = _call("kb_delete", kb_id="kb_1", confirm=True, expected_updated_at=token)
    assert resp["ok"] is True
    assert resp["data"]["deleted_entry"]["content"] == "original"
    assert embedded == ["deleted kb_1"]


@pytest.mark.parametrize("operation", ["update", "delete"])
def test_sqlite_write_that_matches_no_row_returns_no_data(db, tmp_path, monkeypatch, operation):
    """Another connection writes between the query's SELECT and its UPDATE/DELETE."""
    token = _row(db)["updated_at"]
    query = db.table("knowledge.kb_entries")
    query = query.update({"content": "mine"}) if operation == "update" else query.delete()
    query = query.eq("kb_id", "kb_1").eq("updated_at", token)
    real_fetch = query._fetch_rows

    def fetch_then_lose_the_race(conn, sql, params):
        rows = real_fetch(conn, sql, params)
        with sqlite3.connect(tmp_path / "kb.db") as other:
            other.execute(
                "UPDATE knowledge_kb_entries SET content = 'theirs', updated_at = ?", (STALE,)
            )
        other.close()
        return rows

    monkeypatch.setattr(query, "_fetch_rows", fetch_then_lose_the_race)
    assert query.execute().data == []
    assert _row(db)["content"] == "theirs"


def test_sqlite_race_between_two_connections_has_one_winner(db, tmp_path):
    rivals = [SqliteClient(db_path=str(tmp_path / "kb.db")) for _ in range(2)]
    token = _row(db)["updated_at"]
    for _ in range(20):
        barrier = threading.Barrier(2)
        results: dict[int, list] = {}

        def write(n, token=token, barrier=barrier, results=results):
            query = rivals[n].table("knowledge.kb_entries").update({"content": f"w{n}"})
            query = query.eq("kb_id", "kb_1").eq("updated_at", token)
            barrier.wait()
            results[n] = query.execute().data

        threads = [threading.Thread(target=write, args=(n,)) for n in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        winners = [n for n, rows in results.items() if rows]
        assert len(winners) == 1
        assert _row(db)["content"] == f"w{winners[0]}"
        token = results[winners[0]][0]["updated_at"]
    for rival in rivals:
        rival.close()


@pytest.mark.parametrize("tool", ["kb_update", "kb_delete"])
def test_schema_exposes_the_optional_parameter(tool):
    schema = srv._TOOL_SCHEMA_MAP[tool]
    assert "expected_updated_at" in schema["properties"]
    assert "expected_updated_at" not in schema["required"]
