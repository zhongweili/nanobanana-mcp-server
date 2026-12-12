"""Shared pieces of the tools that make images (design 3.3, 3.4, 3.7, 3.8).

* ``check_combination``: tier capabilities come from the model registry (T5),
  never from hard-coded tier names; a mismatch is ``unsupported_combination``
  naming the tiers that do support the value.
* ``error_result`` / ``error_for``: tool execution errors (``isError: true``)
  whose text block is ``{"error": {code, message, retryable, details}}``.
* ``build_result``: text summary, one ``resource_link`` per image, then the
  ``preview`` image blocks, plus ``structuredContent`` matching ``output_schema``.
* ``client_reads_resource_links``: clients on a protocol version without
  ``resource_link`` get the URI in the text summary instead of the block.
* Descriptions depend on the profile: the remote profile never mentions paths.
"""

from __future__ import annotations

import base64
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal

from fastmcp.tools.base import ToolResult
from mcp.types import ImageContent, ResourceLink, TextContent

from ..budget import SEARCH_QUERY_USD, estimate_cost
from ..core.exceptions import (
    GeminiCallError,
    ModelUnavailableError,
    ToolCallError,
    ValidationError,
)
from ..store import SVG_MIME, PathEscapeError, make_thumbnail

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from ..engine import EngineResult
    from ..models import ModelRegistry, TierSpec
    from ..services import AppServices
    from ..sizes import CustomSize
    from ..sources import ResolvedSource

logger = logging.getLogger(__name__)

AspectRatio = Literal[
    "1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4", "9:16", "16:9", "21:9",
    "4:1", "1:4", "8:1", "1:8",
]
Resolution = Literal["1k", "2k", "4k", "8k"]
ThinkingLevel = Literal["low", "high"]
Preview = Literal["thumbnail", "full", "none"]
Background = Literal["auto", "transparent", "opaque"]

EXTREME_ASPECT_RATIOS: Final = ("4:1", "1:4", "8:1", "1:8")
_RES_RANK: Final = {"1k": 1, "2k": 2, "4k": 3, "8k": 4}
FULL_PREVIEW_LIMIT: Final = {"local": 8 * 1024 * 1024, "remote": 2 * 1024 * 1024}
# Never inlined in full, however few bytes (an 8K image is 67 MP).
FULL_PREVIEW_MAX_PIXELS: Final = 50_000_000
# ``resource_link`` content blocks entered MCP in 2025-06-18. These handshake versions
# do not define them, and a strict client rejects a result holding an unknown block.
PROTOCOLS_WITHOUT_RESOURCE_LINKS: Final = frozenset({"2024-11-05", "2025-03-26"})


# --- what the connection can read ------------------------------------------------------


def client_reads_resource_links(ctx: Any) -> bool:
    """False only when this request negotiated a protocol version without ``resource_link``.

    Background tasks, 2026-07-28 requests and calls without a request context keep the
    links: nothing there says the client cannot read them.
    """
    if getattr(ctx, "is_background_task", False):
        return True
    try:
        rc = ctx.request_context
    except (AttributeError, RuntimeError):
        return True
    version = getattr(rc, "protocol_version", None)
    return version not in PROTOCOLS_WITHOUT_RESOURCE_LINKS


# --- descriptions (profile dependent) --------------------------------------------------


def source_help(local: bool) -> str:
    if local:
        return (
            "an image_id handle (img_…) from an earlier result, an absolute or ~ file "
            "path inside the allowed directories, or an https:// URL when the server "
            "enables them. Files and URLs are imported on first use and get an image_id"
        )
    return (
        "an image_id handle (img_…) from an earlier result, or an https:// URL when "
        "the server enables them. URLs are imported on first use and get an image_id"
    )


RETENTION_NOTE: Final = (
    "Every result image gets an image_id handle that later calls accept as a source; "
    "handles stay valid until the image is deleted or the retention period set by "
    "NANOBANANA_RETENTION_DAYS ends (no expiry by default)."
)

