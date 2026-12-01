# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.5.0] - 2026-11-30

Tool names, parameters and results are unchanged from 0.4.8. 0.6.0 will change the tool surface; this release warns about the parts that go away.

### Added
- **MCP 2026-07-28 support**: The server now answers both the stateless 2026-07-28 protocol (`server/discover`, per-request `_meta`, no `initialize`) and the handshake protocol up to 2025-11-25, on the same STDIO process. Clients that use the new protocol also get cache hints on the list and discovery results (`tools/list`, `prompts/list`, `resources/list`, `resources/templates/list`, `server/discover`: `ttlMs: 300000`, `cacheScope: public`). `resources/read` carries no cache hint, because progress resources are live. Older clients see no change.
- **Deprecation notices**: When a call uses something 0.6.0 removes (`generate_image`'s `file_id`, `mode` other than `auto`, `system_instruction`; the `upload_file` and `maintenance` tools), the result carries `structured_content.deprecations` with the replacement, and a warning is logged to stderr. Behaviour is otherwise unchanged.
- **Protocol contract tests** (`tests/contract/`): a full `tools/list` snapshot, one tool call under each protocol era, protocol-version negotiation edges, and a STDIO subprocess check that every stdout line is a JSON-RPC message.

### Changed
- **FastMCP 4**: Depends on `fastmcp>=4.2,<5` (was `>=2.11.0,<3`). `ToolResult` is imported from `fastmcp.tools.base`.
- **Deterministic `tools/list`**: Tools are registered in name order (`generate_image`, `maintenance`, `show_output_stats`, `upload_file`).
- **Server version**: `serverInfo.version` now reports the package version instead of the FastMCP version.
- **Schema details from FastMCP 4**: Each tool's `inputSchema` now states `additionalProperties: false`. Unknown arguments were already rejected in 0.4.x; the schema now says so. FastMCP's own tool metadata moved from `_meta._fastmcp` to `_meta.fastmcp`. The non-standard `description` key inside `show_output_stats`'s annotations is no longer sent; the tool description itself is unchanged.

### Fixed
- **Coverage configuration**: `[tool.coverage.run] source` and ruff's `known-first-party` now name `nanobanana_mcp_server` instead of top-level packages that do not exist, so coverage is actually measured.
- **`fastmcp.json`**: Dependencies and environment variables now match `pyproject.toml` and the code.
- **Dev tooling**: `ruff` and `mypy` are in the default `dev` dependency group, so `uv sync` installs them.

## [0.4.8] - 2026-11-30

### Changed
- **Default save location for NB2 and Pro**: When `output_path` is omitted, NB2 and Pro images (generated or edited) are now saved directly in `IMAGE_OUTPUT_DIR` (default `~/nanobanana-images`), next to Flash images, with a `_thumb.jpeg` thumbnail beside each one. They are never deleted automatically. Until 0.4.7 these images went to `IMAGE_OUTPUT_DIR/temp_images/` and were deleted once they were an hour old, the next time the server started or the image store was read.
  - **If you used 0.4.7 or earlier**: NB2 and Pro images generated without `output_path` may already have been deleted from `temp_images/`. Anything still there is kept; 0.4.8 no longer deletes it. Flash images and images saved with `output_path` were never affected.
- **`output_path` is stricter**: It must end with an image extension (`.png`, `.jpg`, `.jpeg`, `.webp`, `.gif`) or name a directory, either an existing one or a path ending with `/`. Any other path is rejected with an error. Before, a path without an extension was written as-is, so image bytes could overwrite any writable file (for example `~/.bashrc`).

### Fixed
- **`output_path` system-directory check**: The check now runs on the real path, after expanding `~` and resolving symlinks and `..`, and compares whole path components without regard to case. It now works on macOS, where `/etc` resolves to `/private/etc` and the old check never matched; `/System`, `/private/etc` and `/private/var/log` are also blocked. A symlink pointing into a system directory, or an image-named symlink pointing at a non-image file, is rejected.
- **Multi-image `output_path` names**: With `n > 1`, the derived names for the second and later images (`out_2.png`, `out_3.png`, ...) get the same checks as `output_path`. A derived name that is already a symlink or a directory is rejected, so a planted `out_2.png` link can no longer redirect the write. A path that cannot be resolved (a symlink loop, or an embedded NUL byte) is reported as a validation error instead of an internal error.
- **Image format check**: Edit paths now reject unsupported input MIME types (for example `image/bmp`) before calling Gemini. The check existed but its result was ignored everywhere. A missing MIME type is rejected the same way instead of crashing.
- **`use_storage=False` on NB2 and Pro**: Without `output_path`, `use_storage=False` again returns images in memory without writing to `IMAGE_OUTPUT_DIR`. The tools always pass `use_storage=True`, so tool behaviour is unchanged.
- **Tool annotations**: `generate_image` is no longer marked read-only (it writes files and uploads to Gemini). `maintenance` is marked destructive (it deletes files and database rows). `upload_file` is marked non-destructive.
- **Version metadata**: `server.json` and `fastmcp.json` now carry the package version instead of `0.2.0` and `0.1.0`.

## [0.4.7] - 2026-11-20

### Added
- **Model ID environment overrides**: Support `NANOBANANA_NB2_MODEL`, `NANOBANANA_PRO_MODEL`, and `NANOBANANA_FLASH_MODEL` environment variables to override default model IDs without waiting for a release (#42).

### Fixed
- **NB2/Pro 404 on fresh installs**: Explicitly set `api_version="v1beta"` for Developer API (API-key) clients and cap `google-genai` at `>=1.57.0,<3` so fresh `uvx` installs do not fail under `google-genai` 3.x's `v1` default (#40, #41, #42).
- **Intel Mac installs**: Cap `cryptography<49` on macOS `x86_64` so `uvx` installs use prebuilt `universal2` wheels instead of compiling from source without OpenSSL headers (#38, #39).
- **Python 3.15 compatibility**: Replace removed `datetime.utcnow()` and update `pydantic`/`beartype` constraints for Python 3.15+.
- **Package metadata URLs**: Fix `[project.urls]` in `pyproject.toml` to point to `https://github.com/zhongweili/nanobanana-mcp-server` (#42).

### Contributors
- `@borrecw` (#40, #41)

## [0.4.6] - 2026-09-27

### Fixed
- **Fresh installs**: Cap `fastmcp` at `>=2.11.0,<3`. FastMCP 4 removes `fastmcp.tools.tool`, so an unbounded `>=2.11.0` resolved 4.x and crashed on startup.
- **Startup log**: Report the configured `NANOBANANA_MODEL` instead of always logging `gemini-2.5-flash-image`.
- **Input images**: `input_image_path_*` and path-based edits only read png, jpg, jpeg, webp, or gif. Symlinks are resolved and must point at a supported image too.

### Changed
- Document that a relative `output_path` resolves from the server working directory. `IMAGE_OUTPUT_DIR` is used only when `output_path` is omitted.

## [0.4.5] - 2026-05-18

### Fixed
- **Vertex AI hang**: Configure request timeouts (60s for Flash/NB2, 90s for Pro) so an unresponsive endpoint returns an error instead of waiting forever (#31, #32).

### Changed
- Document `GCP_REGION=global` as the Vertex default for current image models (#28, #30).

## [0.4.4] - 2026-03-27

### Fixed
- **NB2 thinking support**: Send `thinking_level` to Gemini as `thinking_config` for NB2 requests
- **NB2 aspect ratio validation**: Allow extreme aspect ratios (`4:1`, `1:4`, `8:1`, `1:8`) on the NB2 path
- **Runtime/test alignment**: Update tests to cover NB2 thinking and model-specific aspect ratio behavior

## [0.3.3] - 2026-01-26

### Added
- **aspect_ratio support for Pro model**: Pass aspect ratio parameter to Gemini API for Pro service (#10)
- **output_path support for Pro model**: Direct file saving with automatic thumbnail generation (#10)

### Fixed
- **Input validation**: Add aspect_ratio validation before API calls to prevent invalid requests
- **Error handling**: Graceful degradation when thumbnail creation fails (returns full image instead)
- **Code quality**: Fix datetime timezone awareness (DTZ005) and hashlib security parameter (S324)

### Contributors
- @paulrobello (#10)

## [0.3.2] - 2026-01-17

### Fixed
- **API compatibility**: Remove unsupported `output_mime_type` parameter from `ImageConfig` (#11)
- **Dependency version**: Bump `google-genai` requirement from `>=1.41.0` to `>=1.57.0` to ensure `image_size` parameter support (#12)
- **Test coverage**: Update test expectations after `output_mime_type` removal

### Changed
- `ImageConfig` is now only created when there are actual parameters to configure (aspect_ratio or resolution)

### Contributors
- @georgesung (#13)

## [0.3.1] - 2026-01-08

### Added
- **output_path parameter**: Control where generated images are saved (#8)
  - Exact file path mode: `/path/to/image.png`
  - Directory mode: `/path/to/dir/`
  - Default fallback: `IMAGE_OUTPUT_DIR` or `~/nanobanana-images`

### Fixed
- **Pro model routing**: Fix critical bug where Pro model requests were always routed to Flash service (#9)
- **API parameters**: Remove unsupported `thinking_level` parameter from gemini-3-pro-image-preview
- **Response modalities**: Change from `["Image"]` to `["TEXT", "IMAGE"]` for Pro model compatibility
- **Default region**: Change default GCP region to `global` for Pro model support

### Contributors
- @jgeewax
- @akshayvkt

## [0.3.0] - 2026-01-06

### Added
- **Nano Banana Pro Integration**: Support for Gemini 3 Pro Image model
  - 4K resolution support (up to 3840px)
  - Google Search grounding for factual accuracy
  - Configurable thinking levels (LOW/HIGH)
  - Media resolution control
- **Intelligent Model Selection**: Automatic routing between Flash and Pro models
  - `ModelSelector` service for smart model routing
  - Quality/speed keyword detection
  - Resolution-based selection
- **ADC Authentication**: Application Default Credentials support for Vertex AI (#6)

### Changed
- Multi-tier configuration system: `ModelSelectionConfig`, `ProImageConfig`
- `ProImageService` for dedicated Gemini 3 Pro Image operations

## [0.2.0] - 2026-01-03

### Added
- Initial production-ready release
- Gemini 2.5 Flash Image support
- FastMCP framework integration
- Image generation and editing tools
- Aspect ratio validation
- Comprehensive test coverage
- MIT License

[0.4.8]: https://github.com/zhongweili/nanobanana-mcp-server/compare/v0.4.7...v0.4.8
[0.4.7]: https://github.com/zhongweili/nanobanana-mcp-server/compare/v0.4.6...v0.4.7
[0.4.6]: https://github.com/zhongweili/nanobanana-mcp-server/compare/v0.4.5...v0.4.6
[0.4.5]: https://github.com/zhongweili/nanobanana-mcp-server/compare/v0.4.4...v0.4.5
[0.4.4]: https://github.com/zhongweili/nanobanana-mcp-server/compare/v0.4.3...v0.4.4
[0.3.3]: https://github.com/zhongweili/nanobanana-mcp-server/compare/v0.3.2...v0.3.3
[0.3.2]: https://github.com/zhongweili/nanobanana-mcp-server/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/zhongweili/nanobanana-mcp-server/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/zhongweili/nanobanana-mcp-server/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/zhongweili/nanobanana-mcp-server/releases/tag/v0.2.0
