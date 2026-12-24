"""kb_search ``exclude_topics``: SQL condition, every SQLite path, and routing.

These run the real SQL against a temporary SQLite database. The PostgreSQL
paths are covered in tests/integration/test_postgres_embeddings.py.
"""

from __future__ import annotations

import json
import sqlite3

import pytest
from starlette.testclient import TestClient

import lore.search as srch
import lore.server as srv
from lore.db_client import SqliteClient, SupabaseWrapper

NOISE = "hermes-conversations"
CURATED = {"kb_c0", "kb_c1", "kb_c2"}


# ---------------------------------------------------------------------------
# SQL condition
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("exclude", [[NOISE], [" HERMES-conversations\t", "other"]])
def test_matching_topics_ignores_case_and_whitespace(exclude):
    kept = [None, "", "homelab", "hermes-conversations-2"]
    dropped = [NOISE, "Hermes-Conversations", f" {NOISE}\t", f"\r\n{NOISE}\x0b\x0c\xa0"]
    assert srch.matching_topics(kept + dropped, exclude) == dropped


def test_matching_topics_blank_names_match_nothing():
    assert srch.matching_topics([None, "", " ", "a"], ["", "  "]) == []


def test_condition_keeps_null_topics():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t (topic TEXT)")
    conn.executemany("INSERT INTO t VALUES (?)", [(None,), ("keep",), ("a",), ("b",)])
    condition, params = srch.exclude_topics_sql("topic", ["a", "b"], "?")
    rows = conn.execute(f"SELECT topic FROM t WHERE {condition}", params).fetchall()
    assert [r[0] for r in rows] == [None, "keep"]


def test_condition_binds_values_as_parameters():
    evil = "x') OR 1=1 --"
    condition, params = srch.exclude_topics_sql("topic", [evil], "%s")
    assert params == [evil]
    assert "1=1" not in condition


# ---------------------------------------------------------------------------
# SQLite search paths
# ---------------------------------------------------------------------------


def _vector(closeness: float) -> list[float]:
    """384-d vector; larger ``closeness`` is nearer to ``_vector(1.0)``."""
    return [closeness] + [0.0] * 383


@pytest.fixture
def crowded_db(tmp_path, monkeypatch):
    """100 transcripts that outrank 3 curated entries for the query "backup"."""
    monkeypatch.delenv("LORE_SEMANTIC_SEARCH", raising=False)
    monkeypatch.setenv("DB_BACKEND", "sqlite")
    client = SqliteClient(str(tmp_path / "kb.db"))
    conn = client._get_connection()
    rows = [(f"kb_n{i}", NOISE.title(), "backup backup", "backup " * 5) for i in range(100)]
    rows += [(kb_id, "homelab", "nightly job", "about backup") for kb_id in sorted(CURATED)]
    conn.executemany(
        "INSERT INTO knowledge_kb_entries (kb_id, topic, title, content) VALUES (?, ?, ?, ?)", rows
    )
    if client.vec_extension_loaded:
        import sqlite_vec

        conn.executemany(
            "INSERT INTO knowledge_kb_vec_embeddings (kb_id, embedding) VALUES (?, ?)",
            [
                (r[0], sqlite_vec.serialize_float32(_vector(1.0 if r[0][3] == "n" else 0.1)))
                for r in rows
            ],
        )
    conn.commit()
    monkeypatch.setattr(srv, "db", client)
    yield client
    client.close()


def _ids(rows):
    return {r["kb_id"] for r in rows}


def _enable_vectors(client, monkeypatch):
    if not client.vec_extension_loaded:
        pytest.skip("sqlite-vec not installed")
    monkeypatch.setenv("LORE_SEMANTIC_SEARCH", "true")
    monkeypatch.setattr("lore.embeddings.encode_text", lambda _q: _vector(1.0))


def test_fts_path_excludes_before_limit(crowded_db):
    if not crowded_db.fts5_available:
        pytest.skip("FTS5 not available")
    plain = srv.handle_kb_search("backup", search_mode="fts", top_k=5)
    assert not _ids(plain["data"]["results"]) & CURATED  # crowded out
    resp = srv.handle_kb_search("backup", search_mode="fts", top_k=5, exclude_topics=[NOISE])
    assert _ids(resp["data"]["results"]) == CURATED


@pytest.mark.parametrize("mode", ["semantic", "hybrid"])
def test_vector_paths_exclude_before_limit(crowded_db, monkeypatch, mode):
    _enable_vectors(crowded_db, monkeypatch)
    plain = srv.handle_kb_search("backup", search_mode=mode, top_k=3)
    assert not _ids(plain["data"]["results"]) & CURATED
    resp = srv.handle_kb_search("backup", search_mode=mode, top_k=3, exclude_topics=[NOISE])
    assert resp["data"]["search_mode"] == mode
    assert _ids(resp["data"]["results"]) == CURATED


def test_vector_branch_alone_fills_k_after_exclusion(crowded_db, monkeypatch):
    # Called directly so the FTS branch of hybrid cannot mask an underfilled result.
    _enable_vectors(crowded_db, monkeypatch)
    rows = srch.vector_search_sqlite(crowded_db, _vector(1.0), None, 3, [NOISE.title()])
    assert _ids(rows) == CURATED


