"""Unit tests for lore.reranker — cross-encoder reranker client.

All network calls are intercepted with httpx.MockTransport / monkeypatching so
these tests run offline without the reranker service.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest

import lore.reranker as rr

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _closed_breaker():
    """Each test starts (and ends) with the circuit breaker closed."""
    rr.reset_breaker()
    yield
    rr.reset_breaker()


def _make_results(*titles: str) -> list[dict]:
    """Build minimal KB result dicts with the given titles."""
    return [
        {"kb_id": f"kb_{i}", "title": t, "content": f"Content for {t}"}
        for i, t in enumerate(titles)
    ]


# ---------------------------------------------------------------------------
# _passage_text
# ---------------------------------------------------------------------------


def test_passage_text_uses_content_when_present():
    result = {"title": "My Title", "content": "detailed content here"}
    text = rr._passage_text(result)
    assert "My Title" in text
    assert "detailed content" in text


def test_passage_text_falls_back_to_title_and_tags_when_no_content():
    result = {"title": "GPU Monitoring", "tags": ["nvidia", "cgroup"]}
    text = rr._passage_text(result)
    assert "GPU Monitoring" in text
    assert "nvidia" in text


def test_passage_text_caps_at_max_chars():
    result = {"title": "T", "content": "x" * 5000}
    text = rr._passage_text(result)
    assert len(text) <= rr._MAX_PASSAGE_CHARS


def test_passage_text_handles_missing_fields():
    text = rr._passage_text({})
    assert isinstance(text, str)  # empty string is fine


# ---------------------------------------------------------------------------
# enabled()
# ---------------------------------------------------------------------------


def test_enabled_default_is_false(monkeypatch):
    monkeypatch.delenv("LORE_RERANKER_ENABLED", raising=False)
    assert rr.enabled() is False


def test_enabled_true_when_opt_in(monkeypatch):
    monkeypatch.setenv("LORE_RERANKER_ENABLED", "true")
    assert rr.enabled() is True


def test_enabled_case_insensitive(monkeypatch):
    monkeypatch.setenv("LORE_RERANKER_ENABLED", "TRUE")
    assert rr.enabled() is True


# ---------------------------------------------------------------------------
# rerank_results — short-circuit paths
# ---------------------------------------------------------------------------


def test_rerank_empty_list_returns_empty():
    assert rr.rerank_results("q", []) == []


def test_rerank_single_result_returns_unchanged():
    results = _make_results("Only One")
    assert rr.rerank_results("q", results) is results


def test_rerank_disabled_returns_original(monkeypatch):
    monkeypatch.setenv("LORE_RERANKER_ENABLED", "false")
    results = _make_results("A", "B", "C")
    assert rr.rerank_results("q", results) is results


# ---------------------------------------------------------------------------
# rerank_results — HTTP interaction (mocked transport)
# ---------------------------------------------------------------------------


def _mock_transport(ranked_indices: list[int], scores: list[float]):
    """Return an httpx MockTransport that answers /rerank with the given order."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        passages = body["passages"]
        results = [
            {"index": idx, "score": score, "passage": passages[idx]}
            for idx, score in zip(ranked_indices, scores)
        ]
        return httpx.Response(200, json={"results": results})

    return httpx.MockTransport(handler)


def _patch_client(monkeypatch, transport):
    """Patch httpx.Client inside the reranker module to use a MockTransport.

    Avoids global httpx.Client replacement (which causes recursion inside the
    mock factory) by patching the reference inside the reranker module directly.
    """
    _real_client = httpx.Client

    def _factory(*args, **kwargs):
        return _real_client(transport=transport)

    monkeypatch.setattr(rr.httpx, "Client", _factory)


def test_rerank_reorders_by_score(monkeypatch):
    """rerank_results re-orders candidates: highest score first."""
    results = _make_results("A", "B", "C")
    # Reranker says C (index 2) is best, then A (index 0), then B (index 1)
    _patch_client(monkeypatch, _mock_transport([2, 0, 1], [-5.0, -8.0, -11.0]))
    monkeypatch.setenv("LORE_RERANKER_ENABLED", "true")

    reranked = rr.rerank_results("query", results)
    assert [r["title"] for r in reranked] == ["C", "A", "B"]


def test_rerank_preserves_all_result_fields(monkeypatch):
    """Reranking does not strip metadata fields from result dicts."""
    results = [
        {"kb_id": "kb_0", "title": "Alpha", "content": "text", "trust_score": 0.9},
        {"kb_id": "kb_1", "title": "Beta", "content": "other", "trust_score": 0.7},
    ]
    _patch_client(monkeypatch, _mock_transport([1, 0], [-3.0, -9.0]))
    monkeypatch.setenv("LORE_RERANKER_ENABLED", "true")

    reranked = rr.rerank_results("q", results)
    assert reranked[0]["kb_id"] == "kb_1"
    assert reranked[0]["trust_score"] == 0.7
    assert reranked[1]["kb_id"] == "kb_0"


# ---------------------------------------------------------------------------
# rerank_results — graceful fallback on error
# ---------------------------------------------------------------------------


def test_rerank_fallback_on_network_error(monkeypatch):
    """Connection error returns original order without raising."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    _patch_client(monkeypatch, httpx.MockTransport(handler))
    monkeypatch.setenv("LORE_RERANKER_ENABLED", "true")

    results = _make_results("X", "Y", "Z")
    assert rr.rerank_results("q", results) is results


def test_rerank_fallback_on_http_error(monkeypatch):
    """5xx response from reranker returns original order without raising."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "internal"})

    _patch_client(monkeypatch, httpx.MockTransport(handler))
    monkeypatch.setenv("LORE_RERANKER_ENABLED", "true")

    results = _make_results("P", "Q")
    assert rr.rerank_results("q", results) is results


