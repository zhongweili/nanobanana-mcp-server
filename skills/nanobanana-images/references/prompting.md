# Writing prompts for the Gemini image models

The server sends your `prompt` (or `instruction`) to Gemini as written: it does
not rewrite or expand it. A good prompt is a short paragraph, not a list of tags.

## General rules

- **Describe the scene, do not list keywords.** "A ceramic mug of black coffee on a
  weathered oak table by a rainy window, soft morning light, shallow depth of
  field" works better than "mug, coffee, table, rain, bokeh, 4k".
- **Cover five things:** subject, setting, composition (framing, angle, distance),
  style (photo, watercolour, flat vector, 3D render...), and lighting or mood.
- **Text in the image goes in quotes**, with the font style and where it sits:
  `The headline "SUMMER SALE" in a bold condensed sans-serif across the top`.
  Keep rendered text short; for long or dense text use the `pro` tier.
- **Set the shape with `aspect_ratio`**, not with words like "landscape" in the
  prompt. Set the size with `resolution`.
- **For a transparent image set `background` to `transparent`** (`nb3`) and describe
  only the subject. Do not write "white background", "transparent background" or
  "checkerboard": the model may paint what you name.
- **Say what to avoid in `negative_prompt`**: "text, watermark, extra fingers".
- **Be concrete about style references**: "in the style of a 1960s travel poster,
  flat colours, visible paper grain" rather than "retro".
- **One image, one idea.** For a set of matching assets, generate one, then use
  its handle in `reference_images` for the others so they share the style.

## Templates

These replace the six MCP prompts that 0.4.x and 0.5.x registered (photorealistic
shot, logo with text, product shot, flat sticker, iterative edit instruction,
composition and style transfer). Fill in the parts in angle brackets.

### Photorealistic shot

> A photorealistic `<subject>`. Composition: `<framing and angle>`. Lighting:
> `<light source, time of day, mood>`. Camera: `<lens, depth of field, film or
> sensor look>`.

```
generate_image(prompt="A photorealistic portrait of an elderly fisherman mending a net on a pier. Composition: medium close-up, eye level, subject on the left third. Lighting: low golden-hour sun from the right, long shadows. Camera: 85mm lens, shallow depth of field, slight film grain.", aspect_ratio="4:5")
```

### Logo with text

> A modern, minimalist logo for `<brand>`. The text reads "`<exact text>`" in a
> `<font style>` font. The design is `<shapes, symbol, mood>`. Colour scheme:
> `<colours>`. Plain background.

Logos need crisp lettering: prefer `nb2` with `thinking_level` `high`, or `pro`,
and check the spelling in the result before you hand it over.

```
generate_image(prompt="A modern, minimalist logo for a bakery called Crumb & Co. The text reads \"CRUMB & CO\" in a rounded geometric sans-serif font. A simple line drawing of a wheat stalk sits above the text. Colour scheme: warm brown on cream. Plain background.", aspect_ratio="1:1", thinking_level="high")
```

### Product shot

> A high-resolution, studio-lit product photograph of `<product>` on
> `<surface or background>`. Lighting: `<setup, e.g. softbox key light and rim light>`.
> Camera angle: `<angle>`. Ultra-realistic, sharp focus on `<detail>`.

```
generate_image(prompt="A high-resolution, studio-lit product photograph of a matte black wireless earbud case, lid open, on a seamless light grey background. Lighting: large softbox from the left, thin rim light from behind. Camera angle: three-quarter view from slightly above. Ultra-realistic, sharp focus on the hinge.", resolution="2k", aspect_ratio="4:3")
```

### Flat sticker

> A kawaii-style sticker of `<character>` with `<accessory or action>`. Bold, clean
> outlines, simple cel shading, vibrant palette (`<colours>`). White background,
> thick white border around the sticker.

```
generate_image(prompt="A kawaii-style sticker of a sleepy red panda holding a cup of bubble tea. Bold, clean outlines, simple cel shading, vibrant palette (orange, cream, mint). White background, thick white border around the sticker.", negative_prompt="text, watermark")
```

With `nb3` the sticker can have a real transparent background. Leave the backdrop out:

```
generate_image(prompt="A kawaii-style sticker of a sleepy red panda holding a cup of bubble tea. Bold, clean outlines, simple cel shading, vibrant palette (orange, cream, mint), thick white border around the sticker.", model_tier="nb3", background="transparent")
```

### Iterative edit instruction

> Using the provided image, `<what to change>`. Make sure the change
> `<how it should blend>` and matches the original style, lighting and perspective.
> Keep `<what must not change>` exactly as it is.

```
edit_image(image="img_7K3M9Q2XVB4NH8TR6WDJ5YCE1A", instruction="Using the provided image, replace the coffee mug with a glass of iced tea. Make sure the glass casts a shadow consistent with the window light and matches the original style, lighting and perspective. Keep the table, the window and the framing exactly as they are.")
```

Edit in small steps: one change per call, then look at the result before the
next instruction. Large rewrites are better done as a new `generate_image`.

### Composition and style transfer

> Transform the provided image of `<subject>` into the style of `<style reference>`.
> Preserve the composition; render with `<medium, palette, texture>`.

With a reference image that carries the style:

```
edit_image(image="img_7K3M9Q2XVB4NH8TR6WDJ5YCE1A", reference_images=["img_2B8D4F6H8J0K2M4N6P8Q0R2S4T"], instruction="Transform the first image of a city street into the style of the second image. Preserve the composition of the first image; render with thick oil brush strokes and the second image's palette.")
```

The image to change is always `image`; references come after it, in the order
you list them, so refer to them as "the second image", "the third image".
