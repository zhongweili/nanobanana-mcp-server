"""The 0.4/0.5 tool surface behind ``NANOBANANA_COMPAT=0.4`` (design 10.5).

A whole-surface switch, not extra parameters on the new tools: the server then
registers only the old ``generate_image`` (16 parameters), ``upload_file`` and
``show_output_stats``, each a thin mapping onto the 0.6 code paths (sources,
engine, store). ``maintenance`` is not part of it (design 10.5). Local profile
only; the remote profile always serves the 0.6 surface. Removed in 1.0.0.

Mapping (design 10.4):

* ``mode`` / ``input_image_path_1..3`` / ``file_id``: ``mode="auto"`` edits when
  ``file_id`` or exactly one path is given, as in 0.5. Edits go to ``run_edit``
  (first image is the one edited, the rest are references), generations to
  ``run_generate`` (every image is a reference).
* ``file_id`` takes an ``image_id`` (``upload_file`` now returns one); Gemini
  Files API IDs (``files/…``) are rejected with ``invalid_argument``.
* ``system_instruction`` is appended to the prompt; ``resolution="high"`` is 1K;
  a resolution above the tier's maximum is lowered, and ``thinking_level`` is
  dropped for tiers without it, both with a warning (0.5 ignored them silently).
* ``enable_grounding`` stays a no-op, exactly as in 0.5 (the search tool was never
  sent); real grounding is a 0.6-surface feature.
* ``return_full_image`` maps to ``preview``.
"""

import asyncio
from collections.abc import Sequence
import dataclasses
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Final

from fastmcp import Context, FastMCP
from fastmcp.tools.base import ToolResult
from mcp.types import InputRequiredResult, TextContent
from pydantic import Field

from ..core.deprecations import deprecation_notice, generate_image_deprecations
from ..core.exceptions import ToolCallError
from ..services import services_from
from ..sources import SourceResolver
from ..store import LOCAL_OWNER, is_valid_image_id
from .edit_image import run_edit
from .generate_image import _tier_literal, run_generate
from .image_common import _RES_RANK, AspectRatio, error_for, error_result

if TYPE_CHECKING:
    TierName = str

logger = logging.getLogger(__name__)

COMPAT_SURFACE: Final = "0.4"
COMPAT_TOOLS: Final = ("generate_image", "show_output_stats", "upload_file")
_RESOLUTIONS: Final = {"high": "1k", "1k": "1k", "2k": "2k", "4k": "4k"}


def _with_notices(result: ToolResult, notices: list[dict[str, str]],
                  extra: dict[str, Any] | None = None) -> ToolResult:
    """Attach legacy fields and deprecation notices to ``structured_content``."""
    if not notices and not extra:
        return result
    structured = dict(result.structured_content or {})
    if result.is_error and not structured:
        # Keep the design 3.8 error object machine-readable next to the notices.
        try:
            structured = json.loads(result.content[0].text)  # type: ignore[union-attr]
        except (ValueError, IndexError, AttributeError):
            structured = {}
    structured.update(extra or {})
    if notices:
        structured["deprecations"] = notices
    return ToolResult(content=result.content, structured_content=structured,
                      is_error=result.is_error)


def _legacy_resolution(value: str | None, max_resolution: str, warnings: list[str]) -> str:
    key = (value or "high").strip().lower()
    if key not in _RESOLUTIONS:
        raise ToolCallError("invalid_argument",
                            f"resolution must be one of {', '.join(_RESOLUTIONS)}.",
                            details={"parameter": "resolution"})
    res = _RESOLUTIONS[key]
    if _RES_RANK[res] > _RES_RANK[max_resolution]:
        warnings.append(f"resolution={res} is above this tier's maximum; used {max_resolution}.")
        res = max_resolution
    return res


def _legacy_thinking(value: str | None, supported: bool, warnings: list[str]) -> str | None:
    if not value:
        return None
    level = value.strip().lower()
    if level not in ("low", "high"):
        warnings.append(f"thinking_level={value!r} is not low or high; used 'high' (as 0.5 did).")
        level = "high"
    if not supported:
        warnings.append("thinking_level is ignored: this tier has no thinking control.")
        return None
    return level