def test_lexical_fallback_excludes_before_limit(crowded_db):
    # hybrid without LORE_SEMANTIC_SEARCH degrades to the query-builder path,
    # whose limit is 50: fewer than the 100 transcripts.
    plain = srv.handle_kb_search("backup", search_mode="hybrid", top_k=5)
    assert plain["data"]["degraded"] is True
    assert not _ids(plain["data"]["results"]) & CURATED
    resp = srv.handle_kb_search("backup", search_mode="hybrid", top_k=5, exclude_topics=[NOISE])
    assert resp["data"]["degraded"] is True
    assert _ids(resp["data"]["results"]) == CURATED


@pytest.mark.parametrize("mode", ["fts", "hybrid"])
def test_exclusion_wins_over_topic(crowded_db, mode):
    resp = srv.handle_kb_search(
        "backup", search_mode=mode, topic="homelab", exclude_topics=["HomeLab"]
    )
    assert resp["ok"] is True
    assert resp["data"]["results"] == []


def test_topic_and_unrelated_exclusion_combine(crowded_db):
    resp = srv.handle_kb_search("backup", topic="homelab", exclude_topics=[NOISE])
    assert _ids(resp["data"]["results"]) == CURATED


@pytest.mark.parametrize("empty", [None, [], ["  "]])
def test_empty_exclusion_changes_nothing(crowded_db, empty):
    plain = srv.handle_kb_search("backup", search_mode="fts", top_k=5)
    resp = srv.handle_kb_search("backup", search_mode="fts", top_k=5, exclude_topics=empty)
    assert resp["data"]["results"] == plain["data"]["results"]


def _add(client, kb_id, topic):
    conn = client._get_connection()
    conn.execute(
        "INSERT INTO knowledge_kb_entries (kb_id, topic, title, content) VALUES (?, ?, ?, ?)",
        (kb_id, topic, "zebrafish", "zebrafish"),
    )
    if client.vec_extension_loaded:
        import sqlite_vec

        conn.execute(
            "INSERT INTO knowledge_kb_vec_embeddings (kb_id, embedding) VALUES (?, ?)",
            (kb_id, sqlite_vec.serialize_float32(_vector(1.0))),
        )
    conn.commit()


@pytest.mark.parametrize("mode", ["fts", "hybrid", "degraded"])
@pytest.mark.parametrize(
    ("stored", "excluded"),
    [("Étude", "Étude"), ("Étude", "étude"), ("étude", "ÉTUDE"), ("Noise\xa0", "noise")],
)
def test_matching_is_unicode_aware(crowded_db, monkeypatch, mode, stored, excluded):
    if mode == "hybrid":
        _enable_vectors(crowded_db, monkeypatch)
    _add(crowded_db, "kb_u", stored)
    _add(crowded_db, "kb_keep", "etude")
    resp = srv.handle_kb_search(
        "zebrafish",
        search_mode="fts" if mode == "fts" else "hybrid",
        exclude_topics=[excluded, NOISE],
    )
    assert resp["data"].get("degraded", False) is (mode == "degraded")
    ids = _ids(resp["data"]["results"])
    assert "kb_keep" in ids
    assert "kb_u" not in ids


@pytest.mark.parametrize("invalid", [NOISE, "", [None], [1], [NOISE, None], 5, {"a": 1}])
def test_invalid_exclude_topics_is_a_validation_error(crowded_db, invalid):
    resp = srv.handle_kb_search("backup", search_mode="fts", exclude_topics=invalid)
    assert resp["ok"] is False
    assert resp["error"] == "invalid_input"
    assert "exclude_topics" in resp["message"]


# ---------------------------------------------------------------------------
# Backends and transport
# ---------------------------------------------------------------------------


def test_postgres_vector_sql_keeps_index_unless_excluding():
    """Without exclusions the SQL text must stay HNSW-indexable, byte for byte."""
    executed: list[tuple[str, list]] = []

    class _Cursor:
        description = [("kb_id",)]

        def execute(self, sql, params):
            executed.append((sql, params))

        def fetchall(self):
            return []

        def close(self):
            pass

    class _Client:
        vec_extension_loaded = True
        vector_type = "halfvec"

        def _get_connection(self):
            return self

        def cursor(self):
            return _Cursor()

    srch.vector_search_postgres(_Client(), [0.1], None, 5)
    srch.vector_search_postgres(_Client(), [0.1], "t", 5, [NOISE])
    (plain_sql, plain_params), (sql, params) = executed
    assert plain_sql.endswith("WHERE TRUE ORDER BY em.embedding <=> q.qvec LIMIT %s")
    assert plain_params == ["[0.1]", 5]
    assert sql.endswith("ORDER BY (em.embedding <=> q.qvec) + 0 LIMIT %s")
    assert params == ["[0.1]", "t", NOISE, 5]


def test_supabase_errors_instead_of_returning_unfiltered_rows(monkeypatch):
    monkeypatch.setenv("DB_BACKEND", "supabase")
    monkeypatch.setattr(srv, "db", SupabaseWrapper.__new__(SupabaseWrapper))
    resp = srv.handle_kb_search("backup", exclude_topics=[NOISE])
    assert resp["ok"] is False
    assert "not supported on the Supabase backend" in resp["message"]


def test_exclude_topics_over_http(crowded_db, monkeypatch):
    """The argument is accepted on /mcp and reaches the query."""
    monkeypatch.delenv("LORE_API_KEY", raising=False)
    import lore.server_fastmcp as fm

    arguments = {"query": "backup", "search_mode": "fts", "exclude_topics": [NOISE]}
    reply = TestClient(fm.build_http_app()).post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "kb_search", "arguments": arguments},
        },
    )
    result = json.loads(reply.json()["result"]["content"][0]["text"])
    assert _ids(result["data"]["results"]) == CURATED
