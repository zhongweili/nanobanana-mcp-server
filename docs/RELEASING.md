# Releasing

How a version of `nanobanana-mcp-server` goes to PyPI. Publishing, tagging and
pushing are done by the maintainer by hand; nothing here runs in CI.

## 1. Version and notes

The version appears in four files, and `tests/contract/test_release_metadata.py`
fails if they disagree:

- `pyproject.toml` (`[project] version`)
- `nanobanana_mcp_server/__init__.py` (`__version__`)
- `server.json` (`version` and `packages[0].version`, the MCP Registry manifest)
- `fastmcp.json` (`server.version`)

Run `uv lock` after changing `pyproject.toml`. Add a dated section to
`CHANGELOG.md`; a release that breaks tool names, parameters or results also needs
a note at the top of `README.md` and a migration guide under `docs/`.

## 2. Checks

```bash
uv sync --extra test
uv run pytest                                   # whole suite, no Gemini calls
uv sync --extra test --extra tasks && uv run pytest && uv sync --extra test
NANOBANANA_COMPAT=0.4 uv run pytest tests/compat/
NANOBANANA_PROFILE=remote uv run pytest tests/contract/test_remote_schema.py
uv run pytest --cov=nanobanana_mcp_server --cov-fail-under=80
uv run ruff check nanobanana_mcp_server tests
```

A change to any tool's schema or description shows up as a diff of
`tests/contract/snapshots/tools_list.json`. Regenerate it only on purpose:
`UPDATE_SNAPSHOTS=1 uv run pytest tests/contract`.

## 3. Build and smoke test

```bash
rm -rf dist && uv build
uvx --no-cache --from dist/*.whl nanobanana-mcp-server --help
uvx --no-cache --from dist/*.whl nanobanana-mcp-server --version
uvx --no-cache --from dist/*.whl nanobanana-mcp-server --skill-path   # the Skill is in the wheel
uv run --with twine twine check dist/*
```

`--no-cache` matters: `uvx` caches a local wheel by its file name, so after a rebuild
with the same version, even `--refresh` or `--reinstall` keeps running the earlier build.

Optionally run the wheel in a real client before uploading: point the client's
command at `uvx --from /absolute/path/to/dist/<wheel>.whl nanobanana-mcp-server`.

## 4. Upload

Credentials come from `~/.pypirc` (API tokens for `pypi` and, optionally,
`testpypi`) or from `TWINE_USERNAME=__token__` and `TWINE_PASSWORD`. Never commit
them.

```bash
uv run python scripts/upload.py          # interactive: TestPyPI or PyPI, runs twine check
# or directly:
uv run --with twine twine upload --repository testpypi dist/*
uv run --with twine twine upload dist/*
```

Check the TestPyPI upload with
`uvx --index-url https://test.pypi.org/simple/ --extra-index-url https://pypi.org/simple/ nanobanana-mcp-server@<version> --help`.

## 5. After the upload

- `uvx nanobanana-mcp-server@<version> --version` from a clean cache.
- Tag the release commit `v<version>` and push the tag.
- If the MCP Registry entry should change, publish `server.json` with the
  registry's publisher tool.
- Create the GitHub release from the CHANGELOG section.
