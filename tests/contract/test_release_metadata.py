"""Every place that states the release version or the FastMCP range agrees."""

import json
from pathlib import Path
import tomllib

import pytest

from nanobanana_mcp_server import __version__

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]


def _pyproject() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def test_package_version_matches_pyproject() -> None:
    assert _pyproject()["project"]["version"] == __version__


def test_server_json_versions_match() -> None:
    manifest = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
    assert manifest["version"] == __version__
    assert [p["version"] for p in manifest["packages"]] == [__version__]


def test_the_sdk_and_its_http_client_are_declared() -> None:
    """``gemini_client`` imports both; a transitive install is not a declaration."""
    manifest = json.loads((ROOT / "fastmcp.json").read_text(encoding="utf-8"))["server"]
    for deps in (_pyproject()["project"]["dependencies"], manifest["dependencies"]):
        assert {"google-genai>=3.8.0,<4", "httpx2>=2,<3"} <= set(deps)


def test_fastmcp_json_matches_pyproject() -> None:
    manifest = json.loads((ROOT / "fastmcp.json").read_text(encoding="utf-8"))["server"]
    assert manifest["version"] == __version__
    deps = _pyproject()["project"]["dependencies"]
    fastmcp_dep = next(d for d in deps if d.startswith("fastmcp"))
    assert fastmcp_dep == "fastmcp>=4.2,<5"
    assert fastmcp_dep in manifest["dependencies"]


def test_coverage_measures_the_real_package() -> None:
    assert _pyproject()["tool"]["coverage"]["run"]["source"] == ["nanobanana_mcp_server"]
