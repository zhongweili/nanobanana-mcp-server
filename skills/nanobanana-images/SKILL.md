---
name: nanobanana-images
description: Generate and edit images with the nanobanana MCP server (Gemini image models). Use when the user wants a picture, illustration, logo, poster, product shot, sticker, icon or other visual asset created, or an existing image changed, restyled, enlarged or combined with others, and the generate_image / edit_image tools are available. Covers keeping image_id handles across calls, choosing a model tier and resolution, spend confirmations and limits, saving results into the project, and recovering from tool errors.
---

# nanobanana-images

The nanobanana MCP server wraps Google's Gemini image models in seven tools. This
Skill says which tool to call, which arguments matter, and what to do with each
result and error. Prompt-writing advice is in
[references/prompting.md](references/prompting.md); multi-step flows (iterative
edits, compositing, style transfer, posters with text) are in
[references/recipes.md](references/recipes.md).

## The tools

| Tool | Use it to |
|---|---|
| `generate_image` | Create new images from a text prompt, optionally guided by reference images |
| `edit_image` | Change one existing image by instruction; always returns new images, the original is untouched |
| `upscale_image` | Enlarge one existing image to 2K, 4K or 8K without changing it; no prompt |
| `layer_image` | Make a layered SVG with editable text, or split one image into transparent PNG layers |
| `list_images` | Find handles of images made earlier (newest first) |
| `delete_images` | Remove stored images; dry run unless told otherwise |
| `list_models` | See the tiers, their capabilities and the price per image |

## Handles: remember the `image_id`

Every image the server returns has an `image_id` such as `img_7K3M9Q2XVB4NH8TR6WDJ5YCE1A`.
It is the only thing later calls need:

- Keep the `image_id` of every result you may want to change or reuse. It is in
  the text block of the result and in `images[].image_id`.
- To change a result, pass its handle as `edit_image.image`. To use it as a style
  or content reference, put it in `reference_images`.
- A source can also be a local file path (absolute, or starting with `~`) or an
  `https://` URL when the server allows those. The first use imports it and the
  result lists the new handle in `inputs[].image_id`; use that handle from then on.
- Lost a handle? Call `list_images` and pick by time, `kind` or file name.
- Handles last until the image is deleted. A server configured with
  `NANOBANANA_RETENTION_DAYS` expires them after that many days.

## Generate

```
generate_image(prompt="A flat vector illustration of a banana surfing a wave at sunset, bold outlines, warm palette", aspect_ratio="16:9")
```

Arguments worth knowing (all but `prompt` are optional):

- `prompt`: describe the scene in full sentences: subject, setting, composition,
  style, lighting, and any text to render (in quotes). See references/prompting.md.
- `n`: 1 to 4 variants. The model may return fewer; check `request.n_returned`.
- `model_tier`: `auto` (the default) uses the server's default tier (`nb2` unless
  the user configured otherwise) and never switches on its own. Ask for `pro`
  explicitly when it is worth the price (below).
- `resolution`: `1k` (default), `2k`, `4k` or `8k`. `8k` needs `nb3`; `flash`
  supports `1k` only.
- `aspect_ratio`: `1:1`, `16:9`, `9:16`, `4:3`, `3:4`, `3:2`, `2:3`, `4:5`, `5:4`,
  `21:9`; the extreme `4:1`, `1:4`, `8:1`, `1:8` need a tier with extreme ratios (`nb2`, `nb3`).
  Set the ratio here, not in the prompt.
- `custom_size`: exact pixels, such as `custom_size="1920x1080"`, on `nb3` only. Ratio
  1:8 to 8:1, area between 512x512 and 2048x2048. Leave `resolution` and `aspect_ratio`
  out when you use it; `aspect_ratio` or a `resolution` above `1k` next to it is an
  error. It costs the 1K price up to 1024x1024 pixels of area, the 2K price above.
- `background`: `transparent` (PNG with alpha, for stickers, icons, cut-outs) or
  `opaque`, on `nb3` only; `auto` leaves it to the model. With `transparent`, describe
  no backdrop in the prompt. Thumbnails show transparent areas as white: the stored
  file has the alpha.
- `reference_images`: up to 3 images, on `nb3` up to 14. Google caps the size
  of a whole request, so use small files when you pass many.
- `negative_prompt`: things to keep out of the picture.
- `thinking_level`: `low` or `high`, `nb2` and `nb3` only. `high` helps crowded
  compositions. On `nb3`, `low` is sent as MINIMAL (the model has no LOW level) and
  leaving it empty gives the model's default, MEDIUM.
