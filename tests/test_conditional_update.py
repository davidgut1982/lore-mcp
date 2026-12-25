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
from starlette.testclient import TestClient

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
    client.table("knowledge.kb_entries").insert(
        {"kb_id": "kb_1", "topic": "t", "title": "Title", "content": "original"}
    ).execute()
    yield client
    client.close()


def _call(tool: str, **arguments) -> dict:
    """Call a tool the way a client does: JSON in, JSON out."""
    result = asyncio.run(fm.mcp.call_tool(tool, json.loads(json.dumps(arguments))))
    return json.loads(result.content[0].text)


def _call_dispatcher(tool: str, **arguments) -> dict:
    """The same through the older dispatcher, lore.server.call_tool."""
    return json.loads(asyncio.run(srv.call_tool(tool, arguments))[0].text)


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


def test_omitted_updates_unconditionally(db, embedded):
    before = _row(db)["updated_at"]
    resp = _call("kb_update", kb_id="kb_1", content="v2")
    assert resp["ok"] is True
    assert set(resp["data"]) == {"kb_id", "updated_fields", "entry", "re_embedded"}
    assert _row(db)["content"] == "v2"
    assert _row(db)["updated_at"] != before
    assert embedded == ["v2"]


@pytest.mark.parametrize("call", [_call, _call_dispatcher])
@pytest.mark.parametrize("value", [None, "", "yesterday", "2026-13-01T00:00:00Z", "1735000000"])
@pytest.mark.parametrize("tool", ["kb_update", "kb_delete"])
def test_null_or_malformed_value_is_invalid_input(db, embedded, tool, value, call):
    before = _row(db)
    arguments = {"content": "x"} if tool == "kb_update" else {"confirm": True}
    resp = call(tool, kb_id="kb_1", expected_updated_at=value, **arguments)
    assert resp["error"] == "invalid_input"
    assert _row(db) == before
    assert embedded == []


def test_non_string_value_is_invalid_input(db):
    resp = srv.handle_kb_update(kb_id="kb_1", content="x", expected_updated_at=1735000000)
    assert resp["error"] == "invalid_input"


@pytest.mark.parametrize("path", ["/mcp", "/jsonrpc"])
def test_null_over_http_is_an_invalid_input_envelope(db, monkeypatch, path):
    """The client gets the normal envelope, not a JSON-RPC transport error."""
    monkeypatch.delenv("LORE_API_KEY", raising=False)
    before = _row(db)
    arguments = {"kb_id": "kb_1", "content": "x", "expected_updated_at": None}
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "kb_update", "arguments": arguments},
    }
    body = TestClient(fm.build_http_app()).post(path, json=request).json()
    assert json.loads(body["result"]["content"][0]["text"])["error"] == "invalid_input"
    assert _row(db) == before


@pytest.mark.parametrize("call", [_call, _call_dispatcher])
def test_omitted_is_unconditional_on_both_dispatch_paths(db, call):
    assert call("kb_update", kb_id="kb_1", content="v2")["ok"] is True
    assert call("kb_delete", kb_id="kb_1", confirm=True)["ok"] is True


@pytest.mark.parametrize("call", [_call, _call_dispatcher])
def test_kb_add_returns_a_usable_token(db, call):
    added = call("kb_add", topic="t", title="New", content="v1")["data"]
    assert set(added) == {
        "kb_id",
        "topic",
        "author",
        "source_type",
        "trust_score",
        "embedded",
        "updated_at",
    }
    kb_id, token = added["kb_id"], added["updated_at"]
    assert token == call("kb_get", kb_id=kb_id)["data"]["updated_at"]
    assert call("kb_update", kb_id=kb_id, content="v2", expected_updated_at=token)["ok"]
    stale = call("kb_delete", kb_id=kb_id, confirm=True, expected_updated_at=token)
    assert stale["error"] == "conflict"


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


class _RacingDb:
    """One connection per thread; both writers reach their UPDATE before either runs.

    The barrier sits where the handler starts building its UPDATE, so whatever it
    checked by reading beforehand was true for both.
    """

    def __init__(self, path: str) -> None:
        self._path = path
        self._local = threading.local()
        self._barrier = threading.Barrier(2, timeout=10)

    def table(self, name):
        if not hasattr(self._local, "client"):
            self._local.client = SqliteClient(db_path=self._path)
        query = self._local.client.table(name)
        real_update = query.update

        def update(data):
            self._barrier.wait()
            return real_update(data)

        query.update = update
        return query

    def close(self) -> None:
        self._local.client.close()


def test_handler_update_race_has_exactly_one_winner(db, tmp_path, monkeypatch, embedded):
    """Fails if the handler compares by reading first and then writes."""
    token = _row(db)["updated_at"]
    racing = _RacingDb(str(tmp_path / "kb.db"))
    monkeypatch.setattr(srv, "db", racing)
    results: dict[str, dict] = {}

    def write(name: str) -> None:
        try:
            results[name] = _call(
                "kb_update", kb_id="kb_1", content=name, expected_updated_at=token
            )
        finally:
            racing.close()

    writers = [threading.Thread(target=write, args=(name,)) for name in ("alice", "bob")]
    for writer in writers:
        writer.start()
    for writer in writers:
        writer.join(timeout=20)

    winners = [name for name, resp in results.items() if resp["ok"]]
    losers = [name for name, resp in results.items() if resp["error"] == "conflict"]
    assert (len(winners), len(losers)) == (1, 1), results
    final = _row(db)
    assert final["content"] == winners[0]
    assert results[losers[0]]["data"]["current_updated_at"] == final["updated_at"]
    assert embedded == [winners[0]]


def test_handler_delete_loses_to_an_update_after_its_reads(db, tmp_path, monkeypatch, embedded):
    """Another connection updates the entry just before the handler's DELETE."""
    token = _row(db)["updated_at"]
    rival = SqliteClient(db_path=str(tmp_path / "kb.db"))
    real_table = db.table

    def table(name):
        query = real_table(name)
        real_delete = query.delete

        def delete():
            rival.table(name).update({"content": "theirs"}).eq("kb_id", "kb_1").execute()
            return real_delete()

        query.delete = delete
        return query

    monkeypatch.setattr(db, "table", table)
    resp = _call("kb_delete", kb_id="kb_1", confirm=True, expected_updated_at=token)
    rival.close()
    assert resp["error"] == "conflict"
    assert _row(db)["content"] == "theirs"
    assert embedded == []


@pytest.mark.parametrize("tool", ["kb_update", "kb_delete"])
def test_schema_publishes_an_optional_string(tool):
    """Both schemas say the same: a string or nothing, never null."""
    fastmcp_tool = asyncio.run(fm.mcp.get_tool(tool))
    expected = {"type": "string", "description": srv.EXPECTED_UPDATED_AT_DESCRIPTION}
    for schema in (srv._TOOL_SCHEMA_MAP[tool], fastmcp_tool.parameters):
        assert schema["properties"]["expected_updated_at"] == expected
        assert "expected_updated_at" not in schema["required"]
