"""Drive the real server over STDIO with raw JSON-RPC lines, without any client library.

The point is to see exactly what the server writes to stdout: in the STDIO transport
stdout is reserved for JSON-RPC, so every byte there must belong to a JSON-RPC message.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
import queue
import subprocess
import sys
import threading
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pathlib import Path

MODERN_VERSION = "2026-07-28"
LEGACY_VERSION = "2025-11-25"
RESPONSE_TIMEOUT_S = 30.0

# Env vars that would let the subprocess reach a real backend or change transport.
_SCRUBBED_ENV = (
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "GEMINI_BASE_URL",
    "GCP_PROJECT_ID",
    "GOOGLE_CLOUD_PROJECT",
    "GCP_REGION",
    "GOOGLE_CLOUD_LOCATION",
    "NANOBANANA_AUTH_METHOD",
    "FASTMCP_TRANSPORT",
    "IMAGE_OUTPUT_DIR",
    "LOG_LEVEL",
    "LOG_FORMAT",
)


def modern_meta(version: str = MODERN_VERSION, **extra: Any) -> dict[str, Any]:
    """The per-request `_meta` envelope of the stateless (2026-07-28) protocol."""
    return {
        "io.modelcontextprotocol/protocolVersion": version,
        "io.modelcontextprotocol/clientCapabilities": {},
        **extra,
    }


def server_env(tmp_path: Path, **overrides: str) -> dict[str, str]:
    """Env for an offline server: fake API key, temp output dir, STDIO transport.

    Values set here (even empty strings) take precedence over any `.env` file,
    because python-dotenv does not override variables that already exist.
    """
    env = {k: v for k, v in os.environ.items() if k not in _SCRUBBED_ENV}
    env.update(
        {
            "GEMINI_API_KEY": "fake-key-for-contract-tests",
            "GOOGLE_API_KEY": "",
            "GCP_PROJECT_ID": "",
            "GOOGLE_CLOUD_PROJECT": "",
            "NANOBANANA_AUTH_METHOD": "api_key",
            "FASTMCP_TRANSPORT": "stdio",
            "IMAGE_OUTPUT_DIR": str(tmp_path / "images"),
            "LOG_LEVEL": "INFO",
        }
    )
    env.update(overrides)
    return env


@dataclass
class Transcript:
    stdout_lines: list[bytes]
    stderr: str
    returncode: int | None
    responses: dict[int, dict[str, Any]] = field(default_factory=dict)


class StdioSession:
    """One server subprocess. Send lines, wait for responses, then close and collect."""

    def __init__(self, env: dict[str, str], cwd: Path) -> None:
        self._proc = subprocess.Popen(
            [sys.executable, "-m", "nanobanana_mcp_server.server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=cwd,
        )
        self._lines: queue.Queue[bytes] = queue.Queue()
        self._stdout_lines: list[bytes] = []
        self._responses: dict[int, dict[str, Any]] = {}
        self._stderr_chunks: list[bytes] = []
        self._pumps = [
            threading.Thread(target=self._pump_stdout, daemon=True),
            threading.Thread(target=self._pump_stderr, daemon=True),
        ]
        for pump in self._pumps:
            pump.start()

    def _pump_stdout(self) -> None:
        assert self._proc.stdout is not None
        for line in self._proc.stdout:
            self._lines.put(line)

    def _pump_stderr(self) -> None:
        assert self._proc.stderr is not None
        for chunk in self._proc.stderr:
            self._stderr_chunks.append(chunk)

    def send_raw(self, line: bytes) -> None:
        assert self._proc.stdin is not None
        self._proc.stdin.write(line.rstrip(b"\n") + b"\n")
        self._proc.stdin.flush()

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self.send_raw(json.dumps(msg).encode())

    def request(self, msg_id: int, method: str, params: dict[str, Any] | None = None) -> dict:
        """Send a request and return the JSON-RPC response carrying the same id."""
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": msg_id, "method": method}
        if params is not None:
            msg["params"] = params
        self.send_raw(json.dumps(msg).encode())
        while True:
            try:
                line = self._lines.get(timeout=RESPONSE_TIMEOUT_S)
            except queue.Empty:
                raise AssertionError(
                    f"no response to {method} (id={msg_id}) within {RESPONSE_TIMEOUT_S}s; "
                    f"stderr tail: {self.stderr()[-2000:]}"
                ) from None
            self._stdout_lines.append(line)
            try:
                parsed = json.loads(line)
            except ValueError:
                continue  # left for the purity check to report
            if isinstance(parsed, dict) and parsed.get("id") == msg_id:
                self._responses[msg_id] = parsed
                return parsed

    def stderr(self) -> str:
        return b"".join(self._stderr_chunks).decode("utf-8", "replace")

    def close(self, timeout: float = 15.0) -> Transcript:
        """Close stdin (the STDIO shutdown signal) and collect everything the server wrote."""
        if self._proc.stdin is not None and not self._proc.stdin.closed:
            self._proc.stdin.close()
        try:
            self._proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.wait()
        # The pumps end at EOF once the process has exited.
        for pump in self._pumps:
            pump.join(timeout=5)
        while not self._lines.empty():
            self._stdout_lines.append(self._lines.get_nowait())
        return Transcript(
            stdout_lines=list(self._stdout_lines),
            stderr=self.stderr(),
            returncode=self._proc.returncode,
            responses=dict(self._responses),
        )


def run_startup_only(env: dict[str, str], cwd: Path, timeout: float = 30.0) -> Transcript:
    """Run the server with stdin closed immediately (e.g. to observe a startup failure)."""
    proc = subprocess.run(
        [sys.executable, "-m", "nanobanana_mcp_server.server"],
        input=b"",
        capture_output=True,
        env=env,
        cwd=cwd,
        timeout=timeout,
        check=False,
    )
    return Transcript(
        stdout_lines=proc.stdout.splitlines(keepends=True),
        stderr=proc.stderr.decode("utf-8", "replace"),
        returncode=proc.returncode,
    )


def jsonrpc_violations(lines: list[bytes]) -> list[str]:
    """Return a description of every stdout line that is not a JSON-RPC 2.0 message.

    A valid line is one UTF-8 JSON object with ``"jsonrpc": "2.0"`` that is a
    response (``id`` plus exactly one of ``result``/``error``), a request
    (``id`` plus ``method``) or a notification (``method`` without ``id``).
    """
    problems = []
    for n, raw in enumerate(lines, 1):
        if not raw.endswith(b"\n"):
            problems.append(f"line {n}: not newline-terminated: {raw[:120]!r}")
        try:
            msg = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            problems.append(f"line {n}: not JSON: {raw[:120]!r}")
            continue
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            problems.append(f"line {n}: not a JSON-RPC 2.0 object: {raw[:120]!r}")
            continue
        is_response = "id" in msg and (("result" in msg) != ("error" in msg))
        is_request_or_notification = "method" in msg and "result" not in msg and "error" not in msg
        if not (is_response or is_request_or_notification):
            problems.append(f"line {n}: neither response, request nor notification: {raw[:120]!r}")
    return problems
