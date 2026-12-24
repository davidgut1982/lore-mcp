"""Opt-in bearer-token authentication for Lore's HTTP transport (P1-8).

Applied to the consolidated FastMCP HTTP surface (P1-3):

  * ``lore.server_fastmcp``    (FastMCP HTTP — what production runs)

Design (do NOT break existing deployments):

  * Auth is OPT-IN. It is active ONLY when ``LORE_API_KEY`` holds at least one
    non-empty key. When unset, the HTTP surfaces behave exactly as before
    (open) so clients that send no auth header keep working.
  * ``LORE_API_KEY`` is a comma-separated list. Whitespace around entries is
    trimmed and empty entries are ignored. A request is authorized if its token
    matches ANY key, which allows rotation (add the new key, move clients,
    drop the old key). Every key is compared in constant time
    (``hmac.compare_digest``) and all keys are always checked.
  * ``LORE_API_AUTH_MODE`` picks what happens to a missing/invalid token:

      - ``enforce`` (default): ``401`` with JSON ``{"error": "unauthorized"}``
        and ``WWW-Authenticate: Bearer realm="lore"``.
      - ``warn``: the request passes through and a WARNING is logged with the
        client IP, method, path, reason (``missing`` / ``invalid``) and
        User-Agent. The presented token is never logged. Logs are deduplicated
        to at most one per (client IP, reason, User-Agent) per minute, with a
        suppressed count. User-Agent is client-controlled, so each (client IP,
        reason) gets a limited number of separate callers; the rest share one line.

    Any other value fails closed (treated as ``enforce``) and is reported by
    :func:`log_auth_startup`. The mode is ignored when no keys are set.
  * Health/readiness endpoints are always exempt so liveness probes work even
    when a key is configured (exact match, at most one trailing slash).
  * Scope types: ``http`` and ``websocket`` are authenticated the same way
    (Authorization header); an unauthorized websocket is closed before accept
    with code 1008 in enforce mode. ``lifespan`` always passes through. Any
    other scope type passes only when no keys are set and is dropped otherwise.
  * More than one ``Authorization`` header is treated as invalid.
  * Warn-mode log lines escape control characters in every request-derived
    field and cap their length (no log injection).
  * stdio mode is unaffected (no network surface) — only the HTTP paths get the
    check.

It also centralises the CORS configuration and fixes a latent bug: the prior
``allow_origins=["*"]`` combined with ``allow_credentials=True`` is invalid per
the CORS spec and is rejected by browsers. We force ``allow_credentials=False``
whenever origins are wildcard, and allow explicit origins (via
``LORE_CORS_ORIGINS``) to opt back into credentials.
"""

from __future__ import annotations

import hmac
import logging
import threading
import time
from collections.abc import Callable

from starlette.types import ASGIApp, Receive, Scope, Send

from .env_config import get_env

logger = logging.getLogger(__name__)

# Paths that never require auth: liveness/readiness probes and the root ping.
# Matching is exact (after stripping a trailing slash) so a protected route is
# never accidentally exempted by a prefix collision.
_EXEMPT_PATHS: frozenset[str] = frozenset({"/health", "/healthz", "/ready", "/readyz", "/"})

# Hosts that are considered local (no insecure-bind warning needed).
_LOCAL_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1", ""})

_UNAUTHORIZED_BODY = b'{"error":"unauthorized"}'

MODE_ENFORCE = "enforce"
MODE_WARN = "warn"
MODE_OFF = "off"  # effective mode when no keys are configured
_VALID_MODES: frozenset[str] = frozenset({MODE_ENFORCE, MODE_WARN})

REASON_MISSING = "missing"
REASON_INVALID = "invalid"

# Warn-mode log dedupe window, per (client IP, reason, caller).
WARN_LOG_INTERVAL_S = 60.0
# Callers (User-Agents) logged separately per (client IP, reason) within one
# window. A client can send a new User-Agent every time, so further ones share a
# single overflow entry: at most this many + 1 lines per window.
_WARN_LIMITER_MAX_CALLERS = 10
# Cap on tracked (IP, reason) pairs so a scan from many IPs cannot grow memory
# without bound; stale entries are pruned first, then the table is reset.
_WARN_LIMITER_MAX_ENTRIES = 4096


def api_keys() -> tuple[str, ...]:
    """Return the configured ``LORE_API_KEY`` values (empty tuple = auth off).

    The variable is a comma-separated list; entries are stripped and blanks
    dropped, so a whitespace-only or ``","`` value does not enable auth with a
    blank key.
    """
    raw = get_env("LORE_API_KEY", None)
    if raw is None:
        return ()
    return tuple(k for k in (part.strip() for part in raw.split(",")) if k)


def auth_enabled() -> bool:
    """Whether any API key is configured (auth is active in some mode)."""
    return bool(api_keys())