TIER_HELP: Final = (
    "Model tier. 'auto' is the configured default tier and never upgrades on its own. "
    "Capabilities differ per tier (resolution, extreme aspect ratios, thinking_level, "
    "grounding, background, custom_size, mask, image search, number of reference images); an "
    "unsupported combination is an error naming the tiers that support it. See list_models for model IDs, capabilities and prices."
)
PREVIEW_HELP: Final = (
    "What to inline per image: 'thumbnail' (512px JPEG), 'full' (the original; falls "
    "back to thumbnails above the size limit) or 'none'."
)
COST_HELP: Final = (
    "Spend (USD) the user already approved for this call. Only needed when a call "
    "returned confirmation_required (the client cannot show a confirmation): ask the "
    "user, then retry with at least the estimated amount. It never lifts the daily or "
    "monthly spending limits."
)
BACKGROUND_HELP: Final = (
    "'transparent' returns a PNG with an alpha channel, 'opaque' forces a solid "
    "background; 'auto' (the default) leaves it to the model. nb3 only. With "
    "'transparent', describe the subject and no backdrop (no 'white background', no "
    "checkerboard)."
)
CUSTOM_SIZE_HELP: Final = (
    "Exact output size in pixels, 'WIDTHxHEIGHT' such as '1920x1080'. nb3 only. Aspect "
    "ratio 1:8 to 8:1, area between 512x512 and 2048x2048. It replaces resolution and "
    "aspect_ratio: leave both out (aspect_ratio or a resolution other than '1k' next to "
    "it is an error). Priced as 1K up to 1024x1024 pixels of area, as 2K above."
)
MASK_HELP: Final = (
    "Limits the edit to one area: a PNG with the same width and height as image, pure "
    "white where it may change and pure black where it must stay (no grey, no "
    "transparency). nb3 only. image must then be opaque and between 512x512 and 2048x2048 "
    "pixels of area; leave resolution, aspect_ratio and custom_size out, the result has the "
    "size of image. The whole result is encoded anew, so the black area keeps its content "
    "but not its exact pixel values. Still describe the change in instruction."
)
SEARCH_COST_NOTE: Final = (
    f"This includes an allowance for Google's search queries (${SEARCH_QUERY_USD:g} each); the "
    "amount booked follows the number the model makes."
)
OUTPUT_HELP: Final = (
    "Also save a copy at this local file or directory (ending with '/'). The file name "
    "must end with .png, .jpg, .jpeg, .webp or .gif; existing files are never "
    "overwritten (a numbered name is used); must be inside the allowed directories."
)


def reference_limits_text(limits: Mapping[str, int], *, taken: int = 0) -> str:
    """``up to 3 (nb2, pro, flash) or 14 (nb3)``; ``taken`` images are already spoken for."""
    by_limit: dict[int, list[str]] = {}
    for tier, limit in limits.items():
        by_limit.setdefault(max(0, limit - taken), []).append(tier)
    if len(by_limit) == 1:
        return f"up to {next(iter(by_limit))}"
    return "up to " + " or ".join(
        f"{limit} ({', '.join(tiers)})" for limit, tiers in sorted(by_limit.items()))


# --- capability checks -------------------------------------------------------------------


def _unsupported(spec: TierSpec, parameter: str, value: Any, tiers: list[str]) -> ToolCallError:
    where = f"Supported by: {', '.join(tiers)}." if tiers else "No configured tier supports it."
    return ToolCallError(
        "unsupported_combination",
        f"Tier '{spec.name}' does not support {parameter}={value!r}. {where}",
        details={"tier": spec.name, "parameter": parameter, "value": value,
                 "supported_tiers": tiers},
    )


