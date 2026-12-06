"""The command line: ``--help``, ``--version`` and ``--skill-path`` work without any config."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest

from nanobanana_mcp_server import __version__, server
from nanobanana_mcp_server.core.exceptions import ConfigurationError

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]


def _no_auth_env(tmp_path: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("GEMINI_", "GOOGLE_", "GCP_", "NANOBANANA_"))}
    env["HOME"] = str(tmp_path)  # no .env, no ~/nanobanana-images
    return env


def test_help_needs_no_api_key_and_starts_nothing(tmp_path: Path) -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "nanobanana_mcp_server.server", "--help"],
        cwd=tmp_path, env=_no_auth_env(tmp_path), capture_output=True, text=True,
        timeout=60, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.startswith("usage: nanobanana-mcp-server")
    for name in ("GEMINI_API_KEY", "NANOBANANA_RETENTION_DAYS", "NANOBANANA_TASKS",
                 "NANOBANANA_COMPAT", "--skill-path"):
        assert name in proc.stdout
    assert "Starting" not in proc.stderr
    assert not (tmp_path / "nanobanana-images").exists()


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        server.main(["--version"])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.strip() == f"nanobanana-mcp-server {__version__}"


def test_skill_path_prints_the_bundled_skill(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        server.main(["--skill-path"])
    assert exit_info.value.code == 0
    printed = Path(capsys.readouterr().out.strip())
    assert printed == ROOT / "skills" / "nanobanana-images"
    assert (printed / "SKILL.md").is_file()


def test_skill_path_without_the_skill_fails_on_stderr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("nanobanana_mcp_server.skill.skill_dir", lambda: None)
    with pytest.raises(SystemExit) as exit_info:
        server.main(["--skill-path"])
    assert exit_info.value.code == 1
    out = capsys.readouterr()
    assert out.out == ""
    assert "not bundled" in out.err


def test_unknown_arguments_are_ignored_with_a_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Existing client configs that pass stray arguments keep starting the server."""
    monkeypatch.setattr(server, "setup_logging", lambda **_: None)

    def stop() -> None:
        raise ConfigurationError("stop here")

    monkeypatch.setattr(server, "create_wrapper_app", stop)
    with pytest.raises(SystemExit) as exit_info:
        server.main(["--stdio", "extra"])
    assert exit_info.value.code == 1  # reached the server start, not an argparse error (2)
    assert "Ignoring unknown command-line arguments: --stdio extra" in caplog.text
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(("unknown", "shown"), [
    (["--stdio", "extra"], "--stdio extra"),
    (["--api-key=sk-live-123"], "--api-key=***"),
    (["GEMINI_API_KEY=sk-live-123"], "GEMINI_API_KEY=***"),
    (["--api-key", "sk-live-123", "--stdio"], "--api-key *** --stdio"),
    (["--auth-token", "t0ken", "--port=8080"], "--auth-token *** --port=***"),
    (["--password", "--stdio"], "--password --stdio"),  # no value to hide
    (["--Secret=a=b"], "--Secret=***"),
    (["--mode=x", "plain"], "--mode=*** plain"),
])
def test_unknown_argument_warning_hides_values(unknown: list[str], shown: str) -> None:
    assert server._redact_unknown(unknown) == shown


def test_unknown_argument_warning_never_logs_a_key_given_on_the_command_line(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(server, "setup_logging", lambda **_: None)

    def stop() -> None:
        raise ConfigurationError("stop here")

    monkeypatch.setattr(server, "create_wrapper_app", stop)
    with pytest.raises(SystemExit):
        server.main(["--api-key=sk-live-123", "GEMINI_API_KEY=sk-live-456", "--token", "sk-789"])
    assert "Ignoring unknown command-line arguments: --api-key=*** GEMINI_API_KEY=*** --token ***" in caplog.text
    assert "sk-" not in caplog.text
    captured = capsys.readouterr()
    assert captured.out == "" and "sk-" not in captured.err
