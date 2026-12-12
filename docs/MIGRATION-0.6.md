# Migrating from 0.4.x / 0.5.x to 0.6.0

0.6.0 replaces the tool surface. This guide lists every change and what to do
about it. 0.5.x had the same tools as 0.4.x, so "0.4" below means both.

## Do you need to do anything?

| You use the server through... | What happens | What to do |
|---|---|---|
| An agent (Claude Code, Claude Desktop, Cursor, Codex...) and nothing else | The agent reads the new `tools/list` and calls the new tools | Nothing. Optionally install the [companion Skill](../README.md#companion-skill) |
| Your own Skill, prompt, script or workflow that names 0.4 tools or parameters (`file_id`, `input_image_path_1`, `upload_file`, `mode`, `return_full_image`...) | Those calls fail: unknown tool, or unknown parameter | Update them with the tables below, or set `NANOBANANA_COMPAT=0.4` while you do |
| `FASTMCP_TRANSPORT=http` | The server now starts in the **remote** profile: file paths and `output_path` are refused | Set `NANOBANANA_PROFILE=local` to keep local behaviour over HTTP (see "HTTP") |
| A client with `uvx nanobanana-mcp-server@latest` | You get 0.6 or later on the next start | If you cannot update yet: `uvx nanobanana-mcp-server@0.4.7` |

Unchanged: every 0.4 environment variable keeps its meaning (`GEMINI_API_KEY`,
`NANOBANANA_MODEL`, `NANOBANANA_*_MODEL`, `IMAGE_OUTPUT_DIR`, `LOG_*`, `FASTMCP_*`,
Vertex AI settings); images stay in `~/nanobanana-images` (or `IMAGE_OUTPUT_DIR`);
nothing you generated is moved or deleted. `RETURN_FULL_IMAGE` still works but is
deprecated.

## Tools

| 0.4 | 0.6 | Notes |
|---|---|---|
| `generate_image` without input images | `generate_image(prompt, ...)` | Generation only |
| `generate_image` with `mode="edit"`, or with one input image or `file_id` | `edit_image(image, instruction, ...)` | Editing is its own tool; it never changes the original |
| `upload_file(path)` | none | Pass the path directly as `image` or in `reference_images`; it is imported on first use and the result gives its `image_id` |
| `show_output_stats()` | `list_images()` | Paged list newest first, with `total_count` and `total_bytes` |
| `maintenance(operation=...)` | `delete_images(...)` | Deleting old images is `delete_images(older_than_days=N)` (dry run first); expiry (`NANOBANANA_RETENTION_DAYS`) and database checks run automatically; there is no Files API quota to check any more |
| none | `list_models(refresh=false)` | Tiers, model IDs, availability, capabilities, prices |
| 6 MCP prompts (`photorealistic_shot`, `logo_text`, `product_shot`, `sticker_flat`, `iterative_edit_instruction`, `composition_and_style_transfer`) | none | Rewritten as `skills/nanobanana-images/references/prompting.md` in the companion Skill |

## Parameters

| 0.4 `generate_image` | 0.6 | Notes |
|---|---|---|
| `prompt` | `generate_image.prompt`; for edits `edit_image.instruction` | Up to 8192 characters |
| `input_image_path_1`, `_2`, `_3` | `reference_images: [...]` (0–3); for edits the image to change is `edit_image.image`, plus up to 2 `reference_images` | Absolute or `~` paths still work on a local server, but must be inside the allowed directories (below); relative paths and `..` are refused |
| `file_id` | an `image_id` in `image` or `reference_images` | Gemini Files API IDs (`files/...`) are no longer accepted |
| `mode` | none | Pick the tool instead |
| `system_instruction` | none | Write it into `prompt` |
| `return_full_image=true` | `preview="full"` | `preview` also takes `thumbnail` (default, now 512px) and `none` |
| `resolution="high"` (the 0.4 default) | `resolution="1k"` | Values are `1k`, `2k`, `4k`; `high` always meant 1K. Default `1k` |
| `model_tier` | `model_tier` | Same values (`auto`, `nb2`, `pro`, `flash`). `auto` no longer upgrades to Pro on keywords (below) |
| `thinking_level`, `aspect_ratio`, `n`, `negative_prompt` | same names | Now enums and ranges: an invalid value is an error instead of a silent default. `thinking_level` is `low` or `high` and only for `nb2` |
| `enable_grounding` (default `true`) | `enable_grounding` (default `false`) | Now really attaches Google Search (0.4 only added a sentence to the prompt). Only `nb2` and `pro` |
| `output_path` | `output_path` (local server only) | Stricter, see "Files" |
| none | `approved_cost_usd` | See "Spend guard" |

An unsupported combination (`flash` with `2k`, `pro` with `8:1`, `pro` with
`thinking_level`) is now the error `unsupported_combination`, naming the tiers
that support it. 0.4 silently ignored or changed such values.

## Results

0.4 returned a long Markdown text with emoji and a `structured_content` with
`workflow`, `output_method`, `file_paths`, `files_api_ids`,
`parent_relationships` and more. 0.6 returns:

1. a two- or three-line text summary with each `image_id` (and file path locally);
2. a `resource_link` per image: `nanobanana://images/{image_id}` (clients that
   negotiate a protocol version older than 2025-06-18, which has no
   `resource_link`, get the URI in the text summary instead);
3. a preview image per image (512px JPEG thumbnail by default);
4. `structuredContent` (declared as the tool's `outputSchema`):
   `images[]` (`image_id`, `uri`, `mime_type`, `width`, `height`, `size_bytes`,
   `kind`, `parent_ids`, `created_at`, `expires_at`, `path`, `output_file`,
   `download_url`), `inputs[]` (handles given to imported sources), `model`
   (`tier`, `model_id`, `requested_tier`, `fallback_from`), `request`, `cost`
   (`estimated_usd`, `confirmed`, `budget_remaining_usd`) and `warnings`.

| 0.4 field | 0.6 field |
|---|---|
| `file_paths`, `images[].full_path` | `images[].path` (stored file) and `images[].output_file` (the `output_path` copy) |
| `files_api_ids` | none; use `images[].image_id` |
| `structured_content.deprecations` (0.5) | none; the removed parameters no longer exist |

Errors are tool results with `isError: true` and a JSON body
`{"error": {"code", "message", "retryable", "details"}}`; the codes are listed in
the README.

## Behaviour changes

- **`auto` stays on the default tier.** 0.4 counted words such as "professional",
  "4K" or "HD" in the prompt (substring matches: "print" matched "blueprint") and
  could switch to the twice-as-expensive Pro model. 0.6 `auto` is always the
  default tier (`nb2`, or `NANOBANANA_MODEL`). Ask for `model_tier="pro"` explicitly.
- **No automatic prompt expansion** for Pro: the prompt is sent as written.
- **Grounding is off by default and real when on** (see the table).
- **Model fallback.** Each tier has candidate model IDs. If Gemini answers "model
  not found", the next candidate is used and the result says so in
  `model.fallback_from` and `warnings`. `NANOBANANA_*_MODEL` pins one ID without
  fallback, as before.
- **Retries.** 429 and 5xx answers are retried twice with backoff; safety blocks
  are reported as `safety_blocked` instead of "no image returned".
- **Several images run concurrently**, with a progress notification as each one
  starts and finishes.

## Files

- **`output_path`** must be absolute or start with `~`, contain no `..`, end in an
  image extension (or in `/` for a directory), and be inside the allowed
  directories. An existing file is **never overwritten**: a numbered name is used
  and returned in `images[].output_file`. 0.4.8 already required the extension.
- **Allowed directories** (new, local only): by default your home directory (except
  dot-directories directly under it), the server's working directory, the temp
  directory and `IMAGE_OUTPUT_DIR`. Add others with `NANOBANANA_ALLOWED_DIRS`
  (separated by `:`, or by `;` on Windows). This applies to file sources too.
- **A second stored copy.** With `output_path`, 0.6 writes your file *and* keeps
  its own copy in `IMAGE_OUTPUT_DIR` (under a dated folder) so the `image_id`
  stays valid if you move or edit your file. Imported sources get a stored copy
  too. Nothing expires by default, so **these copies accumulate**: set
  `NANOBANANA_RETENTION_DAYS=30` (or any number of days) to delete generated and
  edited images and their handles after that time, or use `delete_images`. Your
  files at `output_path` are never deleted by the server.
- **Existing images.** On first start, images listed in the 0.4 records inside
  `IMAGE_OUTPUT_DIR` (`images.db`, `temp_images/image_registry.json`) that still
  exist get a handle of kind `imported`, so `list_images` shows them. Their files
  stay where they are; deleting such a handle keeps the file. Files written by 0.4
  to an `output_path` outside `IMAGE_OUTPUT_DIR` are not imported. The old
  `images.db` is read once and no longer written.
- **Gemini Files API** is not used any more: no uploads, no 48-hour `file_id`s.

## Resources

Removed: `gemini://files/{name}`, `progress://operations/{id}`,
`progress://operations/list`, `nano-banana://prompt-templates` and the dangling
`file://images/...` links. New: `nanobanana://images/{image_id}`, `.../thumbnail`,
`.../meta` and `nanobanana://models`. The server registers no MCP prompts.

## Spend guard (new)

Every generation is estimated (price per image × images) before Gemini is called.

| | Local default | Variable (`0` turns it off) |
|---|---|---|
| Ask for confirmation above | $0.50 per call | `NANOBANANA_CONFIRM_ABOVE_USD` |
| Daily hard limit | $10 | `NANOBANANA_DAILY_BUDGET_USD` |
| Monthly hard limit | off | `NANOBANANA_MONTHLY_BUDGET_USD` |
| Generation calls per minute | 10 | `NANOBANANA_RATE_LIMIT_PER_MINUTE` |

The day and month follow `NANOBANANA_BUDGET_TZ` (default: the machine's time
zone). A confirmation is also asked when a call first takes the day past 80% of the
daily limit. Clients that support elicitation show a yes/no dialog. Clients that do
not get the error `confirmation_required` with the estimate; the agent asks you in
chat and retries with `approved_cost_usd`. A client that supports MCP Tasks but not
elicitation runs such calls inline and gets the same error, so a task never waits on
a question it cannot show. Hard limits answer `budget_exceeded`; nothing lifts
them except changing the variable. One 4K Pro image ($0.24) needs no confirmation;
four do ($0.96).

If you script the server and never want a confirmation, set
`NANOBANANA_CONFIRM_ABOVE_USD=0`; keep a daily limit.

## MCP Tasks (new, optional)

Slow calls (`n` > 1, `2k`/`4k`, `pro`, `thinking_level="high"`) can run as MCP Tasks
for clients that declare the tasks extension and elicitation. Install the extra
(`uvx --from 'nanobanana-mcp-server[tasks]@latest' nanobanana-mcp-server`); turn it
off with `NANOBANANA_TASKS=off`. Without the extra everything runs inline as before.

## HTTP

`FASTMCP_TRANSPORT=http` now means the **remote** profile unless
`NANOBANANA_PROFILE=local` is set: no file paths as sources, no `output_path`, no
server paths in results, remote budget defaults ($5 per caller and $10 in total per
day, $50 per month). 0.6 has **no authentication** on HTTP yet (it arrives in 1.0),
so keep the server on `127.0.0.1` (the default) or a private network.
`NANOBANANA_COMPAT` has no effect in the remote profile.

## The compatibility switch: `NANOBANANA_COMPAT=0.4`

For scripts and Skills you cannot update right away. With
`NANOBANANA_COMPAT=0.4` (local profile only) the server registers the 0.4 tools
instead of the 0.6 ones, running on the 0.6 engine:

- `generate_image` with its 16 parameters, `upload_file` and `show_output_stats`.
  `maintenance` is not available (use 0.4.7, or delete files by hand).
- `file_id` accepts an `image_id`; `upload_file` imports the file locally and
  returns its `image_id` as `file.name`. Gemini Files API IDs are refused.
- `resolution="high"` is 1K; a resolution above the tier's maximum is lowered and an
  unsupported `thinking_level` dropped, each with a warning. `enable_grounding` does
  nothing, as in 0.4.
- Results are the 0.6 results plus the old `mode`, `file_paths` and `deprecations`
  fields.
- The spend guard applies. The 0.4 `generate_image` has no `approved_cost_usd`, so a
  client without confirmation dialogs cannot approve an expensive call: raise or zero
  `NANOBANANA_CONFIRM_ABOVE_USD` while you use the switch.
- Calls never run as MCP Tasks.

The switch is removed in 1.0.0, together with `RETURN_FULL_IMAGE`.

## Checklist

1. Search your Skills, prompts and scripts for `upload_file`, `show_output_stats`,
   `maintenance`, `file_id`, `input_image_path_`, `mode=`, `system_instruction`,
   `return_full_image` and `full_path`; rewrite them with the tables above.
2. Make every `output_path` absolute (or `~/...`) and inside the allowed directories.
3. Decide on retention: `NANOBANANA_RETENTION_DAYS`, or clean up with `delete_images`.
4. Check the spend defaults against your usage.
5. If you run over HTTP, add `NANOBANANA_PROFILE=local` or accept the remote profile.
6. Install the companion Skill: `cp -R "$(uvx nanobanana-mcp-server@latest --skill-path)" ~/.claude/skills/`.
