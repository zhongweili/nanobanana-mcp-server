"""STDIO red line with ``NANOBANANA_COMPAT=0.4``: deprecation warnings go to stderr only.

Moved here from tests/contract/test_stdio_stdout.py in 0.6 T7, together with the
0.4 tools that emit the warnings. Only offline calls: ``show_output_stats`` and
``upload_file`` on a rejected path, so nothing reaches Gemini.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.contract.stdio_harness import (
    StdioSession,
    jsonrpc_violations,
    modern_meta,
    server_env,
)

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = [pytest.mark.integration, pytest.mark.slow]


def test_compat_session_keeps_stdout_pure_and_warns_on_stderr(tmp_path: Path) -> None:
    session = StdioSession(server_env(tmp_path, NANOBANANA_COMPAT="0.4"), cwd=tmp_path)
    try:
        session.request(1, "tools/list", {"_meta": modern_meta()})
        session.request(
            2, "tools/call", {"name": "show_output_stats", "arguments": {}, "_meta": modern_meta()}
        )
        session.request(
            3,
            "tools/call",
            {"name": "upload_file", "arguments": {"path": "../not-allowed.png"},
             "_meta": modern_meta()},
        )
    finally:
        transcript = session.close()

    tail = transcript.stderr[-2000:]
    assert jsonrpc_violations(transcript.stdout_lines) == [], tail
    assert transcript.returncode == 0 and not transcript.killed_on_close, tail
    assert len(transcript.stdout_lines) == 3

    tools = [t["name"] for t in transcript.responses[1]["result"]["tools"]]
    assert tools == ["generate_image", "show_output_stats", "upload_file"]
    stats = transcript.responses[2]["result"]
    assert stats["isError"] is False and stats["structuredContent"]["total_images"] == 0
    upload = transcript.responses[3]["result"]
    assert upload["isError"] is True
    assert [d["feature"] for d in upload["structuredContent"]["deprecations"]] == ["upload_file"]

    stderr = transcript.stderr
    assert "NANOBANANA_COMPAT=0.4: serving the 0.4 tool surface" in stderr
    assert "Deprecated feature used: 'upload_file'" in stderr
    assert "Deprecated feature used: 'show_output_stats'" in stderr
    stdout = b"".join(transcript.stdout_lines).decode()
    assert "Deprecated feature used" not in stdout
