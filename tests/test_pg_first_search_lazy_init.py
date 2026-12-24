"""Regression: the first kb_search after a restart must not degrade to lexical FTS.

``LocalPostgresClient`` used to set ``vec_extension_loaded`` only inside
``_init_schema()``, which ran lazily on the first ``_get_connection()``.
``handle_kb_search`` reads the flag *before* touching the DB, so when the first
DB request of a fresh process was a search it saw ``False`` and silently served
the legacy lexical path (``search_mode="fts"``, ``degraded=true``, top_k
ignored via ``max(top_k, 50)``).

These tests use a real ``LocalPostgresClient`` with ``psycopg2.connect`` and
``_init_schema`` stubbed, so they run without a database.
"""

from __future__ import annotations

import threading
import time

import pytest

psycopg2 = pytest.importorskip("psycopg2")

import lore.server as srv  # noqa: E402
from lore import search as _search  # noqa: E402
from lore.db_client import LocalPostgresClient  # noqa: E402


class _FakeCursor:
    description = None

    def execute(self, *args, **kwargs):
        return None

    def fetchall(self):
        return []

    def fetchone(self):
        return None

    def close(self):
        return None


class _FakeConn:
    def __init__(self):
        self.closed = False
        self.autocommit = False

    def set_client_encoding(self, enc):
        return None

    def cursor(self, *args, **kwargs):
        return _FakeCursor()


@pytest.fixture
def fake_pg(monkeypatch):
    """Patch connect + _init_schema; count calls. Simulates pgvector present."""
    calls = {"connect": 0, "init": 0}

    def _connect(**kwargs):
        calls["connect"] += 1
        return _FakeConn()

    def _init_schema(self):
        calls["init"] += 1
        time.sleep(0.01)  # widen the race window for the concurrency test
        self.vec_extension_loaded = True
        self.pgvector_version = "0.8.0"
        self.vector_type = "halfvec"

    monkeypatch.setattr(psycopg2, "connect", _connect)
    monkeypatch.setattr(LocalPostgresClient, "_init_schema", _init_schema)
    return calls


# ---------------------------------------------------------------------------
# LocalPostgresClient: capability flag triggers initialization
# ---------------------------------------------------------------------------


def test_vec_extension_loaded_triggers_init_on_fresh_client(fake_pg):
    client = LocalPostgresClient(password="x")
    assert fake_pg == {"connect": 0, "init": 0}  # constructor stays lazy

    assert client.vec_extension_loaded is True
    assert client.vector_type == "halfvec"
    assert fake_pg == {"connect": 1, "init": 1}

    # Repeated reads and later connections do not re-run init.
    assert client.vec_extension_loaded is True
    client._get_connection()
    assert fake_pg == {"connect": 1, "init": 1}


def test_vec_extension_loaded_concurrent_first_reads_init_once(fake_pg):
    client = LocalPostgresClient(password="x")
    results: list[bool] = []
    barrier = threading.Barrier(8)

    def _read():
        barrier.wait()
        results.append(client.vec_extension_loaded)

    threads = [threading.Thread(target=_read) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results == [True] * 8
    assert fake_pg == {"connect": 1, "init": 1}


def test_vec_extension_loaded_db_down_returns_false_then_recovers(monkeypatch, fake_pg):
    client = LocalPostgresClient(password="x")
    real_connect = psycopg2.connect

    def _down(**kwargs):
        raise psycopg2.OperationalError("connection refused")

    monkeypatch.setattr(psycopg2, "connect", _down)
    assert client.ensure_initialized() is False
    assert client.vec_extension_loaded is False  # no exception escapes

    monkeypatch.setattr(psycopg2, "connect", real_connect)
    assert client.vec_extension_loaded is True  # lazy retry once DB is back
    assert fake_pg["init"] == 1


def test_vec_extension_loaded_is_assignable(fake_pg):
    """Callers/tests that set the flag directly keep working."""
    client = LocalPostgresClient(password="x")
    client.vec_extension_loaded = False
    client._schema_initialized = True  # pretend init already ran
    assert client.vec_extension_loaded is False
    assert fake_pg["connect"] == 0


# ---------------------------------------------------------------------------
# handle_kb_search: first call on a fresh process
# ---------------------------------------------------------------------------


def test_first_kb_search_on_fresh_client_is_hybrid_not_degraded(monkeypatch, fake_pg):
    from lore import embeddings
    from lore import telemetry as tel

    monkeypatch.setenv("DB_BACKEND", "postgres")
    monkeypatch.setenv("LORE_SEMANTIC_SEARCH", "true")
    monkeypatch.setattr(tel, "mining_enabled", lambda: False)
    monkeypatch.setattr(embeddings, "encode_text", lambda q: [0.0] * 384)
    monkeypatch.setattr(embeddings, "get_model_name", lambda: "test-model")

    seen: dict = {}

    def _hybrid(db, query, topic=None, top_k=20, search_mode="hybrid", encode_query=None):
        seen["top_k"] = top_k
        seen["mode"] = search_mode
        return [{"kb_id": f"kb_{i}", "rrf_score": 1.0 / (i + 1)} for i in range(top_k)]

    monkeypatch.setattr(_search, "hybrid_search_postgres", _hybrid)

    # Fresh client, nothing has touched the DB yet: this is the post-restart state.
    monkeypatch.setattr(srv, "db", LocalPostgresClient(password="x"))
    assert fake_pg["init"] == 0

    resp = srv.handle_kb_search(query="asyncio gather", search_mode="hybrid", top_k=20)

    assert resp["ok"] is True, resp
    data = resp["data"]
    assert data["search_mode"] == "hybrid"
    assert "degraded" not in data
    assert data["count"] == 20
    assert seen == {"top_k": 20, "mode": "hybrid"}
    assert "(mode=hybrid)" in resp["message"]


# ---------------------------------------------------------------------------
# server_fastmcp lifespan: eager init at startup, never fatal
# ---------------------------------------------------------------------------


class _LifespanDb:
    def __init__(self, behaviour):
        self.behaviour = behaviour
        self.calls = 0

    def ensure_initialized(self):
        self.calls += 1
        if self.behaviour == "raise":
            raise RuntimeError("boom")
        return self.behaviour == "ok"


@pytest.mark.parametrize("behaviour", ["ok", "down", "raise"])
def test_lifespan_eagerly_initializes_db_without_crashing(monkeypatch, behaviour):
    import asyncio

    from lore import server_fastmcp as sf

    fake = _LifespanDb(behaviour)
    monkeypatch.setattr(sf, "get_db_client", lambda: fake)
    monkeypatch.setattr(sf, "_semantic_enabled", lambda: False)
    monkeypatch.setattr(srv, "db", None)

    async def _run():
        async with sf.lore_lifespan(sf.mcp) as state:
            return state

    assert asyncio.run(_run()) == {}
    assert srv.db is fake
    assert fake.calls == 1


def test_lifespan_tolerates_db_without_ensure_initialized(monkeypatch):
    """SQLite/Supabase clients have no ensure_initialized; startup is unchanged."""
    import asyncio

    from lore import server_fastmcp as sf

    fake = object()
    monkeypatch.setattr(sf, "get_db_client", lambda: fake)
    monkeypatch.setattr(sf, "_semantic_enabled", lambda: False)
    monkeypatch.setattr(srv, "db", None)

    async def _run():
        async with sf.lore_lifespan(sf.mcp):
            pass

    asyncio.run(_run())
    assert srv.db is fake
