"""Cross-encoder reranker client for kb_search result re-ordering.

Calls the reranker service at LORE_RERANKER_URL (default http://192.168.1.37:8109)
to re-score kb_search candidates with a cross-encoder model (ms-marco-MiniLM-L-6-v2).

Design contract:
- Never raises: any error falls back to original order, logging a warning.
- 5-second timeout: a slow reranker must not block search.
- Opt-in: set LORE_RERANKER_ENABLED=true to enable; disabled by default.
- URL override: set LORE_RERANKER_URL to point at a different endpoint.
- Response validation: the reranker must return exactly one row per passage
  (a permutation of the indexes sent); anything else falls back to original
  order so results are never silently dropped.
- Circuit breaker: after 3 consecutive failures the reranker is skipped for
  30 seconds, so a dead endpoint does not add its timeout to every search.
"""

from __future__ import annotations

import logging
import os
import time
from typing import Any

import httpx

logger = logging.getLogger(__name__)

_DEFAULT_URL = "http://192.168.1.37:8109"
_TIMEOUT = 5.0
# Cross-encoders typically cap at ~512 tokens; 2000 chars ≈ 500 tokens at 4 chars/token.
_MAX_PASSAGE_CHARS = 2000

# Circuit breaker (process-local; races between threads only shift the count).
_BREAKER_THRESHOLD = 3
_BREAKER_COOLDOWN_S = 30.0
_consecutive_failures = 0
_skip_until = 0.0


def reset_breaker() -> None:
    """Close the circuit breaker (used by tests)."""
    global _consecutive_failures, _skip_until
    _consecutive_failures = 0
    _skip_until = 0.0


def _record_failure() -> None:
    global _consecutive_failures, _skip_until
    _consecutive_failures += 1
    if _consecutive_failures >= _BREAKER_THRESHOLD:
        _skip_until = time.monotonic() + _BREAKER_COOLDOWN_S
        logger.warning(
            "[reranker] %d consecutive failures; skipping reranker for %.0fs",
            _consecutive_failures,
            _BREAKER_COOLDOWN_S,
        )


def enabled() -> bool:
    """Return True only when LORE_RERANKER_ENABLED=true is explicitly set."""
    return os.getenv("LORE_RERANKER_ENABLED", "false").strip().lower() == "true"


def _url() -> str:
    return os.getenv("LORE_RERANKER_URL", _DEFAULT_URL).rstrip("/")


def _passage_text(result: dict[str, Any]) -> str:
    """Extract the best available text from a result dict for cross-encoder scoring.

    Semantic/hybrid results carry full ``content``; FTS-only paths strip it to
    save bandwidth. Fall back to title + tags so FTS results are still reranked.
    """
    title = result.get("title") or ""
    content = result.get("content") or ""
    if content:
        return f"{title}\n{content}"[:_MAX_PASSAGE_CHARS].strip()
    tags = result.get("tags") or []
    tag_str = " ".join(tags) if isinstance(tags, list) else str(tags)
    return f"{title} {tag_str}".strip() or title


def rerank_results(
    query: str,
    results: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Re-rank *results* for *query* using the cross-encoder service.

    Sends all candidates to the reranker and returns them sorted by descending
    cross-encoder score.  Original order is preserved on any error
    (network failure, timeout, bad response) so search is never broken.

    Args:
        query: The original search query string.
        results: List of KB result dicts as returned by handle_kb_search.

    Returns:
        The same list, reordered by cross-encoder relevance (best first).
    """
    if not enabled() or not results or len(results) <= 1:
        return results
    if time.monotonic() < _skip_until:
        logger.debug("[reranker] circuit open; keeping original order")
        return results
    try:
        passages = [_passage_text(r) for r in results]
        payload = {
            "query": query,
            "passages": passages,
            "top_k": len(passages),  # return all, just reordered
        }
        with httpx.Client(timeout=_TIMEOUT) as client:
            resp = client.post(f"{_url()}/rerank", json=payload)
            resp.raise_for_status()
        rows = resp.json()["results"]
        # Must be a permutation of the indexes sent: a short, padded, duplicated
        # or out-of-range response would otherwise drop or repeat results.
        indices = sorted(r["index"] for r in rows)
        if indices != list(range(len(results))):
            raise ValueError(
                f"reranker returned {len(rows)} rows with indexes {indices[:10]} "
                f"for {len(results)} passages"
            )
        ranked = sorted(rows, key=lambda x: x["score"], reverse=True)
        reranked = [results[r["index"]] for r in ranked]
        logger.debug(
            "[reranker] reranked %d results for query %r (top: %r)",
            len(reranked),
            query[:60],
            reranked[0].get("title", "") if reranked else "",
        )
        reset_breaker()
        return reranked
    except Exception as exc:  # noqa: BLE001 — never break search
        logger.warning("[reranker] fallback to original order: %s", exc)
        _record_failure()
        return results
