"""What Nano Banana 3 accepts as input images for a mask edit, checked before the call.

Google's rules, read on 2026-12-12 (docs.cloud.google.com/gemini/platform/models/
capabilities/mask-edit-images): the mask is a lossless PNG with the pixel size of the
image it belongs to (EXIF orientation applied), white where the image may change and
black where it must stay, with at least one white pixel and no alpha-only masks; the
image is fully opaque, 512x512 to about 4.2 MP, 1:8 to 8:1. The result has the size of
the image: 4K and 8K are refused by Google, other sizes ignored. "About" is Google's
word; as in ``sizes.py``, 2048x2048 is the exact bound here.

Every failure is ``invalid_argument`` naming the parameter. Nothing here calls Gemini.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
import io
from typing import TYPE_CHECKING, Any, Final

from PIL import Image as PILImage
from PIL import ImageChops, ImageOps

from .core.exceptions import ToolCallError
from .sizes import MAX_PIXELS, MAX_RATIO, MIN_PIXELS, CustomSize

if TYPE_CHECKING:
    from collections.abc import Iterator

_EXIF_ORIENTATION: Final = 0x0112
_SWAPS_SIDES: Final = frozenset({5, 6, 7, 8})  # orientations that turn the image by 90 degrees
_MASK_MODES: Final = frozenset({"1", "L", "LA", "P", "PA", "RGB", "RGBA"})


def _invalid(parameter: str, message: str, **details: Any) -> ToolCallError:
    return ToolCallError("invalid_argument", message,
                         details={"parameter": parameter, **details})


@contextlib.contextmanager
def _opened(data: bytes, parameter: str) -> Iterator[PILImage.Image]:
    """The decoded image; damaged bytes (a handle's file is not re-checked) are an error."""
    try:
        with PILImage.open(io.BytesIO(data)) as im:
            yield im
    except ToolCallError:
        raise
    except Exception:
        raise _invalid(parameter, f"{parameter} is not a readable image.") from None


def _upright_size(im: PILImage.Image) -> tuple[int, int]:
    """Width and height after the EXIF orientation, which Gemini applies."""
    width, height = im.size
    turned = im.getexif().get(_EXIF_ORIENTATION) in _SWAPS_SIDES
    return (height, width) if turned else (width, height)


def _is_opaque(im: PILImage.Image) -> bool:
    if not im.has_transparency_data:
        return True
    lowest, _ = im.convert("RGBA").getchannel("A").getextrema()
    return lowest == 255


@dataclass(frozen=True)
class MaskEdit:
    """A checked mask edit: the size of the image (and result) and the mask to send."""

    size: CustomSize
    mask_png: bytes


def check_mask_options(
    *, resolution: str | None, aspect_ratio: str | None, custom_size: str | None
) -> None:
    """A mask edit keeps the size of its image, so it takes no size argument."""
    given = {"resolution": resolution, "aspect_ratio": aspect_ratio, "custom_size": custom_size}
    for parameter, value in given.items():
        if value is not None:
            hint = (" To get a larger image, pass the result to upscale_image."
                    if value in ("4k", "8k") else "")
            raise _invalid(
                "mask", f"With mask the result has the size of the image; leave "
                f"{parameter}={value!r} out.{hint}", value=value)


def check_mask_edit(image: bytes, mask: bytes) -> MaskEdit:
    """Check the image and its mask against Google's rules (blocking: decodes both)."""
    with _opened(image, "image") as im:
        width, height = _upright_size(im)
        size = CustomSize(width, height)
        if max(width, height) > MAX_RATIO * min(width, height):
            raise _invalid("image", f"image is {size}; with mask its aspect ratio must be between "
                           f"1:{MAX_RATIO} and {MAX_RATIO}:1.")
        if not MIN_PIXELS <= width * height <= MAX_PIXELS:
            raise _invalid(
                "image", f"image is {size} ({width * height} pixels); with mask it must have "
                f"between {MIN_PIXELS} (512x512) and {MAX_PIXELS} (2048x2048) pixels. Resize the "
                "image and the mask first.", min_pixels=MIN_PIXELS, max_pixels=MAX_PIXELS)
        if not _is_opaque(im):
            raise _invalid("image", "image has transparent pixels; with mask it must be fully "
                           "opaque. Flatten it onto a background first.")
    return MaskEdit(size, _checked_mask(mask, size))


def _checked_mask(mask: bytes, size: CustomSize) -> bytes:
    """The mask as an 8-bit greyscale PNG holding only 0 and 255."""
    with _opened(mask, "mask") as im:
        if im.format != "PNG":
            raise _invalid("mask", f"mask is a {im.format} image; it must be a PNG, because lossy "
                           "formats blur the edge between black and white.")
        width, height = _upright_size(im)
        if (width, height) != (size.width, size.height):
            raise _invalid("mask", f"mask is {width}x{height} but image is {size}; they must have "
                           "the same width and height.")
        if im.mode not in _MASK_MODES:
            raise _invalid("mask", f"mask has an unsupported pixel format ({im.mode}); save it as "
                           "an 8-bit black and white PNG.")
        if not _is_opaque(im):
            raise _invalid("mask", "mask has transparent pixels; draw the area to change in white "
                           "on an opaque black background instead of using transparency.")
        colour = ImageOps.exif_transpose(im).convert("RGB")
    red, green, blue = colour.split()
    levels = red.histogram()
    coloured = any(ImageChops.difference(red, other).getbbox() for other in (green, blue))
    if coloured or any(levels[1:255]):
        raise _invalid("mask", "mask must hold only pure black (0) and pure white (255) pixels; "
                       "it has other colours or grey edges. Threshold it without anti-aliasing.")
    if not levels[255]:
        raise _invalid("mask", "mask is all black; paint the area to change in white.")
    out = io.BytesIO()
    red.save(out, format="PNG")
    return out.getvalue()


__all__ = ["MaskEdit", "check_mask_edit", "check_mask_options"]
