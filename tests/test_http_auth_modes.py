"""Multi-key LORE_API_KEY and LORE_API_AUTH_MODE (enforce | warn) tests.

Phased rollout support:
  * LORE_API_KEY is a comma-separated list; any key authorizes (rotation).
  * LORE_API_AUTH_MODE=warn logs missing/invalid tokens (deduped per IP+reason,
    never logging the token) and lets the request through.
  * enforce (default) keeps the existing 401 contract; invalid modes fail
    closed to enforce; exempt paths are unchanged in every mode.
"""

from __future__ import annotations

import logging

import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from lore import http_auth

KEY_A = "key-alpha-111"
KEY_B = "key-bravo-222"
WRONG = "totally-wrong-token-xyz"
LOGGER = "lore.http_auth"


class _FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _build_app(limiter: http_auth._WarnLogLimiter | None = None) -> Starlette:
    async def protected(request):  # noqa: ANN001
        return JSONResponse({"ok": True})

    async def health(request):  # noqa: ANN001
        return JSONResponse({"status": "healthy"})

    routes = [
        Route("/mcp", protected, methods=["POST"]),
        Route("/health", health, methods=["GET"]),
        Route("/healthz", health, methods=["GET"]),
        Route("/ready", health, methods=["GET"]),
        Route("/readyz", health, methods=["GET"]),
        Route("/", health, methods=["GET"]),
    ]
    mw = [Middleware(http_auth.BearerAuthMiddleware, limiter=limiter)]
    return Starlette(routes=routes, middleware=mw)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("LORE_API_KEY", raising=False)
    monkeypatch.delenv("LORE_API_AUTH_MODE", raising=False)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _warn_records(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == LOGGER and r.levelno == logging.WARNING]


# ---------------------------------------------------------------------------
# Key list parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (f"{KEY_A},{KEY_B}", (KEY_A, KEY_B)),
        (f"  {KEY_A} ,  {KEY_B}  ", (KEY_A, KEY_B)),
        (f",{KEY_A},,{KEY_B},", (KEY_A, KEY_B)),
        (" , ,", ()),
        ("", ()),
    ],
)
def test_api_keys_parses_comma_list(monkeypatch, raw, expected):
    monkeypatch.setenv("LORE_API_KEY", raw)
    assert http_auth.api_keys() == expected


# ---------------------------------------------------------------------------
# Multi-key enforce
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("token", [KEY_A, KEY_B])
def test_multi_key_any_key_authorizes(monkeypatch, token):
    monkeypatch.setenv("LORE_API_KEY", f"{KEY_A}, {KEY_B}")
    client = TestClient(_build_app())
    assert client.post("/mcp", json={}, headers=_bearer(token)).status_code == 200


def test_multi_key_wrong_token_rejected(monkeypatch):
    monkeypatch.setenv("LORE_API_KEY", f"{KEY_A},{KEY_B}")
    client = TestClient(_build_app())
    resp = client.post("/mcp", json={}, headers=_bearer(WRONG))
    assert resp.status_code == 401
    assert resp.json() == {"error": "unauthorized"}


def test_multi_key_does_not_accept_joined_list(monkeypatch):
    """The raw comma-joined value is not itself a valid token."""
    monkeypatch.setenv("LORE_API_KEY", f"{KEY_A},{KEY_B}")
    client = TestClient(_build_app())
    assert client.post("/mcp", json={}, headers=_bearer(f"{KEY_A},{KEY_B}")).status_code == 401


def test_check_token_compares_every_key(monkeypatch):
    """All keys are compared (no early exit) via hmac.compare_digest."""
    calls: list[bytes] = []
    real = http_auth.hmac.compare_digest

    def spy(a, b):
        calls.append(b)
        return real(a, b)

    monkeypatch.setattr(http_auth.hmac, "compare_digest", spy)
    keys = (KEY_A, KEY_B, "key-charlie-333")
    assert http_auth._check_token(f"Bearer {KEY_A}", keys) is None
    assert len(calls) == 3


