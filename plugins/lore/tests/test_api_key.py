"""Optional Lore API key: config ``lore_api_key`` > env ``LORE_API_KEY``.

When a key resolves, every JSON-RPC POST (tools/call and tools/list) carries
``Authorization: Bearer <key>``; otherwise no Authorization header is sent.
httpx.post is stubbed, so no network is touched.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

import lore as lore_plugin
from lore import lore_client
from lore.lore_client import LoreClient, resolve_api_key


class _Resp:
    status_code = 200

    def __init__(self, body: dict[str, Any]) -> None:
        self.text = json.dumps(body)

    def raise_for_status(self) -> None:
        return None


@pytest.fixture
def captured(monkeypatch) -> list[dict[str, str]]:
    """Stub httpx.post; record the headers of every request."""
    seen: list[dict[str, str]] = []

    def fake_post(url, *, json, headers, timeout):  # noqa: A002 - httpx signature
        seen.append(dict(headers))
        if json["method"] == "tools/list":
            return _Resp({"jsonrpc": "2.0", "id": 1, "result": {"tools": [{"name": "kb_get"}]}})
        inner = {"ok": True, "data": {"kb_id": "kb_1"}}
        return _Resp(
            {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": inner, "content": []}}
        )

    monkeypatch.setattr(lore_client.httpx, "post", fake_post)
    return seen


@pytest.fixture(autouse=True)
def _no_ambient_key(monkeypatch):
    monkeypatch.delenv("LORE_API_KEY", raising=False)


# ---------------------------------------------------------------------------
# resolve_api_key precedence
# ---------------------------------------------------------------------------


def test_resolve_none_when_unset():
    assert resolve_api_key({}) is None
    assert resolve_api_key(None) is None


def test_resolve_config_wins_over_env(monkeypatch):
    monkeypatch.setenv("LORE_API_KEY", "from-env")
    assert resolve_api_key({"lore_api_key": "from-config"}) == "from-config"


def test_resolve_env_fallback(monkeypatch):
    monkeypatch.setenv("LORE_API_KEY", "from-env")
    assert resolve_api_key({}) == "from-env"


def test_resolve_blank_config_falls_back_to_env(monkeypatch):
    monkeypatch.setenv("LORE_API_KEY", "from-env")
    assert resolve_api_key({"lore_api_key": "   "}) == "from-env"


def test_resolve_env_comma_list_uses_first_entry(monkeypatch):
    monkeypatch.setenv("LORE_API_KEY", " , new-key , old-key")
    assert resolve_api_key({}) == "new-key"


def test_resolve_blank_env_is_none(monkeypatch):
    monkeypatch.setenv("LORE_API_KEY", " , ")
    assert resolve_api_key({}) is None


def test_resolve_ignores_non_string_config(monkeypatch):
    assert resolve_api_key({"lore_api_key": 12345}) is None


# ---------------------------------------------------------------------------
# Headers on the wire
# ---------------------------------------------------------------------------


def test_no_key_sends_no_authorization(captured):
    c = LoreClient("http://test")
    c.kb_get("kb_1")
    c._list_tool_names()
    assert len(captured) == 2
    assert all("Authorization" not in h for h in captured)


def test_key_sends_bearer_on_call_and_list(captured):
    c = LoreClient("http://test", api_key="s3cret")
    c.kb_get("kb_1")
    c._list_tool_names()
    assert [h.get("Authorization") for h in captured] == ["Bearer s3cret", "Bearer s3cret"]
    assert captured[0]["Content-Type"] == "application/json"


def test_blank_key_is_ignored(captured):
    LoreClient("http://test", api_key="  ").kb_get("kb_1")
    assert "Authorization" not in captured[0]


# ---------------------------------------------------------------------------
# Provider wiring: config/env flows into the client it builds
# ---------------------------------------------------------------------------


def test_provider_uses_config_key(captured):
    p = lore_plugin.LoreMemoryProvider(config={"lore_url": "http://test", "lore_api_key": "cfg"})
    p.initialize("sess-1")
    p._client.kb_get("kb_1")
    assert captured[-1]["Authorization"] == "Bearer cfg"


def test_provider_falls_back_to_env(captured, monkeypatch):
    monkeypatch.setenv("LORE_API_KEY", "envkey")
    p = lore_plugin.LoreMemoryProvider(config={"lore_url": "http://test"})
    p.initialize("sess-1")
    p._client.kb_get("kb_1")
    assert captured[-1]["Authorization"] == "Bearer envkey"


def test_provider_without_key_sends_none(captured):
    p = lore_plugin.LoreMemoryProvider(config={"lore_url": "http://test"})
    p.initialize("sess-1")
    p._client.kb_get("kb_1")
    assert "Authorization" not in captured[-1]


def test_config_schema_declares_secret_key():
    schema = lore_plugin.LoreMemoryProvider(config={}).get_config_schema()
    field = next(f for f in schema if f["key"] == "lore_api_key")
    assert field["secret"] is True
    assert field["env_var"] == "LORE_API_KEY"
