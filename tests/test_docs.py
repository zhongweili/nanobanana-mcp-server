"""README, migration guide and ``fastmcp.json`` stay in step with the code.

The environment variables the server reads are taken from the package source with
``ast``: every ``NANOBANANA_*`` string constant, plus upper-case names passed to a
call such as ``os.getenv("GEMINI_API_KEY")`` (``getattr(os, "O_…")`` excluded).
"""

from __future__ import annotations

import ast
import functools
import json
from pathlib import Path
import re

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "nanobanana_mcp_server"
README = ROOT / "README.md"
MIGRATION = ROOT / "docs" / "MIGRATION-0.6.md"
ENV = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+")
OURS = re.compile(r"\bNANOBANANA_[A-Z0-9_]*[A-Z0-9]\b")


@functools.cache
def read_env_names() -> frozenset[str]:
    names: set[str] = set()
    for path in PACKAGE.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if OURS.fullmatch(node.value):
                    names.add(node.value)
            elif isinstance(node, ast.Call) and getattr(node.func, "id", "") != "getattr":
                names.update(
                    a.value for a in node.args
                    if isinstance(a, ast.Constant) and isinstance(a.value, str)
                    and ENV.fullmatch(a.value)
                )
    return frozenset(names)


def test_the_env_scan_finds_the_known_anchors() -> None:
    names = read_env_names()
    assert {"GEMINI_API_KEY", "NANOBANANA_TASKS", "NANOBANANA_MODELS_FILE",
            "NANOBANANA_RETENTION_DAYS"} <= names
    assert not any(n.startswith("O_") for n in names)


def test_readme_documents_every_environment_variable() -> None:
    text = README.read_text(encoding="utf-8")
    missing = sorted(n for n in read_env_names() if f"`{n}`" not in text)
    assert not missing, f"README does not mention: {missing}"


def test_fastmcp_json_lists_every_environment_variable() -> None:
    env = json.loads((ROOT / "fastmcp.json").read_text(encoding="utf-8"))["server"]["environment"]
    assert set(env) <= read_env_names(), "fastmcp.json lists variables the server never reads"
    described = set(env) | {n for v in env.values() for n in ENV.findall(v.get("description", ""))}
    missing = sorted(read_env_names() - described)  # aliases may be named in a description
    assert not missing, f"fastmcp.json does not mention: {missing}"


@pytest.mark.parametrize("doc", ["README.md", "docs/MIGRATION-0.6.md", "CHANGELOG.md",
                                 "docs/RELEASING.md", "CLAUDE.md"])
def test_documented_nanobanana_variables_exist(doc: str) -> None:
    text = (ROOT / doc).read_text(encoding="utf-8")
    # NANOBANANA_*_MODEL is shorthand for the three per-tier overrides.
    unknown = sorted(set(OURS.findall(text)) - read_env_names() - {"NANOBANANA_"})
    assert not unknown, f"{doc} mentions variables the server never reads: {unknown}"


@pytest.mark.parametrize("doc", ["README.md", "docs/MIGRATION-0.6.md", "CHANGELOG.md",
                                 "docs/RELEASING.md"])
def test_local_links_resolve(doc: str) -> None:
    path = ROOT / doc
    for target in re.findall(r"\]\(([^)\s]+)\)", path.read_text(encoding="utf-8")):
        if "://" in target or target.startswith("#"):
            continue
        assert (path.parent / target.split("#")[0]).exists(), f"{doc}: broken link {target}"


def test_readme_points_old_users_at_the_migration_guide() -> None:
    head = README.read_text(encoding="utf-8")[:2000]
    assert "docs/MIGRATION-0.6.md" in head
    assert "NANOBANANA_COMPAT=0.4" in head
