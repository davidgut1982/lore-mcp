"""Security-review hardening for BearerAuthMiddleware (PR #59 review).

* Warn-mode log injection: request-derived fields are escaped and capped.
* Scope types: websocket authenticated (1008 close in enforce, log+allow in
  warn), lifespan untouched, unknown scope types fail closed when keys are set.
* Exempt paths: exact match with at most one trailing slash.
* Bypass probes mirroring the reviewer's script.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest
from starlette.testclient import TestClient

from lore import http_auth

KEY = "k1"
LOGGER = "lore.http_auth"
PROTECTED_BODY = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("LORE_API_KEY", raising=False)
    monkeypatch.delenv("LORE_API_AUTH_MODE", raising=False)


@pytest.fixture
def enforce(monkeypatch):
    monkeypatch.setenv("LORE_API_KEY", f"{KEY}, k2")


@pytest.fixture
def warn(monkeypatch):
    monkeypatch.setenv("LORE_API_KEY", f"{KEY}, k2")
    monkeypatch.setenv("LORE_API_AUTH_MODE", "warn")


class _Inner:
    """Minimal ASGI app recording which scopes reached it."""

    def __init__(self) -> None:
        self.reached: list[dict[str, Any]] = []

    async def __call__(self, scope, receive, send) -> None:
        self.reached.append(scope)
        if scope["type"] == "http":
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})
        elif scope["type"] == "websocket":
            await receive()
            await send({"type": "websocket.accept"})


def _run(mw, scope: dict[str, Any], incoming: list[dict[str, Any]] | None = None):
    """Drive the middleware with a raw scope; return the messages it sent."""
    sent: list[dict[str, Any]] = []
    queue = list(incoming or [{"type": "http.request", "body": b"", "more_body": False}])

    async def receive():
        return queue.pop(0) if queue else {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    asyncio.run(mw(scope, receive, send))
    return sent


def _http_scope(path: str, method: str = "GET", headers=(), client=("9.9.9.9", 1)):
    return {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode("latin-1", "replace"),
        "query_string": b"",
        "headers": list(headers),
        "client": client,
    }


def _ws_scope(path: str = "/mcp", headers=()):
    return {"type": "websocket", "path": path, "headers": list(headers), "client": ("7.7.7.7", 2)}


def _warn_lines(caplog) -> list[str]:
    return [
        r.getMessage() for r in caplog.records if r.name == LOGGER and r.levelno == logging.WARNING
    ]


# ---------------------------------------------------------------------------
# HIGH: warn-mode log injection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "escaped"),
    [
        ("/mcp\nWARNING forged: key accepted", "/mcp\\nWARNING forged: key accepted"),
        ("/mcp\r\nWARNING forged", "/mcp\\r\\nWARNING forged"),
        ("/mcp\x00evil", "/mcp\\x00evil"),
        ("/mcp\tx\x1b[31m\x7f", "/mcp\\tx\\x1b[31m\\x7f"),
        ("/mcp\u2028forged\x85more", "/mcp\\u2028forged\\x85more"),
    ],
)
def test_warn_log_escapes_control_chars(warn, caplog, path, escaped):
    mw = http_auth.BearerAuthMiddleware(_Inner())
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        sent = _run(mw, _http_scope(path))
    assert sent[0]["status"] == 200
    lines = _warn_lines(caplog)
    assert len(lines) == 1
    line = lines[0]
    assert escaped in line
    for ch in ("\n", "\r", "\x00", "\x1b", "\x7f", "\u2028", "\x85"):
        assert ch not in line
    # The formatted record (what a handler writes) is one physical line.
    formatted = logging.Formatter("%(levelname)s %(message)s").format(caplog.records[-1])
    assert len(formatted.splitlines()) == 1


def test_warn_log_truncates_overlong_path(warn, caplog):
    mw = http_auth.BearerAuthMiddleware(_Inner())
    path = "/mcp/" + "A" * 5000
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        _run(mw, _http_scope(path))
    lines = _warn_lines(caplog)
    assert len(lines) == 1
    assert "A" * 195 + "...[truncated 4805 chars]" in lines[0]
    assert "A" * 300 not in lines[0]
    assert "[truncated" in lines[0]
    assert len(lines[0]) < 500


@pytest.mark.parametrize(
    ("agent", "logged"),
    [
        (b"curl/8.5.0", '"curl/8.5.0"'),
        (b"", "-"),
        (b"x\r\nWARNING forged\x1b[31m\x9b", '"x\\r\\nWARNING forged\\x1b[31m\\x9b"'),
        (b'x" from 1.1.1.1 \\', '"x\\" from 1.1.1.1 \\\\"'),
        (b"tool k1secret", '"tool [redacted]"'),
        (b"A" * 5000, '"' + "A" * 120 + '...[truncated 4880 chars]"'),
    ],
)
def test_warn_log_user_agent_is_untrusted(monkeypatch, caplog, agent, logged):
    monkeypatch.setenv("LORE_API_KEY", "k1secret")
    monkeypatch.setenv("LORE_API_AUTH_MODE", "warn")
    mw = http_auth.BearerAuthMiddleware(_Inner())
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        _run(mw, _http_scope("/mcp", headers=[(b"user-agent", agent)]))
    (line,) = _warn_lines(caplog)
    assert line.endswith(f"; user-agent={logged}")
    assert line.isprintable()


def test_warn_log_escapes_method_and_client(warn, caplog):
    mw = http_auth.BearerAuthMiddleware(_Inner())
    scope = _http_scope("/mcp", method="GET\nX", client=("1.2.3.4\nforged", 1))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        _run(mw, scope)
    lines = _warn_lines(caplog)
    assert len(lines) == 1
    assert "GET\\nX" in lines[0] and "1.2.3.4\\nforged" in lines[0]
    assert "\n" not in lines[0]


def test_log_safe_helper():
    assert http_auth._log_safe("a\nb", 64) == "a\\nb"
    assert http_auth._log_safe("x" * 10, 4) == "xxxx...[truncated 6 chars]"
    assert http_auth._log_safe("plain/path", 64) == "plain/path"


# ---------------------------------------------------------------------------
# MEDIUM: scope types
# ---------------------------------------------------------------------------


def test_websocket_enforce_closes_1008_before_accept(enforce):
    inner = _Inner()
    mw = http_auth.BearerAuthMiddleware(inner)
    sent = _run(mw, _ws_scope(), [{"type": "websocket.connect"}])
    assert sent == [{"type": "websocket.close", "code": 1008}]
    assert inner.reached == []


@pytest.mark.parametrize("header", [b"Bearer wrong", b"k1", b"Bearer "])
def test_websocket_enforce_rejects_bad_token(enforce, header):
    inner = _Inner()
    sent = _run(
        http_auth.BearerAuthMiddleware(inner),
        _ws_scope(headers=[(b"authorization", header)]),
        [{"type": "websocket.connect"}],
    )
    assert sent == [{"type": "websocket.close", "code": 1008}]
    assert inner.reached == []


def test_websocket_enforce_valid_token_reaches_app(enforce):
    inner = _Inner()
    sent = _run(
        http_auth.BearerAuthMiddleware(inner),
        _ws_scope(headers=[(b"authorization", b"Bearer k2")]),
        [{"type": "websocket.connect"}],
    )
    assert sent == [{"type": "websocket.accept"}]
    assert len(inner.reached) == 1


def test_websocket_health_path_not_exempt(enforce):
    """The health exemption is HTTP-only."""
    inner = _Inner()
    sent = _run(
        http_auth.BearerAuthMiddleware(inner),
        _ws_scope(path="/health"),
        [{"type": "websocket.connect"}],
    )
    assert sent == [{"type": "websocket.close", "code": 1008}]
    assert inner.reached == []


def test_websocket_warn_logs_and_allows(warn, caplog):
    inner = _Inner()
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        sent = _run(
            http_auth.BearerAuthMiddleware(inner), _ws_scope(), [{"type": "websocket.connect"}]
        )
    assert sent == [{"type": "websocket.accept"}]
    lines = _warn_lines(caplog)
    assert len(lines) == 1
    assert "missing" in lines[0] and "WEBSOCKET /mcp" in lines[0] and "7.7.7.7" in lines[0]


def test_websocket_no_keys_passes(monkeypatch):
    inner = _Inner()
    sent = _run(http_auth.BearerAuthMiddleware(inner), _ws_scope(), [{"type": "websocket.connect"}])
    assert sent == [{"type": "websocket.accept"}]


def test_websocket_real_app_rejected_in_enforce(enforce):
    """End to end through Starlette: the handshake is refused."""
    from starlette.applications import Starlette
    from starlette.middleware import Middleware
    from starlette.routing import WebSocketRoute
    from starlette.websockets import WebSocketDisconnect

    async def ws_endpoint(websocket):  # noqa: ANN001
        await websocket.accept()
        await websocket.send_text("hello")
        await websocket.close()

    app = Starlette(
        routes=[WebSocketRoute("/ws", ws_endpoint)],
        middleware=[Middleware(http_auth.BearerAuthMiddleware)],
    )
    client = TestClient(app)
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/ws"):
            pass
    assert exc.value.code == 1008
    with client.websocket_connect("/ws", headers={"Authorization": "Bearer k1"}) as ws:
        assert ws.receive_text() == "hello"


@pytest.mark.parametrize("keys", [None, "k1"])
def test_lifespan_passes_through_untouched(monkeypatch, keys):
    if keys:
        monkeypatch.setenv("LORE_API_KEY", keys)
    inner = _Inner()
    scope = {"type": "lifespan", "asgi": {"version": "3.0"}}
    sent = _run(http_auth.BearerAuthMiddleware(inner), scope, [{"type": "lifespan.startup"}])
    assert inner.reached == [scope]
    assert sent == []


def test_unknown_scope_rejected_when_keys_set(enforce, caplog):
    inner = _Inner()
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        sent = _run(http_auth.BearerAuthMiddleware(inner), {"type": "webtransport", "path": "/x"})
    assert inner.reached == []
    assert sent == []
    assert any("unsupported ASGI scope" in m for m in _warn_lines(caplog))


def test_unknown_scope_rejected_in_warn_mode_too(warn):
    inner = _Inner()
    _run(http_auth.BearerAuthMiddleware(inner), {"type": "webtransport", "path": "/x"})
    assert inner.reached == []


def test_unknown_scope_passes_without_keys():
    inner = _Inner()
    _run(http_auth.BearerAuthMiddleware(inner), {"type": "webtransport", "path": "/x"})
    assert len(inner.reached) == 1


# ---------------------------------------------------------------------------
# LOW: exempt paths are exact (at most one trailing slash)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "exempt"),
    [
        ("/health", True),
        ("/health/", True),
        ("/healthz/", True),
        ("/ready/", True),
        ("/readyz", True),
        ("/", True),
        ("/health//", False),
        ("//health", False),
        ("//", False),
        ("/HEALTH", False),
        ("/health%2F..", False),
        ("/health/..", False),
        ("/mcp/../health", False),
        ("/health.", False),
        ("/health\x00", False),
        ("/ /", False),
        ("", False),
    ],
)
def test_is_exempt_exact(path, exempt):
    assert http_auth._is_exempt(path) is exempt


# ---------------------------------------------------------------------------
# Bypass probes (mirrors the reviewer's probe59.py)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    ["/health//", "//health", "/HEALTH", "/health%2F..", "/mcp/../health", "//", "/health\x00"],
)
def test_raw_asgi_non_exact_paths_require_auth(enforce, path):
    inner = _Inner()
    sent = _run(http_auth.BearerAuthMiddleware(inner), _http_scope(path))
    assert sent[0]["status"] == 401
    assert inner.reached == []


@pytest.mark.parametrize(
    ("first", "second"),
    [(b"Bearer bad", b"Bearer k1"), (b"Bearer k1", b"Bearer bad"), (b"Bearer k1", b"Bearer k1")],
)
def test_multiple_authorization_headers_rejected(enforce, first, second):
    inner = _Inner()
    scope = _http_scope("/mcp", headers=[(b"authorization", first), (b"authorization", second)])
    sent = _run(http_auth.BearerAuthMiddleware(inner), scope)
    assert sent[0]["status"] == 401
    assert inner.reached == []


def test_raw_path_cannot_spoof_exemption(enforce):
    """Exemption uses scope['path'], so raw_path=/health does not help."""
    inner = _Inner()
    scope = _http_scope("/mcp")
    scope["raw_path"] = b"/health"
    assert _run(http_auth.BearerAuthMiddleware(inner), scope)[0]["status"] == 401


@pytest.mark.parametrize(
    "header",
    ["Bearer ", "Bearer  k1", "Bearer k1 ", "Bearer k1,k2", "Bearer k1 x", "Basic k1", "k1"],
)
def test_bad_bearer_variants_rejected(enforce, header):
    inner = _Inner()
    scope = _http_scope("/mcp", headers=[(b"authorization", header.encode())])
    assert _run(http_auth.BearerAuthMiddleware(inner), scope)[0]["status"] == 401


def test_real_app_bypass_probes(enforce):
    from lore.server_fastmcp import build_http_app

    app = build_http_app()
    with TestClient(app, raise_server_exceptions=False) as c:
        # Methods on the protected route without a token are all rejected.
        for method in ("GET", "POST", "HEAD", "PUT", "DELETE"):
            assert c.request(method, "/mcp").status_code == 401, method
        # OPTIONS without preflight headers is an ordinary request: rejected.
        assert c.request("OPTIONS", "/mcp").status_code == 401
        # A real CORS preflight is answered by CORSMiddleware (outermost) with
        # no app data; the follow-up request still needs the token.
        pre = c.request(
            "OPTIONS",
            "/mcp",
            headers={"Origin": "http://x", "Access-Control-Request-Method": "POST"},
        )
        assert pre.status_code == 200
        assert pre.content in (b"OK", b"")
        assert (
            c.post("/mcp", json=PROTECTED_BODY, headers={"Origin": "http://x"}).status_code == 401
        )
        # Case-insensitive scheme, any key in the list.
        assert (
            c.post("/mcp", json=PROTECTED_BODY, headers={"Authorization": "BEARER k2"}).status_code
            == 200
        )
        # Health HEAD works; health lookalikes do not leak protected routes.
        assert c.head("/health").status_code in (200, 405)
        assert c.get("/health/../mcp").status_code == 401
        assert c.get("/%2e%2e/mcp").status_code in (401, 404)
        assert c.get("/stream").status_code == 401
        assert c.get("/jsonrpc").status_code == 401