async def run_legacy_generate(ctx: Any, *, prompt: str, n: int, negative_prompt: str | None,
                              system_instruction: str | None, paths: list[str],
                              file_id: str | None, mode: str, model_tier: str | None,
                              resolution: str | None, thinking_level: str | None,
                              aspect_ratio: str | None, output_path: str | None,
                              return_full_image: bool | None) -> ToolResult | InputRequiredResult:
    services = services_from(ctx)
    notices = generate_image_deprecations(file_id=file_id, mode=mode,
                                          system_instruction=system_instruction)
    warnings: list[str] = []
    try:
        if mode not in ("auto", "generate", "edit"):
            raise ToolCallError("invalid_argument", "mode must be 'auto', 'generate' or 'edit'.")
        handle = file_id.strip() if file_id else None
        if handle and not is_valid_image_id(handle):
            raise ToolCallError(
                "invalid_argument",
                "file_id: Gemini Files API IDs are no longer supported; pass the image_id "
                "returned by upload_file or by an earlier generate_image call.",
                details={"parameter": "file_id"})
        detected = mode
        if mode == "auto":
            detected = "edit" if handle or len(paths) == 1 else "generate"
        registry = services.model_registry()
        spec = registry.get(registry.resolve_tier(model_tier or "auto"))
        res = _legacy_resolution(resolution, spec.max_resolution, warnings)
        think = _legacy_thinking(thinking_level, spec.supports.get("thinking", False), warnings)
        full_prompt = f"{prompt}\n\n{system_instruction}" if system_instruction else prompt
        preview = (services.server_config.preview_default if return_full_image is None
                   else "full" if return_full_image else "thumbnail")
        if detected == "edit":
            if not handle and not paths:
                raise ToolCallError("invalid_argument",
                                    "Edit mode requires file_id or input_image_path_1.")
            image, refs = (handle, paths) if handle else (paths[0], paths[1:])
            if len(refs) > 2:
                raise ToolCallError("invalid_argument",
                                    "An edit takes at most 2 extra input images.")
            if negative_prompt:
                warnings.append("negative_prompt is ignored when editing.")
            result = await run_edit(
                ctx, local=True, image=image, instruction=full_prompt, reference_images=refs,
                n=n, model_tier=model_tier or "auto", resolution=res, aspect_ratio=aspect_ratio,
                thinking_level=think, preview=preview, approved_cost_usd=None,
                output_path=output_path)
        else:
            refs = [handle, *paths] if handle else list(paths)
            if len(refs) > 3:
                raise ToolCallError("invalid_argument", "At most 3 input images are accepted.")
            result = await run_generate_compat(
                ctx, prompt=full_prompt, n=n, model_tier=model_tier or "auto", resolution=res,
                aspect_ratio=aspect_ratio, reference_images=refs,
                negative_prompt=negative_prompt, thinking_level=think, preview=preview,
                output_path=output_path)
    except Exception as e:
        err = error_for(e)
        if err is None:
            raise
        logger.info("compat generate_image failed: %s", getattr(e, "code", type(e).__name__))
        return _with_notices(err, notices)
    if isinstance(result, InputRequiredResult):
        return result  # spend confirmation round (design 5.3), passed through unchanged
    extra: dict[str, Any] = {"mode": detected}
    if not result.is_error:
        sc = result.structured_content or {}
        images = sc.get("images") or []
        extra["file_paths"] = [i.get("output_file") or i.get("path") for i in images
                               if i.get("output_file") or i.get("path")]
        extra["warnings"] = [*sc.get("warnings", []), *warnings]
    return _with_notices(result, notices, extra)


async def run_generate_compat(ctx: Any, **kwargs: Any) -> ToolResult | InputRequiredResult:
    return await run_generate(ctx, local=True, enable_grounding=False, approved_cost_usd=None,
                              **kwargs)