def test_non_ascii_token_rejected_not_500(monkeypatch):
    """A non-ASCII token is a clean 401, not a TypeError from compare_digest."""
    monkeypatch.setenv("LORE_API_KEY", KEY_A)
    client = TestClient(_build_app())
    resp = client.post(
        "/mcp", json={}, headers={"Authorization": "Bearer caf\xe9".encode("latin-1")}
    )
    assert resp.status_code == 401


@pytest.mark.parametrize(
    ("header", "reason"),
    [
        (None, http_auth.REASON_MISSING),
        ("", http_auth.REASON_MISSING),
        (KEY_A, http_auth.REASON_INVALID),
        ("Basic abc", http_auth.REASON_INVALID),
        ("Bearer ", http_auth.REASON_INVALID),
        (f"Bearer  {KEY_A}", http_auth.REASON_INVALID),
        (f"Bearer {WRONG}", http_auth.REASON_INVALID),
        (f"Bearer {KEY_A}", None),
    ],
)
def test_check_token_reasons(header, reason):
    assert http_auth._check_token(header, (KEY_A,)) == reason


# ---------------------------------------------------------------------------
# Mode parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, http_auth.MODE_ENFORCE),
        ("", http_auth.MODE_ENFORCE),
        ("enforce", http_auth.MODE_ENFORCE),
        ("warn", http_auth.MODE_WARN),
        ("  WARN ", http_auth.MODE_WARN),
        ("Enforce", http_auth.MODE_ENFORCE),
        ("off", http_auth.MODE_ENFORCE),
        ("disabled", http_auth.MODE_ENFORCE),
        ("warning", http_auth.MODE_ENFORCE),
    ],
)
def test_auth_mode_values(monkeypatch, raw, expected):
    monkeypatch.setenv("LORE_API_KEY", KEY_A)
    if raw is not None:
        monkeypatch.setenv("LORE_API_AUTH_MODE", raw)
    assert http_auth.auth_mode() == expected


def test_auth_mode_off_without_keys_even_if_warn(monkeypatch):
    monkeypatch.setenv("LORE_API_AUTH_MODE", "warn")
    assert http_auth.auth_mode() == http_auth.MODE_OFF


def test_invalid_mode_fails_closed_401(monkeypatch):
    monkeypatch.setenv("LORE_API_KEY", KEY_A)
    monkeypatch.setenv("LORE_API_AUTH_MODE", "permissive")
    client = TestClient(_build_app())
    assert client.post("/mcp", json={}).status_code == 401
    assert client.post("/mcp", json={}, headers=_bearer(KEY_A)).status_code == 200


def test_invalid_mode_startup_warning(monkeypatch, caplog):
    monkeypatch.setenv("LORE_API_KEY", KEY_A)
    monkeypatch.setenv("LORE_API_AUTH_MODE", "permissive")
    with caplog.at_level(logging.INFO, logger=LOGGER):
        desc = http_auth.log_auth_startup()
    assert desc == "ENFORCE (1 key)"
    assert any(
        "Invalid LORE_API_AUTH_MODE" in r.getMessage() and "enforce" in r.getMessage()
        for r in _warn_records(caplog)
    )


# ---------------------------------------------------------------------------
# Startup logging: mode + key count, never key values
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("keys", "mode", "expected"),
    [
        (None, None, "DISABLED (open; LORE_API_KEY unset)"),
        (KEY_A, None, "ENFORCE (1 key)"),
        (f"{KEY_A},{KEY_B}", "enforce", "ENFORCE (2 keys)"),
        (
            f"{KEY_A},{KEY_B}",
            "warn",
            "WARN (2 keys; unauthenticated requests are logged and allowed)",
        ),
    ],
)
def test_log_auth_startup_describes_mode(monkeypatch, caplog, keys, mode, expected):
    if keys is not None:
        monkeypatch.setenv("LORE_API_KEY", keys)
    if mode is not None:
        monkeypatch.setenv("LORE_API_AUTH_MODE", mode)
    with caplog.at_level(logging.INFO, logger=LOGGER):
        assert http_auth.log_auth_startup() == expected
    text = caplog.text
    assert expected in text
    assert KEY_A not in text and KEY_B not in text


