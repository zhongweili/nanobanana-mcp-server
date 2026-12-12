# Recipes

Call sequences for common jobs. Handles in the examples (`img_…`) stand for the
`image_id` values your own results return.

## Explore, then refine

1. Draft several options cheaply:

   ```
   generate_image(prompt="Hero illustration for a gardening app: a child watering a giant sunflower, flat vector style, soft greens and yellows", n=4, aspect_ratio="16:9")
   ```

   Four `nb2` images at `1k` cost about $0.27, below the default confirmation
   threshold. Look at the thumbnails and ask the user which one to keep.

2. Refine the chosen one with small edits, one change per call:

   ```
   edit_image(image="img_7K3M9Q2XVB4NH8TR6WDJ5YCE1A", instruction="Make the sunflower slightly smaller and move it to the right third; keep the child and the colours unchanged")
   ```

3. Enlarge the final version and save it into the project:

   ```
   upscale_image(image="img_2B8D4F6H8J0K2M4N6P8Q0R2S4T", resolution="4k", output_path="~/projects/garden-app/assets/hero.png")
   ```

   Report `images[].output_file` to the user: if `assets/hero.png` already
   existed, the copy got a numbered name.

## Iterative editing with branches

Each edit returns a new handle and leaves its input untouched, so the history is a
tree. Keep a short list of the handles and what each one is ("v1 original",
"v2 stormy sky", "v3 stormy sky + rain"). To try a different direction, edit an
older handle instead of the newest one. If the list is lost, `list_images` shows
recent images newest first, with `kind` set to `edited` for edits.

## Change one area and leave the rest alone

Draw the mask with a script: black, the size of the image, with the area to change in
white and no smoothing. Then:

```
edit_image(image="img_7K3M9Q2XVB4NH8TR6WDJ5YCE1A", mask="~/projects/shop/mask.png", instruction="Replace the poster on the wall with a framed map", model_tier="nb3")
```

Reuse the mask's handle from `inputs` for further tries on the same image. The mask fits
only images of its own size.

## Print size from a small image

`8k` does not take a small image, so go up in two steps and check the real size of each
result:

```
upscale_image(image="img_7K3M9Q2XVB4NH8TR6WDJ5YCE1A", resolution="2k")
upscale_image(image="img_2B8D4F6H8J0K2M4N6P8Q0R2S4T", resolution="8k", output_path="~/projects/shop/print/poster.jpg")
```

If the first result came back at about 1024x1024, run `2k` on it once more before `8k`.

## A design the user will keep editing

```
layer_image(format="svg", prompt="A square announcement card: cream background, a hand-drawn teapot in the centre, the title \"SPRING HARVEST\" above it, \"From 3 April\" below it", aspect_ratio="1:1", output_path="~/projects/shop/card/")
```

Check the spelling on the PNG preview, then hand over the SVG file: its text stays text in
a vector editor. To turn an existing picture into one, pass it as `image`. Wording and
colours are quicker to change in the SVG than with another call.

## Take a scene apart

```
layer_image(format="png", image="img_7K3M9Q2XVB4NH8TR6WDJ5YCE1A", prompt="the cup, the apple and the book", resolution="2k")
```

Show the user each layer before you build on it. For one subject only, `edit_image` on `nb3`
with `background="transparent"` is cheaper.

## Put an object into a scene

```
edit_image(image="img_7K3M9Q2XVB4NH8TR6WDJ5YCE1A", reference_images=["img_2B8D4F6H8J0K2M4N6P8Q0R2S4T"], instruction="Place the backpack from the second image on the bench in the first image, at the same scale as the person sitting there, matching the afternoon light and shadows")
```

The scene is `image`; the object comes in through `reference_images`. Describe
size, position and lighting, since the model has to blend two photos.

## Compose a new image from several references

```
generate_image(prompt="A product banner: the sneaker from the first image standing on the rock from the second image, against the sky of the third image. Photorealistic, low angle, dramatic light.", reference_images=["img_7K3M9Q2XVB4NH8TR6WDJ5YCE1A", "img_2B8D4F6H8J0K2M4N6P8Q0R2S4T", "img_4D6F8H0J2K4M6N8P0Q2R4S6T8V"], aspect_ratio="21:9", model_tier="pro")
```

Up to 3 references, or 14 with `nb3`. Several references with a demanding layout is where `pro`
pays off; tell the user it costs more.

## Style transfer from the user's own file

On a local server a file path works as a source directly:

```
edit_image(image="~/Pictures/street.jpg", reference_images=["~/Pictures/van-gogh-sample.jpg"], instruction="Repaint the first image in the style of the second image; keep the composition and the people")
```

The result's `inputs` list gives each imported file its handle; use those handles
for follow-up edits instead of the paths.

## Poster or slide with text

1. Write the exact text in the prompt, in quotes, with its place and typeface.
2. Use `nb2` with `thinking_level` `high` first; switch to `pro` if letters come out
   wrong.
3. Look at the result with `preview` `full` to check the spelling, then edit
   only the faulty part ("Correct the word 'Festval' to 'Festival'; change nothing else").

```
generate_image(prompt="A concert poster in a 1970s psychedelic style. Large wavy lettering at the top reads \"SUMMER FESTIVAL\". Below it, smaller text reads \"12-14 July, Riverside Park\". Orange, magenta and teal.", aspect_ratio="2:3", resolution="2k", thinking_level="high", preview="full")
```

## Facts from the real world

For a recognisable real place, product or event, turn on search grounding:

```
generate_image(prompt="An isometric illustration of the current skyline of Singapore's Marina Bay at night", enable_grounding=true)
```

Grounding works on `nb2`, `nb3` and `pro` and may add latency and cost on Google's side.

When the model must see what something looks like, let it search images (`nb2`, `nb3`):

```
generate_image(prompt="A detailed field-guide painting of a resplendent quetzal on a mossy branch", enable_image_search=true)
```

Show the user every link in `sources` and the `suggestions_html` of each `search`
entry next to the image: Google requires it.

## An asset with an exact size

```
generate_image(prompt="Website header: rolling tea fields at dawn, soft mist, empty sky on the right for a headline", model_tier="nb3", custom_size="1920x1080")
```

## A matching set of assets

Generate the first asset, then pass its handle as a reference for each of the
others so they share style and palette:

```
generate_image(prompt="Icon of a calendar in the same style, colours and line weight as the reference image", reference_images=["img_7K3M9Q2XVB4NH8TR6WDJ5YCE1A"], aspect_ratio="1:1", output_path="~/projects/shop/assets/icons/")
```

An `output_path` ending in `/` is a directory; the server picks the file name.

## Large batches without flooding the conversation

Inline thumbnails cost context. For many images the agent does not need to see,
use `preview` `none` and work from `images[].path` or `output_file`:

```
generate_image(prompt="Seamless tileable texture of mossy cobblestones, top-down, even lighting", n=4, preview="none", output_path="~/projects/game/textures/")
```

## Check the models before a big job

```
list_models(refresh=true)
```

`refresh` probes Gemini (free metadata calls) and shows which model ID each tier
will use, its status and the price per image. Without it, the last known status is
shown with no network call.

## Clean up

```
list_images(limit=50)
delete_images(older_than_days=14)
delete_images(older_than_days=14, dry_run=false)
```

The first `delete_images` call only reports. Show the user what would go and how
many bytes it frees; run the second only when they agree.
