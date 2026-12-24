"""Tests for the ``scripts/kb`` bash CLI (Issue #47).

The script is run as a subprocess against a tiny in-process fake MCP HTTP
server (``http.server`` on 127.0.0.1, random port), selected via ``KB_URL``.
Each test drives one of the four fixes:

1. SIGPIPE: ``kb search ... | head -1`` must not print
   "tool result was not valid JSON" and must exit 0.
2. ``.ok == false`` in the tool result exits non-zero, still printing the JSON.
3. Multi-word free text (``kb search disk space``, ``kb list a b``) is sent as
   one value, not just the first word.
4. ``kb add`` tags are trimmed and empty entries dropped.

Requires bash, curl and jq on PATH; skipped otherwise.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

KB_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "kb"

pytestmark = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("bash", "curl", "jq")),
    reason="scripts/kb tests need bash, curl and jq on PATH",
)

# Large enough to overflow a pipe buffer (64 KiB on Linux) many times over, so
# jq is guaranteed to still be writing when `head -1` closes the pipe.
BIG_RESULT_COUNT = 4000


def _envelope(arguments: dict[str, Any], tool: str) -> dict[str, Any]:
    """Canned tool result (the lore ResponseEnvelope) for a tools/call."""
    if tool == "kb_get" and arguments.get("kb_id") == "kb_doesnotexist":
        return {
            "ok": False,
            "error": "not_found",
            "message": "KB entry kb_doesnotexist not found",
        }
    if tool == "kb_search" and arguments.get("query") == "big":
        results = [
            {"kb_id": f"kb_{i:06d}", "title": f"entry {i}", "content": "x" * 200}
            for i in range(BIG_RESULT_COUNT)
        ]
        return {"ok": True, "data": {"results": results, "count": len(results)}}
    return {"ok": True, "data": {"echo": arguments}}


class _FakeMCPServer(ThreadingHTTPServer):
    """Threaded HTTP server that records every JSON-RPC request body."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _FakeMCPHandler)
        self.calls: list[dict[str, Any]] = []

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/mcp"


class _FakeMCPHandler(BaseHTTPRequestHandler):
    server: _FakeMCPServer

    def do_POST(self) -> None:  # noqa: N802 (http.server API)
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append(body)
        params = body.get("params", {})
        text = json.dumps(_envelope(params.get("arguments", {}), params.get("name", "")))
        reply = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": body.get("id"),
                "result": {"content": [{"type": "text", "text": text}]},
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def log_message(self, *_args: Any) -> None:  # keep pytest output clean
        pass


@pytest.fixture
def fake_mcp() -> Iterator[_FakeMCPServer]:
    server = _FakeMCPServer()
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def _env(server: _FakeMCPServer) -> dict[str, str]:
    # Minimal environment: same PATH the skipif probed, plus the fake endpoint.
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "KB_URL": server.url}


def _run_kb(
    server: _FakeMCPServer, *args: str, stdin: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(KB_SCRIPT), *args],
        input=stdin,
        capture_output=True,
        text=True,
        env=_env(server),
        timeout=20,
    )


def _last_arguments(server: _FakeMCPServer) -> dict[str, Any]:
    call = server.calls[-1]
    assert call["method"] == "tools/call"
    arguments: dict[str, Any] = call["params"]["arguments"]
    return arguments


# --- Fix 1: SIGPIPE is not a parse error ------------------------------------


def test_search_piped_to_head_prints_no_error(fake_mcp: _FakeMCPServer) -> None:
    # PIPESTATUS[0] is kb's own exit status; emit it on stderr for the assert.
    proc = subprocess.run(
        [
            "bash",
            "-c",
            'bash "$KB" search big | head -1; echo "KB_EXIT=${PIPESTATUS[0]}" >&2',
        ],
        capture_output=True,
        text=True,
        env={**_env(fake_mcp), "KB": str(KB_SCRIPT)},
        timeout=20,
    )
    assert proc.stdout == "{\n"
    assert "kb: error" not in proc.stderr
    assert "not valid JSON" not in proc.stderr
    assert "KB_EXIT=0" in proc.stderr


def test_search_full_output_is_pretty_json(fake_mcp: _FakeMCPServer) -> None:
    proc = _run_kb(fake_mcp, "search", "big")
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr == ""
    assert json.loads(proc.stdout)["data"]["count"] == BIG_RESULT_COUNT


# --- Fix 2: ok == false exits non-zero, JSON still printed -------------------


def test_get_not_found_exits_nonzero_and_prints_json(fake_mcp: _FakeMCPServer) -> None:
    proc = _run_kb(fake_mcp, "get", "kb_doesnotexist")
    assert proc.returncode == 1
    printed = json.loads(proc.stdout)
    assert printed["ok"] is False
    assert printed["error"] == "not_found"
    assert "not_found" in proc.stderr


def test_get_success_exits_zero(fake_mcp: _FakeMCPServer) -> None:
    proc = _run_kb(fake_mcp, "get", "kb_123")
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["ok"] is True
    assert _last_arguments(fake_mcp) == {"kb_id": "kb_123"}


# --- Fix 3: multi-word free-text args ----------------------------------------


def test_search_uses_all_words(fake_mcp: _FakeMCPServer) -> None:
    proc = _run_kb(fake_mcp, "search", "disk", "space")
    assert proc.returncode == 0, proc.stderr
    assert _last_arguments(fake_mcp) == {"query": "disk space"}


def test_search_quoted_phrase_still_works(fake_mcp: _FakeMCPServer) -> None:
    proc = _run_kb(fake_mcp, "search", "disk space")
    assert proc.returncode == 0, proc.stderr
    assert _last_arguments(fake_mcp) == {"query": "disk space"}


def test_list_uses_all_words(fake_mcp: _FakeMCPServer) -> None:
    proc = _run_kb(fake_mcp, "list", "home", "lab")
    assert proc.returncode == 0, proc.stderr
    assert _last_arguments(fake_mcp) == {"topic": "home lab"}


def test_list_without_topic_sends_no_filter(fake_mcp: _FakeMCPServer) -> None:
    proc = _run_kb(fake_mcp, "list")
    assert proc.returncode == 0, proc.stderr
    assert _last_arguments(fake_mcp) == {}


def test_search_without_query_is_usage_error(fake_mcp: _FakeMCPServer) -> None:
    proc = _run_kb(fake_mcp, "search")
    assert proc.returncode == 1
    assert "Usage: kb search" in proc.stderr
    assert fake_mcp.calls == []


# --- Fix 4: kb add tag parsing -----------------------------------------------


@pytest.mark.parametrize(
    "tags_csv,expected",
    [
        ("", []),
        ("a, b", ["a", "b"]),
        ("  infra ,, docker  ,", ["infra", "docker"]),
        ("single", ["single"]),
    ],
)
def test_add_trims_tags_and_drops_empties(
    fake_mcp: _FakeMCPServer, tags_csv: str, expected: list[str]
) -> None:
    stdin = f"ops\nDisk cleanup\n{tags_csv}\nline one\nline two\nEOF\n"
    proc = _run_kb(fake_mcp, "add", stdin=stdin)
    assert proc.returncode == 0, proc.stderr
    assert _last_arguments(fake_mcp) == {
        "topic": "ops",
        "title": "Disk cleanup",
        "content": "line one\nline two\n",
        "tags": expected,
    }
