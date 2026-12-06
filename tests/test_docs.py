"""README, migration guide and ``fastmcp.json`` stay in step with the code.

The environment variables the server reads are taken from the package source with
``ast``: every ``NANOBANANA_*`` string constant, plus upper-case names read through
``os.getenv("X")``, ``environ.get("X", default)``, ``os.environ["X"]``, ``"X" in
os.environ`` or a keyword such as ``read(name="X")`` (``getattr(os, "O_…")`` excluded).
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


def _is_env_mapping(node: ast.expr) -> bool:
    """``os.environ``, ``environ``, ``env`` and ``self.env``: where a variable is looked up."""
    name = node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")
    return name in {"environ", "env"}


def env_names_in(source: str) -> set[str]:
    """Variable names one module reads: ``NANOBANANA_*`` constants, plus upper-case names
    passed (positionally or by keyword) to a call such as ``os.getenv("X")``,
    ``environ.get("X")`` or ``read(name="X")``, used as ``os.environ["X"]`` or tested
    with ``"X" in os.environ``. ``getattr(os, "O_…")`` is excluded."""

    def is_name(value: object) -> bool:
        return isinstance(value, str) and ENV.fullmatch(value) is not None

    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if OURS.fullmatch(node.value):
                names.add(node.value)
        elif isinstance(node, ast.Call) and getattr(node.func, "id", "") != "getattr":
            values = [*node.args, *(k.value for k in node.keywords)]
            names.update(
                v.value for v in values
                if isinstance(v, ast.Constant) and isinstance(v.value, str) and is_name(v.value)
            )
        elif isinstance(node, ast.Subscript) and _is_env_mapping(node.value):
            key = node.slice
            if isinstance(key, ast.Constant) and is_name(key.value):
                names.add(key.value)
        elif (
            isinstance(node, ast.Compare)
            and isinstance(node.left, ast.Constant)
            and is_name(node.left.value)
            and any(
                isinstance(op, ast.In | ast.NotIn) and _is_env_mapping(c)
                for op, c in zip(node.ops, node.comparators, strict=True)
            )
        ):
            names.add(node.left.value)
    return names


@functools.cache
def read_env_names() -> frozenset[str]:
    names: set[str] = set()
    for path in PACKAGE.rglob("*.py"):
        names |= env_names_in(path.read_text(encoding="utf-8"))
    return frozenset(names)


def test_the_env_scan_finds_the_known_anchors() -> None:
    names = read_env_names()
    assert {"GEMINI_API_KEY", "NANOBANANA_TASKS", "NANOBANANA_MODELS_FILE",
            "NANOBANANA_RETENTION_DAYS"} <= names
    assert not any(n.startswith("O_") for n in names)


@pytest.mark.parametrize(("source", "expected"), [
    ('os.getenv("GEMINI_API_KEY")', {"GEMINI_API_KEY"}),
    ('os.environ.get("FASTMCP_TRANSPORT", "stdio")', {"FASTMCP_TRANSPORT"}),
    ('os.environ["FASTMCP_PORT"]', {"FASTMCP_PORT"}),
    ('env["FASTMCP_HOST"]', {"FASTMCP_HOST"}),
    ('self.environ["SOME_FLAG"]', {"SOME_FLAG"}),
    ('read(name="IMAGE_OUTPUT_DIR")', {"IMAGE_OUTPUT_DIR"}),
    ('environ.get(key="LOG_LEVEL", default="INFO")', {"LOG_LEVEL"}),
    ('"LOG_FORMAT" in os.environ', {"LOG_FORMAT"}),
    ('"LOG_FORMAT" not in env', {"LOG_FORMAT"}),
    ('x = "NANOBANANA_THING"', {"NANOBANANA_THING"}),
    # not variables: a mapping that is not the environment, lower-case keys, getattr(os, ...)
    ('settings["SOME_FLAG"]', set()),
    ('os.environ["lower_case"]', set()),
    ('getattr(os, "O_BINARY")', set()),
    ('f(name="A")', set()),
])
def test_the_env_scan_understands_every_way_of_reading_a_variable(
    source: str, expected: set[str]
) -> None:
    assert env_names_in(source) == expected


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


@pytest.mark.parametrize("doc", ["README.md", "docs/MIGRATION-0.6.md"])
def test_allowed_dirs_separator_is_documented_per_platform(doc: str) -> None:
    # ``parse_allowed_dirs`` splits on ``os.pathsep``: ``:`` on POSIX, ``;`` on Windows
    # (where drive letters contain ``:``).
    text = " ".join((ROOT / doc).read_text(encoding="utf-8").split())
    windows_note = re.compile(r"NANOBANANA_ALLOWED_DIRS`.{0,200}?`;`.{0,20}?Windows")
    assert windows_note.search(text), f"{doc} must say ALLOWED_DIRS uses `;` on Windows"