- `enable_grounding`: `true` lets the model use Google Search for real-world facts
  (current landmarks, real products). Off by default; `nb2`, `nb3` and `pro` only.
- `enable_image_search`: `true` lets the model look at web images (what a rare bird, a
  building or a product looks like), on `nb2` and `nb3`. Not for people. Off by default.
  Google bills each search query ($0.014; the estimate assumes 3). When the result has entries in
  `search`, you must show the user the `sources` links and the search suggestions
  (`suggestions_html`) together with the image.
- `preview`: what the result inlines per image: `thumbnail` (512px JPEG, default),
  `full` (the original, capped by size) or `none`. Use `none` when you do not need
  to look at the image yourself; use `full` to check small text or fine detail.
- `output_path`: also save a copy into the user's project (local server only, see below).

## Edit

```
edit_image(image="img_7K3M9Q2XVB4NH8TR6WDJ5YCE1A", instruction="Make the sky stormy and add rain; keep the surfer and the board unchanged")
```

- `image` is the one image to change; `instruction` says what to change and what
  must stay. Name what must not move: the subject, the framing, the text.
- `reference_images` (up to 2, on `nb3` up to 13) brings in a style reference or an
  object to add.
- `mask` limits the change to one area, on `nb3` only (see below).
- `custom_size` and `background` work as in `generate_image`. To cut a subject out:
  `nb3` with `background="transparent"` and "remove the background, keep the subject".
- `resolution` empty lets the model follow the source image.
- Every edit returns a new handle. Chain edits by editing the newest handle;
  go back to an older handle to branch.

### Change only one area: `mask`

```
edit_image(image="img_7K3M9Q2XVB4NH8TR6WDJ5YCE1A", mask="~/projects/shop/mask.png", instruction="Replace the window with a round porthole", model_tier="nb3")
```

- The mask is a PNG with exactly the width and height of `image`: pure white where
  the image may change, pure black everywhere else. No grey, no soft edges, no
  transparency. Draw it with a script (Pillow, ImageMagick) from the size in
  `images[].width` and `images[].height`.
- `image` must be opaque and between 512x512 and 2048x2048 pixels of area. Leave
  `resolution`, `aspect_ratio` and `custom_size` out: the result has the size of `image`.
  For 4K or 8K, upscale the result.
- Do not promise the user that the rest stays identical pixel for pixel. The whole
  image is encoded anew: the black area keeps its content, with tiny differences. If
  exact pixels matter, paste the white area of the result back into the original.

## Upscale

```
upscale_image(image="img_7K3M9Q2XVB4NH8TR6WDJ5YCE1A", resolution="4k")
```

- No prompt and no other options: it enlarges what is there. To change the picture,
  use `edit_image` first and upscale last.
- `resolution` is `2k` (default), `4k` or `8k`, and must not be below the size of the
  image. `8k` needs an image of more than 2048x1024 pixels of area or a side of at least
  4096: go to `2k` first, then upscale that result to `8k`.
- The result can be smaller than asked (512x512 asked to `2k` came back as 1024x1024).
  Read `images[].width` and `images[].height` and tell the user the real size.
- It always runs on `nb3` and costs that tier's price for the resolution; the booked
  cost is lower when the result comes back smaller.

## Layers

```
layer_image(format="svg", prompt="A poster for a tea shop: a steaming cup on the left, the title \"SPRING HARVEST\" at the top, \"Open daily 9-18\" at the bottom", aspect_ratio="3:4")
layer_image(format="png", image="img_7K3M9Q2XVB4NH8TR6WDJ5YCE1A", prompt="the cup, the book and the plant")
```

- `svg` is for posters, banners and infographics whose text the user wants to edit
  afterwards. It takes a `prompt`, an `image` to convert (not a GIF), or both. `png` is
  for photos and scenes: it returns the background without the subjects, then one
  transparent PNG per subject. Name the subjects in `prompt`.
- Always on `nb3`, at `1k` (default) or `2k`. There is no mask, search or `background` option.
- An SVG call returns two handles: the SVG (`images[].role` is `svg`) and a flat PNG
  (`preview`). Look at the PNG; give the user the SVG's `path` or `uri`. The SVG itself is
  never in the result, and no tool takes it as a source: pass the PNG's handle instead.