def register_compat_generate_tool(server: FastMCP, tiers: Sequence[str] | None = None) -> None:
    """The 0.5 ``generate_image`` schema (16 parameters) on the 0.6 engine."""
    if not TYPE_CHECKING:  # the type checker sees the module-level ``str`` alias
        TierName = _tier_literal(tiers)  # noqa: N806
    path_field = Field(description="Path to an input image (png, jpg, jpeg, webp, or gif).")

    @server.tool(
        name="generate_image",
        description=(
            "0.4-compatible generate_image (NANOBANANA_COMPAT=0.4). Generates images, or "
            "edits one when mode='edit' (or, with mode='auto', when file_id or exactly one "
            "input image is given). Results carry image_id handles; file_id accepts one."
        ),
        annotations={
            "title": "Generate or edit images (0.4-compatible)",
            "readOnlyHint": False,
            "destructiveHint": False,
            "openWorldHint": True,
        },
    )
    async def generate_image(
        prompt: Annotated[str, Field(description="Image prompt (the instruction when editing).",
                                     min_length=1, max_length=8192)],
        n: Annotated[int, Field(description="Requested image count.", ge=1, le=4)] = 1,
        negative_prompt: Annotated[
            str | None, Field(description="Things to avoid.", max_length=1024)] = None,
        system_instruction: Annotated[
            str | None, Field(description="Style guidance; appended to the prompt.",
                              max_length=512)] = None,
        input_image_path_1: Annotated[str | None, path_field] = None,
        input_image_path_2: Annotated[str | None, path_field] = None,
        input_image_path_3: Annotated[str | None, path_field] = None,
        file_id: Annotated[str | None, Field(
            description="image_id (img_…) of an earlier result or upload_file.")] = None,
        mode: Annotated[str, Field(description="'auto', 'generate' or 'edit'.")] = "auto",
        model_tier: Annotated[TierName | None, Field(
            description="Model tier; 'auto' is the configured default tier.")] = "auto",
        resolution: Annotated[str | None, Field(
            description="'high' (= 1k), '1k', '2k' or '4k'.")] = "high",
        thinking_level: Annotated[str | None, Field(
            description="'low' or 'high' (tiers with thinking control).")] = None,
        enable_grounding: Annotated[bool, Field(
            description="Accepted for compatibility; no effect, as in 0.5.")] = True,
        aspect_ratio: Annotated[AspectRatio | None, Field(
            description="Output aspect ratio.")] = None,
        output_path: Annotated[str | None, Field(
            description="Also save a copy at this file (.png/.jpg/.jpeg/.webp/.gif) or "
                        "directory (ending with '/').")] = None,
        return_full_image: Annotated[bool | None, Field(
            description="Inline the full image instead of a thumbnail.")] = None,
        _ctx: Context | None = None,
    ) -> ToolResult:
        del enable_grounding  # a no-op in 0.5 too
        paths = [p for p in (input_image_path_1, input_image_path_2, input_image_path_3) if p]
        # A spend confirmation round returns an InputRequiredResult (FastMCP passes it
        # through); the annotation stays ToolResult so the 0.4 schema has no outputSchema.
        return await run_legacy_generate(  # type: ignore[return-value]
            _ctx, prompt=prompt, n=n, negative_prompt=negative_prompt,
            system_instruction=system_instruction, paths=paths, file_id=file_id, mode=mode,
            model_tier=model_tier, resolution=resolution, thinking_level=thinking_level,
            aspect_ratio=aspect_ratio, output_path=output_path,
            return_full_image=return_full_image)