def check_combination(
    registry: ModelRegistry,
    tier: str,
    *,
    resolution: str | None = None,
    aspect_ratio: str | None = None,
    thinking_level: str | None = None,
    grounding: bool = False,
    background: str | None = None,
    custom_size: CustomSize | None = None,
    image_search: bool = False,
    mask: bool = False,
    references: int = 0,
    edited: int = 0,
) -> TierSpec:
    """The tier's spec, or ``unsupported_combination`` for the first unsupported value.

    ``edited`` counts the image to edit and its mask: they share the tier's
    ``max_reference_images`` with the ``references``.
    """
    spec = registry.get(tier)
    specs = list(registry.tiers.values())
    if resolution and _RES_RANK[resolution] > _RES_RANK[spec.max_resolution]:
        raise _unsupported(spec, "resolution", resolution, [
            t.name for t in specs if _RES_RANK[t.max_resolution] >= _RES_RANK[resolution]])
    checks = (
        ("aspect_ratio", aspect_ratio if aspect_ratio in EXTREME_ASPECT_RATIOS else None,
         "extreme_aspect"),
        ("thinking_level", thinking_level, "thinking"),
        ("enable_grounding", True if grounding else None, "grounding"),
        ("background", background if background != "auto" else None, "background"),
        ("custom_size", str(custom_size) if custom_size else None, "custom_size"),
        ("enable_image_search", True if image_search else None, "image_search"),
        ("mask", True if mask else None, "mask"),
    )
    for parameter, value, key in checks:
        if value is not None and not spec.supports.get(key, False):
            raise _unsupported(spec, parameter, value,
                               [t.name for t in specs if t.supports.get(key, False)])
    if custom_size is not None:  # a registry may cap a tier below 2K
        rank = _RES_RANK[custom_size.billed_as]
        if rank > _RES_RANK[spec.max_resolution]:
            raise _unsupported(spec, "custom_size", str(custom_size), [
                t.name for t in specs
                if t.supports.get("custom_size", False) and _RES_RANK[t.max_resolution] >= rank])
    limit = spec.max_reference_images - edited
    if references > limit:
        able = [t.name for t in specs if t.max_reference_images - edited >= references]
        where = f"Supported by: {', '.join(able)}." if able else "No configured tier takes more."
        raise ToolCallError(
            "unsupported_combination",
            f"Tier '{spec.name}' takes at most {limit} reference_images, got {references}. "
            f"{where}",
            details={"tier": spec.name, "parameter": "reference_images", "value": references,
                     "limit": limit, "supported_tiers": able},
        )
    return spec


def optional_request(background: str, size: CustomSize | None) -> dict[str, Any]:
    """The entries of a result's ``request`` that appear only when the call set them."""
    request: dict[str, Any] = {}
    if size is not None:
        request["custom_size"] = str(size)
    if background != "auto":
        request["background"] = background
    return request


# --- errors --------------------------------------------------------------------------------


def error_result(code: str, message: str, *, retryable: bool = False,
                 details: dict[str, Any] | None = None) -> ToolResult:
    payload = {"error": {"code": code, "message": message, "retryable": retryable,
                         "details": details or {}}}
    text = json.dumps(payload, ensure_ascii=False, default=str)
    return ToolResult(content=[TextContent(type="text", text=text)], is_error=True)


def error_for(exc: BaseException) -> ToolResult | None:
    """The design 3.8 error result for ``exc``; None for unexpected errors (re-raised)."""
    if isinstance(exc, ToolCallError):
        return error_result(exc.code, exc.message, retryable=exc.retryable, details=exc.details)
    if isinstance(exc, ModelUnavailableError):
        return error_result(exc.code, str(exc), details=exc.details)
    if isinstance(exc, GeminiCallError):
        details: dict[str, Any] = {}
        for attr in ("status", "reason", "finish_reason"):
            if getattr(exc, attr, None) is not None:
                details[attr] = getattr(exc, attr)
        return error_result(exc.code, str(exc), retryable=exc.retryable, details=details)
    if isinstance(exc, ValidationError):
        return error_result("invalid_argument", str(exc))
    return None


