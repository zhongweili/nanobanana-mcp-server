"""STDIO red line: stdout carries JSON-RPC and nothing else.

Each test starts the real server as a subprocess (``python -m nanobanana_mcp_server.server``)
with a fake API key, talks raw JSON-RPC on stdin, and checks every stdout line.
Only offline tools are called (``list_images``, ``delete_images`` as a dry run on an
image the 0.4.x migration imported), so nothing reaches Gemini.
"""

from __future__ import annotations

import io
import json
import sys
from typing import TYPE_CHECKING, Any

from PIL import Image as PILImage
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
    """stdout is only JSON-RPC, and the server shut down cleanly on stdin EOF.

    A server that had to be killed, or exited non-zero, fails here (with the
    stderr tail), so every test that starts a subprocess checks the shutdown too.
    """
    tail = transcript.stderr[-2000:]
    assert jsonrpc_violations(transcript.stdout_lines) == [], f"stderr tail:\n{tail}"
    assert not transcript.killed_on_close, f"server killed on close; stderr tail:\n{tail}"
    assert transcript.returncode == 0, (
        f"server exited with {transcript.returncode}; stderr tail:\n{tail}"
    )


def seed_legacy_image(tmp: Path) -> None:
    """A 0.4.x NB2/Pro registry entry in IMAGE_OUTPUT_DIR; the store imports it at startup."""
    legacy = tmp / "images" / "temp_images"
    legacy.mkdir(parents=True)
    buf = io.BytesIO()
    PILImage.new("RGB", (8, 8), (9, 9, 9)).save(buf, format="PNG")
    (legacy / "old.png").write_bytes(buf.getvalue())
    entry = {"full_path": str(legacy / "old.png"), "created_at": 1750000000.0,
             "metadata": {"prompt": "old"}}
    (legacy / "image_registry.json").write_text(json.dumps({"old": entry}))


def listed_id(reply: dict[str, Any]) -> str:
    return str(reply["result"]["structuredContent"]["images"][0]["image_id"])


