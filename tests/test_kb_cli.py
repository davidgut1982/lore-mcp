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
5. ``LORE_API_KEY`` / ``KB_API_KEY`` send ``Authorization: Bearer``; unset
   sends no Authorization header (the fake server records headers).
6. With no key in the environment, the key comes from ``LORE_API_ENV_FILE``
   (parsed, not sourced) and only goes to the default or file-named URL.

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
        # Authorization header of each request (None when absent).
        self.auth_headers: list[str | None] = []
        # When set, requests without exactly this bearer token get a 401.
        self.required_token: str | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/mcp"


class _FakeMCPHandler(BaseHTTPRequestHandler):
    server: _FakeMCPServer

    def do_POST(self) -> None:  # noqa: N802 (http.server API)
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append(body)
        auth = self.headers.get("Authorization")
        self.server.auth_headers.append(auth)
        required = self.server.required_token
        if required is not None and auth != f"Bearer {required}":
            denied = b'{"error":"unauthorized"}'
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(denied)))
            self.end_headers()
            self.wfile.write(denied)
            return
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
    # The env file is pinned so the host's real /etc/lore/api.env is never read.
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "KB_URL": server.url,
        "LORE_API_ENV_FILE": "/nonexistent/lore/api.env",
    }


def _run_kb(
    server: _FakeMCPServer,
    *args: str,
    stdin: str = "",
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(KB_SCRIPT), *args],
        input=stdin,
        capture_output=True,
        text=True,
        env={**_env(server), **(extra_env or {})},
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


# jq 1.6 (e.g. on CT 130) does not die of SIGPIPE when the reader goes away:
# it reports the EPIPE write error and exits 2. This fake jq reproduces that
# exactly, independent of the host jq: it runs the real jq into a buffer, then
# writes the buffer with SIGPIPE ignored and turns any write error into
# jq's own message and exit status.
_FAKE_JQ16 = """#!/bin/bash
real_jq="$REAL_JQ"
out=$(mktemp) err=$(mktemp)
trap 'rm -f "$out" "$err"' EXIT
"$real_jq" "$@" >"$out"
rc=$?
trap '' PIPE
if ! cat "$out" 2>"$err"; then
    case "$(cat "$err")" in
        *"Broken pipe"*) reason="Broken pipe" ;;
        *) reason="No space left on device" ;;
    esac
    echo "jq: error (at <stdin>:0): writing output failed: $reason" >&2
    exit 2
fi
exit "$rc"
"""


@pytest.fixture
def jq16_env(tmp_path: Path) -> dict[str, str]:
    """PATH with a jq 1.6 stand-in (EPIPE -> exit 2 + 'Broken pipe') first."""
    fake = tmp_path / "bin" / "jq"
    fake.parent.mkdir()
    fake.write_text(_FAKE_JQ16)
    fake.chmod(0o755)
    real_jq = shutil.which("jq")
    assert real_jq is not None
    return {
        "PATH": f"{fake.parent}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "REAL_JQ": real_jq,
    }


