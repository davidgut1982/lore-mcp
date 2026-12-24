"""Regression: the first kb_search after a restart must not degrade to lexical FTS.

``LocalPostgresClient`` used to set ``vec_extension_loaded`` only inside
``_init_schema()``, which ran lazily on the first ``_get_connection()``.
``handle_kb_search`` reads the flag *before* touching the DB, so when the first
DB request of a fresh process was a search it saw ``False`` and silently served
the legacy lexical path (``search_mode="fts"``, ``degraded=true``, top_k
ignored via ``max(top_k, 50)``).

These tests use a real ``LocalPostgresClient`` with ``psycopg2.connect`` (and,
where noted, ``_init_schema``) stubbed, so they run without a database.
"""

from __future__ import annotations

import threading
import time

import pytest

psycopg2 = pytest.importorskip("psycopg2")

import lore.server as srv  # noqa: E402
from lore import db_client as dbc  # noqa: E402
from lore import search as _search  # noqa: E402
from lore.db_client import LocalPostgresClient  # noqa: E402


class _FakeCursor:
    """Answers the probes _init_schema makes; optionally fails DDL N times."""

    def __init__(self, conn):
        self.conn = conn
        self.description = None
        self._last = ""

    def execute(self, sql, *args, **kwargs):
        if self.conn.ddl_failures > 0:
            self.conn.ddl_failures -= 1
            raise psycopg2.ProgrammingError("simulated DDL failure")
        self._last = sql

    def fetchall(self):
        return []

    def fetchone(self):
        if "pg_extension" in self._last:
            return ("0.8.0",)
        if "information_schema" in self._last:
            return (True,)
        return None

    def close(self):
        return None


class _FakeConn:
    def __init__(self, ddl_failures=0):
        self.closed = False
        self.autocommit = False
        self.ddl_failures = ddl_failures

    def set_client_encoding(self, enc):
        return None

    def cursor(self, *args, **kwargs):
        return _FakeCursor(self)


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def monotonic(self):
        return self.t


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr(dbc, "time", c)
    return c


@pytest.fixture(autouse=True)
def _no_mining(monkeypatch):
    from lore import telemetry as tel

    monkeypatch.setattr(tel, "mining_enabled", lambda: False)


@pytest.fixture
def fake_pg(monkeypatch):
    """Patch connect + _init_schema; count calls. Simulates pgvector present."""
    calls = {"connect": 0, "init": 0, "kwargs": None}

    def _connect(**kwargs):
        calls["connect"] += 1
        calls["kwargs"] = kwargs
        return _FakeConn()

    def _init_schema(self):
        calls["init"] += 1
        time.sleep(0.01)  # widen the race window for the concurrency test
        self._vec_extension_loaded = True
        self.pgvector_version = "0.8.0"
        self.vector_type = "halfvec"
        return True

    monkeypatch.setattr(psycopg2, "connect", _connect)
    monkeypatch.setattr(LocalPostgresClient, "_init_schema", _init_schema)
    return calls


def _counts(calls):
    return {"connect": calls["connect"], "init": calls["init"]}


# ---------------------------------------------------------------------------
# LocalPostgresClient: capability flag triggers initialization
# ---------------------------------------------------------------------------


def test_vec_extension_loaded_triggers_init_on_fresh_client(fake_pg):
    client = LocalPostgresClient(password="x")
    assert _counts(fake_pg) == {"connect": 0, "init": 0}  # constructor stays lazy

    assert client.vec_extension_loaded is True
    assert client.vector_type == "halfvec"
    assert _counts(fake_pg) == {"connect": 1, "init": 1}

    # Repeated reads and later connections do not re-run init.
    assert client.vec_extension_loaded is True
    client._get_connection()
    assert _counts(fake_pg) == {"connect": 1, "init": 1}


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
    assert _counts(fake_pg) == {"connect": 1, "init": 1}


def test_vec_extension_loaded_is_read_only(fake_pg):
    client = LocalPostgresClient(password="x")
    with pytest.raises(AttributeError):
        client.vec_extension_loaded = True  # type: ignore[misc]


def test_connect_timeout_passed_with_sane_default(fake_pg):
    LocalPostgresClient(password="x")._get_connection()
    assert fake_pg["kwargs"]["connect_timeout"] == 5


