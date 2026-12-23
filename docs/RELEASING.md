# Releasing

How a version of `nanobanana-mcp-server` goes to PyPI. Merging to `master` only runs
the tests (`.github/workflows/ci.yml`). Pushing a `v<version>` tag publishes that version
(`.github/workflows/release.yml`), once the checks pass and the maintainer approves the
run on GitHub.

## One-time setup

Do these in this order, before the first tag. If the `pypi` environment does not exist
yet, GitHub creates it without any approval rule.

1. GitHub, Settings > Environments: create `pypi`, add the maintainer under *Required
   reviewers*, leave *Prevent self-review* off, and allow only `v*` tags to deploy to it.
2. PyPI, the project's Publishing page: add a GitHub trusted publisher with owner
   `zhongweili`, repository `nanobanana-mcp-server`, workflow `release.yml` and
   environment `pypi`. No API token is stored anywhere.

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

CI runs the tests below on every pull request and again on the tag; `ruff` is not in CI
yet, because files nobody has touched still have old findings.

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

The release workflow repeats this on the tagged commit. Running it first, with a real
client, catches problems while the version number can still be reused: PyPI never accepts
the same version twice.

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

## 4. Tag and approve

With the version bump merged to `master`:

```bash
git checkout master && git pull
git tag -a v<version> -m "v<version>"
git push origin v<version>
```

The workflow stops if the tag does not match `pyproject.toml` or the commit is not on
`master`. When the checks and the build are green, approve the waiting `pypi` deployment
on the run's page; the upload follows.

Uploading by hand still works if GitHub Actions is down: `uv run python scripts/upload.py`,
with an API token in `~/.pypirc` or in `TWINE_USERNAME=__token__` and `TWINE_PASSWORD`.
Never commit them.

## 5. After the upload

- `uvx nanobanana-mcp-server@<version> --version` from a clean cache.
- If the MCP Registry entry should change, publish `server.json` with the
  registry's publisher tool.
- Create the GitHub release from the CHANGELOG section.