def test_rerank_fallback_on_bad_json(monkeypatch):
    """Malformed reranker response returns original order without raising."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"unexpected": "shape"})

    _patch_client(monkeypatch, httpx.MockTransport(handler))
    monkeypatch.setenv("LORE_RERANKER_ENABLED", "true")

    results = _make_results("M", "N")
    assert rr.rerank_results("q", results) is results


# ---------------------------------------------------------------------------
# rerank_results — response validation (rows must match passages 1:1)
# ---------------------------------------------------------------------------


def _raw_rows_transport(rows: list[dict]):
    """MockTransport that answers /rerank with exactly *rows* (no validation)."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"results": rows})

    return httpx.MockTransport(handler)


@pytest.mark.parametrize(
    "rows",
    [
        # fewer rows than passages: C would be silently dropped
        [{"index": 1, "score": -1.0}, {"index": 0, "score": -2.0}],
        # duplicate index: B twice, C dropped
        [
            {"index": 1, "score": -1.0},
            {"index": 1, "score": -2.0},
            {"index": 0, "score": -3.0},
        ],
        # out-of-range index
        [
            {"index": 3, "score": -1.0},
            {"index": 1, "score": -2.0},
            {"index": 0, "score": -3.0},
        ],
        # extra row
        [
            {"index": 2, "score": -1.0},
            {"index": 1, "score": -2.0},
            {"index": 0, "score": -3.0},
            {"index": 0, "score": -4.0},
        ],
        # negative index (would wrap around in Python)
        [
            {"index": -1, "score": -1.0},
            {"index": 1, "score": -2.0},
            {"index": 0, "score": -3.0},
        ],
    ],
    ids=["short", "duplicate", "out_of_range", "extra", "negative"],
)
def test_rerank_mismatched_response_falls_back(monkeypatch, caplog, rows):
    """A response that is not a permutation of the sent indexes keeps the
    original order (all results present) and logs a warning."""
    _patch_client(monkeypatch, _raw_rows_transport(rows))
    monkeypatch.setenv("LORE_RERANKER_ENABLED", "true")
    results = _make_results("A", "B", "C")

    with caplog.at_level("WARNING", logger="lore.reranker"):
        out = rr.rerank_results("q", results)

    assert out is results
    assert [r["title"] for r in out] == ["A", "B", "C"]
    assert any("fallback to original order" in m for m in caplog.messages)


# ---------------------------------------------------------------------------
# rerank_results — circuit breaker
# ---------------------------------------------------------------------------


def _counting_failing_transport(counter: dict):
    def handler(request: httpx.Request) -> httpx.Response:
        counter["calls"] += 1
        raise httpx.ConnectError("refused")

    return httpx.MockTransport(handler)


def test_breaker_opens_after_threshold_and_skips_calls(monkeypatch):
    counter = {"calls": 0}
    _patch_client(monkeypatch, _counting_failing_transport(counter))
    monkeypatch.setenv("LORE_RERANKER_ENABLED", "true")
    results = _make_results("A", "B")

    for _ in range(rr._BREAKER_THRESHOLD):
        assert rr.rerank_results("q", results) is results
    assert counter["calls"] == rr._BREAKER_THRESHOLD

    # Circuit is open: no HTTP call, original order returned.
    assert rr.rerank_results("q", results) is results
    assert counter["calls"] == rr._BREAKER_THRESHOLD


def test_breaker_retries_after_cooldown(monkeypatch):
    counter = {"calls": 0}
    _patch_client(monkeypatch, _counting_failing_transport(counter))
    monkeypatch.setenv("LORE_RERANKER_ENABLED", "true")
    now = {"t": 1000.0}
    monkeypatch.setattr(rr, "time", SimpleNamespace(monotonic=lambda: now["t"]))
    results = _make_results("A", "B")

    for _ in range(rr._BREAKER_THRESHOLD):
        rr.rerank_results("q", results)
    now["t"] += rr._BREAKER_COOLDOWN_S + 0.1
    rr.rerank_results("q", results)
    assert counter["calls"] == rr._BREAKER_THRESHOLD + 1


def test_breaker_success_resets_failure_count(monkeypatch):
    monkeypatch.setenv("LORE_RERANKER_ENABLED", "true")
    results = _make_results("A", "B")
    # One transport whose behaviour is switched per phase (_patch_client must
    # only be applied once per test: it wraps whatever httpx.Client currently is).
    mode = {"fail": True}

    def handler(request: httpx.Request) -> httpx.Response:
        if mode["fail"]:
            raise httpx.ConnectError("refused")
        return httpx.Response(
            200, json={"results": [{"index": 1, "score": -1.0}, {"index": 0, "score": -2.0}]}
        )

    _patch_client(monkeypatch, httpx.MockTransport(handler))
    for _ in range(rr._BREAKER_THRESHOLD - 1):
        rr.rerank_results("q", results)

    mode["fail"] = False
    assert [r["title"] for r in rr.rerank_results("q", results)] == ["B", "A"]

    # The count restarted, so threshold-1 more failures leave the circuit closed.
    mode["fail"] = True
    for _ in range(rr._BREAKER_THRESHOLD - 1):
        rr.rerank_results("q", results)
    assert rr._skip_until == 0.0


# ---------------------------------------------------------------------------
# URL configuration
# ---------------------------------------------------------------------------


def test_custom_reranker_url(monkeypatch):
    """LORE_RERANKER_URL is used as the endpoint base."""
    monkeypatch.setenv("LORE_RERANKER_URL", "http://my-reranker:9999")
    assert rr._url() == "http://my-reranker:9999"


def test_default_reranker_url(monkeypatch):
    monkeypatch.delenv("LORE_RERANKER_URL", raising=False)
    assert rr._url() == rr._DEFAULT_URL