@pytest.mark.parametrize(("env", "expected"), [("2", 2), ("junk", 5), ("0", 5), ("", 5)])
def test_get_db_client_reads_db_connect_timeout(monkeypatch, env, expected):
    monkeypatch.setenv("DB_BACKEND", "postgres")
    monkeypatch.setenv("DB_CONNECT_TIMEOUT", env)
    client = dbc.get_db_client()
    assert isinstance(client, LocalPostgresClient)
    assert client.connect_timeout == expected


# ---------------------------------------------------------------------------
# Failed init must not latch; retries are rate-limited
# ---------------------------------------------------------------------------


def test_failed_ddl_does_not_latch_and_retries_after_backoff(monkeypatch, clock):
    """Real _init_schema: DDL fails once, then succeeds -> False, then True."""
    conns: list[_FakeConn] = []

    def _connect(**kwargs):
        conns.append(_FakeConn(ddl_failures=1))
        return conns[-1]

    monkeypatch.setattr(psycopg2, "connect", _connect)
    client = LocalPostgresClient(password="x")

    assert client.vec_extension_loaded is False  # read 1: DDL failed
    assert client.ensure_initialized() is False
    assert client._schema_initialized is False  # not latched

    clock.t += dbc._PG_INIT_RETRY_BACKOFF_S
    assert client.vec_extension_loaded is True  # read 2: retried on same conn
    assert client._schema_initialized is True
    assert client.pgvector_version == "0.8.0"
    assert len(conns) == 1


def test_db_down_reads_within_backoff_make_one_attempt(monkeypatch, clock, fake_pg):
    attempts = {"n": 0}

    def _down(**kwargs):
        attempts["n"] += 1
        raise psycopg2.OperationalError("connection refused")

    monkeypatch.setattr(psycopg2, "connect", _down)
    client = LocalPostgresClient(password="x")

    for _ in range(20):
        assert client.vec_extension_loaded is False
    assert attempts["n"] == 1

    clock.t += dbc._PG_INIT_RETRY_BACKOFF_S - 0.1
    assert client.vec_extension_loaded is False
    assert attempts["n"] == 1  # still inside the window

    clock.t += 0.1
    assert client.vec_extension_loaded is False
    assert attempts["n"] == 2  # window elapsed: retried (still down)

    monkeypatch.setattr(psycopg2, "connect", lambda **kw: _FakeConn())
    clock.t += dbc._PG_INIT_RETRY_BACKOFF_S
    assert client.vec_extension_loaded is True  # successful retry flips to True
    assert fake_pg["init"] == 1


def test_concurrent_readers_while_db_down_make_one_attempt(monkeypatch, clock, fake_pg):
    """Waiters re-check the backoff after acquiring the lock instead of retrying."""
    attempts = {"n": 0}

    def _slow_down(**kwargs):
        attempts["n"] += 1
        time.sleep(0.05)
        raise psycopg2.OperationalError("timeout")

    monkeypatch.setattr(psycopg2, "connect", _slow_down)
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

    assert results == [False] * 8
    assert attempts["n"] == 1


def test_ensure_initialized_never_raises_on_unexpected_error(monkeypatch, clock):
    def _boom(**kwargs):
        raise RuntimeError("not a psycopg2 error")

    monkeypatch.setattr(psycopg2, "connect", _boom)
    client = LocalPostgresClient(password="x")
    assert client.ensure_initialized() is False
    assert client.vec_extension_loaded is False


# ---------------------------------------------------------------------------
# handle_kb_search: first call on a fresh process
# ---------------------------------------------------------------------------


def test_first_kb_search_on_fresh_client_is_hybrid_not_degraded(monkeypatch, fake_pg):
    from lore import embeddings

    monkeypatch.setenv("DB_BACKEND", "postgres")
    monkeypatch.setenv("LORE_SEMANTIC_SEARCH", "true")
    monkeypatch.setattr(embeddings, "encode_text", lambda q: [0.0] * 384)
    monkeypatch.setattr(embeddings, "get_model_name", lambda: "test-model")

    seen: dict = {}

    def _hybrid(
        db, query, topic=None, top_k=20, search_mode="hybrid", encode_query=None, exclude_topics=()
    ):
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