@pytest.fixture(scope="module")
def modern_transcript(tmp_path_factory: pytest.TempPathFactory) -> Transcript:
    """One stateless-era session covering the happy path and the negotiation edges."""
    tmp = tmp_path_factory.mktemp("stdio-modern")
    seed_legacy_image(tmp)
    session = StdioSession(server_env(tmp), cwd=tmp)
    try:
        session.request(1, "server/discover", {"_meta": modern_meta()})
        session.request(2, "tools/list", {"_meta": modern_meta()})
        image_id = listed_id(session.request(
            3, "tools/call", {"name": "list_images", "arguments": {}, "_meta": modern_meta()}
        ))
        session.request(
            4,
            "tools/call",
            {
                "name": "delete_images",
                "arguments": {"image_ids": [image_id]},  # dry run by default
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
        session.request(
            8,
            "resources/read",
            {"uri": f"nanobanana://images/{image_id}/meta", "_meta": modern_meta()},
        )
    finally:
        transcript = session.close()
    return transcript


@pytest.fixture(scope="module")
def legacy_transcript(tmp_path_factory: pytest.TempPathFactory) -> Transcript:
    """One handshake-era session: initialize, then the same calls."""
    tmp = tmp_path_factory.mktemp("stdio-legacy")
    seed_legacy_image(tmp)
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
        image_id = listed_id(
            session.request(3, "tools/call", {"name": "list_images", "arguments": {}})
        )
        session.request(4, "resources/read", {"uri": f"nanobanana://images/{image_id}/meta"})
    finally:
        transcript = session.close()
    return transcript


# --- stdout purity -----------------------------------------------------------


def test_modern_session_stdout_is_only_jsonrpc(modern_transcript: Transcript) -> None:
    _assert_pure(modern_transcript)
    # Exactly one line per request: the malformed line produced nothing, and
    # nothing else (banner, logs, warnings) was written to stdout.
    assert len(modern_transcript.stdout_lines) == 8
    assert sorted(modern_transcript.responses) == [1, 2, 3, 4, 5, 6, 7, 8]


def test_legacy_session_stdout_is_only_jsonrpc(legacy_transcript: Transcript) -> None:
    _assert_pure(legacy_transcript)
    assert len(legacy_transcript.stdout_lines) == 4  # the notification gets no reply


def test_logs_go_to_stderr_and_results_to_stdout(modern_transcript: Transcript) -> None:
    # The deprecation-warning half of this test moved to tests/compat/ with the
    # 0.4 tools that emit it (0.6 T7); the 0.6 surface reports no deprecations.
    stderr = modern_transcript.stderr
    assert "Starting Nano Banana MCP Server" in stderr
    assert "Imported 1 image(s) from 0.4.x storage" in stderr
    assert "Deprecated feature used" not in stderr
    stdout = b"".join(modern_transcript.stdout_lines).decode()
    assert "Starting Nano Banana MCP Server" not in stdout
    assert "Imported 1 image(s)" not in stdout
    # The dry run reaches stdout only inside the JSON-RPC result, and deletes nothing.
    image_id = modern_transcript.responses[3]["result"]["structuredContent"]["images"][0][
        "image_id"]
    dry = modern_transcript.responses[4]["result"]["structuredContent"]
    assert (dry["dry_run"], dry["deleted"]) == (True, [image_id])
    assert "deprecations" not in dry


def test_debug_logging_still_keeps_stdout_pure(tmp_path: Path) -> None:
    session = StdioSession(server_env(tmp_path, LOG_LEVEL="DEBUG"), cwd=tmp_path)
    try:
        session.request(1, "server/discover", {"_meta": modern_meta()})
        session.request(
            2, "tools/call", {"name": "list_images", "arguments": {}, "_meta": modern_meta()}
        )
    finally:
        transcript = session.close()
    _assert_pure(transcript)
    assert len(transcript.stdout_lines) == 2
    assert " - DEBUG - " in transcript.stderr
    # The update check is off: FastMCP neither asked PyPI nor wrote its version cache.
    assert not list((tmp_path / "fastmcp").glob("version_cache*.json"))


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
    assert tools == [
        "delete_images", "edit_image", "generate_image", "layer_image", "list_images",
        "list_models", "upscale_image",
    ]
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


def test_modern_list_results_are_public_but_reads_are_not(modern_transcript: Transcript) -> None:
    listed = modern_transcript.responses[7]["result"]
    assert (listed["ttlMs"], listed["cacheScope"]) == (300_000, "public")
    read = modern_transcript.responses[8]["result"]
    assert read["contents"]  # the imported image's metadata was actually served
    assert read.get("cacheScope") != "public"
    assert read.get("cacheScope") == "private"  # its own hint (design 3.9), never the list one
    assert read.get("ttlMs") == 86_400_000  # private, 1 day; never the 5-minute public hint


def test_legacy_resource_read_has_no_cache_fields(legacy_transcript: Transcript) -> None:
    read = legacy_transcript.responses[4]["result"]
    assert read["contents"]
    assert "ttlMs" not in read
    assert "cacheScope" not in read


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


# --- the harness itself (so a passing check means something) -----------------


def _transcript(**kw: object) -> Transcript:
    line = b'{"jsonrpc": "2.0", "id": 1, "result": {}}\n'
    base: dict[str, object] = {"stdout_lines": [line], "stderr": "boom at the end", "returncode": 0}
    base.update(kw)
    return Transcript(**base)  # type: ignore[arg-type]


def test_assert_pure_accepts_clean_shutdown() -> None:
    _assert_pure(_transcript())


def test_assert_pure_fails_when_server_was_killed() -> None:
    with pytest.raises(AssertionError, match=r"killed on close(?s:.*)boom at the end"):
        _assert_pure(_transcript(killed_on_close=True, returncode=-9))


@pytest.mark.parametrize("code", [1, -9, None])
def test_assert_pure_fails_on_unclean_exit(code: int | None) -> None:
    with pytest.raises(AssertionError, match=r"exited with(?s:.*)boom at the end"):
        _assert_pure(_transcript(returncode=code))


def test_close_kills_a_hung_process_and_says_so(tmp_path: Path) -> None:
    hung = [sys.executable, "-c", "import time; time.sleep(60)"]
    session = StdioSession(server_env(tmp_path), cwd=tmp_path, argv=hung)
    transcript = session.close(timeout=0.5)
    assert transcript.killed_on_close is True
    with pytest.raises(AssertionError, match="killed on close"):
        _assert_pure(transcript)


def test_close_on_clean_exit_is_not_marked_killed(tmp_path: Path) -> None:
    session = StdioSession(server_env(tmp_path), cwd=tmp_path, argv=[sys.executable, "-c", ""])
    transcript = session.close()
    assert transcript.killed_on_close is False
    assert transcript.returncode == 0


def test_server_env_drops_host_fastmcp_and_nanobanana_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FASTMCP_SHOW_SERVER_BANNER", "false")
    monkeypatch.setenv("FASTMCP_ENV_FILE", "/somewhere/.env")
    monkeypatch.setenv("NANOBANANA_SOMETHING_NEW", "1")
    monkeypatch.setenv("NANOBANANA_MODEL", "pro")
    monkeypatch.setenv("UNRELATED_HOST_VAR", "kept")
    env = server_env(tmp_path)
    assert "FASTMCP_SHOW_SERVER_BANNER" not in env  # banner stays on, so stdout purity is tested
    assert "FASTMCP_ENV_FILE" not in env
    assert "NANOBANANA_SOMETHING_NEW" not in env
    assert env["NANOBANANA_MODEL"] == "auto"
    assert env["UNRELATED_HOST_VAR"] == "kept"


def test_server_env_pins_every_dotenv_key_over_host_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = {
        "GEMINI_BASE_URL": "https://proxy.example",
        "GCP_REGION": "us-central1",
        "GOOGLE_CLOUD_LOCATION": "europe-west4",
        "LOG_FORMAT": "json",
        "RETURN_FULL_IMAGE": "true",
        "NANOBANANA_PRO_MODEL": "some-model",
    }
    for key, value in host.items():
        monkeypatch.setenv(key, value)
    env = server_env(tmp_path)
    # Present (so load_dotenv cannot fill them from a .env) and neutral.
    assert env["GEMINI_BASE_URL"] == ""
    assert env["GCP_REGION"] == ""
    assert env["GOOGLE_CLOUD_LOCATION"] == ""
    assert env["LOG_FORMAT"] == "standard"
    assert env["RETURN_FULL_IMAGE"] == "false"
    assert env["NANOBANANA_PRO_MODEL"] == ""


def test_server_env_turns_off_fastmcp_update_check(tmp_path: Path) -> None:
    env = server_env(tmp_path)
    assert env["FASTMCP_CHECK_FOR_UPDATES"] == "off"
    assert env["FASTMCP_HOME"] == str(tmp_path / "fastmcp")
    assert server_env(tmp_path, LOG_LEVEL="DEBUG")["LOG_LEVEL"] == "DEBUG"  # overrides still win


# The purity checker:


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