def test_log_auth_startup_warns_mode_without_keys(monkeypatch, caplog):
    monkeypatch.setenv("LORE_API_AUTH_MODE", "warn")
    with caplog.at_level(logging.INFO, logger=LOGGER):
        http_auth.log_auth_startup()
    assert any("has no effect" in r.getMessage() for r in _warn_records(caplog))


# ---------------------------------------------------------------------------
# Warn mode
# ---------------------------------------------------------------------------


@pytest.fixture
def warn_env(monkeypatch):
    monkeypatch.setenv("LORE_API_KEY", f"{KEY_A},{KEY_B}")
    monkeypatch.setenv("LORE_API_AUTH_MODE", "warn")


def test_warn_mode_missing_key_passes_and_logs(warn_env, caplog):
    client = TestClient(_build_app())
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        resp = client.post("/mcp", json={})
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    records = _warn_records(caplog)
    assert len(records) == 1
    msg = records[0].getMessage()
    assert "missing" in msg
    assert "testclient" in msg  # client IP reported by Starlette's TestClient
    assert "POST /mcp" in msg


def test_warn_mode_invalid_key_passes_and_never_logs_token(warn_env, caplog):
    client = TestClient(_build_app())
    with caplog.at_level(logging.DEBUG):
        resp = client.post("/mcp", json={}, headers=_bearer(WRONG))
    assert resp.status_code == 200
    records = _warn_records(caplog)
    assert len(records) == 1
    assert "invalid" in records[0].getMessage()
    # Neither the presented token nor any configured key appears anywhere.
    assert WRONG not in caplog.text
    assert KEY_A not in caplog.text and KEY_B not in caplog.text


def test_warn_mode_valid_key_passes_silently(warn_env, caplog):
    client = TestClient(_build_app())
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        resp = client.post("/mcp", json={}, headers=_bearer(KEY_B))
    assert resp.status_code == 200
    assert _warn_records(caplog) == []


def test_warn_mode_exempt_paths_silent(warn_env, caplog):
    client = TestClient(_build_app())
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        for path in ("/health", "/healthz", "/ready", "/readyz", "/"):
            assert client.get(path).status_code == 200
    assert _warn_records(caplog) == []


def test_warn_mode_dedupes_per_ip_and_reason(warn_env, caplog):
    clock = _FakeClock()
    limiter = http_auth._WarnLogLimiter(interval=60.0, clock=clock)
    client = TestClient(_build_app(limiter))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        for _ in range(5):
            assert client.post("/mcp", json={}).status_code == 200
        # A different reason from the same IP is logged separately.
        for _ in range(3):
            assert client.post("/mcp", json={}, headers=_bearer(WRONG)).status_code == 200
    msgs = [r.getMessage() for r in _warn_records(caplog)]
    assert len(msgs) == 2
    assert "missing" in msgs[0] and "invalid" in msgs[1]

    # After the window, the next event logs again and reports suppressed count.
    caplog.clear()
    clock.now += 61
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        client.post("/mcp", json={})
    msgs = [r.getMessage() for r in _warn_records(caplog)]
    assert len(msgs) == 1
    assert "(4 similar suppressed)" in msgs[0]


def test_limiter_separates_ips():
    clock = _FakeClock()
    limiter = http_auth._WarnLogLimiter(interval=60.0, clock=clock)
    assert limiter.should_log("10.0.0.1", "missing") == (True, 0, False)
    assert limiter.should_log("10.0.0.1", "missing") == (False, 0, False)
    assert limiter.should_log("10.0.0.2", "missing") == (True, 0, False)
    clock.now += 60
    assert limiter.should_log("10.0.0.1", "missing") == (True, 1, False)


def test_limiter_bounded_entries():
    clock = _FakeClock()
    limiter = http_auth._WarnLogLimiter(interval=60.0, clock=clock, max_entries=3)
    for i in range(10):
        assert limiter.should_log(f"10.0.0.{i}", "missing")[0] is True
    assert len(limiter._state) <= 3