def _parse_mode() -> tuple[str, str | None]:
    """Return ``(mode, invalid_raw)`` from ``LORE_API_AUTH_MODE``.

    Unset/blank means ``enforce``. An unrecognised value fails closed to
    ``enforce`` and is returned as ``invalid_raw`` so startup can warn about it.
    """
    raw = (get_env("LORE_API_AUTH_MODE", "") or "").strip()
    if not raw:
        return MODE_ENFORCE, None
    mode = raw.lower()
    if mode in _VALID_MODES:
        return mode, None
    return MODE_ENFORCE, raw


def auth_mode() -> str:
    """Effective auth mode: ``off`` (no keys), ``enforce`` or ``warn``."""
    if not auth_enabled():
        return MODE_OFF
    return _parse_mode()[0]


def describe_auth() -> str:
    """One-line description of the effective auth config (never key values)."""
    keys = api_keys()
    if not keys:
        return "DISABLED (open; LORE_API_KEY unset)"
    n = len(keys)
    plural = "key" if n == 1 else "keys"
    if auth_mode() == MODE_WARN:
        return f"WARN ({n} {plural}; unauthenticated requests are logged and allowed)"
    return f"ENFORCE ({n} {plural})"


def log_auth_startup() -> str:
    """Log the effective auth mode at startup and return its description.

    Also warns when ``LORE_API_AUTH_MODE`` is invalid (fail-closed to enforce)
    or is set while no keys are configured (it then has no effect).
    """
    mode, invalid_raw = _parse_mode()
    if invalid_raw is not None:
        logger.warning(
            "Invalid LORE_API_AUTH_MODE=%r (expected 'enforce' or 'warn'); "
            "failing closed to 'enforce'.",
            invalid_raw,
        )
    raw_mode_set = bool((get_env("LORE_API_AUTH_MODE", "") or "").strip())
    if raw_mode_set and not auth_enabled():
        logger.warning(
            "LORE_API_AUTH_MODE is set but LORE_API_KEY is not: the mode has no "
            "effect and HTTP stays open."
        )
    description = describe_auth()
    logger.info("Lore HTTP auth: %s", description)
    return description


def _is_exempt(path: str) -> bool:
    """Whether ``path`` is an always-open health/readiness endpoint.

    Exact match, allowing at most ONE trailing slash on non-root paths:
    ``/health`` and ``/health/`` are exempt; ``/health//``, ``//health`` and
    ``//`` are not.
    """
    if path in _EXEMPT_PATHS:
        return True
    if len(path) > 1 and path.endswith("/"):
        trimmed = path[:-1]
        return trimmed != "/" and trimmed in _EXEMPT_PATHS
    return False


# Control characters (C0, DEL, C1) and Unicode line/paragraph separators,
# mapped to visible escapes so request-derived text can never start a new log
# line or smuggle terminal control sequences.
_LOG_ESCAPES: dict[int, str] = {
    **{c: f"\\x{c:02x}" for c in range(0x20)},
    0x09: "\\t",
    0x0A: "\\n",
    0x0D: "\\r",
    **{c: f"\\x{c:02x}" for c in range(0x7F, 0xA0)},
    0x2028: "\\u2028",
    0x2029: "\\u2029",
}
_MAX_LOG_PATH = 200
_MAX_LOG_FIELD = 64
_MAX_LOG_USER_AGENT = 120


def _log_safe(value: object, limit: int = _MAX_LOG_FIELD) -> str:
    """Escape control characters in request-derived text and cap its length."""
    text = str(value).translate(_LOG_ESCAPES)
    if len(text) > limit:
        text = f"{text[:limit]}...[truncated {len(text) - limit} chars]"
    return text


def _log_user_agent(scope: Scope, keys: tuple[str, ...]) -> str:
    """The request's User-Agent, quoted and made safe to log; ``-`` when absent.

    Quotes and backslashes are escaped so the value cannot fake other fields, and
    a configured API key pasted into the header is redacted.
    """
    raw = next((v for k, v in scope.get("headers", []) if k == b"user-agent"), b"")
    text = raw.decode("latin-1").strip()
    if not text:
        return "-"
    for key in sorted(keys, key=len, reverse=True):
        text = text.replace(key.encode("utf-8").decode("latin-1"), "[redacted]")
    text = text.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{_log_safe(text, _MAX_LOG_USER_AGENT)}"'


