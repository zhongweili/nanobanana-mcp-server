# CLAUDE.md

Guidance for Claude Code (claude.ai/code) when working in this repository.

## Project

**Nano Banana MCP Server** (`nanobanana-mcp-server` on PyPI): a FastMCP 4 server that
lets agents generate and edit images with Google's Gemini image models. Version 0.7
serves seven tools: `generate_image`, `edit_image`, `upscale_image`, `layer_image`,
`list_images`, `delete_images`, `list_models`; images are referenced by `image_id` handles stored in SQLite. User
documentation is `README.md`; upgrade notes are `docs/MIGRATION-0.6.md`; how an
agent should use the tools is the companion Skill in `skills/nanobanana-images/`.

## Hard constraints

- **STDIO stdout is JSON-RPC only.** Never `print` or write to `sys.stdout` on a
  path that runs while serving; log through `logging` (stderr).
  `tests/contract/test_stdio_stdout.py` checks this in a subprocess.
- **Secrets**: never log or return `GEMINI_API_KEY` or other credentials; keep
  `mask_error_details` working.
- **Tests never call Gemini.** They use the fakes in `tests/_fakes.py`, `tmp_path`
  and FastMCP's in-memory `Client`; never the real `~/nanobanana-images`.
- **The tool surface is locked by a snapshot**
  (`tests/contract/snapshots/tools_list.json`). Changing a tool's name, parameters,
  description or annotations is an interface change: update the snapshot on purpose
  (`UPDATE_SNAPSHOTS=1`), the README, the Skill, and `tests/test_skill_files.py`
  will check the Skill against the new schema.
- **Legacy lint debt**: `ruff` and `mypy` report pre-existing issues in files nobody
  has touched (`core/progress_tracker.py` and others). Keep the files you change clean.

## Commands

```bash
uv sync --extra test                    # add --extra tasks for MCP Tasks
uv run pytest                           # whole suite (-o addopts="" for less noise)
uv run pytest tests/contract/           # tools/list snapshot, both protocol eras, stdout purity
NANOBANANA_COMPAT=0.4 uv run pytest tests/compat/
NANOBANANA_PROFILE=remote uv run pytest tests/contract/test_remote_schema.py
uv run pytest --cov=nanobanana_mcp_server --cov-fail-under=80
uv run ruff check nanobanana_mcp_server tests
uv run mypy nanobanana_mcp_server/core nanobanana_mcp_server/tools
uv run python -m nanobanana_mcp_server.server     # STDIO; needs GEMINI_API_KEY
uv run nanobanana-mcp-server --help
```

## Layout

| Path | Role |
|---|---|
| `server.py` | Entry point: CLI (`--help`, `--version`, `--skill-path`), `create_app()` for the FastMCP CLI, `main()` |
| `core/server.py` | `NanoBananaMCP`: registers tools in name order (or the 0.4 surface under `NANOBANANA_COMPAT=0.4`), resources, cache hints, rate-limit middleware, optional Tasks; lifespan injects `AppServices` |
| `config/settings.py` | `ServerConfig.from_env()`: auth, profile (`local`/`remote`), preview default, allowed dirs, compat, tasks |
| `services/__init__.py` | `AppServices` and `build_services()`: store, engine, budget, model registry, built once per process |
| `engine.py` | `ImageEngine`: async generate/edit, concurrency, candidate-model fallback, persistence, progress hooks |
| `services/gemini_client.py` | Async Gemini wrapper: retries on 429/5xx, safety and finish-reason handling |
| `models.py`, `models.toml` | Model registry: tiers, candidate IDs, capabilities, prices; env and file overrides; `model_status` |
| `store.py` | `ImageStore` = `StateStore` (SQLite, WAL) + `BlobStore` (files); handles, retention, 0.4 import, safe deletion |
| `sources.py` | Image sources: handles, local paths (allowed dirs, no `..`), optional HTTPS with SSRF guards; `output_path` rules |
| `sizes.py` | `custom_size` parsing, Google's limits, which price applies |
| `nb3_inputs.py` | Nano Banana 3 input rules: mask and base image, upscale limits |
| `layers.py` | `layer_image`: prompts, what each returned file is (SVG, preview, layer), alpha box |
| `budget.py`, `charge.py`, `confirm.py` | Spend guard: estimates, ledger, hard limits, rate limit; which failed requests stay booked; confirmation across protocol eras (MRTR, elicit, `confirmation_required`) |
| `tasks.py`, `progress.py` | MCP Tasks for slow calls (`[tasks]` extra, `NANOBANANA_TASKS`); per-image progress |
| `tools/` | One module per tool; `image_common.py` builds results and errors; `compat.py` is the 0.4 surface |
| `resources/` | `nanobanana://images/{image_id}` (+ `/thumbnail`, `/meta`) and `nanobanana://models` |
| `skill.py` | Locates the bundled Skill (the wheel force-includes `skills/nanobanana-images/`) |

Errors the caller can act on are `ToolCallError(code, message, details=...)`, returned
as `isError: true` results; codes are listed in the README. Protocol errors (unknown
tool, schema violations, unknown resource `-32602`) stay JSON-RPC errors.

## Protocol notes

- One process serves MCP 2026-07-28 (stateless, `server/discover`, per-request
  `_meta`) and the handshake protocol up to 2025-11-25. Code that depends on the era
  (confirmation, Tasks, cache hints) branches on `confirm.is_modern(ctx)`.
- No state between calls lives in process memory; use the store.
- HTTP (`FASTMCP_TRANSPORT=http`) defaults to the `remote` profile, which has no
  authentication yet (planned for 1.0).