def test_warn_mode_logs_each_user_agent_once(warn_env, caplog):
    """A busy client must not hide another one on the same machine."""
    client = TestClient(_build_app(http_auth._WarnLogLimiter(clock=_FakeClock())))
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        for agent in ["busy/1.0"] * 5 + ["quiet/2.0", "busy/1.0"]:
            client.post("/mcp", json={}, headers={"User-Agent": agent})
    msgs = [r.getMessage() for r in _warn_records(caplog)]
    assert len(msgs) == 2
    assert 'user-agent="busy/1.0"' in msgs[0] and 'user-agent="quiet/2.0"' in msgs[1]


def test_limiter_bounds_callers_per_ip():
    clock = _FakeClock()
    limiter = http_auth._WarnLogLimiter(interval=60.0, clock=clock, max_callers=3)
    results = [limiter.should_log("10.0.0.1", "missing", f"ua{i}") for i in range(1000)]
    assert sum(emit for emit, _, _ in results) == 4  # 3 callers + 1 overflow line
    assert results[3] == (True, 0, True)
    assert len(limiter._state["10.0.0.1", "missing"]) == 4
    # Other IPs are unaffected, and known callers keep their own entry.
    assert limiter.should_log("10.0.0.2", "missing", "ua999") == (True, 0, False)
    assert limiter.should_log("10.0.0.1", "missing", "ua0") == (False, 0, False)

    clock.now += 60  # stale callers make room; overflow still reports its count
    assert [limiter.should_log("10.0.0.1", "missing", f"new{i}") for i in range(3)] == [
        (True, 0, False),
        (True, 0, False),
        (True, 996, True),
    ]


# ---------------------------------------------------------------------------
# Enforce mode contract and exempt paths unchanged
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", [None, "enforce"])
def test_enforce_401_contract_unchanged(monkeypatch, mode):
    monkeypatch.setenv("LORE_API_KEY", f"{KEY_A},{KEY_B}")
    if mode:
        monkeypatch.setenv("LORE_API_AUTH_MODE", mode)
    client = TestClient(_build_app())
    for headers in ({}, _bearer(WRONG), {"Authorization": KEY_A}):
        resp = client.post("/mcp", json={}, headers=headers)
        assert resp.status_code == 401
        assert resp.json() == {"error": "unauthorized"}
        assert resp.headers["www-authenticate"] == 'Bearer realm="lore"'


@pytest.mark.parametrize("mode", [None, "enforce", "warn", "bogus"])
def test_exempt_paths_unchanged_in_every_mode(monkeypatch, mode):
    monkeypatch.setenv("LORE_API_KEY", KEY_A)
    if mode:
        monkeypatch.setenv("LORE_API_AUTH_MODE", mode)
    client = TestClient(_build_app())
    for path in ("/health", "/healthz", "/ready", "/readyz", "/"):
        assert client.get(path).status_code == 200


def test_no_keys_warn_mode_still_open_and_silent(monkeypatch, caplog):
    monkeypatch.setenv("LORE_API_AUTH_MODE", "warn")
    client = TestClient(_build_app())
    with caplog.at_level(logging.DEBUG, logger=LOGGER):
        assert client.post("/mcp", json={}).status_code == 200
    assert _warn_records(caplog) == []


# ---------------------------------------------------------------------------
# Insecure-bind warning covers warn mode
# ---------------------------------------------------------------------------


def test_insecure_bind_warns_in_warn_mode(warn_env, caplog):
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert http_auth.warn_if_insecure_bind("0.0.0.0") is True
    assert "LORE_API_AUTH_MODE=warn" in caplog.text


def test_insecure_bind_silent_in_enforce_mode(monkeypatch, caplog):
    monkeypatch.setenv("LORE_API_KEY", KEY_A)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert http_auth.warn_if_insecure_bind("0.0.0.0") is False


# ---------------------------------------------------------------------------
# Real FastMCP app in warn mode
# ---------------------------------------------------------------------------


def test_fastmcp_app_warn_mode_allows_and_logs(warn_env, caplog):
    from lore import server_fastmcp

    app = server_fastmcp.build_http_app()
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    with TestClient(app) as client, caplog.at_level(logging.WARNING, logger=LOGGER):
        resp = client.post("/mcp", json=body)
        assert resp.status_code == 200
        assert resp.json()["result"]["tools"]
    assert any("missing" in r.getMessage() for r in _warn_records(caplog))