- Tell the user that opening the SVG loads its fonts from Google Fonts.
- For PNG layers only the order is certain: `images[].layer` 0 is the back. Their number
  varies, and a layer can sit elsewhere or have another scale than in the original. Compare
  `images[].alpha_box` (the visible rectangle) and look at the layers before you stack them;
  do not promise the user that they rebuild the picture.
- Read `warnings`: a missing SVG or preview, a single layer (nothing was separated) or an
  empty layer is reported there, not as an error.
- `output_path` must be a directory, such as `"~/projects/shop/layers/"`.

## Choosing a tier and resolution

`list_models` is authoritative for the deployment you are talking to. The bundled
registry of 0.7.0 prices, in USD per output image (estimates, not Google's bill):

| Tier | Good for | 1K | 2K | 4K | 8K |
|---|---|---|---|---|---|
| `nb2` | Default. Fast, good quality, text rendering, extreme ratios, thinking | $0.067 | $0.101 | $0.151 | — |
| `nb3` | Nano Banana 3, opt-in. Everything `nb2` does, plus `8k`, `custom_size`, `background`, `mask`, 14 references | $0.0336 | $0.0504 | $0.113 | $0.3402 |
| `pro` | Complex scenes, dense or long text, highest fidelity | $0.134 | $0.134 | $0.24 | — |
| `flash` | Cheapest drafts and simple images | $0.039 | — | — | — |

- Start with `nb2` at `1k`. Go to `2k` or `4k` only for a final asset that needs
  the pixels (print, hero images, wallpapers).
- Use `pro` when `nb2` got the text or a complex layout wrong, or when the user
  asks for the best quality. Say so to the user: it costs about twice as much.
- `pro` has no `thinking_level` and no extreme ratios; `flash` has neither and only
  `1k`. An unsupported mix fails with `unsupported_combination`, naming the tiers
  that do support it.
- `nb3` is not the default: use it when the user asks for it or needs `8k`, an
  exact pixel size, a transparent background, a masked edit or more than 3 references. An
  `8k` image is about 67 megapixels and tens of megabytes: use it for print or very
  large assets, not drafts, and expect `preview="full"` to fall back to a thumbnail. An `8k` image (about 67 MP)
  is over the 50 MP limit for edit sources, so `edit_image` on it fails with
  `input_too_large`, by handle or by path: edit first, and upscale to `8k` last.
- Drafting many options: `n` up to 4 at `1k`, then edit or regenerate the winner.

## Spend: confirmations and limits

The server estimates each call's cost (price × images, plus input images on `nb3` and searches) before calling Gemini.

- **Confirmation.** Above a threshold (default $0.50 per call), or when a call first
  takes the day's spend past 80% of the daily limit, the user must agree. If the
  client can show a dialog, the server asks there and you do nothing.
- **`confirmation_required`** means the client cannot show that dialog. The error
  carries `estimated_cost_usd` (and the day's spend and limit when relevant). Tell
  the user the amount and what it buys, and ask. Only if they agree, repeat the
  same call with `approved_cost_usd` set to at least the estimate. Never fill
  `approved_cost_usd` without asking the user.
- **`spend_declined`**: the user said no. Do not retry; offer a cheaper option
  (fewer images, lower resolution, `nb2` instead of `pro`) if it helps.
- **`budget_exceeded`**: a daily or monthly hard limit. Nothing was sent to Gemini.
  No argument lifts it (`approved_cost_usd` included). Tell the user the limit and
  when it resets; the user can change it with `NANOBANANA_DAILY_BUDGET_USD` or
  `NANOBANANA_MONTHLY_BUDGET_USD` in the server configuration.
- **`rate_limited`**: too many generations in a minute (default 10). Wait a minute,
  then retry.
- Search queries (`enable_grounding`, `enable_image_search`) cost $0.014 each. The
  estimate assumes 3 per image and kind of search; the booked cost follows the number
  made (`cost.note`). On `nb3` each input image adds about $0.0017 per requested image.
- `layer_image` is estimated at 8 images because the model decides how many it makes:
  about $0.39 at `1k`, $0.53 at `2k` (which asks for confirmation by default). The booked
  cost follows the real token counts. It is usually lower and can be higher.
- A call that timed out, was cancelled or got a server error after it reached Gemini
  stays booked at its estimate, because Google may charge for it: `details.booked_usd` in
  the error has the amount. Every retry is booked again, so tell the user before you
  repeat an expensive call.
- `cost.estimated_usd` in each result is what the call booked;
  `cost.budget_remaining_usd` is what is left of the tightest daily limit.

## Long calls

Calls with `n` above 1, `2k`, `4k` or `8k`, the `pro` tier or `thinking_level="high"`,
and every `upscale_image` and `layer_image` call, take tens of seconds (layers up to minutes). Clients that support MCP Tasks get them as a task and poll;
others wait for the result while progress notifications arrive. Either way, wait
for the result and do not send the same call again while one is running: a
repeated call is generated and paid for again.

If the client gives up first (a request timeout or a dropped connection, not an
error result from the tool), the call usually still finishes on the server and
the images are stored and charged. Call `list_images` with `limit` 5 before
trying again: if the newest entries are the images you asked for, use those
handles instead of generating them a second time.

## Saving into the project (local server)

On a local server (STDIO), every image is stored under the server's image
directory (`IMAGE_OUTPUT_DIR`, default `~/nanobanana-images`) and its location is
`images[].path`. To put a copy where the user wants it, pass `output_path`:

```
generate_image(prompt="App icon: a stylised banana on a deep blue rounded square, no text", output_path="~/projects/shop/assets/icon.png")
```

- `output_path` must be absolute or start with `~`, must not contain `..`, and
  must be inside the allowed directories (by default: home, the server's working
  directory, the temp directory). Use the project's absolute path.
- A file name must end in `.png`, `.jpg`, `.jpeg`, `.webp` or `.gif`; a value
  ending in `/` is a directory. With `n` above 1 the later images get numbered names.
- Existing files are never overwritten: a numbered name is used instead. Read the
  actual location from `images[].output_file` and report that to the user.
- The image is not converted to match the file name. If `warnings` says the
  extension differs from the real format, tell the user (`images[].mime_type`
  is the real one).
- The handle still points at the stored copy, which stays in the image
  directory. Without retention those stored copies accumulate; clean them up with
  `delete_images` when the user asks. The file at `output_path` is never deleted
  by the server.

A remote server (HTTP) has no `output_path` and rejects file paths as sources:
use handles, and the `uri` or `download_url` of each image.

## Finding and deleting images

```
list_images(limit=20, kind="edited")
delete_images(older_than_days=30)
delete_images(image_ids=["img_7K3M9Q2XVB4NH8TR6WDJ5YCE1A"], dry_run=false)
```

- `list_images` pages with `next_cursor`; `total_count` and `total_bytes` show
  how much is stored.
- `delete_images` is a dry run unless `dry_run` is false. Run the dry run, show
  the user `deleted` and `freed_bytes`, and delete for real only after the user
  agrees. With both `image_ids` and `older_than_days`, only listed images that old
  are deleted.
- Deleting removes the handle and the server's stored file. Copies written with
  `output_path` and images from 0.4.x keep their files.

## Errors

A failed call returns `isError` with a JSON body
`{"error": {"code", "message", "retryable", "details"}}`.

| Code | What to do |
|---|---|
| `invalid_argument` | Fix the argument named in the message; do not retry unchanged. If the source is an SVG, the message names the PNG preview to use |
| `unsupported_combination` | Switch to a tier named in the message, or drop the option |
| `image_not_found` | Wrong or deleted handle, or a missing file: call `list_images` and pick a valid one |
| `image_expired` | The retention period ended: regenerate, or use another handle |
| `source_not_allowed` | Use an absolute path inside the allowed directories (no `..`, no relative path); for URLs the server must allow `https://` sources. Otherwise ask the user to move the file or set `NANOBANANA_ALLOWED_DIRS` |
| `input_too_large` | The source is over 20 MB (50 MB for the `image_id` of an image the server generated or edited) or over 50 megapixels (`upscale_image`: 50 MB and 67.1 megapixels for any source): use a smaller version |
| `confirmation_required` | Ask the user, then retry with `approved_cost_usd` (see Spend) |
| `spend_declined` | Stop; offer a cheaper alternative |
| `budget_exceeded` | Stop; tell the user the limit and when it resets |
| `rate_limited` | Wait about a minute, then retry |
| `model_unavailable` | Try another tier; `list_models` with `refresh` true shows which model IDs work. If `details.pinned_by` names an environment variable, the user must fix it |
| `safety_blocked` | Gemini refused the prompt or the image. Rephrase; do not resend the same prompt |
| `upstream_timeout`, `upstream_error` | Retry once; if it fails again, lower `n` or `resolution`, or try later. If `details.booked_usd` is set, the failed call counts against the budget |

Also read `warnings` on successful results: a model fallback
(`model.fallback_from`), fewer images than asked, or a `full` preview that fell
back to thumbnails.
