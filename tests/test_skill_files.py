"""The companion Skill (``skills/nanobanana-images``) matches the server it documents.

Nothing here is a hand-kept list of tool or parameter names. Every name the Skill
uses is checked against what the current server publishes:

* tools, parameters, enums and bounds: the ``tools/list`` result of a freshly built
  server (local profile, the superset: remote only drops ``output_path``);
* result fields: each tool's ``outputSchema``, plus the live ``list_models`` result
  (the one tool without an ``outputSchema``), called on fake Gemini models;
* error codes and their ``details`` keys: read from the package source with ``ast``
  (``ToolCallError(...)``, the ``code`` of each Gemini error class, ``details``);
* resource URIs: the server's resource templates and resources;
* environment variables: names that appear in the package source;
* names that exist only on the 0.4 surface (``NANOBANANA_COMPAT=0.4``, built the same
  way) must not appear at all.

How the Skill's Markdown is read (inline code spans and fenced code blocks only):

* ``tool(arg=value, ...)``: a call. The tool must exist and the literal arguments
  must validate against its ``inputSchema`` (JSON Schema), so unknown parameters,
  bad enum values and out-of-range numbers fail. ``true``/``false``/``null`` are JSON.
* ``param=value``: the parameter must exist on some tool and the value must be valid
  for it there.
* ``tool.param``: the parameter must exist on that tool. ``a.b`` / ``a[].b`` paths
  are result fields; ``details.x`` is an error ``details`` key.
* a bare ``snake_case`` name: a tool, parameter, enum value, result field, error code
  or error ``details`` key.
* ``UPPER_CASE`` names: environment variables read somewhere in the package.
* ``nanobanana://`` URIs: must match a registered resource or template.
"""

from __future__ import annotations

import ast
import asyncio
import functools
import json
from pathlib import Path
import re
import tomllib
from typing import TYPE_CHECKING, Any

from fastmcp import Client
import jsonschema
import pytest

from nanobanana_mcp_server.config.settings import ServerConfig
from nanobanana_mcp_server.core.server import NanoBananaMCP
from nanobanana_mcp_server.models import load_registry
from nanobanana_mcp_server.skill import SKILL_NAME, skill_dir
from nanobanana_mcp_server.store import ImageStore
from tests._fakes import fake_services

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "nanobanana_mcp_server"
SKILL = ROOT / "skills" / SKILL_NAME
SKILL_MD = SKILL / "SKILL.md"
MODERN = "2026-07-28"

FENCE = re.compile(r"^```[^\n]*\n(.*?)^```", re.DOTALL | re.MULTILINE)
INLINE = re.compile(r"`([^`\n]+)`")
SNAKE = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*")
ENV = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+")
CALL = re.compile(r"([a-z_][a-z0-9_]*)\(.*\)", re.DOTALL)
ASSIGN = re.compile(r"([a-z_][a-z0-9_]*)\s*=\s*(\S.*)")
PATH = re.compile(r"[a-z_][a-z0-9_]*(?:\[\d*\])?(?:\.[a-z_][a-z0-9_]*(?:\[\d*\])?)+")
JSON_NAMES = {"true": True, "false": False, "null": None}


# --- what the server publishes -------------------------------------------------------------


async def _surface(config: ServerConfig, tmp: Path) -> dict[str, Any]:
    app = NanoBananaMCP(config)
    store = ImageStore(tmp / "store")
    app.services = fake_services(tmp, store=store)
    try:
        async with Client(app.server, mode=MODERN) as client:
            tools = (await client.list_tools_mcp()).tools
            templates = [t.uriTemplate for t in await client.list_resource_templates()]
            resources = [str(r.uri) for r in await client.list_resources()]
            models = None
            if any(t.name == "list_models" for t in tools):
                models = (await client.call_tool("list_models", {})).structured_content
    finally:
        store.close()
    return {
        "tools": {t.name: t for t in tools},
        "templates": templates,
        "resources": resources,
        "list_models": models,
    }


_SURFACES: dict[str, dict[str, Any]] = {}


@pytest.fixture
def surfaces(tmp_path_factory: pytest.TempPathFactory) -> dict[str, dict[str, Any]]:
    """The local 0.6 surface and the 0.4 compat surface, built once per session.

    Function scoped so conftest's autouse environment isolation is in place first.
    """
    if not _SURFACES:
        base = tmp_path_factory.mktemp("skill-surfaces")
        for name, config in (("local", ServerConfig()), ("compat", ServerConfig(compat="0.4"))):
            _SURFACES[name] = asyncio.run(_surface(config, base / name))
    return _SURFACES


def _props(schema: dict[str, Any]) -> dict[str, Any]:
    return dict(schema.get("properties") or {})


