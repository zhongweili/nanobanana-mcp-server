"""Deprecation notices for the 0.4 tool features that 0.6.0 removed.

0.6.0 serves them only with ``NANOBANANA_COMPAT=0.4`` (``tools/compat.py``), until
1.0.0. When a compat call uses one, the tool result carries a note in
``structured_content["deprecations"]`` and a warning is logged to stderr (never
stdout: STDIO reserves it for JSON-RPC).
"""

from __future__ import annotations

import logging
from typing import Any, Final

logger = logging.getLogger(__name__)

REMOVED_IN: Final = "0.6.0"
COMPAT_REMOVED_IN: Final = "1.0.0"

# feature -> what to use instead in 0.6.0
_REPLACEMENTS: Final[dict[str, str]] = {
    "file_id": "Pass the image_id returned by an earlier call instead of a Files API file_id.",
    "mode": "Use the separate edit_image tool for edits; generate_image only generates.",
    "system_instruction": "Put the style or tone guidance into the prompt itself.",
    "upload_file": (
        "Pass the local path directly to edit_image's image or generate_image's "
        "reference_images; no upload step is needed."
    ),
    "show_output_stats": "Use list_images: it lists image_id handles and the bytes stored.",
}

DEPRECATED_FEATURES: Final = tuple(sorted(_REPLACEMENTS))


def deprecation_notice(feature: str) -> dict[str, str]:
    """Build the notice for one deprecated feature and log it to stderr."""
    replacement = _REPLACEMENTS[feature]
    message = (
        f"'{feature}' is deprecated: removed from the default tool surface in {REMOVED_IN} "
        f"and served only with NANOBANANA_COMPAT=0.4 until {COMPAT_REMOVED_IN}. {replacement}"
    )
    logger.warning("Deprecated feature used: %s", message)
    return {
        "feature": feature,
        "removed_in": REMOVED_IN,
        "replacement": replacement,
        "message": message,
    }


def generate_image_deprecations(
    *, file_id: str | None, mode: str, system_instruction: str | None
) -> list[dict[str, str]]:
    """Notices for the deprecated generate_image parameters a call actually used.

    ``mode`` counts as used only when set to something other than its default
    ``"auto"``; ``file_id`` and ``system_instruction`` count when non-empty.
    """
    used = []
    if file_id:
        used.append("file_id")
    if mode != "auto":
        used.append("mode")
    if system_instruction:
        used.append("system_instruction")
    return [deprecation_notice(feature) for feature in used]


def with_deprecations(
    structured_content: dict[str, Any], notices: list[dict[str, str]]
) -> dict[str, Any]:
    """Attach notices to a structured result; leaves it untouched when there are none."""
    if notices:
        structured_content["deprecations"] = notices
    return structured_content