def _check_token(header_value: str | None, keys: tuple[str, ...]) -> str | None:
    """Validate an ``Authorization`` header against ``keys``.

    Returns ``None`` when authorized, else the failure reason:
    ``missing`` (no header) or ``invalid`` (wrong scheme, empty or wrong token).
    """
    if not header_value:
        return REASON_MISSING
    parts = header_value.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return REASON_INVALID
    # RFC 6750: exactly one space between scheme and token; do NOT strip so
    # "Bearer  secret" (double space) is correctly rejected.
    presented = parts[1]
    if not presented:
        return REASON_INVALID
    # Compare as bytes: compare_digest on str raises TypeError for non-ASCII
    # input, which a latin-1-decoded header can contain. Check every key with
    # no early exit so timing does not reveal which key (if any) matched.
    presented_b = presented.encode("utf-8")
    matched = False
    for key in keys:
        matched |= hmac.compare_digest(presented_b, key.encode("utf-8"))
    return None if matched else REASON_INVALID


class _WarnLogLimiter:
    """Allow one log per (client IP, reason, caller) per ``interval`` seconds.

    Thread-safe; counts suppressed events so the next emitted line can report
    how many were dropped. Each (client IP, reason) tracks at most
    ``max_callers`` callers; more of them share one overflow entry.
    """

    def __init__(
        self,
        interval: float = WARN_LOG_INTERVAL_S,
        clock: Callable[[], float] = time.monotonic,
        max_entries: int = _WARN_LIMITER_MAX_ENTRIES,
        max_callers: int = _WARN_LIMITER_MAX_CALLERS,
    ) -> None:
        self._interval = interval
        self._clock = clock
        self._max_entries = max_entries
        self._max_callers = max_callers
        self._lock = threading.Lock()
        # (ip, reason) -> {caller: [last_emit_time, suppressed_since_last_emit]};
        # caller None is the overflow entry.
        self._state: dict[tuple[str, str], dict[str | None, list[float]]] = {}

    def should_log(self, ip: str, reason: str, caller: str = "-") -> tuple[bool, int, bool]:
        """Return ``(emit, suppressed_count, overflow)`` for this event.

        ``overflow`` means the event was counted under the shared entry for
        callers beyond ``max_callers``.
        """
        now = self._clock()
        key = (ip, reason)
        with self._lock:
            callers = self._state.get(key)
            if callers is None:
                if len(self._state) >= self._max_entries:
                    self._prune(now)
                callers = self._state[key] = {}
            slot: str | None = caller
            if caller not in callers and len(callers) >= self._max_callers:
                self._drop_stale(callers, now)
                if len(callers) >= self._max_callers:
                    slot = None
            entry = callers.get(slot)
            if entry is not None and now - entry[0] < self._interval:
                entry[1] += 1
                return False, 0, slot is None
            suppressed = int(entry[1]) if entry is not None else 0
            callers[slot] = [now, 0]
            return True, suppressed, slot is None

    def _drop_stale(self, callers: dict[str | None, list[float]], now: float) -> None:
        # The overflow entry stays, so its suppressed count is still reported.
        for caller, (emitted, _) in list(callers.items()):
            if caller is not None and now - emitted >= self._interval:
                del callers[caller]

    def _prune(self, now: float) -> None:
        for key, callers in list(self._state.items()):
            if all(now - t >= self._interval for t, _ in callers.values()):
                del self._state[key]
        if len(self._state) >= self._max_entries:
            self._state.clear()


class BearerAuthMiddleware:
    """Pure-ASGI middleware for opt-in bearer auth (enforce or warn mode).

    Implemented at the ASGI level (rather than as a Starlette
    ``BaseHTTPMiddleware``) so it composes cleanly with all three transports,
    including FastMCP's streaming responses, without buffering bodies.

    No-op unless ``LORE_API_KEY`` is set, so the open back-compat path adds only
    a single env read per request and never alters behaviour.
    """

    def __init__(self, app: ASGIApp, *, limiter: _WarnLogLimiter | None = None) -> None:
        self.app = app
        self._limiter = limiter or _WarnLogLimiter()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope_type = scope["type"]
        # Lifespan carries no request: always pass through untouched.
        if scope_type == "lifespan":
            await self.app(scope, receive, send)
            return

        keys = api_keys()
        if not keys:
            # Auth disabled — behave exactly as before (open), for every scope.
            await self.app(scope, receive, send)
            return

        if scope_type not in ("http", "websocket"):
            # Unknown scope type with auth configured: fail closed.
            logger.warning(
                "Rejecting unsupported ASGI scope type %s (LORE_API_KEY is set)",
                _log_safe(scope_type),
            )
            return

        # Health/readiness exemption applies to plain HTTP only.
        if scope_type == "http" and _is_exempt(scope.get("path", "")):
            await self.app(scope, receive, send)
            return

        reason = _check_token(_extract_authorization(scope), keys)
        if reason is None:
            await self.app(scope, receive, send)
            return

        if auth_mode() == MODE_WARN:
            self._log_warn(scope, reason, _log_user_agent(scope, keys))
            await self.app(scope, receive, send)
            return

        if scope_type == "websocket":
            await _close_websocket_policy_violation(receive, send)
        else:
            await _send_unauthorized(send)

    def _log_warn(self, scope: Scope, reason: str, user_agent: str) -> None:
        """Log a warn-mode auth failure (deduped). Never logs the token.

        Every request-derived field is escaped and length-capped so a crafted
        path (e.g. ``/mcp%0AWARNING forged``) cannot forge extra log lines.
        """
        client = scope.get("client")
        ip = _log_safe(client[0]) if client else "unknown"
        emit, suppressed, overflow = self._limiter.should_log(ip, reason, user_agent)
        if not emit:
            return
        suffix = " (one of many user agents; others share this line)" if overflow else ""
        if suppressed:
            suffix += f" ({suppressed} similar suppressed)"
        if scope["type"] == "websocket":
            method = "WEBSOCKET"
        else:
            method = _log_safe(scope.get("method", "?"), 16)
        logger.warning(
            "LORE_API_AUTH_MODE=warn: %s API key from %s for %s %s; allowed "
            "(would be rejected under enforce); user-agent=%s%s",
            reason,
            ip,
            method,
            _log_safe(scope.get("path", ""), _MAX_LOG_PATH),
            user_agent,
            suffix,
        )