def _walk(node: Any, defs: dict[str, Any], seen: set[int] | None = None) -> Iterator[dict[str, Any]]:
    """Every sub-schema (resolving local ``$ref``) of a JSON schema."""
    seen = set() if seen is None else seen
    if not isinstance(node, dict) or id(node) in seen:
        return
    seen.add(id(node))
    ref = node.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/$defs/"):
        yield from _walk(defs.get(ref.rsplit("/", 1)[-1], {}), defs, seen)
    yield node
    for key in ("properties", "$defs"):
        for child in (node.get(key) or {}).values():
            yield from _walk(child, defs, seen)
    for key in ("anyOf", "oneOf", "allOf", "prefixItems"):
        for child in node.get(key) or []:
            yield from _walk(child, defs, seen)
    for key in ("items", "additionalProperties"):
        yield from _walk(node.get(key), defs, seen)


def _schema_words(schema: dict[str, Any] | None) -> tuple[set[str], set[str]]:
    """(property names, string enum values) anywhere in ``schema``."""
    names: set[str] = set()
    values: set[str] = set()
    if not schema:
        return names, values
    defs = schema.get("$defs") or {}
    for sub in _walk(schema, defs):
        names.update(_props(sub))
        values.update(v for v in sub.get("enum") or [] if isinstance(v, str))
    return names, values


def _json_keys(value: Any) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {k for v in value.values() for k in _json_keys(v)}
    if isinstance(value, list):
        return {k for v in value for k in _json_keys(v)}
    return set()


@functools.cache
def _source_facts() -> dict[str, frozenset[str]]:
    """Error codes, error ``details`` keys and environment variable names in the package."""
    codes: set[str] = set()
    detail_keys: set[str] = set()
    env: set[str] = set()
    for path in PACKAGE.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        env.update(ENV.findall(text))
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Call):
                func = node.func
                name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                if name in ("ToolCallError", "_fail"):
                    if node.args and isinstance(node.args[0], ast.Constant):
                        codes.add(str(node.args[0].value))
                    for kw in node.keywords:
                        if kw.arg == "details" and isinstance(kw.value, ast.Dict):
                            detail_keys.update(
                                k.value for k in kw.value.keys if isinstance(k, ast.Constant)
                            )
                        elif kw.arg and kw.arg != "retryable":
                            detail_keys.add(kw.arg)
            elif isinstance(node, ast.ClassDef):
                for stmt in node.body:
                    if (isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Constant)
                            and any(getattr(t, "id", "") == "code" for t in stmt.targets)):
                        codes.add(str(stmt.value.value))
            elif isinstance(node, ast.FunctionDef) and node.name == "details":
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Dict):
                        detail_keys.update(k.value for k in sub.keys if isinstance(k, ast.Constant))
                    elif isinstance(sub, ast.Subscript) and isinstance(sub.slice, ast.Constant):
                        detail_keys.add(sub.slice.value)
    for path in PACKAGE.rglob("*.toml"):
        env.update(ENV.findall(path.read_text(encoding="utf-8")))
    return {"codes": frozenset(codes), "details": frozenset(detail_keys), "env": frozenset(env)}


class Vocabulary:
    """Everything a name in the Skill may refer to, built from one server surface."""

    def __init__(self, surface: dict[str, Any], *, with_source: bool = True) -> None:
        self.tools: dict[str, Any] = surface["tools"]
        self.inputs = {name: tool.inputSchema for name, tool in self.tools.items()}
        self.params: dict[str, list[dict[str, Any]]] = {}
        self.enum_values: set[str] = set()
        self.fields: set[str] = set(_json_keys(surface["list_models"]))
        for tool in self.tools.values():
            for param, schema in _props(tool.inputSchema).items():
                self.params.setdefault(param, []).append(schema)
            _, values = _schema_words(tool.inputSchema)
            self.enum_values |= values
            names, values = _schema_words(tool.outputSchema)
            self.fields |= names
            self.enum_values |= values
        facts = _source_facts() if with_source else {}
        self.codes = set(facts.get("codes", ()))
        self.details = set(facts.get("details", ()))
        self.env = set(facts.get("env", ()))
        self.uris = [_uri_pattern(t) for t in surface["templates"]] + [
            re.compile(re.escape(u)) for u in surface["resources"]
        ]

    def words(self) -> set[str]:
        return (set(self.tools) | set(self.params) | self.enum_values | self.fields
                | self.codes | self.details | set(JSON_NAMES))


def _uri_pattern(template: str) -> re.Pattern[str]:
    parts = re.split(r"(\{[^}]+\})", template)
    return re.compile("".join("[^/]+" if p.startswith("{") else re.escape(p) for p in parts))


# --- what the Skill says -------------------------------------------------------------------


def _skill_files() -> list[Path]:
    return sorted(SKILL.rglob("*.md"))