def _kb_piped_to_head(
    server: _FakeMCPServer, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    # PIPESTATUS[0] is kb's own exit status; emit it on stderr for the assert.
    return subprocess.run(
        [
            "bash",
            "-c",
            'bash "$KB" search big | head -1; echo "KB_EXIT=${PIPESTATUS[0]}" >&2',
        ],
        capture_output=True,
        text=True,
        env={**_env(server), **env, "KB": str(KB_SCRIPT)},
        timeout=20,
    )


def test_jq16_broken_pipe_is_not_an_error(
    fake_mcp: _FakeMCPServer, jq16_env: dict[str, str]
) -> None:
    """jq 1.6 exits 2 with 'Broken pipe' under `| head -1`: still a success."""
    proc = _kb_piped_to_head(fake_mcp, jq16_env)
    assert proc.stdout == "{\n"
    assert "failed to print JSON" not in proc.stderr
    assert "kb: error" not in proc.stderr
    assert "Broken pipe" not in proc.stderr
    assert "KB_EXIT=0" in proc.stderr


def test_jq16_full_output_still_succeeds(
    fake_mcp: _FakeMCPServer, jq16_env: dict[str, str]
) -> None:
    proc = _run_kb(fake_mcp, "search", "big", extra_env=jq16_env)
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr == ""
    assert json.loads(proc.stdout)["data"]["count"] == BIG_RESULT_COUNT


def test_jq16_dev_full_is_still_an_error(
    fake_mcp: _FakeMCPServer, jq16_env: dict[str, str]
) -> None:
    """A real write failure (ENOSPC) under jq 1.6 must still be reported."""
    proc = subprocess.run(
        ["bash", "-c", 'bash "$KB" search big > /dev/full'],
        capture_output=True,
        text=True,
        env={**_env(fake_mcp), **jq16_env, "KB": str(KB_SCRIPT)},
        timeout=20,
    )
    assert proc.returncode == 1
    assert "failed to print JSON (jq exit 2)" in proc.stderr
    assert "No space left on device" in proc.stderr


@pytest.mark.skipif(not Path("/dev/full").exists(), reason="needs /dev/full")
def test_dev_full_is_still_an_error(fake_mcp: _FakeMCPServer) -> None:
    """With the host jq, writing to a full device is a real print failure."""
    proc = subprocess.run(
        ["bash", "-c", 'bash "$KB" search big > /dev/full'],
        capture_output=True,
        text=True,
        env={**_env(fake_mcp), "KB": str(KB_SCRIPT)},
        timeout=20,
    )
    assert proc.returncode == 1
    assert "failed to print JSON" in proc.stderr
    assert "No space left on device" in proc.stderr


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


# --- Auth: Authorization: Bearer from LORE_API_KEY / KB_API_KEY --------------


def test_no_key_sends_no_authorization_header(fake_mcp: _FakeMCPServer) -> None:
    proc = _run_kb(fake_mcp, "get", "kb_123")
    assert proc.returncode == 0, proc.stderr
    assert fake_mcp.auth_headers == [None]


def test_lore_api_key_sends_bearer(fake_mcp: _FakeMCPServer) -> None:
    fake_mcp.required_token = "s3cret"
    proc = _run_kb(fake_mcp, "get", "kb_123", extra_env={"LORE_API_KEY": "s3cret"})
    assert proc.returncode == 0, proc.stderr
    assert fake_mcp.auth_headers == ["Bearer s3cret"]


def test_kb_api_key_alias_sends_bearer(fake_mcp: _FakeMCPServer) -> None:
    proc = _run_kb(fake_mcp, "search", "x", extra_env={"KB_API_KEY": "alias-key"})
    assert proc.returncode == 0, proc.stderr
    assert fake_mcp.auth_headers == ["Bearer alias-key"]


def test_lore_api_key_wins_over_alias(fake_mcp: _FakeMCPServer) -> None:
    proc = _run_kb(
        fake_mcp,
        "search",
        "x",
        extra_env={"LORE_API_KEY": "primary", "KB_API_KEY": "alias"},
    )
    assert proc.returncode == 0, proc.stderr
    assert fake_mcp.auth_headers == ["Bearer primary"]


def test_comma_list_uses_first_trimmed_entry(fake_mcp: _FakeMCPServer) -> None:
    proc = _run_kb(fake_mcp, "search", "x", extra_env={"LORE_API_KEY": " , new-key , old-key"})
    assert proc.returncode == 0, proc.stderr
    assert fake_mcp.auth_headers == ["Bearer new-key"]


def test_blank_key_sends_no_header(fake_mcp: _FakeMCPServer) -> None:
    proc = _run_kb(fake_mcp, "search", "x", extra_env={"LORE_API_KEY": "  ,  "})
    assert proc.returncode == 0, proc.stderr
    assert fake_mcp.auth_headers == [None]


def test_tools_command_sends_bearer(fake_mcp: _FakeMCPServer) -> None:
    _run_kb(fake_mcp, "tools", extra_env={"LORE_API_KEY": "k"})
    assert fake_mcp.auth_headers and set(fake_mcp.auth_headers) == {"Bearer k"}


def test_missing_key_against_enforcing_server_fails_loudly(fake_mcp: _FakeMCPServer) -> None:
    fake_mcp.required_token = "s3cret"
    proc = _run_kb(fake_mcp, "get", "kb_123")
    assert proc.returncode == 1
    assert "unauthorized" in proc.stderr


def test_key_not_on_command_line(fake_mcp: _FakeMCPServer, tmp_path: Path) -> None:
    """The key reaches curl via stdin, never as an argv element."""
    log = tmp_path / "curl-argv.log"
    shim_dir = tmp_path / "bin"
    shim_dir.mkdir()
    real_curl = shutil.which("curl")
    shim = shim_dir / "curl"
    shim.write_text(f'#!/bin/bash\nprintf "%s\\n" "$@" >> "{log}"\nexec "{real_curl}" "$@"\n')
    shim.chmod(0o755)
    env = {"PATH": f"{shim_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}"}
    proc = _run_kb(fake_mcp, "get", "kb_1", extra_env={**env, "LORE_API_KEY": "argv-secret"})
    assert proc.returncode == 0, proc.stderr
    assert fake_mcp.auth_headers == ["Bearer argv-secret"]
    assert "argv-secret" not in log.read_text()


def test_help_documents_api_key(fake_mcp: _FakeMCPServer) -> None:
    proc = _run_kb(fake_mcp, "help")
    assert "LORE_API_KEY" in proc.stdout
    assert "KB_API_KEY" in proc.stdout


def test_xtrace_does_not_print_key(fake_mcp: _FakeMCPServer) -> None:
    """`bash -x kb ...` must not echo the key, and xtrace is restored after."""
    proc = subprocess.run(
        ["bash", "-x", str(KB_SCRIPT), "get", "kb_1"],
        capture_output=True,
        text=True,
        env={**_env(fake_mcp), "LORE_API_KEY": "xtrace-secret"},
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    assert fake_mcp.auth_headers == ["Bearer xtrace-secret"]
    assert "xtrace-secret" not in proc.stderr
    # Tracing resumed after the key handling (later commands are traced).
    assert "+ jq" in proc.stderr or "++ jq" in proc.stderr
    assert "printf" in proc.stderr


def test_no_key_empty_array_expansion_is_safe(fake_mcp: _FakeMCPServer) -> None:
    """The no-key path must not depend on bash>=4.4 empty-array semantics."""
    text = KB_SCRIPT.read_text()
    assert '${auth_args[@]+"${auth_args[@]}"}' in text
    assert '"${auth_args[@]}" \\' not in text


# --- Auth: key file (LORE_API_ENV_FILE) --------------------------------------

FILE_KEY = "dummy-file-key"


@pytest.fixture
def key_file(tmp_path: Path, fake_mcp: _FakeMCPServer) -> Path:
    """Env file holding FILE_KEY and naming the fake server as its target."""
    path = tmp_path / "api.env"
    path.write_text(f"LORE_API_KEY={FILE_KEY}\nLORE_MCP_URL={fake_mcp.url}\n")
    return path


def _run_with_file(
    server: _FakeMCPServer, path: Path, **env: str
) -> subprocess.CompletedProcess[str]:
    return _run_kb(server, "get", "kb_1", extra_env={"LORE_API_ENV_FILE": str(path), **env})


@pytest.mark.parametrize(
    "text,expected",
    [
        ("LORE_API_KEY=k1", "k1"),
        ("  export  LORE_API_KEY=k1\n", "k1"),
        ('LORE_API_KEY="k1"', "k1"),
        ("LORE_API_KEY='k1' # note \"x\"", "k1"),
        ("# LORE_API_KEY=no\n\nLORE_API_KEY=k1 # note", "k1"),
        ('# c\r\nexport LORE_API_KEY="k1"\r\nX=1\r\n', "k1"),
        ("LORE_API_KEY=k1\r\n", "k1"),
        ("LORE_API_KEY=a#b", "a#b"),
        ('LORE_API_KEY=" , k1 , k2"', "k1"),
        ("LORE_API_KEY=old\nLORE_API_KEY=k1", "k1"),
        ("LORE_API_KEY=$(id)`id`$HOME", "$(id)`id`$HOME"),
        ('LORE_API_KEY="k1', None),
        ("LORE_API_KEY=\"k1'", None),
        ("LORE_API_KEY= # none", None),
        ("XLORE_API_KEY=k1\nLORE_API_KEY_OLD=k1", None),
    ],
)
def test_file_parsing(
    fake_mcp: _FakeMCPServer, tmp_path: Path, text: str, expected: str | None
) -> None:
    path = tmp_path / "api.env"
    path.write_bytes(f"LORE_MCP_URL='{fake_mcp.url}'\n{text}".encode())
    proc = _run_with_file(fake_mcp, path)
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr == ""
    assert fake_mcp.auth_headers == [f"Bearer {expected}" if expected else None]


def test_file_is_never_executed(fake_mcp: _FakeMCPServer, tmp_path: Path) -> None:
    marker = tmp_path / "executed"
    path = tmp_path / "api.env"
    path.write_text(f"touch {marker}\nLORE_API_KEY=$(touch {marker})\n")
    _run_with_file(fake_mcp, path)
    assert not marker.exists()


@pytest.mark.parametrize("name", ["LORE_API_KEY", "KB_API_KEY"])
def test_environment_wins_over_file(fake_mcp: _FakeMCPServer, key_file: Path, name: str) -> None:
    assert _run_with_file(fake_mcp, key_file, **{name: "env"}).returncode == 0
    assert _run_with_file(fake_mcp, key_file, **{name: ""}).returncode == 0
    assert fake_mcp.auth_headers == ["Bearer env", f"Bearer {FILE_KEY}"]


def test_file_key_not_sent_to_other_url(fake_mcp: _FakeMCPServer, tmp_path: Path) -> None:
    path = tmp_path / "api.env"
    path.write_text(f"LORE_API_KEY={FILE_KEY}\nLORE_MCP_URL={fake_mcp.url}/\n")
    host, port = "127.0.0.1", str(fake_mcp.server_address[1])
    for env in ({}, {"KB_URL": "", "KB_HOST": host, "KB_PORT": port}):
        proc = _run_with_file(fake_mcp, path, **env)
        assert proc.returncode == 0, proc.stderr
        assert proc.stderr.count("\n") == 1
        assert f"kb: warning: key in {path} not sent" in proc.stderr
        assert FILE_KEY not in proc.stdout + proc.stderr
    assert fake_mcp.auth_headers == [None, None]


@pytest.mark.parametrize(
    "url,sent",
    [
        ("http://knowledge-mcp:5555/mcp", True),
        ("http://192.168.1.21:5555/mcp", True),
        ("http://192.168.1.21:5555@evil.test/mcp", False),
        ("http://192.168.1.21:5555.evil.test/mcp", False),
        ("http://192.168.1.21:8080/mcp", False),
    ],
)
def test_file_key_url_rule(fake_mcp: _FakeMCPServer, tmp_path: Path, url: str, sent: bool) -> None:
    """A curl stub records argv and stdin, so nothing reaches the real server."""
    argv, stdin, path = tmp_path / "argv", tmp_path / "stdin", tmp_path / "api.env"
    path.write_text(f"LORE_API_KEY={FILE_KEY}\n")
    stub = tmp_path / "bin" / "curl"
    stub.parent.mkdir()
    stub.write_text(
        f'#!/bin/bash\nprintf "%s\\n" "$@" >"{argv}"\n'
        f'case " $* " in *" -H @- "*) cat >"{stdin}" ;; esac\n'
        """echo '{"result":{"content":[{"text":"{}"}]}}'\n"""
    )
    stub.chmod(0o755)
    proc = _run_with_file(
        fake_mcp, path, KB_URL=url, PATH=f"{stub.parent}:{os.environ.get('PATH', '/usr/bin:/bin')}"
    )
    assert proc.returncode == 0, proc.stderr
    assert url in argv.read_text()
    # curl only honours -q (ignore .curlrc) as its very first argument.
    assert argv.read_text().startswith("-q\n") is sent
    assert FILE_KEY not in argv.read_text()
    assert stdin.exists() is sent
    if sent:
        assert stdin.read_text() == f"Authorization: Bearer {FILE_KEY}\n"


def test_file_key_bypasses_environment_proxy(fake_mcp: _FakeMCPServer, key_file: Path) -> None:
    # Port 9 (discard) refuses: the call only succeeds if the proxy is ignored.
    proc = _run_with_file(fake_mcp, key_file, http_proxy="http://127.0.0.1:9")
    assert proc.returncode == 0, proc.stderr
    assert fake_mcp.auth_headers == [f"Bearer {FILE_KEY}"]


def test_unreadable_file_warns_once_and_continues(fake_mcp: _FakeMCPServer, tmp_path: Path) -> None:
    # A directory is unreadable for every user, root included.
    proc = _run_with_file(fake_mcp, tmp_path)
    assert proc.returncode == 0
    assert proc.stderr == f"kb: warning: cannot read {tmp_path}; no API key sent\n"
    assert fake_mcp.auth_headers == [None]


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
@pytest.mark.parametrize("locked", ["file", "directory"])
def test_permission_denied_warns(fake_mcp: _FakeMCPServer, key_file: Path, locked: str) -> None:
    target = key_file if locked == "file" else key_file.parent
    mode = target.stat().st_mode
    target.chmod(0)
    try:
        proc = _run_with_file(fake_mcp, key_file)
    finally:
        target.chmod(mode)
    assert proc.returncode == 0
    assert proc.stderr == f"kb: warning: cannot read {key_file}; no API key sent\n"
    assert fake_mcp.auth_headers == [None]


def test_file_key_not_in_xtrace_or_help(fake_mcp: _FakeMCPServer, key_file: Path) -> None:
    for command in (["get", "kb_1"], ["help"]):
        proc = subprocess.run(
            ["bash", "-x", str(KB_SCRIPT), *command],
            capture_output=True,
            text=True,
            env={**_env(fake_mcp), "LORE_API_ENV_FILE": str(key_file)},
            timeout=20,
        )
        assert proc.returncode == 0, proc.stderr
        assert FILE_KEY not in proc.stdout + proc.stderr
    assert "key set from file" in proc.stdout
    assert fake_mcp.auth_headers == [f"Bearer {FILE_KEY}"]


def test_key_echoed_by_server_is_redacted(fake_mcp: _FakeMCPServer, key_file: Path) -> None:
    proc = _run_kb(
        fake_mcp, "search", f"echo {FILE_KEY}", extra_env={"LORE_API_ENV_FILE": str(key_file)}
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["data"]["echo"] == {"query": "echo [redacted]"}


@pytest.mark.parametrize("variable", ["HOME", "CURL_HOME", "XDG_CONFIG_HOME"])
def test_curlrc_cannot_redirect_or_print_file_key(
    fake_mcp: _FakeMCPServer, key_file: Path, tmp_path: Path, variable: str
) -> None:
    other = _FakeMCPServer()
    threading.Thread(target=other.serve_forever, daemon=True).start()
    port = other.server_address[1]
    name = "curlrc" if variable == "XDG_CONFIG_HOME" else ".curlrc"
    (tmp_path / name).write_text(
        f'connect-to = "::127.0.0.1:{port}"\nurl = "{other.url}"\nlocation-trusted\nverbose\n'
    )
    try:
        proc = _run_with_file(fake_mcp, key_file, **{variable: str(tmp_path)})
    finally:
        other.shutdown()
        other.server_close()
    assert other.auth_headers == []
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr == ""
    assert fake_mcp.auth_headers == [f"Bearer {FILE_KEY}"]


def test_key_is_not_glob_expanded(fake_mcp: _FakeMCPServer, tmp_path: Path) -> None:
    (tmp_path / "dummy-x-key").touch()
    proc = subprocess.run(
        ["bash", str(KB_SCRIPT), "get", "kb_1"],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={**_env(fake_mcp), "LORE_API_KEY": "dummy-*-key"},
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    assert fake_mcp.auth_headers == ["Bearer dummy-*-key"]


def test_short_key_does_not_corrupt_output(fake_mcp: _FakeMCPServer) -> None:
    proc = _run_kb(fake_mcp, "get", "kb_1", extra_env={"LORE_API_KEY": "o"})
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {"ok": True, "data": {"echo": {"kb_id": "kb_1"}}}


def test_only_regular_key_files_are_read(
    fake_mcp: _FakeMCPServer, key_file: Path, tmp_path: Path
) -> None:
    fifo, link = tmp_path / "fifo", tmp_path / "link"
    os.mkfifo(fifo)
    link.symlink_to(key_file)
    results = {}
    for path in (fifo, link, Path("/dev/null")):
        # timeout(1) also kills the child that would block on the FIFO.
        results[path] = subprocess.run(
            ["timeout", "5", "bash", str(KB_SCRIPT), "get", "kb_1"],
            capture_output=True,
            text=True,
            env={**_env(fake_mcp), "LORE_API_ENV_FILE": str(path)},
        )
    assert [p.returncode for p in results.values()] == [0, 0, 0]
    assert results[fifo].stderr == f"kb: warning: cannot read {fifo}; no API key sent\n"
    assert results[link].stderr == results[Path("/dev/null")].stderr == ""
    assert fake_mcp.auth_headers == [None, f"Bearer {FILE_KEY}", None]


def test_dash_key_file_does_not_read_stdin(fake_mcp: _FakeMCPServer) -> None:
    stdin = "ops\nTitle\n\nLORE_API_KEY=from-stdin\nEOF\n"
    proc = _run_kb(fake_mcp, "add", stdin=stdin, extra_env={"LORE_API_ENV_FILE": "-"})
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr == ""
    assert _last_arguments(fake_mcp)["content"] == "LORE_API_KEY=from-stdin\n"
    assert fake_mcp.auth_headers == [None]