async def run_upload(ctx: Any, *, path: str, display_name: str | None) -> ToolResult:
    """Import a local image into the store (no Gemini Files API) and return its image_id."""
    services = services_from(ctx)
    notices = [deprecation_notice("upload_file")]
    try:
        # A local import only (openWorldHint false): never fetch a URL, even when the
        # 0.6 tools may (NANOBANANA_ALLOW_HTTPS_SOURCES).
        policy = dataclasses.replace(services.source_policy(), allow_https=False)
        resolver = SourceResolver(services.store, policy)
        src = await asyncio.to_thread(resolver.resolve, path, "path")
    except Exception as e:
        err = error_for(e)
        if err is None:
            raise
        logger.info("compat upload_file failed: %s", getattr(e, "code", type(e).__name__))
        return _with_notices(err, notices)
    rec = src.record
    if rec is None:
        return _with_notices(error_result(
            "invalid_argument", "The image store is unavailable; nothing was imported."),
            notices)
    file_info = {
        "name": rec.image_id, "image_id": rec.image_id, "uri": rec.uri,
        "display_name": display_name, "mime_type": rec.mime_type,
        "size_bytes": rec.size_bytes, "imported": src.imported,
    }
    text = (f"Imported {path} as {rec.image_id}. Pass it as file_id here, or as image / "
            "reference_images on the 0.6 tools.")
    return ToolResult(content=[TextContent(type="text", text=text)],
                      structured_content={"success": True, "file": file_info,
                                          "deprecations": notices})


def register_compat_upload_tool(server: FastMCP) -> None:
    @server.tool(
        name="upload_file",
        description=("0.4-compatible upload_file (NANOBANANA_COMPAT=0.4): imports a local "
                     "image and returns its image_id (file.name). Nothing is sent to Google."),
        annotations={
            "title": "Import a local image (0.4-compatible)",
            "readOnlyHint": False,
            "destructiveHint": False,
            "openWorldHint": False,
        },
    )
    async def upload_file(
        path: Annotated[str, Field(description="Local image file to import.",
                                   min_length=1, max_length=512)],
        display_name: Annotated[str | None, Field(description="Optional display name.",
                                                  max_length=256)] = None,
        _ctx: Context | None = None,
    ) -> ToolResult:
        return await run_upload(_ctx, path=path, display_name=display_name)


async def run_output_stats(ctx: Any) -> ToolResult:
    """The 0.5 stats shape, computed from the store (the same data as list_images)."""
    services = services_from(ctx)
    notices = [deprecation_notice("show_output_stats")]
    store = services.store
    if store is None:
        return _with_notices(error_result(
            "invalid_argument", "The image store is unavailable."), notices)

    def query() -> tuple[int, int, list[Any]]:
        count, size = store.usage(owner=LOCAL_OWNER)
        rows, _ = store.list_page(owner=LOCAL_OWNER, limit=5)
        return count, size, rows

    count, size, rows = await asyncio.to_thread(query)
    stats = {
        "output_directory": str(store.root),
        "total_images": count,
        "total_size_bytes": size,
        "total_size_mb": round(size / (1024 * 1024), 2),
        "recent_images": [Path(r.storage_key).name for r in rows],
        "recent_image_ids": [r.image_id for r in rows],
        "deprecations": notices,
    }
    lines = [f"Output directory: {stats['output_directory']}",
             f"Total images: {count} ({stats['total_size_mb']} MB)"]
    lines += [f"- {r.image_id} {Path(r.storage_key).name}" for r in rows]
    return ToolResult(content=[TextContent(type="text", text="\n".join(lines))],
                      structured_content=stats)


def register_compat_stats_tool(server: FastMCP) -> None:
    @server.tool(
        name="show_output_stats",
        description=("0.4-compatible show_output_stats (NANOBANANA_COMPAT=0.4): image count, "
                     "size and the five newest images. Use list_images on the 0.6 surface."),
        annotations={"title": "Show output directory stats (0.4-compatible)",
                     "readOnlyHint": True, "openWorldHint": False},
    )
    async def show_output_stats(_ctx: Context | None = None) -> ToolResult:
        return await run_output_stats(_ctx)


def compat_registrations(tiers: Sequence[str] | None) -> dict[str, Any]:
    """Tool name -> register function of the compat surface."""
    return {
        "generate_image": lambda server: register_compat_generate_tool(server, tiers),
        "show_output_stats": register_compat_stats_tool,
        "upload_file": register_compat_upload_tool,
    }

