"""``expected_updated_at`` against live PostgreSQL, including a real race.

Needs DB_BACKEND=local/postgres/postgresql and DB_* pointing at a test database.
No embedding model needed. Every test uses its own entry and removes it.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
import uuid

import pytest

import lore.server as srv
import lore.server_fastmcp as fm
from lore.db_client import LocalPostgresClient, get_db_client

pytestmark = [
    pytest.mark.slow,
    pytest.mark.integration,
    pytest.mark.skipif(
        os.getenv("DB_BACKEND", "").strip().lower() not in {"local", "postgres", "postgresql"},
        reason="needs a PostgreSQL DB_BACKEND",
    ),
]


class _PerThreadDb:
    """Gives each thread its own client, so handlers race on separate connections."""

    def __init__(self) -> None:
        self._local = threading.local()
        self._clients: list[LocalPostgresClient] = []

    def client(self) -> LocalPostgresClient:
        if not hasattr(self._local, "client"):
            self._local.client = get_db_client()
            self._clients.append(self._local.client)
        return self._local.client

    def __getattr__(self, name):
        return getattr(self.client(), name)

    def close_all(self) -> None:
        for client in self._clients:
            client.close()


@pytest.fixture
def embedded(monkeypatch):
    """Record embed calls instead of loading a model."""
    calls: list[str] = []

    def record(kb_id, title, content, *, expected_hash=None):
        calls.append(content)
        return True, "hash"

    monkeypatch.setattr(srv, "_semantic_write_enabled", lambda: True)
    monkeypatch.setattr(srv, "_embed_kb_entry", record)
    return calls


@pytest.fixture
def db(monkeypatch, embedded):
    per_thread = _PerThreadDb()
    try:
        per_thread._get_connection()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Cannot connect to PostgreSQL: {exc}")
    monkeypatch.setattr(srv, "db", per_thread)
    yield per_thread
    per_thread.close_all()


@pytest.fixture
def kb_id(db):
    entry_id = f"kb_cas_{uuid.uuid4().hex[:12]}"
    _sql(
        db,
        "INSERT INTO knowledge.kb_entries (kb_id, topic, title, content) VALUES (%s, %s, %s, %s)",
        (entry_id, "_test_cas", "Title", "original"),
    )
    yield entry_id
    _sql(db, "DELETE FROM knowledge.kb_entries WHERE kb_id = %s", (entry_id,))


def _sql(db, sql, params=()):
    with db._get_connection().cursor() as cursor:
        cursor.execute(sql, params)
        return cursor.fetchall() if cursor.description else []


def _row(db, kb_id):
    return _sql(db, "SELECT * FROM knowledge.kb_entries WHERE kb_id = %s", (kb_id,))


def _get(kb_id) -> dict:
    return json.loads(fm.kb_get(kb_id=kb_id))["data"]


def _update(**kwargs) -> dict:
    return json.loads(fm.kb_update(**kwargs))


@pytest.mark.parametrize("zone", ["UTC", "America/New_York", "Asia/Kolkata"])
def test_token_survives_json_in_any_session_timezone(db, kb_id, zone):
    _sql(db, "SET TIME ZONE %s", (zone,))
    token = _get(kb_id)["updated_at"]
    for i in range(3):
        resp = _update(kb_id=kb_id, content=f"v{i}", expected_updated_at=token)
        assert resp["ok"] is True, resp
        token = resp["data"]["entry"]["updated_at"]
        assert token == _get(kb_id)["updated_at"]


def test_token_is_the_same_instant_in_another_session_timezone(db, kb_id):
    _sql(db, "SET TIME ZONE 'Asia/Kolkata'")
    token = _get(kb_id)["updated_at"]
    _sql(db, "SET TIME ZONE 'UTC'")
    assert _get(kb_id)["updated_at"] != token
    assert _update(kb_id=kb_id, content="v2", expected_updated_at=token)["ok"] is True


def test_one_microsecond_off_is_a_conflict_and_changes_nothing(db, kb_id, embedded):
    _sql(
        db,
        "UPDATE knowledge.kb_entries SET updated_at = '2026-01-02 03:04:05.123456+00' "
        "WHERE kb_id = %s",
        (kb_id,),
    )
    before, current = _row(db, kb_id), _get(kb_id)["updated_at"]
    stale = "2026-01-02T03:04:05.123455+00:00"

    resp = _update(kb_id=kb_id, content="stolen", expected_updated_at=stale)

    assert resp["error"] == "conflict"
    assert resp["data"] == {
        "kb_id": kb_id,
        "expected_updated_at": stale,
        "current_updated_at": current,
    }
    assert _row(db, kb_id) == before
    assert embedded == []


def test_omitted_updates_unconditionally(db, kb_id, embedded):
    before = _get(kb_id)["updated_at"]
    assert _update(kb_id=kb_id, content="v2")["ok"] is True
    assert _get(kb_id)["content"] == "v2"
    assert _get(kb_id)["updated_at"] != before
    assert embedded == ["v2"]


def _via_fastmcp(tool: str, arguments: dict) -> dict:
    return json.loads(asyncio.run(fm.mcp.call_tool(tool, arguments)).content[0].text)


def _via_dispatcher(tool: str, arguments: dict) -> dict:
    return json.loads(asyncio.run(srv.call_tool(tool, arguments))[0].text)


@pytest.mark.parametrize("call", [_via_fastmcp, _via_dispatcher])
@pytest.mark.parametrize("value", [None, ""])
def test_null_or_empty_is_invalid_input_and_changes_nothing(db, kb_id, embedded, call, value):
    before = _row(db, kb_id)
    token = {"kb_id": kb_id, "expected_updated_at": value}
    assert call("kb_update", {**token, "content": "x"})["error"] == "invalid_input"
    assert call("kb_delete", {**token, "confirm": True})["error"] == "invalid_input"
    assert _row(db, kb_id) == before
    assert embedded == []


@pytest.mark.parametrize("call", [_via_fastmcp, _via_dispatcher])
def test_kb_add_returns_a_usable_token(db, call):
    added = call("kb_add", {"topic": "_test_cas", "title": "New", "content": "v1"})["data"]
    kb_id, token = added["kb_id"], added["updated_at"]
    try:
        assert token == call("kb_get", {"kb_id": kb_id})["data"]["updated_at"]
        update = {"kb_id": kb_id, "content": "v2", "expected_updated_at": token}
        assert call("kb_update", update)["ok"] is True
        assert call("kb_update", update)["error"] == "conflict"
    finally:
        _sql(db, "DELETE FROM knowledge.kb_entries WHERE kb_id = %s", (kb_id,))


def test_malformed_and_missing(db, kb_id):
    before = _row(db, kb_id)
    malformed = _update(kb_id=kb_id, content="x", expected_updated_at="yesterday")
    assert malformed["error"] == "invalid_input"
    assert _row(db, kb_id) == before
    missing = _update(kb_id="kb_nope", content="x", expected_updated_at=_get(kb_id)["updated_at"])
    assert missing["error"] == "not_found"


def test_conditional_delete(db, kb_id):
    token = _get(kb_id)["updated_at"]
    assert _update(kb_id=kb_id, content="v2")["ok"] is True
    stale = json.loads(fm.kb_delete(kb_id=kb_id, confirm=True, expected_updated_at=token))
    assert stale["error"] == "conflict"
    current = stale["data"]["current_updated_at"]
    done = json.loads(fm.kb_delete(kb_id=kb_id, confirm=True, expected_updated_at=current))
    assert done["ok"] is True
    assert done["data"]["deleted_entry"]["content"] == "v2"
    assert _row(db, kb_id) == []


def test_race_of_two_connections_has_exactly_one_winner(db, kb_id, embedded):
    """Both UPDATEs are in flight, blocked on the same row lock, when it is released.

    A read-then-write check would pass in both writers here, since the row still
    has the expected updated_at when each of them starts.
    """
    token = _get(kb_id)["updated_at"]
    results: dict[str, dict] = {}
    pids: dict[str, int] = {}
    connected = threading.Barrier(3, timeout=15)
    locked = threading.Event()

    def write(name: str) -> None:
        # Connect first: schema init takes table locks that would block on ours.
        pids[name] = _sql(db, "SELECT pg_backend_pid()")[0][0]
        connected.wait()
        locked.wait(timeout=15)
        results[name] = _update(kb_id=kb_id, content=name, expected_updated_at=token)

    locker = db._get_connection()
    writers = [threading.Thread(target=write, args=(name,)) for name in ("alice", "bob")]
    for writer in writers:
        writer.start()
    connected.wait()
    locker.autocommit = False
    try:
        _sql(db, "SELECT 1 FROM knowledge.kb_entries WHERE kb_id = %s FOR UPDATE", (kb_id,))
        locked.set()
        deadline = time.monotonic() + 15
        blocked = 0
        while blocked < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
            blocked = _sql(
                db,
                "SELECT count(*) FROM pg_locks WHERE NOT granted AND pid = ANY(%s)",
                (list(pids.values()),),
            )[0][0]
        assert blocked == 2, "both writers must be waiting on the row before it is released"
        assert results == {}
    finally:
        locker.rollback()
        locker.autocommit = True
        for writer in writers:
            writer.join(timeout=10)

    assert len(set(pids.values())) == 2
    winners = [name for name, resp in results.items() if resp["ok"]]
    losers = [name for name, resp in results.items() if resp["error"] == "conflict"]
    assert (len(winners), len(losers)) == (1, 1), results
    final = _get(kb_id)
    assert final["content"] == winners[0]
    assert results[losers[0]]["data"]["current_updated_at"] == final["updated_at"]
    assert embedded == [winners[0]]