# Sentinel for a request carrying more than one Authorization header.
_AMBIGUOUS_AUTH = "\x00ambiguous"


def _extract_authorization(scope: Scope) -> str | None:
    """Pull the ``Authorization`` header value out of an ASGI scope.

    More than one Authorization header is ambiguous (which one wins depends on
    the proxy), so it is returned as a value that never matches a key.
    """
    values = [value for name, value in scope.get("headers", []) if name == b"authorization"]
    if not values:
        return None
    if len(values) > 1:
        return _AMBIGUOUS_AUTH
    try:
        return str(values[0].decode("latin-1"))
    except UnicodeDecodeError:  # pragma: no cover - latin-1 decodes any byte
        return None


async def _close_websocket_policy_violation(receive: Receive, send: Send) -> None:
    """Reject a websocket handshake before accept with close code 1008.

    Consumes the initial ``websocket.connect`` event first, as the ASGI spec
    expects, then closes; servers turn a pre-accept close into an HTTP 403.
    """
    message = await receive()
    if message.get("type") == "websocket.connect":
        await send({"type": "websocket.close", "code": 1008})


async def _send_unauthorized(send: Send) -> None:
    """Emit a ``401`` JSON response without touching the wrapped app.

    Includes ``WWW-Authenticate: Bearer realm="lore"`` per RFC 6750 §3 so
    clients know the required authentication scheme.
    """
    await send(
        {
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(_UNAUTHORIZED_BODY)).encode("ascii")),
                (b"www-authenticate", b'Bearer realm="lore"'),
            ],
        }
    )
    await send({"type": "http.response.body", "body": _UNAUTHORIZED_BODY})


def cors_config() -> dict:
    """Return CORS kwargs for ``CORSMiddleware`` with the credentials bug fixed.

    Origins come from ``LORE_CORS_ORIGINS`` (comma-separated); default ``*``.
    ``allow_credentials`` is forced ``False`` whenever origins are wildcard,
    because ``allow_origins=["*"]`` + ``allow_credentials=True`` is invalid per
    the CORS spec and rejected by browsers. Token auth does not need cookies, so
    disabling credentials for the wildcard case is both correct and sufficient.
    """
    raw = get_env("LORE_CORS_ORIGINS", "*") or "*"
    origins = [o.strip() for o in raw.split(",") if o.strip()] or ["*"]
    wildcard = "*" in origins
    return {
        "allow_origins": origins,
        "allow_credentials": not wildcard,
        "allow_methods": ["*"],
        "allow_headers": ["*"],
    }


def warn_if_insecure_bind(host: str | None) -> bool:
    """Warn (and return True) if binding to a non-local host without enforced auth.

    Helps operators notice that an open (or warn-mode) Lore is reachable on the
    LAN. Does nothing in enforce mode or when bound to a loopback address.
    """
    mode = auth_mode()
    if mode == MODE_ENFORCE:
        return False
    if (host or "").strip() in _LOCAL_HOSTS:
        return False
    if mode == MODE_WARN:
        logger.warning(
            "Lore HTTP is binding to non-localhost host %r with LORE_API_AUTH_MODE=warn: "
            "requests without a valid key are logged but NOT rejected. Switch to "
            "LORE_API_AUTH_MODE=enforce once all clients send the key.",
            host,
        )
        return True
    logger.warning(
        "Lore HTTP is binding to non-localhost host %r WITHOUT LORE_API_KEY set: "
        "the server is reachable on your network with NO authentication. "
        "Set LORE_API_KEY to require 'Authorization: Bearer <key>' on requests.",
        host,
    )
    return True
