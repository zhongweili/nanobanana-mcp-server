"""Layered output of Nano Banana 3: the prompts sent, and what is read off each layer.

Google's pages, read on 2026-12-12 (docs.cloud.google.com/gemini/platform/models/capabilities/),
checked against the live probe T-P11-020 of the same day:

* ``svg-layering``: ``imageConfig.task`` = ``SVG_LAYERING``, from a prompt or a PNG, JPEG or
  WebP image (a GIF makes the service leave the SVG out). Answers an SVG with live text and
  embedded raster layers (2K at most) and a flattened PNG preview; either can be missing.
* ``transparent-images#decompose-layers``: no task, only a prompt; ``background`` is left
  unset (``TRANSPARENT`` would cut holes into the bottom layer) and thinking is HIGH. Answers
  one opaque background (a JPEG in the probe) and transparent PNGs, back to front. Nothing
  names a layer, the number is not promised, and the probe got one layer moved and enlarged.

Both need a client timeout of at least 300 s.
"""

from __future__ import annotations

import io
from typing import Any, Final

from PIL import Image as PILImage

# One attempt of a layering request is never cut off earlier than this.
LAYER_TIMEOUT_SECONDS: Final = 300.0

_SVG_PARTS: Final = (
    "an inpainted background, movable foreground object layers, and live editable text using "
    "Google Fonts"
)
SVG_FROM_PROMPT: Final = f"Create a layered SVG graphic with {_SVG_PARTS}."
SVG_FROM_IMAGE: Final = f"Convert this image into an editable layered SVG with {_SVG_PARTS}."
DECOMPOSE: Final = (
    "Decompose this scene into separate raster layers in back-to-front order: first return one "
    "opaque inpainted background plate with the foreground subjects removed, then return each "
    "foreground subject as its own separate image with a transparent background, preserving "
    "canvas alignment."
)


def layer_prompt(fmt: str, prompt: str | None, *, has_image: bool) -> str:
    """The text sent to the model: Google's wording, then what the caller asked for."""
    if fmt == "png":
        return f"{DECOMPOSE} Foreground subjects to separate: {prompt}" if prompt else DECOMPOSE
    base = SVG_FROM_IMAGE if has_image else SVG_FROM_PROMPT
    return f"{base}\n\n{prompt}" if prompt else base


def alpha_box(data: bytes) -> dict[str, int] | None:
    """The smallest rectangle holding every pixel that is not fully transparent.

    The whole canvas for an image without transparency, None when nothing is visible.
    """
    with PILImage.open(io.BytesIO(data)) as im:
        box = (im.convert("RGBA").getchannel("A").getbbox() if im.has_transparency_data
               else (0, 0, *im.size))
    if box is None:
        return None
    left, top, right, bottom = box
    return {"x": left, "y": top, "width": right - left, "height": bottom - top}


def layer_fields(fmt: str, position: int, data: bytes, *, svg: bool) -> dict[str, Any]:
    """What ``layer_image`` reports about one returned file (``position`` counts from 0)."""
    if fmt == "svg":
        return {"role": "svg" if svg else "preview", "layer": None, "alpha_box": None}
    return {"role": "layer", "layer": position, "alpha_box": alpha_box(data)}


__all__ = ["LAYER_TIMEOUT_SECONDS", "alpha_box", "layer_fields", "layer_prompt"]
