# Nano Banana MCP Server 🍌

An **MCP (Model Context Protocol)** server that lets agents generate and edit images with Google's **Gemini** image models: Nano Banana 2 (Gemini 3.1 Flash Image, the default), **Nano Banana 3**, Nano Banana Pro (Gemini 3 Pro Image) and Nano Banana (Gemini 2.5 Flash Image).

> [!NOTE]
> **New in 0.7.0: the full Nano Banana 3 feature set.** Transparent backgrounds, exact pixel sizes, up to 14 input images, edits inside a mask, upscaling to 8K, layered SVGs with editable text, splitting a picture into layers, and Google Image Search. See [Nano Banana 3](#nano-banana-3). Everything new is optional, and the default tier stays `nb2`.

> [!IMPORTANT]
> **Coming from 0.4 or 0.5?** 0.6 replaced the tools: scripts, prompts or Skills that hard-code the 0.4 parameter names need [the migration guide](docs/MIGRATION-0.6.md). Agents that read `tools/list` adapt by themselves. To keep the old tools for now, set `NANOBANANA_COMPAT=0.4` (removed in 1.0) or pin `uvx nanobanana-mcp-server@0.4.7`.

<a href="https://glama.ai/mcp/servers/@zhongweili/nanobanana-mcp-server">
  <img width="380" height="200" src="https://glama.ai/mcp/servers/@zhongweili/nanobanana-mcp-server/badge" alt="nanobanana-mcp-server MCP server" />
</a>

mcp-name: io.github.zhongweili/nanobanana-mcp-server

## What it does

| Tool | Purpose |
|---|---|
| `generate_image` | Text to image, optionally guided by reference images (up to 3; 14 on `nb3`) |
| `edit_image` | Change one image by instruction, optionally with reference images (up to 2; 13 on `nb3`) or only inside a mask (`nb3`); always produces a new image |
| `upscale_image` | Enlarge one image to 2K, 4K or 8K with Nano Banana 3; takes no prompt and always produces a new image |
| `layer_image` | Make a picture as layers with Nano Banana 3: one layered SVG with editable text, or an image split into a background and transparent PNG layers |
| `list_images` | Page through stored images, newest first, with total count and bytes |
| `delete_images` | Delete stored images by handle or age; dry run by default |
| `list_models` | Model tiers, the model ID each will use, capabilities, availability and price per image |

- **Handles, not hidden state.** Every result image gets an `image_id` (`img_` plus 26 characters). Pass it to `edit_image` or `reference_images` in any later call, in any conversation. Local file paths (and, if enabled, `https://` URLs) work as sources too and are imported on first use.
- **Typed arguments.** Tiers, resolutions, aspect ratios, thinking levels and previews are enums; an invalid or unsupported combination is an error that says which tier supports it, never a silent fallback.
- **Structured results.** Each call returns a short text summary, a `resource_link` per image (`nanobanana://images/{image_id}`), an inline 512px thumbnail by default, and `structuredContent` with handles, paths, model, request and cost. `resource_link` blocks entered MCP in protocol version 2025-06-18; a client that negotiates an older version (2024-11-05 or 2025-03-26) gets each image's URI in the text summary instead, because such a client may reject a result that holds a block type it does not know.
- **Spend guard.** Costs are estimated before Gemini is called; expensive calls need the user's confirmation and daily limits cannot be bypassed by any argument.
- **MCP 2026-07-28 and older clients.** One process serves the stateless 2026-07-28 protocol and the handshake protocol up to 2025-11-25. Long calls can run as MCP Tasks (optional extra).

Resources: `nanobanana://images/{image_id}` (original), `nanobanana://images/{image_id}/thumbnail` (512px JPEG), `nanobanana://images/{image_id}/meta` (metadata JSON) and `nanobanana://models` (same as `list_models`). The server registers no MCP prompts; prompt-writing guidance lives in the companion Skill.

## Quick start

You need a Gemini API key ([Google AI Studio](https://aistudio.google.com/apikey)) or a Google Cloud project with Vertex AI, and [uv](https://docs.astral.sh/uv/) (which provides `uvx`). Python 3.11+ is only needed for development.

```bash
uvx nanobanana-mcp-server@latest --help      # check that it installs and runs
```

The package is also in the [MCP Registry](https://registry.modelcontextprotocol.io/?q=nanobanana) and on PyPI (`pip install nanobanana-mcp-server`).

### Claude Code

```bash
claude mcp add nanobanana -e GEMINI_API_KEY=your-gemini-api-key -- uvx nanobanana-mcp-server@latest
```

Then install the companion Skill (next section) so Claude knows how to use the tools well.

### Claude Desktop

Add to `claude_desktop_config.json` (macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`, Windows: `%APPDATA%\Claude\claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "nanobanana": {
      "command": "uvx",
      "args": ["nanobanana-mcp-server@latest"],
      "env": {
        "GEMINI_API_KEY": "your-gemini-api-key"
      }
    }
  }
}
```

### Cursor

Add the same `mcpServers` entry as for Claude Desktop to Cursor's MCP configuration.

### OpenAI Codex

Add to `~/.codex/config.toml` (global) or `.codex/config.toml` (project):

```toml
[mcp_servers.nanobanana]
command = "uvx"
args = ["nanobanana-mcp-server@latest"]

[mcp_servers.nanobanana.env]
GEMINI_API_KEY = "your-gemini-api-key"
```

The file is shared by the Codex CLI and IDE extension; a TOML syntax error breaks both.

### Continue.dev

```json
{
  "mcpServers": [
    {
      "name": "nanobanana",
      "command": "uvx",
      "args": ["nanobanana-mcp-server@latest"],
      "env": { "GEMINI_API_KEY": "your-gemini-api-key" }
    }
  ]
}
```

### Any other MCP client

Run `uvx nanobanana-mcp-server@latest` (or `python -m nanobanana_mcp_server.server` after `pip install`) as a STDIO server with `GEMINI_API_KEY` in its environment.

### Vertex AI instead of an API key

```json
"env": {
  "NANOBANANA_AUTH_METHOD": "vertex_ai",
  "GCP_PROJECT_ID": "your-project-id",
  "GCP_REGION": "global"
}
```

Uses Application Default Credentials. Enable the API (`gcloud services enable aiplatform.googleapis.com`) and grant `roles/aiplatform.user`. Keep `GCP_REGION=global` for Nano Banana 2 and Pro. `NANOBANANA_AUTH_METHOD=auto` (the default) uses the API key when one is set, otherwise Vertex AI.

## Companion Skill

`skills/nanobanana-images/` is an [Agent Skill](https://docs.claude.com/en/docs/agents-and-tools/agent-skills/overview) that teaches an agent how to use this server: keep and pass back `image_id` handles, choose tier and resolution by cost, handle spend confirmations and every error code, save results into a project, plus prompt-writing templates (the former MCP prompts) and multi-step recipes. The server works without it; agents use it better with it.

The Skill ships inside the package. Copy it into your agent's Skill directory:

```bash
# Claude Code (user-wide); use .claude/skills/ inside a project for one project only
cp -R "$(uvx nanobanana-mcp-server@latest --skill-path)" ~/.claude/skills/
```

Copy rather than symlink: `uvx` keeps the package in a cache that changes on upgrade. Copy again after upgrading. From a git checkout you can symlink `skills/nanobanana-images` instead.

## Using the tools

The tool descriptions in `tools/list` are written for the model, and the Skill covers usage in depth. The essentials:

```text
generate_image(prompt="A watercolour fox in a snowy birch forest", aspect_ratio="3:2")
  → images[0].image_id = "img_7K3M…", path = "~/nanobanana-images/nb2_…png"
edit_image(image="img_7K3M…", instruction="Add a red scarf to the fox; keep everything else")
  → a new image_id; the original is unchanged
generate_image(prompt="…", reference_images=["img_7K3M…", "/Users/me/ref.png"], output_path="~/proj/assets/")
edit_image(image="img_7K3M…", mask="~/proj/mask.png", instruction="Replace the sky with a sunset", model_tier="nb3")
upscale_image(image="img_7K3M…", resolution="4k")
layer_image(format="svg", prompt="A tea shop poster that says 'SPRING HARVEST'", aspect_ratio="3:4")
layer_image(format="png", image="img_7K3M…", prompt="the fox and the nearest birch")
list_images(kind="edited")
delete_images(older_than_days=30)                 # dry run: reports what would go
delete_images(older_than_days=30, dry_run=false)  # deletes
```

`generate_image` parameters: `prompt` (required, up to 8192 characters), `n` (1–4), `model_tier` (`auto` | `nb2` | `nb3` | `pro` | `flash`), `resolution` (`1k` | `2k` | `4k` | `8k`, default `1k`; `8k` on `nb3` only), `aspect_ratio` (`1:1`, `2:3`, `3:2`, `3:4`, `4:3`, `4:5`, `5:4`, `9:16`, `16:9`, `21:9`, and on `nb2` and `nb3` also `4:1`, `1:4`, `8:1`, `1:8`), `custom_size` (exact pixels such as `1920x1080`, `nb3` only), `background` (`auto` | `transparent` | `opaque`, default `auto`; `nb3` only), `reference_images` (0–3, on `nb3` 0–14), `negative_prompt`, `thinking_level` (`low` | `high`, `nb2` and `nb3`), `enable_grounding` (Google Search grounding, default off), `enable_image_search` (Google Image Search, `nb2` and `nb3`, default off), `preview` (`thumbnail` | `full` | `none`), `approved_cost_usd`, and on a local server `output_path`.

`edit_image` takes `image` and `instruction` (required), `mask` (`nb3` only), `reference_images` (0–2, on `nb3` 0–13: the edited image counts towards the limit, and so does a mask), and the same `n`, `model_tier`, `resolution` (empty: follow the source), `aspect_ratio`, `custom_size`, `background`, `thinking_level`, `preview`, `approved_cost_usd` and `output_path`.

`upscale_image` takes `image` (required), `resolution` (`2k` | `4k` | `8k`, default `2k`), `preview`, `approved_cost_usd` and `output_path`. It always uses `nb3`.

`layer_image` takes `format` (`svg` | `png`, required), `image` (required for `png`), `prompt` (`svg` needs `prompt`, `image` or both), `resolution` (`1k` | `2k`, default `1k`), `aspect_ratio` (`svg` only), `preview`, `approved_cost_usd` and `output_path` (a directory). It always uses `nb3`. See [Layers](#layers).

### Nano Banana 3

| You want | Call |
|---|---|
| A transparent PNG (sticker, icon, cut-out) | `generate_image` or `edit_image` with `background="transparent"` |
| An exact size in pixels | `generate_image` or `edit_image` with `custom_size="1200x800"` |
| Many reference images (up to 14 in all) | `reference_images` |
| To change one area only | `edit_image` with `mask` |
| A larger version, up to 8K | `upscale_image` |
| A poster as an SVG whose text stays editable | `layer_image` with `format="svg"` |
| A photo split into background and subjects | `layer_image` with `format="png"` |
| The model to look things up in web images | `generate_image` with `enable_image_search=true` (also on `nb2`) |

Ask for `model_tier="nb3"`; `upscale_image` and `layer_image` always use it. On another tier an option it lacks is `unsupported_combination`.

**What is not promised:** that the black area of a mask stays identical pixel for pixel, that an upscale reaches the size asked for, how many layers come back, and that PNG layers line up with the original. The details are below.

The options follow Google's documentation as read on 2026-12-12. Each kind of request was also tried once or twice on the live Developer API that day, outside this server; what was not tried is said where it matters.

- `background="transparent"` asks for a PNG with an alpha channel, `opaque` for a solid background; with `auto` nothing is sent and the model decides. The image is stored as Gemini returned it; thumbnails, which are JPEG, show transparent areas as white.
- `custom_size="1920x1080"` sets the exact size in pixels. The aspect ratio must be between 1:8 and 8:1 and the area between 512×512 and 2048×2048; the server checks this before calling Gemini. It replaces `resolution` and `aspect_ratio`: giving `aspect_ratio` too, or a `resolution` other than `1k` (the default of `generate_image`, which the server cannot tell from an omitted value), is `invalid_argument`. The cost is estimated at the 1K price up to 1024×1024 pixels of area and at the 2K price above (from Google's pages; only a size below that line has been tried).
- Up to 14 images per request on `nb3`, 3 on the other tiers; more is `unsupported_combination`. Google also limits the total size of a request with inline images (its pages say 20 MB in one place and 100 MB in another), which the server does not check: use smaller files when you send many.
- `mask` limits an edit to one area. It is a PNG with the same width and height as `image`: pure white where the image may change, pure black where it must stay, at least one white pixel, no grey and no transparency. `image` must then be fully opaque, between 512×512 and 2048×2048 pixels of area and between 1:8 and 8:1. The server checks all of this before calling Gemini and sends the mask as 8-bit greyscale. The result has the size of `image`, so `resolution`, `aspect_ratio` and `custom_size` next to a mask are `invalid_argument` (to get 4K or 8K, upscale the result), and it is priced as 1K or 2K by that size. **The black area is not preserved pixel for pixel**: Gemini encodes the whole result anew (as JPEG when we tried it), which keeps the content there but shifts pixel values slightly, more so near the edge of the mask.
- `upscale_image` enlarges an image without a prompt. The image needs a short side of at least 16 pixels, a long side of at most 16384, at most 8192×8192 pixels of area and a ratio between 1:8 and 8:1. It must not already be larger than the target (2048×2048, 4096×4096 or 8192×8192 pixels of area), because Google would shrink it. `8k` needs more than 2048×1024 pixels or a side of at least 4096: upscale a smaller image to `2k` first, then that result to `8k`. `2k` and `8k` have been tried, `4k` has not. **The result can be smaller than the target**: 512×512 asked to `2k` came back as 1024×1024. `images[].width` and `height` are the real size. Upscaled images have kind `edited`. Whether the transparency of a PNG survives an upscale has not been tried.
- `enable_image_search=true` (also on `nb2`) lets the model find web images with Google Image Search and use them as visual context. It cannot be used to search for people. It works alone or together with `enable_grounding`, which stays web search only. When the model searched, the result has a `search` list with the queries, the source pages and Google's search suggestions (HTML). **Google's terms require showing the source links and the suggestions together with the image.** The server cannot do that for you: whoever shows the image, your agent or your app, has to, with the suggestions unmodified. The server returns them once and does not store them. Google bills each search query (see [Spend guard](#spend-guard)).

### Layers

`layer_image` gives a picture as separate parts. It follows Google's documentation as read on 2026-12-12, and each format was tried once or twice on the live Developer API that day, outside this server.

**`format="svg"`** draws a layered SVG from `prompt`, converts `image` (PNG, JPEG or WebP, not GIF), or both.

- A call returns two images with a handle each: the SVG (`images[].role` is `svg`, `mime_type` `image/svg+xml`) and a flattened PNG (`preview`). If Gemini leaves one of them out, the call succeeds with the other and `warnings` says which is missing; if both are missing it is an `upstream_error` and nothing is booked in the spend ledger.
- The SVG is never put in the tool result, whatever `preview` says. Read it from its resource `nanobanana://images/{image_id}` or, on a local server, from `images[].path`. Its thumbnail and its `width` and `height` are those of the PNG preview; without a preview it has none of them.
- **Showing the SVG contacts Google Fonts.** Its text uses web fonts that the file imports from `fonts.googleapis.com`, so whoever opens it makes a request to Google, and offline the text falls back to another font. The server stores the file as Gemini returned it: treat it like any SVG from outside before you embed it in a web page.
- The SVG is listed and deleted like any image. Deleting it keeps the PNG preview, and the other way round. No tool takes an SVG as a source: that is `invalid_argument`, and the message names the PNG preview to use instead.

**`format="png"`** splits `image` into a background with the subjects removed and one transparent PNG per subject. Name the subjects in `prompt`.

- `images[].layer` counts from 0, the back. **The order is all that is promised.** The number of layers is up to the model, and a layer can be moved or resized against the original, so stacking them does not always rebuild the picture.
- `images[].alpha_box` is the rectangle (`x`, `y`, `width`, `height` in pixels) that holds everything not fully transparent. It is the whole canvas for an opaque layer and null for an empty one, which also gives a warning. The background can be a JPEG.

`mask`, search, `background`, `custom_size`, `4k` and `8k` do not exist here. `output_path` must be a directory (an existing one, or a value ending in `/`) because a call writes several files; `.svg` is still not an accepted file name for any tool. A call gets at least 300 seconds. [Spend guard](#spend-guard) explains the estimate.

**Sources** (`image`, `mask`, `reference_images`): an `image_id`; on a local server an absolute or `~` path inside the allowed directories (`NANOBANANA_ALLOWED_DIRS`; by default your home directory, the server's working directory, the temp directory and `IMAGE_OUTPUT_DIR`; dot-directories directly under home are excluded; relative paths and `..` are rejected); an `https://` URL only with `NANOBANANA_ALLOW_HTTPS_SOURCES=true` (no redirects, no private or loopback addresses). Sources must be PNG, JPEG, WebP or GIF, at most 20 MB, or 50 MB for the `image_id` of an image the server generated or edited (an imported one keeps the 20 MB of the file it came from; `upscale_image` takes 50 MB from any source), and at most 50 megapixels (67.1 for `upscale_image`); more is `input_too_large`. An SVG is not a source. The pixel limit is the same for a handle and a file, so an 8K result (about 67 megapixels) cannot be edited or used as a reference, whichever way it is passed.

**Previews**: `thumbnail` inlines a 512px JPEG per image (the default, also via `NANOBANANA_PREVIEW`), `full` the original (falls back to thumbnails above 8 MB in total or for an image above 50 megapixels, with a warning), `none` nothing.

**Errors** are tool results with `isError: true` and a JSON body `{"error": {"code", "message", "retryable", "details"}}`. Codes: `invalid_argument`, `unsupported_combination`, `image_not_found`, `image_expired`, `source_not_allowed`, `input_too_large`, `confirmation_required`, `spend_declined`, `budget_exceeded`, `rate_limited`, `model_unavailable`, `safety_blocked`, `upstream_timeout`, `upstream_error`. Gemini 429 and 5xx answers are retried twice with backoff first.

## Images, handles and storage

Everything lives under `IMAGE_OUTPUT_DIR` (default `~/nanobanana-images`):

```text
~/nanobanana-images/
  nb2_20261201_103301_….jpg                   # generated and edited images
  2026-12-01/103301-a-fox-7K3M9Q.png          # managed copies (output_path, imported sources)
  .nanobanana/state.db                        # SQLite: handles, metadata, spend ledger, model status
  .nanobanana/thumbs/img_….jpg                # 512px thumbnails
```

- The server names files by what Gemini returned (`.png`, `.jpg`, `.webp`, or `.svg` from `layer_image`), and `images[].mime_type` says the same. A file name you give in `output_path` is kept as written, without conversion; if its extension does not match the image, the result's `warnings` says so.
- Each result's `images[].path` is the stored file; `images[].output_file` is the extra copy written to `output_path`.
- **`output_path`** (local only) must be absolute or start with `~`, end in `.png`, `.jpg`, `.jpeg`, `.webp` or `.gif` (or in `/` for a directory; `layer_image` takes only a directory), and be inside the allowed directories. Existing files are never overwritten; a numbered name is used instead.
- **Stored copies accumulate.** With `output_path` the server still keeps its own copy in `IMAGE_OUTPUT_DIR` (the handle points at it), so every image takes space twice, and by default nothing expires. Set `NANOBANANA_RETENTION_DAYS` (for example `30`) to delete generated and edited images, their stored copies and handles after that many days (checked at startup and hourly), or remove them with `delete_images`. Files written to `output_path` are never deleted by the server, and imported sources never expire.
- `delete_images` removes handles and the files the server wrote for them. Files from 0.4.x and copies at `output_path` keep their files; only the handle goes.
- **Upgrading from 0.4/0.5:** on first start the server gives every image it still finds from the 0.4 records (`images.db`, `temp_images/image_registry.json` inside `IMAGE_OUTPUT_DIR`) a handle of kind `imported`. Files are not moved or deleted.

## Models and prices

| Tier | Model | Max resolution | Thinking | Grounding | Image search | Extreme ratios | `custom_size`, `background`, `mask` | Max input images | USD per image (1K / 2K / 4K / 8K) |
|---|---|---|:-:|:-:|:-:|:-:|:-:|:-:|---|
| `nb2` (default) | Gemini 3.1 Flash Image | 4K | yes | yes | yes | yes | no | 3 | 0.067 / 0.101 / 0.151 |
| `nb3` | Nano Banana 3 (`gemini-nano-banana-3`) | 8K | yes | yes | yes | yes | yes | 14 | 0.0336 / 0.0504 / 0.113 / 0.3402 |
| `pro` | Gemini 3 Pro Image | 4K | no | yes | no | no | no | 3 | 0.134 / 0.134 / 0.24 |
| `flash` | Gemini 2.5 Flash Image | 1K | no | no | no | no | no | 3 | 0.039 |

- `model_tier="auto"` means the default tier (`nb2`, or `NANOBANANA_MODEL`). It **never** switches to Pro by itself; the keyword-based upgrade of 0.4.x is gone.
- `nb3` is opt-in: ask for `model_tier="nb3"` or set `NANOBANANA_MODEL=nb3`. It is the only tier with `8k` (about 67 megapixels and tens of megabytes, so `preview="full"` falls back to thumbnails and `edit_image` does not take an 8K image: edit first, then `upscale_image`). Its thinking levels are Google's MINIMAL, MEDIUM and HIGH: `thinking_level="low"` is sent as MINIMAL, `high` as HIGH, and leaving it empty uses the model's default (MEDIUM). Google lists no free tier for it. On Vertex AI it is served only on the `global` endpoint, so the server always uses `global` for this tier, whatever `GCP_REGION` says. Transparent PNGs it returns are stored as they are, alpha included.
- Each tier has a chain of candidate model IDs (bundled `models.toml`, checked against Google's model and pricing pages on 2026-12-01; `nb3` on 2026-12-08). If Gemini answers "model not found", the server marks that ID unavailable for an hour and falls back to the next candidate, and the result says so in `model.fallback_from` and `warnings`. No network call happens at startup.
- Override per tier with `NANOBANANA_NB2_MODEL`, `NANOBANANA_NB3_MODEL`, `NANOBANANA_PRO_MODEL`, `NANOBANANA_FLASH_MODEL` (a single ID, no fallback), or merge your own TOML with `NANOBANANA_MODELS_FILE` (same layout; may add tiers, change candidates, prices, `supports` and `max_reference_images`; if you change `price_usd` of `nb3`, change its `token_price_usd` too, which `upscale_image` and `layer_image` settle with). Capabilities a new tier does not list are off, and its `max_reference_images` is 3.
- `list_models` shows the live state; `list_models(refresh=true)` probes Gemini with free metadata calls and lists image models no tier uses yet (`discovered_unmapped`).

Prices are estimates for the Gemini Developer API paid tier. They drive the spend guard, not Google's bill: set a budget alert in Google Cloud as well.

## Spend guard

Before any Gemini call the server estimates the cost (images requested × the price per image, plus the input images on `nb3` and an allowance for searches) and checks it against these limits, in one SQLite transaction with the reservation ([what a failed call books](#failed-calls)):

| Setting | Local default | Remote default | Variable (`0` turns it off) |
|---|---|---|---|
| Confirm a call above | $0.50 | $0.50 | `NANOBANANA_CONFIRM_ABOVE_USD` |
| Daily hard limit | $10 | $5 per caller | `NANOBANANA_DAILY_BUDGET_USD` |
| Daily hard limit, all callers | — | $10 | `NANOBANANA_GLOBAL_DAILY_BUDGET_USD` (remote only) |
| Monthly hard limit | off | $50, all callers | `NANOBANANA_MONTHLY_BUDGET_USD` |
| Generation calls per minute | 10 | 10 per caller | `NANOBANANA_RATE_LIMIT_PER_MINUTE` |

Days and months follow `NANOBANANA_BUDGET_TZ` (an IANA name such as `Asia/Shanghai`; default the machine's local zone). A value that is not a number ≥ 0 stops the server at startup.

**Confirmation** is asked when the estimate is above the threshold, when the call first takes the day past 80% of the daily limit, or when the call's `approved_cost_usd` is below the estimate. How it is asked depends on the client:

| Client | What happens |
|---|---|
| 2026-07-28 protocol, declares elicitation | The server returns an input request (MRTR); the client shows a yes/no form and retries with the answer |
| Older protocol over STDIO, declares elicitation | The server sends an elicitation request; same effect |
| Running as an MCP Task | The task waits in `input_required`; the client answers through `tasks/update` |
| No elicitation (or older protocol over stateless HTTP) | The call fails with `confirmation_required` and the estimate. The agent asks the user and retries with `approved_cost_usd` ≥ the estimate |
| Declares MCP Tasks but not elicitation | The call runs inline (never as a task), so a needed confirmation is the immediate `confirmation_required` above rather than a task waiting on a question nobody can answer. Such clients get no task-level reconnect protection |

Nothing is sent to Gemini before the answer. A declined confirmation is `spend_declined`. A hard limit is `budget_exceeded` and no argument, `approved_cost_usd` included, lifts it. `approved_cost_usd` is filled in by the model, so it is a convenience, not a security boundary; the hard limits are.

**Searches are estimated high and settled by count.** With `enable_grounding` or `enable_image_search` Google also bills each search query the model decides to make ($14 per 1,000 queries after 5,000 free per month, shared by the Gemini 3 and later models; pricing page read on 2026-12-12). The estimate adds 3 queries ($0.042) per image and per kind of search. Afterwards the server books $0.014 for every query the responses report, which can be none or more than 3 and then counts in full against the limits; `cost.note` gives the number. The free queries are not deducted, because the server cannot see how many are left.

**Input images.** On `nb3` every image a request carries (references, the image being edited, a mask) adds $0.0017 per requested image, so 14 references add $0.024. The other tiers take at most 3 input images, and their input is not in the estimate.

**Upscaling is settled by tokens.** `upscale_image` is estimated at the price of the requested resolution plus $0.0017 for the input image. After the call the server books what the token counts in Gemini's answer cost, which is less when the result is smaller than requested; without token counts the estimate stands.

**Layers are estimated high and settled by tokens.** Each layer is billed as an image and their number is not known beforehand, so `layer_image` is estimated at 8 images plus 16,000 text and thinking tokens ($0.12) and the input: about $0.39 at `1k`, which runs without asking by default, and $0.53 at `2k`, which is above the default confirmation threshold. Afterwards the server books what the token counts cost; calls we tried at `1k` came to $0.14 to $0.17. **The booked cost can be higher than the estimate** when the model makes many layers; it is then booked in full, even past a limit, and the next call is refused. If Gemini reports no breakdown by kind, all output counts at the image price. For an SVG only embedded images cost image tokens.

Each result's `cost` block reports `estimated_usd` (what was booked), `confirmed`, and `budget_remaining_usd` (what is left of the tightest daily limit).

### Failed calls

A failed call keeps its estimate when Google may have charged for it. A request that went out to Gemini and then timed out, was cancelled, lost its connection or got a 5xx answer stays booked at its estimate, because the server cannot see whether Google bills it. Refunded are requests that never went out (still waiting for their turn, or no connection), requests Gemini refused (4xx) and answers without a usable image, such as a safety block. This is the same for all four image tools and is decided per image: with `n=4`, only the images in doubt stay booked. The error's `details.booked_usd` says what was kept; when other images did come back, `cost` includes it and `warnings` says so. The ledger therefore errs on the high side: Google's [billing page](https://aistudio.google.com/docs/billing) (read on 2026-12-12) says that 5xx answers are not billed. Retrying a slow call that timed out books it again, so the daily limit also stops a series of timeouts.

## Long calls: MCP Tasks and progress

Calls predicted to be slow (`n` > 1, `2k`, `4k` or `8k`, a `custom_size` above 1024×1024 pixels of area, the `pro` tier, or `thinking_level="high"`; every `upscale_image` and `layer_image` call) can run as [MCP Tasks](https://modelcontextprotocol.io/extensions/tasks/overview) so a dropped connection does not lose (or re-bill) a generation. This needs the optional extra:

```bash
uvx --from 'nanobanana-mcp-server[tasks]@latest' nanobanana-mcp-server
```

| | Behaviour |
|---|---|
| `[tasks]` installed, `NANOBANANA_TASKS=auto` (default) | Slow calls from 2026-07-28 clients that declare the tasks extension **and** elicitation become tasks (poll every 2 s, 15-minute TTL, in-memory: a restart loses running tasks). Fast calls stay inline |
| Extra not installed, or `NANOBANANA_TASKS=off` | Every call runs inline, exactly as without Tasks |
| Older-protocol clients, clients without the extension, `NANOBANANA_COMPAT=0.4` | Always inline |

Inline calls report progress when each image starts and finishes (`Generating image 2 of 4`), but only to clients that ask for it with a progress token, and whether progress extends a client's request timeout is up to the client. Some clients never ask and give up after a fixed time (120 seconds in one we examined), which a `pro` or `nb3` call, a high resolution or several images can exceed. A client that gives up without cancelling does not stop the call: the images are still generated, stored and charged. Look for them with `list_images` before sending the same call again. Cancelling a call or task stops images that have not started yet and refunds them; an image already sent to Gemini stays booked at its estimate. Without Tasks a dropped connection means the client resends and the images are generated, and paid for, again.

## HTTP transport

`FASTMCP_TRANSPORT=http` serves Streamable HTTP on `FASTMCP_HOST:FASTMCP_PORT/mcp` (default `127.0.0.1:9000`), stateless, for both protocol generations.

> [!WARNING]
> HTTP selects the **remote** profile by default (no file paths, no `output_path`, results carry no server paths, remote budget defaults) but has **no authentication yet**: anyone who can reach the port can spend your Gemini budget. Keep it on the loopback address or a private network you control. Token authentication and per-caller isolation arrive in 1.0. For HTTP on your own machine with the local features, set `NANOBANANA_PROFILE=local`.

## Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `GEMINI_API_KEY` / `GOOGLE_API_KEY` | — | Gemini API key |
| `NANOBANANA_AUTH_METHOD` | `auto` | `api_key`, `vertex_ai` or `auto` |
| `GCP_PROJECT_ID` / `GOOGLE_CLOUD_PROJECT` | — | Vertex AI project |
| `GCP_REGION` / `GOOGLE_CLOUD_LOCATION` | `global` | Vertex AI region (`nb3` always uses `global`) |
| `GEMINI_BASE_URL` | — | Custom API endpoint (API-key auth; proxies, gateways) |
| `NANOBANANA_MODEL` | `auto` (= `nb2`) | Tier that `model_tier="auto"` means |
| `NANOBANANA_NB2_MODEL`, `NANOBANANA_NB3_MODEL`, `NANOBANANA_PRO_MODEL`, `NANOBANANA_FLASH_MODEL` | — | Pin one model ID for a tier (no fallback) |
| `NANOBANANA_MODELS_FILE` | — | TOML merged over the bundled model registry |
| `IMAGE_OUTPUT_DIR` | `~/nanobanana-images` | Image store |
| `NANOBANANA_RETENTION_DAYS` | `0` (never) | Delete generated/edited images and their handles after N days |
| `NANOBANANA_PREVIEW` | `thumbnail` | Default of `preview` |
| `RETURN_FULL_IMAGE` | `false` | Deprecated: `true` means `NANOBANANA_PREVIEW=full`. Removed in 1.0 |
| `NANOBANANA_ALLOWED_DIRS` | home, cwd, temp | Directories for file sources and `output_path` (`:`-separated, `;` on Windows; `IMAGE_OUTPUT_DIR` is always included) |
| `NANOBANANA_ALLOW_HTTPS_SOURCES` | `false` | Accept `https://` URLs as sources |
| `NANOBANANA_CONFIRM_ABOVE_USD` | `0.5` | Spend guard, see above |
| `NANOBANANA_DAILY_BUDGET_USD` | `10` (remote `5`) | 〃 |
| `NANOBANANA_MONTHLY_BUDGET_USD` | `0` (remote `50`) | 〃 |
| `NANOBANANA_GLOBAL_DAILY_BUDGET_USD` | `10` | 〃 (remote only) |
| `NANOBANANA_RATE_LIMIT_PER_MINUTE` | `10` | 〃 |
| `NANOBANANA_BUDGET_TZ` | local zone | 〃 |
| `NANOBANANA_TASKS` | `auto` | `auto` or `off`; Tasks also need the `[tasks]` extra |
| `NANOBANANA_COMPAT` | — | `0.4` serves the 0.4 tool surface on the current engine (local profile only). Removed in 1.0 |
| `NANOBANANA_PROFILE` | by transport | `local` (STDIO default) or `remote` (HTTP default) |
| `FASTMCP_TRANSPORT` | `stdio` | `stdio` or `http` |
| `FASTMCP_HOST`, `FASTMCP_PORT` | `127.0.0.1`, `9000` | HTTP bind address |
| `FASTMCP_MASK_ERRORS` | `false` | Hide internal error details from clients |
| `LOG_LEVEL`, `LOG_FORMAT` | `INFO`, `standard` | Logging (`json`, `detailed` also available); logs always go to stderr |

When running from a source checkout, a `.env` file in the repository root is read too (see `.env.example`); with `uvx` or `pip`, set variables in the client's `env` block. `nanobanana-mcp-server --help` prints a short version of this table.

## Troubleshooting

- **"No valid authentication configuration found"**: set `GEMINI_API_KEY` in the server's `env` block, or configure Vertex AI.
- **`source_not_allowed` for a file**: use an absolute path; if the file is outside your home directory and the server's working directory, add its folder to `NANOBANANA_ALLOWED_DIRS`.
- **`confirmation_required` on every bigger call**: your client cannot show confirmations. Approve in chat (the agent retries with `approved_cost_usd`), or raise `NANOBANANA_CONFIRM_ABOVE_USD`.
- **`budget_exceeded`**: the daily or monthly limit is reached (timed-out and cancelled calls count, see [Failed calls](#failed-calls)); it resets at the next day or month in `NANOBANANA_BUDGET_TZ`, or raise the limit.
- **`model_unavailable`**: Google renamed or withdrew a model. Run `list_models` with `refresh` true; pin a working ID with `NANOBANANA_*_MODEL` or update with `NANOBANANA_MODELS_FILE`.
- **The image folder keeps growing**: set `NANOBANANA_RETENTION_DAYS`, or ask the agent to `delete_images` (see Storage).
- **Intel Mac: "Failed to build cryptography"**: fixed since 0.4.7; for older versions use `uvx --with "cryptography<49" nanobanana-mcp-server`.

## Development

```bash
git clone https://github.com/zhongweili/nanobanana-mcp-server.git
cd nanobanana-mcp-server
uv sync --extra test                 # add --extra tasks to test MCP Tasks
uv run pytest                        # no test calls Gemini
uv run pytest tests/contract/        # tools/list snapshot, both protocol eras, STDIO stdout purity
NANOBANANA_COMPAT=0.4 uv run pytest tests/compat/
uv run ruff check nanobanana_mcp_server tests
uv run python -m nanobanana_mcp_server.server   # needs GEMINI_API_KEY
```

STDIO's stdout carries JSON-RPC only: never print to stdout, log through `logging` (stderr). Release steps are in [docs/RELEASING.md](docs/RELEASING.md); the change history is in [CHANGELOG.md](CHANGELOG.md).

## License

MIT, see [LICENSE](LICENSE).

## Support

- Issues: [GitHub Issues](https://github.com/zhongweili/nanobanana-mcp-server/issues)
- Discussions: [GitHub Discussions](https://github.com/zhongweili/nanobanana-mcp-server/discussions)
