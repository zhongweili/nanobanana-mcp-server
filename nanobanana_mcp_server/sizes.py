"""``custom_size``: an exact output size in pixels (Nano Banana 3).

Google's limits for ``imageConfig.imageSize`` = ``WIDTHxHEIGHT`` (checked 2026-12-12,
docs.cloud.google.com/gemini/platform/models/capabilities/image-generation and
.../gemini-image-generation-limitations): positive integers, aspect ratio 1:8 to 8:1,
area from roughly 512x512 to 2048x2048, never together with ``aspectRatio``. Up to about
1 MP is billed as 1K, above that as 2K. "Roughly" and "about" are Google's words; this
module takes 512x512, 2048x2048 and 1024x1024 as the exact bounds.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Final

from .core.exceptions import ToolCallError

MIN_PIXELS: Final = 512 * 512
MAX_PIXELS: Final = 2048 * 2048
MAX_RATIO: Final = 8
# The largest area still billed as 1K (every 1K preset is at or below it).
MAX_1K_PIXELS: Final = 1024 * 1024
_SIZE_RE: Final = re.compile(r"([0-9]{1,6})[xX]([0-9]{1,6})")


@dataclass(frozen=True)
class CustomSize:
    width: int
    height: int

    def __str__(self) -> str:
        return f"{self.width}x{self.height}"

    @property
    def billed_as(self) -> str:
        """The resolution whose price applies: ``1k`` or ``2k``."""
        return "1k" if self.width * self.height <= MAX_1K_PIXELS else "2k"


def _invalid(message: str, **details: Any) -> ToolCallError:
    return ToolCallError("invalid_argument", message,
                         details={"parameter": "custom_size", **details})


def parse_custom_size(value: str) -> CustomSize:
    """``"1920x1080"`` -> ``CustomSize``; ``invalid_argument`` outside Google's limits."""
    match = _SIZE_RE.fullmatch(value.strip())
    if match is None:
        raise _invalid(f"custom_size={value!r} is not WIDTHxHEIGHT in whole pixels, such as "
                       "'1920x1080'.", value=value)
    width, height = int(match[1]), int(match[2])
    if width == 0 or height == 0:
        raise _invalid(f"custom_size={value!r}: width and height must be above 0.", value=value)
    if max(width, height) > MAX_RATIO * min(width, height):
        raise _invalid(f"custom_size={value!r}: the aspect ratio must be between 1:{MAX_RATIO} "
                       f"and {MAX_RATIO}:1.", value=value)
    if not MIN_PIXELS <= width * height <= MAX_PIXELS:
        raise _invalid(
            f"custom_size={value!r} is {width * height} pixels; the area must be between "
            f"{MIN_PIXELS} (512x512) and {MAX_PIXELS} (2048x2048). For larger images use "
            "resolution='4k' or '8k'.",
            value=value, min_pixels=MIN_PIXELS, max_pixels=MAX_PIXELS)
    return CustomSize(width, height)


def resolve_custom_size(
    value: str | None, *, resolution: str | None, aspect_ratio: str | None
) -> CustomSize | None:
    """The parsed ``custom_size``, after checking it against the arguments it replaces.

    ``aspect_ratio`` next to it is an error, as at Google. So is any ``resolution``
    but ``1k``: ``1k`` is ``generate_image``'s default, and the tool cannot tell a
    default from the same value written out, so it counts as not given.
    """
    if value is None:
        return None
    if aspect_ratio is not None:
        raise _invalid("custom_size already sets the aspect ratio; leave aspect_ratio out.",
                       value=value, aspect_ratio=aspect_ratio)
    if resolution not in (None, "1k"):
        raise _invalid(f"custom_size replaces resolution; leave resolution={resolution!r} out.",
                       value=value, resolution=resolution)
    return parse_custom_size(value)


__all__ = ["CustomSize", "parse_custom_size", "resolve_custom_size"]
