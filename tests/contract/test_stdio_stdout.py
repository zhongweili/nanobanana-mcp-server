"""STDIO red line: stdout carries JSON-RPC and nothing else.

Each test starts the real server as a subprocess (``python -m nanobanana_mcp_server.server``)
with a fake API key, talks raw JSON-RPC on stdin, and checks every stdout line.
Only offline tools are called (``show_output_stats``, ``upload_file`` on a rejected path),
so nothing reaches Gemini.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from nanobanana_mcp_server import __version__

from .stdio_harness import (
    LEGACY_VERSION,
    MODERN_VERSION,
    StdioSession,
    Transcript,
    jsonrpc_violations,
    modern_meta,
    run_startup_only,
    server_env,
)

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = [pytest.mark.integration, pytest.mark.slow]

UNSUPPORTED_PROTOCOL_VERSION = -32022
INVALID_PARAMS = -32602
OLDER_LEGACY_VERSION = "2025-06-18"  # a supported handshake version that is not the latest


def _assert_pure(transcript: Transcript) -> None:
    assert jsonrpc_violations(transcript.stdout_lines) == []


@pytest.fixture(scope="module")
def modern_transcript(tmp_path_factory: pytest.TempPathFactory) -> Transcript:
    """One stateless-era session covering the happy path and the negotiation edges."""
    tmp = tmp_path_factory.mktemp("stdio-modern")
    session = StdioSession(server_env(tmp), cwd=tmp)
    try:
        session.request(1, "server/discover", {"_meta": modern_meta()})
        session.request(2, "tools/list", {"_meta": modern_meta()})
        session.request(
            3, "tools/call", {"name": "show_output_stats", "arguments": {}, "_meta": modern_meta()}
        )
        session.request(
            4,
            "tools/call",
            {
                "name": "upload_file",
                "arguments": {"path": "../not-allowed.png"},
                "_meta": modern_meta(),
            },
        )
        session.request(5, "tools/list", {"_meta": modern_meta(version="2099-01-01")})
        session.request(
            6,
            "tools/list",
            {"_meta": {"io.modelcontextprotocol/protocolVersion": MODERN_VERSION}},
        )
        session.send_raw(b"{this is not json")
        session.request(7, "tools/list", {"_meta": modern_meta()})
    finally:
        transcript = session.close()
    return transcript


@pytest.fixture(scope="module")
def legacy_transcript(tmp_path_factory: pytest.TempPathFactory) -> Transcript:
    """One handshake-era session: initialize, then the same calls."""
    tmp = tmp_path_factory.mktemp("stdio-legacy")
    session = StdioSession(server_env(tmp), cwd=tmp)
    try:
        session.request(
            1,
            "initialize",
            {
                "protocolVersion": OLDER_LEGACY_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "contract-test", "version": "0"},
            },
        )
        session.notify("notifications/initialized")
        session.request(2, "tools/list", {})
        session.request(3, "tools/call", {"name": "show_output_stats", "arguments": {}})
    finally:
        transcript = session.close()
    return transcript


# --- stdout purity -----------------------------------------------------------


def test_modern_session_stdout_is_only_jsonrpc(modern_transcript: Transcript) -> None:
    _assert_pure(modern_transcript)
    # Exactly one line per request: the malformed line produced nothing, and
    # nothing else (banner, logs, warnings) was written to stdout.
    assert len(modern_transcript.stdout_lines) == 7
    assert sorted(modern_transcript.responses) == [1, 2, 3, 4, 5, 6, 7]
    assert modern_transcript.returncode == 0


def test_legacy_session_stdout_is_only_jsonrpc(legacy_transcript: Transcript) -> None:
    _assert_pure(legacy_transcript)
    assert len(legacy_transcript.stdout_lines) == 3  # the notification gets no reply
    assert legacy_transcript.returncode == 0


def test_logs_and_deprecation_warnings_go_to_stderr(modern_transcript: Transcript) -> None:
    stderr = modern_transcript.stderr
    assert "Starting Nano Banana MCP Server" in stderr
    assert "Deprecated feature used: 'upload_file'" in stderr
    stdout = b"".join(modern_transcript.stdout_lines).decode()
    assert "Starting Nano Banana MCP Server" not in stdout
    # The notice reaches stdout only inside the JSON-RPC result, never as a log line.
    deprecations = modern_transcript.responses[4]["result"]["structuredContent"]["deprecations"]
    assert [d["feature"] for d in deprecations] == ["upload_file"]


def test_debug_logging_still_keeps_stdout_pure(tmp_path: Path) -> None:
    session = StdioSession(server_env(tmp_path, LOG_LEVEL="DEBUG"), cwd=tmp_path)
    try:
        session.request(1, "server/discover", {"_meta": modern_meta()})
        session.request(
            2, "tools/call", {"name": "show_output_stats", "arguments": {}, "_meta": modern_meta()}
        )
    finally:
        transcript = session.close()
    _assert_pure(transcript)
    assert len(transcript.stdout_lines) == 2
    assert " - DEBUG - " in transcript.stderr


def test_startup_failure_writes_nothing_to_stdout(tmp_path: Path) -> None:
    # Empty values beat any .env file (python-dotenv never overrides set vars).
    env = server_env(tmp_path, GEMINI_API_KEY="", NANOBANANA_AUTH_METHOD="api_key")
    transcript = run_startup_only(env, cwd=tmp_path)
    assert transcript.returncode != 0
    assert transcript.stdout_lines == []
    assert "GEMINI_API_KEY" in transcript.stderr or "API key" in transcript.stderr


# --- protocol negotiation over the wire ---------------------------------------


def test_discover_reports_modern_version_and_package_version(
    modern_transcript: Transcript,
) -> None:
    result = modern_transcript.responses[1]["result"]
    assert result["supportedVersions"] == [MODERN_VERSION]
    assert result["_meta"]["io.modelcontextprotocol/serverInfo"] == {
        "name": "nanobanana-mcp-server",
        "version": __version__,
    }
    assert (result["ttlMs"], result["cacheScope"]) == (300_000, "public")


def test_modern_call_without_handshake_succeeds(modern_transcript: Transcript) -> None:
    tools = [t["name"] for t in modern_transcript.responses[2]["result"]["tools"]]
    assert tools == ["generate_image", "maintenance", "show_output_stats", "upload_file"]
    call = modern_transcript.responses[3]["result"]
    assert call["isError"] is False
    assert call["resultType"] == "complete"


def test_unsupported_modern_version_is_rejected(modern_transcript: Transcript) -> None:
    error = modern_transcript.responses[5]["error"]
    assert error["code"] == UNSUPPORTED_PROTOCOL_VERSION
    assert error["data"] == {"supported": [MODERN_VERSION], "requested": "2099-01-01"}


def test_modern_envelope_without_capabilities_is_invalid(modern_transcript: Transcript) -> None:
    error = modern_transcript.responses[6]["error"]
    assert error["code"] == INVALID_PARAMS
    assert "clientCapabilities" in error["message"]


def test_server_keeps_serving_after_malformed_line(modern_transcript: Transcript) -> None:
    assert "result" in modern_transcript.responses[7]


def test_legacy_initialize_negotiates_requested_version(legacy_transcript: Transcript) -> None:
    result = legacy_transcript.responses[1]["result"]
    assert result["protocolVersion"] == OLDER_LEGACY_VERSION
    assert result["serverInfo"] == {"name": "nanobanana-mcp-server", "version": __version__}
    # On the handshake-era wire the cache fields are absent, not 0/private
    # (the in-memory client model fills those in as defaults).
    listed = legacy_transcript.responses[2]["result"]
    assert "ttlMs" not in listed
    assert "cacheScope" not in listed


def test_legacy_initialize_with_unknown_version_gets_counter_offer(tmp_path: Path) -> None:
    session = StdioSession(server_env(tmp_path), cwd=tmp_path)
    try:
        reply = session.request(
            1,
            "initialize",
            {
                "protocolVersion": "1999-01-01",
                "capabilities": {},
                "clientInfo": {"name": "contract-test", "version": "0"},
            },
        )
    finally:
        transcript = session.close()
    _assert_pure(transcript)
    assert reply["result"]["protocolVersion"] == LEGACY_VERSION


# --- the purity checker itself (so a passing check means something) -----------


@pytest.mark.parametrize(
    "line",
    [
        pytest.param(b"Starting server...\n", id="plain-text-log"),
        pytest.param(b'{"jsonrpc": "1.0", "id": 1, "result": {}}\n', id="wrong-jsonrpc-version"),
        pytest.param(b'{"id": 1, "result": {}}\n', id="missing-jsonrpc"),
        pytest.param(b'{"jsonrpc": "2.0", "id": 1}\n', id="response-without-result"),
        pytest.param(
            b'{"jsonrpc": "2.0", "id": 1, "result": {}, "error": {}}\n', id="result-and-error"
        ),
        pytest.param(b'{"jsonrpc": "2.0", "id": 1, "result": {}}', id="unterminated"),
        pytest.param(b"[1, 2]\n", id="json-array"),
        pytest.param(b"\xff\xfe\n", id="not-utf8"),
    ],
)
def test_checker_flags_non_jsonrpc_lines(line: bytes) -> None:
    assert jsonrpc_violations([line]) != []


@pytest.mark.parametrize(
    "line",
    [
        pytest.param(b'{"jsonrpc": "2.0", "id": 1, "result": {}}\n', id="response"),
        pytest.param(
            b'{"jsonrpc": "2.0", "id": "a", "error": {"code": -1, "message": "x"}}\n',
            id="error-response",
        ),
        pytest.param(b'{"jsonrpc": "2.0", "method": "notifications/progress"}\n', id="notify"),
        pytest.param(b'{"jsonrpc": "2.0", "id": 9, "method": "ping"}\n', id="request"),
    ],
)
def test_checker_accepts_jsonrpc_lines(line: bytes) -> None:
    assert jsonrpc_violations([line]) == []