def error_code(exc: BaseException) -> str:
    return getattr(exc, "code", None) or type(exc).__name__


def search_booked_note(queries: int) -> str:
    """``cost.note`` of a call that could search: what of the booked amount is searches."""
    if not queries:
        return "The model made no search queries, so none are included."
    noun = "query" if queries == 1 else "queries"
    return f"Includes {queries} search {noun} at ${SEARCH_QUERY_USD:g} each."


# --- output schema -----------------------------------------------------------------------------


def _nullable(kind: str) -> dict[str, Any]:
    return {"type": [kind, "null"]}


def output_schema(local: bool) -> dict[str, Any]:
    """``structuredContent`` of the tools that make images (design 3.7); ``path`` only in the local profile."""
    image: dict[str, Any] = {
        "image_id": _nullable("string"),
        "uri": _nullable("string"),
        "mime_type": {"type": "string"},
        "width": _nullable("integer"),
        "height": _nullable("integer"),
        "size_bytes": _nullable("integer"),
        "kind": {"type": "string", "enum": ["generated", "edited", "imported"]},
        "parent_ids": {"type": "array", "items": {"type": "string"}},
        "created_at": _nullable("string"),
        "expires_at": _nullable("string"),
        "download_url": _nullable("string"),
    }
    if local:
        image["path"] = _nullable("string")
        image["output_file"] = _nullable("string")
    obj = {"type": "object"}
    return {
        "type": "object",
        "properties": {
            "images": {"type": "array",
                       "items": {**obj, "properties": image, "required": sorted(image)}},
            "model": {**obj, "properties": {
                "tier": {"type": "string"}, "model_id": {"type": "string"},
                "requested_tier": {"type": "string"}, "fallback_from": _nullable("string"),
            }, "required": ["tier", "model_id", "requested_tier", "fallback_from"]},
            "request": {**obj, "properties": {
                "n_requested": {"type": "integer"}, "n_returned": {"type": "integer"},
                "resolution": _nullable("string"), "aspect_ratio": _nullable("string"),
                "thinking_level": _nullable("string"), "grounding": {"type": "boolean"},
                # Present only when the call set them.
                "custom_size": {"type": "string"}, "background": {"type": "string"},
                "image_search": {"type": "boolean"}, "mask": {"type": "boolean"},
            }},
            "cost": {**obj, "properties": {
                "estimated_usd": _nullable("number"), "confirmed": {"type": "boolean"},
                "budget_remaining_usd": _nullable("number"), "note": {"type": "string"},
            }},
            # Present only with enable_image_search: one entry per response that searched.
            "search": {"type": "array", "items": {**obj, "properties": {
                "image_ids": {"type": "array", "items": _nullable("string")},
                "queries": {"type": "array", "items": {"type": "string"}},
                "sources": {"type": "array", "items": {**obj, "properties": {
                    "title": {"type": "string"}, "url": {"type": "string"},
                }}},
                "suggestions_html": _nullable("string"),
            }}},
            "inputs": {"type": "array", "items": {**obj, "properties": {
                "source": {"type": "string"}, "image_id": _nullable("string"),
                "imported": {"type": "boolean"},
            }}},
            "warnings": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["images", "model", "request", "cost", "inputs", "warnings"],
    }


# --- result ------------------------------------------------------------------------------------


def _mime(meta: dict[str, Any]) -> str:
    return str(meta.get("mime_type") or meta.get("result_mime_type") or "image/png")


def _image_object(services: AppServices, meta: dict[str, Any], local: bool) -> dict[str, Any]:
    store = services.store
    image_id = meta.get("image_id")
    rec = store.get(image_id) if store is not None and image_id else None
    obj: dict[str, Any] | None = None
    if rec is not None and store is not None:
        try:
            obj = store.image_object(rec)
        except PathEscapeError:
            obj = None
    if obj is None:
        obj = {
            "image_id": image_id, "uri": meta.get("uri"),
            "mime_type": _mime(meta),
            "width": meta.get("width"), "height": meta.get("height"),
            "size_bytes": meta.get("size_bytes"),
            "kind": "edited" if meta.get("type") == "edit" else "generated",
            "parent_ids": list(meta.get("parent_ids") or []),
            "created_at": None, "expires_at": None,
            "path": meta.get("full_path"), "download_url": None,
        }
    if local:
        obj["output_file"] = meta.get("full_path") if meta.get("output_path_used") else None
    else:
        obj.pop("path", None)
    obj.update(meta.get("result_fields") or {})  # layer_image only
    return obj


def _original_bytes(services: AppServices, meta: dict[str, Any]) -> tuple[bytes, str] | None:
    store, image_id = services.store, meta.get("image_id")
    if store is not None and image_id:
        found = store.read_image(image_id)
        if found is not None:
            return found
    path = meta.get("full_path")
    if not path:
        return None
    try:
        return Path(path).read_bytes(), _mime(meta)
    except (OSError, TypeError):
        return None


def _thumbnail(services: AppServices, meta: dict[str, Any]) -> bytes | None:
    store, image_id = services.store, meta.get("image_id")
    if store is not None and image_id:
        thumb = store.read_thumbnail(image_id)
        if thumb is not None:
            return thumb
    original = _original_bytes(services, meta)
    if original is None:
        return None
    try:
        return make_thumbnail(original[0])
    except Exception as e:
        logger.warning(f"Cannot make a thumbnail: {e}")
        return None


def _preview_blocks(services: AppServices, metas: list[dict[str, Any]], preview: str,
                    local: bool, warnings: list[str]) -> list[ImageContent]:
    # An SVG is megabytes of text no client shows inline; its PNG preview is next to it.
    metas = [m for m in metas if _mime(m) != SVG_MIME]
    if preview == "none":
        return []
    if preview == "full" and any((m.get("width") or 0) * (m.get("height") or 0)
                                 > FULL_PREVIEW_MAX_PIXELS for m in metas):
        warnings.append("preview='full' does not inline an image this large; a thumbnail was "
                        "inlined instead. Read the original from the resource link.")
    elif preview == "full":
        configured = services.server_config.full_preview_max_bytes
        limit = (configured if configured is not None
                 else FULL_PREVIEW_LIMIT["local" if local else "remote"])
        originals = [_original_bytes(services, m) for m in metas]
        present = [o for o in originals if o is not None]
        total = sum(len(data) for data, _ in present)
        if total <= limit and len(present) == len(originals):
            return [ImageContent(type="image", data=base64.b64encode(data).decode(),
                                 mime_type=mime) for data, mime in present if data]
        warnings.append(
            f"preview='full' would inline {total} bytes (limit {limit}); "
            "thumbnails were inlined instead. Read the originals from the resource links."
        )
    blocks = []
    for meta in metas:
        thumb = _thumbnail(services, meta)
        if thumb is not None:
            blocks.append(ImageContent(type="image", data=base64.b64encode(thumb).decode(),
                                       mime_type="image/jpeg"))
    return blocks


def _search_entries(result: EngineResult) -> list[dict[str, Any]]:
    """What Google requires to be shown next to images made with Google Image Search."""
    entries = []
    for response_index, search in sorted(result.search.items()):
        ids = [m.get("image_id") for m in result.metadata
               if m.get("response_index") == response_index]
        if ids:
            entries.append({
                "image_ids": ids, "queries": list(search.queries),
                "sources": [{"title": title, "url": url} for title, url in search.sources],
                "suggestions_html": search.suggestions_html,
            })
    return entries


def _search_lines(entries: list[dict[str, Any]]) -> list[str]:
    lines = []
    for entry in entries:
        names = ", ".join(i or "(no handle)" for i in entry["image_ids"])
        lines.append(f"Google Image Search was used for {names}. Show the user these source links"
                     + (" and the search suggestions (search[].suggestions_html)."
                        if entry["suggestions_html"] else "."))
        lines.extend(f"Source: {s['title']} {s['url']}" for s in entry["sources"])
        if entry["queries"]:
            lines.append(f"Search queries: {'; '.join(entry['queries'])}")
    return lines


def _layer_text(obj: dict[str, Any]) -> str:
    """What one file of a ``layer_image`` result is, for its line of the summary."""
    if obj["role"] == "svg":
        return " layered SVG"
    if obj["role"] == "preview":
        return " flattened PNG preview"
    box = obj["alpha_box"]
    where = (f"visible {box['width']}x{box['height']} at {box['x']},{box['y']}" if box
             else "fully transparent")
    return f" layer {obj['layer']}{' (back)' if obj['layer'] == 0 else ''}, {where}"


def build_result(
    services: AppServices,
    result: EngineResult,
    *,
    verb: str,
    spec: TierSpec,
    requested_tier: str,
    request: dict[str, Any],
    preview: str,
    inputs: Sequence[ResolvedSource],
    local: bool,
    cost: dict[str, Any] | None = None,
    resource_links: bool = True,
    price_resolution: str | None = None,
) -> ToolResult:
    """Blocking (reads files): run it in a thread. ``cost`` comes from the spend gate.

    ``resource_links`` false (see ``client_reads_resource_links``) leaves the link blocks
    out and writes each image's URI on its line of the text summary. ``price_resolution``
    prices the images when there is no ``cost``.
    """
    metas = result.metadata
    warnings = list(result.warnings)
    if result.errors:
        first = result.errors[0]
        warnings.append(
            f"{len(result.errors)} of {result.requested} request(s) failed "
            f"({error_code(first)}: {first})."
        )
    images = [_image_object(services, m, local) for m in metas]
    previews = _preview_blocks(services, metas, preview, local, warnings)

    noun = "image" if len(images) == 1 else "images"
    lines = [f"{verb} {len(images)} {noun} with tier {result.tier} ({result.model_id})."]
    for obj in images:
        size = f"{obj.get('width')}x{obj.get('height')}"
        line = f"{obj.get('image_id') or '(no handle)'} {size}"
        if obj.get("role"):
            line += _layer_text(obj)
        if not resource_links and obj.get("uri"):
            line += f" {obj['uri']}"
        if local and obj.get("path"):
            line += f" {obj['path']}"
        if local and obj.get("output_file"):
            line += f" (copy: {obj['output_file']})"
        lines.append(line)
    for src in inputs:
        if src.imported:
            lines.append(f"Imported {src.source} as {src.image_id}.")
    searches = _search_entries(result)
    lines.extend(_search_lines(searches))
    lines.extend(f"Warning: {w}" for w in warnings)

    content: list[Any] = [TextContent(type="text", text="\n".join(lines))]
    if not resource_links:
        # structuredContent entered MCP in the same version as resource_link: without it
        # these clients would never get the suggestions the user has to see.
        content.extend(TextContent(type="text", text=s["suggestions_html"])
                       for s in searches if s["suggestions_html"])
    for obj in images:
        if resource_links and obj.get("uri"):
            content.append(ResourceLink(type="resource_link", uri=obj["uri"],
                                        name=obj["image_id"], mime_type=obj["mime_type"],
                                        size=obj.get("size_bytes")))
    content.extend(previews)

    structured = {
        "images": images,
        "model": {"tier": result.tier, "model_id": result.model_id,
                  "requested_tier": requested_tier, "fallback_from": result.fallback_from},
        "request": {**request, "n_returned": len(images)},
        "cost": cost or {"estimated_usd": estimate_cost(spec, price_resolution, len(images)),
                         "confirmed": False, "budget_remaining_usd": None},
        "inputs": [src.as_dict() for src in inputs],
        "warnings": warnings,
    }
    if request.get("image_search"):
        structured["search"] = searches
    return ToolResult(content=content, structured_content=structured)