def _code(text: str) -> tuple[list[str], list[str]]:
    """(calls written on their own line in fenced blocks, inline code spans)."""
    block_calls = []
    for block in FENCE.findall(text):
        block_calls += [line.strip() for line in block.splitlines() if CALL.fullmatch(line.strip())]
    spans = INLINE.findall(FENCE.sub("", text))
    return block_calls, [s.strip() for s in spans]


def _literal(node: ast.AST) -> Any:
    if isinstance(node, ast.Name) and node.id in JSON_NAMES:
        return JSON_NAMES[node.id]
    if isinstance(node, ast.List):
        return [_literal(e) for e in node.elts]
    if isinstance(node, ast.Dict):
        return {_literal(k): _literal(v) for k, v in zip(node.keys, node.values, strict=True)}
    return ast.literal_eval(node)


def _parse_call(text: str) -> tuple[str, dict[str, Any]]:
    expr = ast.parse(text, mode="eval").body
    assert isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name), text
    assert not expr.args, f"use keyword arguments: {text}"
    return expr.func.id, {kw.arg: _literal(kw.value) for kw in expr.keywords if kw.arg}


def _problems(vocab: Vocabulary, text: str, legacy_only: set[str]) -> list[str]:
    problems: list[str] = []
    block_calls, spans = _code(text)
    words = vocab.words()

    def check_call(call: str) -> None:
        try:
            tool, args = _parse_call(call)
        except (SyntaxError, ValueError, AssertionError) as e:
            problems.append(f"cannot read call {call!r}: {e}")
            return
        if tool not in vocab.tools:
            problems.append(f"{call!r}: no tool {tool!r} (tools: {sorted(vocab.tools)})")
            return
        try:
            jsonschema.Draft202012Validator(vocab.inputs[tool]).validate(args)
        except jsonschema.ValidationError as e:
            problems.append(f"{call!r}: {e.message}")

    for call in block_calls:
        check_call(call)
    for span in spans:
        if span in legacy_only or span.split("(")[0] in legacy_only:
            problems.append(f"`{span}` exists only on the 0.4 surface")
        elif span.startswith("nanobanana://"):
            if not any(p.fullmatch(span) for p in vocab.uris):
                problems.append(f"`{span}` matches no resource or resource template")
        elif CALL.fullmatch(span):
            check_call(span)
        elif m := ASSIGN.fullmatch(span):
            name, raw = m.groups()
            if name not in vocab.params:
                problems.append(f"`{span}`: no parameter {name!r} on any tool")
                continue
            try:
                value = _literal(ast.parse(raw, mode="eval").body)
            except (SyntaxError, ValueError):
                problems.append(f"`{span}`: cannot read the value")
                continue
            if not any(jsonschema.Draft202012Validator(s).is_valid(value)
                       for s in vocab.params[name]):
                problems.append(f"`{span}`: {value!r} is not a valid {name}")
        elif PATH.fullmatch(span):
            parts = [re.sub(r"\[\d*\]$", "", p) for p in span.split(".")]
            head, rest = parts[0], parts[1:]
            if head in vocab.tools:
                if len(rest) != 1 or rest[0] not in _props(vocab.inputs[head]):
                    problems.append(f"`{span}`: {head} has no parameter {'.'.join(rest)!r}")
            elif head == "details":
                problems.extend(f"`{span}`: no error details key {p!r}"
                                for p in rest if p not in vocab.details)
            else:
                problems.extend(f"`{span}`: no result field {p!r}"
                                for p in parts if p not in vocab.fields)
        elif SNAKE.fullmatch(span):
            if span not in words:
                problems.append(f"`{span}`: not a tool, parameter, value, field or error code")
        elif ENV.fullmatch(span) and span not in vocab.env:
            problems.append(f"`{span}`: no such environment variable in the package")
    return problems


def _frontmatter(text: str) -> tuple[dict[str, str], str]:
    assert text.startswith("---\n"), "SKILL.md must start with YAML frontmatter"
    head, sep, body = text[4:].partition("\n---\n")
    assert sep, "frontmatter is not closed with ---"
    fields: dict[str, str] = {}
    for line in head.splitlines():
        if not line.strip():
            continue
        key, colon, value = line.partition(":")
        assert colon and key == key.strip() and key, f"not a 'key: value' line: {line!r}"
        assert key not in fields, f"duplicate key {key!r}"
        fields[key] = value.strip()
    return fields, body


# --- tests ---------------------------------------------------------------------------------


