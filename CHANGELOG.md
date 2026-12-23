# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.7.1] - 2026-12-22

### Fixed
- **Windows drive paths (`C:\...`, `C:/...`) work as image sources again.** They were classified as relative and refused with `source_not_allowed`; only `~` paths and `image_id` handles worked.

## [0.7.0] - 2026-12-12

**The full Nano Banana 3 feature set**: transparent backgrounds, exact pixel sizes, 14 input images, masked edits, upscaling to 8K, layered SVG and PNG layers, and Google Image Search. The existing tools keep their names and defaults, and the default tier stays `nb2`. Two changes can surprise you: failed calls that Google may have charged for now count against the limits, and `google-genai` 3.x is required.

### Added
- **Nano Banana 3 image options** (tier `nb3`; built from Google's documentation, with each kind of request tried on the live API outside this server). Defaults send nothing new, and a tier without a capability answers `unsupported_combination`.
  - `background` (`auto`, `transparent`, `opaque`) on `generate_image` and `edit_image`.
  - `custom_size` (`"1920x1080"`) on both tools, instead of `resolution` and `aspect_ratio`; checked locally and estimated at the 1K or 2K price by area.
  - Up to 14 reference images on `nb3` (13 next to the image being edited). The other tiers keep 3 (2); more than that is now `unsupported_combination` instead of a schema error.
  - `mask` on `edit_image`: a black and white PNG that limits the edit to its white area. The mask and the image are checked before the call. The result has the size of the image and is encoded anew, so the black area keeps its content but not its exact pixel values.
- **New tool `upscale_image`**: enlarges one image to 2K, 4K or 8K with Nano Banana 3, without a prompt. The input limits are checked before the call; the result reports its real size, which can be below the requested one. The cost is estimated for the requested resolution and settled by the token counts Gemini returns. It has the same spend guard, rate limit, storage and `output_path` as the other image tools, and runs as an MCP Task for clients that support it. The 0.4 surface does not have it.
- **New tool `layer_image`** (Nano Banana 3): `format="svg"` makes one layered SVG with editable text from a prompt or an image, with a PNG preview; `format="png"` splits an image into a background and transparent PNG layers, listed back to front with the visible rectangle of each (`alpha_box`). SVGs are stored, listed, read as a resource and deleted like images, are never put in a tool result, and are refused as a source. Opening such an SVG loads fonts from Google Fonts. The number of layers is the model's choice: the cost is estimated for 8 images and settled by the token counts. The 0.4 surface does not have the tool.
- **`enable_image_search`** on `generate_image` (`nb2`, `nb3`): Google Image Search as visual context. The result's `search` list holds the sources and search suggestions that Google requires you to show; they are not stored. The request `enable_grounding` sends is unchanged.
- **Model registry**: `max_reference_images` per tier and the `supports` keys `background`, `custom_size`, `image_search` and `mask`, shown by `list_models`; `token_price_usd` (optional), used to estimate input images and to settle `upscale_image` and `layer_image`. Existing `NANOBANANA_MODELS_FILE` files load as before.

### Fixed
- **`nb3` requests never carry `temperature`, `top_p` or `top_k`**, which the model rejects. No tool sent them; the client now drops them with a warning.
- **The size limits of sources now also hold for `image_id` handles.** A stored image over the limit was sent to Gemini when passed by handle but refused as a file; both now answer `input_too_large`. Images the server generated or edited may hold 50 MB, so that large 4K PNGs keep working, and `upscale_image` takes 50 MB from any source; files, `https://` addresses and the handles of imported images stay at 20 MB for the other tools; the pixel limit stays 50 megapixels (67.1 for `upscale_image`).
- **`preview="full"` never inlines an image above 50 megapixels**, and thumbnails of large JPEGs are made without decoding them at full size.
- **Titles of image search sources** no longer contain HTML tags such as `<b>`.
- **`httpx2` is now a declared dependency.** The server imports it directly but relied on `google-genai` to install it. `fastmcp.json` now lists the same `google-genai` range as the package.
- **JPEG results are no longer saved as `.png`.** Generated and edited files named by the server (the default folder, or an `output_path` directory) now take their extension from the image bytes, and the reported MIME type matches. A file name you give in `output_path` is still used as written, without conversion; if its extension does not match the image, the result's `warnings` now says so. Existing files and records are not renamed.
- **BMP, TIFF and MPO results are no longer saved as `.bin`.** Gemini is not expected to return them; if it does, the server names the file `.bmp`, `.tiff` or (for MPO, a JPEG with extra frames) `.jpg`.
- **The Nano Banana 3 config default for `request_timeout`** is 300 s, the value the model registry already applied.
- **Results for clients on protocol 2024-11-05 or 2025-03-26** no longer contain `resource_link` blocks, which those protocol versions do not define and which made strict clients reject the whole result after the image had been generated and charged. `generate_image`, `edit_image` and `list_images` put each image's `nanobanana://images/{image_id}` URI in the text summary instead. Results for 2025-06-18 and later, `structuredContent` and the tool schemas are unchanged.

### Changed
- **Timed-out and cancelled calls stay booked.** A request that went out to Gemini and then timed out, was cancelled, lost its connection or got a 5xx answer now keeps its estimate in the spend ledger, because Google may charge for it; until now every failed call was refunded, so a series of timeouts never reached the daily limit. Requests that never went out, 4xx refusals and answers without a usable image are still refunded. It applies to every image tool, per image. The error's `details.booked_usd` gives the amount, and a partly failed call says so in `warnings`.
- **A connection lost after a request went out is an `upstream_error`** (`retryable: true`) with `details.booked_usd`, instead of a bare error without a code.
- **Search queries are part of the spend guard.** `enable_grounding` and `enable_image_search` add 3 queries ($0.042) per image and per kind of search to the estimate, and the ledger books $0.014 for each query the responses report. Until now neither the estimate nor the limits counted `enable_grounding` searches.
- **Input images on `nb3` are part of the estimate**: $0.0017 for each image a request carries.
- **`google-genai` 3.x** is now required (`>=3.8.0,<4`, was `>=1.57.0,<3`), the first release with the Nano Banana 3 image fields. Requests for every tier are unchanged, and the Developer API stays pinned to `v1beta`. The SDK now sends HTTP through `httpx2`, which trusts the operating system's certificate store unless `SSL_CERT_FILE` or `SSL_CERT_DIR` is set; `httpx` is no longer installed with this package.
- **Docs**: progress notifications go only to clients that send a progress token and do not stop a client's own request timeout. The README and the Skill now say that a call the client gave up on still finishes and is charged, and to check `list_images` before repeating it.

## [0.6.0] - 2026-12-09

**Breaking: new tool surface.** Agents that read `tools/list` adapt by themselves; anything that hard-codes 0.4/0.5 tool or parameter names needs updating. See [docs/MIGRATION-0.6.md](docs/MIGRATION-0.6.md). `NANOBANANA_COMPAT=0.4` serves the old tools on the new engine until 1.0.0, and `uvx nanobanana-mcp-server@0.4.7` pins the previous release on PyPI (0.4.8 and 0.5.0 were never published there). Environment variables and the default image folder are unchanged.

### Added
- **Five typed tools**: `generate_image` (generation only), `edit_image` (new; never modifies the original), `list_images`, `delete_images` (dry run by default) and `list_models`. Tier, resolution, aspect ratio, thinking level and preview are enums; invalid values and unsupported combinations are errors (`invalid_argument`, `unsupported_combination`) instead of silent fallbacks.
- **`image_id` handles**: every result image gets an opaque `img_…` handle that later calls accept as `image` or in `reference_images`. Handles, metadata, the spend ledger and model status live in SQLite (`IMAGE_OUTPUT_DIR/.nanobanana/state.db`); nothing is kept in process memory between calls. Local file paths and, with `NANOBANANA_ALLOW_HTTPS_SOURCES=true`, `https://` URLs are imported on first use.
- **Resources**: `nanobanana://images/{image_id}`, `/thumbnail` (512px JPEG), `/meta`, and `nanobanana://models`.
- **Structured results**: a short text summary, a `resource_link` per image, an inline preview (`preview`: `thumbnail`, `full` or `none`; default `NANOBANANA_PREVIEW`), and `structuredContent` declared as each tool's `outputSchema`. Tool errors carry `{"error": {"code", "message", "retryable", "details"}}`.
- **Model registry** (`models.toml`): candidate model IDs per tier, capabilities and prices (checked against Google's pages on 2026-12-01). A "model not found" answer falls back to the next candidate and says so in `model.fallback_from`. `NANOBANANA_MODELS_FILE` merges your own registry; `list_models(refresh=true)` probes Gemini and lists unmapped image models.
- **Spend guard**: costs are estimated before Gemini is called. Confirmation above $0.50 per call or on first crossing 80% of the daily limit (MRTR, elicitation, a task's `input_required`, or the `confirmation_required` error plus `approved_cost_usd` for clients without dialogs); hard daily/monthly limits (`budget_exceeded`, local default $10/day, monthly off); 10 generation calls per minute. Variables: `NANOBANANA_CONFIRM_ABOVE_USD`, `NANOBANANA_DAILY_BUDGET_USD`, `NANOBANANA_MONTHLY_BUDGET_USD`, `NANOBANANA_GLOBAL_DAILY_BUDGET_USD`, `NANOBANANA_RATE_LIMIT_PER_MINUTE`, `NANOBANANA_BUDGET_TZ`.
- **MCP Tasks** (optional `[tasks]` extra, `NANOBANANA_TASKS=auto|off`): slow calls (`n` > 1, 2K/4K, Pro, `thinking_level="high"`) run as tasks for 2026-07-28 clients that declare the tasks extension and elicitation; everything else runs inline. Clients that declare Tasks without elicitation always run inline.
- **Progress notifications** as each image starts and finishes; several images are generated concurrently; cancelling stops images that have not started and refunds the reservation.
- **Retention**: `NANOBANANA_RETENTION_DAYS` deletes generated and edited images and their handles after N days (default: never), checked at startup and hourly.
- **Companion Skill** `skills/nanobanana-images/` (usage, error handling, prompt templates, recipes), shipped in the wheel; `nanobanana-mcp-server --skill-path` prints where.
- **Command line**: `--help` and `--version` work without any configuration.
- **0.4 data import**: on first start, images still listed in `images.db` and `temp_images/image_registry.json` inside `IMAGE_OUTPUT_DIR` get handles of kind `imported`. Files are not moved or deleted.
- `NANOBANANA_PROFILE` (`local`/`remote`), `NANOBANANA_ALLOWED_DIRS`, `NANOBANANA_COMPAT`.
- **Nano Banana 3** as the opt-in tier `nb3` (`gemini-nano-banana-3`, family `nb3`): up to 8K (`resolution="8k"`, accepted only on `nb3`; other tiers answer `unsupported_combination`), thinking, grounding and extreme aspect ratios. `thinking_level="low"` is sent as MINIMAL (the model has no LOW level) and an empty level leaves the model's MEDIUM default. Prices from Google's model page (USD per image: 0.0336 / 0.0504 / 0.113 / 0.3402 for 1K / 2K / 4K / 8K; no free tier). `NANOBANANA_NB3_MODEL` pins its model ID like the other tiers. The default tier stays `nb2`.
- On Vertex AI the `nb3` tier always uses the `global` endpoint (regional endpoints answer 404 for this model), whatever `GCP_REGION` says.
- `8k` counts as a slow call for MCP Tasks.
- The `nb3` request timeout is 300 s (Vertex AI's guide recommends at least 300 s for 8K, which can take minutes); a shorter one cut the request while Google could already have billed it. Other tiers keep 60 s (`nb2`, `flash`) and 90 s (`pro`). An `8k` result (about 67 MP) is over the 50 MP edit-source limit, so `edit_image` on it answers `input_too_large`.

### Changed
- `model_tier="auto"` is always the default tier (`nb2` or `NANOBANANA_MODEL`); the keyword-based upgrade to Pro is gone.
- `enable_grounding` defaults to `false` and, when true, really attaches Google Search (`nb2`, `pro`).
- `resolution` takes `1k`, `2k`, `4k` (default `1k`; 0.4's `high` was 1K).
- `output_path` must be absolute or `~`, without `..`, inside the allowed directories; existing files are never overwritten (a numbered name is returned in `images[].output_file`). The server also keeps its own copy in `IMAGE_OUTPUT_DIR`, so the handle stays valid; without retention these copies accumulate.
- File sources must be inside the allowed directories, at most 20 MB and 50 megapixels, and must open as PNG, JPEG, WebP or GIF.
- Gemini 429 and 5xx answers are retried twice with backoff; safety blocks are reported as `safety_blocked`.
- `FASTMCP_TRANSPORT=http` selects the remote profile (no file paths, no `output_path`) unless `NANOBANANA_PROFILE=local`. HTTP has no authentication in 0.6; keep it on loopback or a private network.
- Prompts are sent as written (no automatic expansion for Pro).
- `model_tier` accepts `nb3` (also on the 0.4 compatibility surface) and `resolution` accepts `8k`.

### Removed
- Tools `upload_file`, `show_output_stats`, `maintenance`; `generate_image`'s `mode`, `file_id`, `input_image_path_1/2/3`, `system_instruction`, `return_full_image`.
- The six MCP prompts (now in the companion Skill), the resources `gemini://files/{name}`, `progress://operations/…`, `nano-banana://prompt-templates`, and all use of the Gemini Files API.
- Outdated design documents under `docs/`.

### Deprecated
- `RETURN_FULL_IMAGE` (use `NANOBANANA_PREVIEW=full`) and `NANOBANANA_COMPAT`; both are removed in 1.0.0.

### Fixed
- `mypy` passes on `tasks.py` with or without the `[tasks]` extra; removed an unused helper.
- A test that failed when the random temporary directory name contained `_2`.
- `models.toml` / `NANOBANANA_MODELS_FILE` reject `nan` and `inf` in `timeout_s` and `price_usd` at load, with the file and key named, instead of failing later.
- `list_models(refresh=true)` refreshes a "model not found" record from a real call once it is older than an hour (when the model is tried again), instead of showing it as unavailable until the next generation.
- The warning for unknown command-line arguments hides values (`--api-key=***`, `GEMINI_API_KEY=***`, and the word after `--token`-style flags).
- `NANOBANANA_ALLOWED_DIRS` is documented as `;`-separated on Windows.

## [0.5.0] - 2026-11-30

Never published to PyPI; its changes ship in 0.6.0.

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

Never published to PyPI; its changes ship in 0.6.0.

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

[0.7.1]: https://github.com/zhongweili/nanobanana-mcp-server/compare/v0.7.0...v0.7.1
[0.7.0]: https://github.com/zhongweili/nanobanana-mcp-server/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/zhongweili/nanobanana-mcp-server/compare/v0.4.7...v0.6.0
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