def test_frontmatter_is_valid() -> None:
    fields, body = _frontmatter(SKILL_MD.read_text(encoding="utf-8"))
    assert set(fields) <= {"name", "description", "license", "allowed-tools", "metadata"}
    assert fields["name"] == SKILL.name == SKILL_NAME
    assert re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", fields["name"])
    assert len(fields["name"]) <= 64
    description = fields["description"]
    assert 50 <= len(description) <= 1024
    assert "<" not in description and ">" not in description
    assert not description.startswith(("'", '"', "|", ">")), "keep the description on one line"
    assert body.strip()


def test_every_name_in_the_skill_exists_in_the_current_server(
    surfaces: dict[str, dict[str, Any]],
) -> None:
    vocab = Vocabulary(surfaces["local"])
    compat = Vocabulary(surfaces["compat"], with_source=False)
    legacy_only = (set(compat.tools) | set(compat.params)) - vocab.words()
    assert legacy_only, "the 0.4 surface should have names the 0.6 one does not"
    problems = {
        str(path.relative_to(ROOT)): found
        for path in _skill_files()
        if (found := _problems(vocab, path.read_text(encoding="utf-8"), legacy_only))
    }
    assert not problems, json.dumps(problems, indent=2)


def test_the_skill_documents_every_tool(surfaces: dict[str, dict[str, Any]]) -> None:
    _, spans = _code(SKILL_MD.read_text(encoding="utf-8"))
    mentioned = {s.split("(")[0] for s in spans}
    assert set(surfaces["local"]["tools"]) <= mentioned


def test_the_skill_calls_every_tool_with_valid_arguments(
    surfaces: dict[str, dict[str, Any]],
) -> None:
    called = set()
    for path in _skill_files():
        block_calls, spans = _code(path.read_text(encoding="utf-8"))
        called |= {_parse_call(c)[0] for c in block_calls + [s for s in spans if CALL.fullmatch(s)]}
    assert set(surfaces["local"]["tools"]) <= called


def test_the_checker_rejects_wrong_names(surfaces: dict[str, dict[str, Any]]) -> None:
    """Guard the guard: each kind of mistake is caught."""
    vocab = Vocabulary(surfaces["local"])
    legacy = {"upload_file", "file_id"}
    bad = {
        "`upload_file`": "0.4 surface",
        "`file_id`": "0.4 surface",
        "`no_such_tool`": "not a tool",
        '`make_image(prompt="x")`': "no tool",
        '`generate_image(prompt="x", size="4k")`': "Additional properties",
        '`generate_image(prompt="x", resolution="16k")`': "is not one of",
        '`generate_image(prompt="x", n=9)`': "maximum",
        '`edit_image(instruction="x")`': "required",
        '`delete_images(image_ids=["img_123"])`': "does not match",
        '`model_tier="ultra"`': "not a valid",
        '`quality="high"`': "no parameter",
        "`edit_image.prompt`": "no parameter",
        "`images[].full_path`": "no result field",
        "`details.no_such_key`": "no error details key",
        "`NANOBANANA_NO_SUCH_VAR`": "environment variable",
        "`nanobanana://files/abc`": "matches no resource",
        "```\nlist_images(limit=500)\n```": "maximum",
    }
    for text, expected in bad.items():
        found = _problems(vocab, text, legacy)
        assert any(expected in p for p in found), (text, found)
    good = ("`edit_image.image` `images[].image_id` `details.estimated_cost_usd` "
            "`confirmation_required` `nanobanana://images/img_X/thumbnail` "
            '`NANOBANANA_RETENTION_DAYS` `preview="none"` `dry_run=false`')
    assert _problems(vocab, good, legacy) == []


def test_price_table_matches_the_bundled_registry() -> None:
    text = SKILL_MD.read_text(encoding="utf-8")
    registry = load_registry()
    for tier in registry.tier_names():
        if tier == "auto":
            continue
        row = re.search(rf"^\| `{re.escape(tier)}` \|.*$", text, re.MULTILINE)
        assert row, f"no price row for {tier}"
        listed = [float(x) for x in re.findall(r"\$(\d+(?:\.\d+)?)", row.group(0))]
        prices = registry.get(tier).price_usd
        assert listed == [prices[r] for r in ("1k", "2k", "4k", "8k") if r in prices], tier


def test_links_resolve_and_every_reference_is_linked() -> None:
    text = SKILL_MD.read_text(encoding="utf-8")
    links = set(re.findall(r"\]\(([^)#]+)\)", text))
    for link in links:
        assert (SKILL / link).is_file(), f"broken link {link}"
    files = {p.relative_to(SKILL).as_posix() for p in SKILL.rglob("*") if p.is_file()}
    assert files - {"SKILL.md"} <= links, "files in the Skill that SKILL.md never links"


def test_the_skill_ships_in_the_wheel() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    force = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    assert force == {f"skills/{SKILL_NAME}": f"nanobanana_mcp_server/skills/{SKILL_NAME}"}
    assert skill_dir() == SKILL
