"""``edit_image`` (design 3.4): change one existing image by instruction; always a new image.

The source image is never modified (``destructiveHint`` false); every result is a
new ``image_id`` whose ``parent_ids`` are the source and reference handles. The
schema depends on the profile exactly like ``generate_image``.
"""

import asyncio
from collections.abc import Mapping, Sequence
import logging
from typing import TYPE_CHECKING, Annotated, Any

from fastmcp import Context, FastMCP
from fastmcp.tools.base import ToolResult
from fastmcp.utilities.tasks import TaskConfig
from mcp.types import InputRequiredResult
from pydantic import Field

from ..confirm import open_spend_gate
from ..core.exceptions import ToolCallError
from ..engine import InputImage
from ..nb3_inputs import check_mask_edit, check_mask_options
from ..progress import ImageProgress
from ..services import services_from
from ..sizes import resolve_custom_size
from ..sources import LOCAL, SourceResolver
from ..utils.validation_utils import validate_output_path
from .generate_image import _tier_literal, default_reference_limits, tier_field
from .image_common import (
    BACKGROUND_HELP,
    COST_HELP,
    CUSTOM_SIZE_HELP,
    MASK_HELP,
    OUTPUT_HELP,
    PREVIEW_HELP,
    RETENTION_NOTE,
    AspectRatio,
    Background,
    Preview,
    Resolution,
    ThinkingLevel,
    build_result,
    check_combination,
    client_reads_resource_links,
    error_code,
    error_for,
    optional_request,
    output_schema,
    reference_limits_text,
    source_help,
)

if TYPE_CHECKING:
    TierName = str

logger = logging.getLogger(__name__)

ANNOTATIONS = {
    "title": "Edit an image",
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": True,
}


def describe(local: bool, limits: Mapping[str, int]) -> str:
    return (
        "Change an existing image by instruction and return new image(s); the original "
        f"is never modified. The image to edit is {source_help(local)}. Extra reference "
        "images (style, objects to add) are accepted the same way, "
        f"{reference_limits_text(limits, taken=1)}. {RETENTION_NOTE}"
    )


async def run_edit(
    ctx: Any,
    *,
    local: bool,
    image: str,
    instruction: str,
    reference_images: list[str],
    n: int,
    model_tier: str,
    resolution: str | None,
    aspect_ratio: str | None,
    thinking_level: str | None,
    preview: str,
    approved_cost_usd: float | None,
    output_path: str | None = None,
    background: str = "auto",
    custom_size: str | None = None,
    mask: str | None = None,
) -> ToolResult | InputRequiredResult:
    services = services_from(ctx)
    try:
        registry = services.model_registry()
        tier = registry.resolve_tier(model_tier)
        if mask is None:
            size = resolve_custom_size(custom_size, resolution=resolution,
                                       aspect_ratio=aspect_ratio)
        else:
            size = None
        if size is not None:
            resolution = None
        price_resolution = size.billed_as if size is not None else resolution
        spec = check_combination(registry, tier, resolution=resolution,
                                 aspect_ratio=aspect_ratio, thinking_level=thinking_level,
                                 background=background, custom_size=size,
                                 mask=mask is not None, references=len(reference_images),
                                 edited=1 if mask is None else 2)
        if mask is not None:
            check_mask_options(resolution=resolution, aspect_ratio=aspect_ratio,
                               custom_size=custom_size)
        policy = services.source_policy()
        if output_path is not None:
            if not local:
                raise ToolCallError("source_not_allowed", "This server does not write files.")
            policy.check_output_path(output_path)
            validate_output_path(output_path)
        resolver = SourceResolver(services.store, policy)
        source = await asyncio.to_thread(resolver.resolve, image, "image")
        refs = await asyncio.to_thread(resolver.resolve_all, reference_images, "reference_images")
        shown_size = str(size) if size is not None else None
        masked = mask_input = None
        if mask is not None:
            masked = await asyncio.to_thread(resolver.resolve, mask, "mask")
            checked = await asyncio.to_thread(check_mask_edit, source.data, masked.data)
            mask_input = InputImage(data=checked.mask_png, mime_type="image/png")
            price_resolution, shown_size = checked.size.billed_as, str(checked.size)
        parent_ids = [r.image_id for r in (source, *refs) if r.image_id]
        request = {"n_requested": n, "resolution": resolution, "aspect_ratio": aspect_ratio,
                   "thinking_level": thinking_level, "grounding": False,
                   **optional_request(background, size)}
        if masked is not None:
            request["mask"] = True
        handle_params = {"tool": "edit_image", "requested_tier": model_tier, "model_tier": tier,
                         "model_id": None, **request, "source_id": source.image_id,
                         "reference_ids": [r.image_id for r in refs],
                         "approved_cost_usd": approved_cost_usd}
        if masked is not None:
            handle_params["mask_id"] = masked.image_id
        gate = await open_spend_gate(ctx, services, tool="edit_image", spec=spec,
                                     resolution=price_resolution, n=n,
                                     approved_cost_usd=approved_cost_usd,
                                     size=shown_size,
                                     input_images=1 + len(refs) + (masked is not None))
        if isinstance(gate, InputRequiredResult):
            return gate  # MRTR: the client asks the user and retries (design 5.3)
        try:
            result = await services.engine.edit(
                tier=tier, instruction=instruction, source=source.input_image(), n=n,
                thinking_level=thinking_level, output_path=output_path,
                handle_params=handle_params, references=[r.input_image() for r in refs],
                resolution=resolution, aspect_ratio=aspect_ratio, background=background,
                custom_size=str(size) if size is not None else None, mask=mask_input,
                parent_ids=parent_ids,
                progress=ImageProgress(ctx, n, verb="Editing"), charges=gate.charges,
            )
        except BaseException as e:
            gate.refund(e)  # what Google may have charged for stays booked
            raise
        await gate.settle(result)
        cost = await gate.cost()
        return await asyncio.to_thread(
            build_result, services, result, verb="Edited", spec=spec,
            requested_tier=model_tier, request=request, preview=preview,
            inputs=[source, *([masked] if masked is not None else []), *refs],
            local=local, cost=cost, resource_links=client_reads_resource_links(ctx), price_resolution=price_resolution,
        )
    except Exception as e:
        err = error_for(e)
        if err is None:
            raise
        logger.info(f"edit_image failed: {error_code(e)}")
        return err


def register_edit_image_tool(
    server: FastMCP,
    tiers: Sequence[str] | None = None,
    *,
    profile: str = LOCAL,
    preview_default: Preview = "thumbnail",
    task: TaskConfig | None = None,
    reference_limits: Mapping[str, int] | None = None,
) -> None:
    """Register ``edit_image`` for ``profile``; ``model_tier``'s enum comes from ``tiers``."""
    if not TYPE_CHECKING:
        TierName = _tier_literal(tiers)  # noqa: N806
    local = profile == LOCAL
    limits = reference_limits if reference_limits is not None else default_reference_limits()
    # ``task``: MCP Tasks are optional for this tool (design 5.1; see ``tasks.py``).
    decorator = server.tool(name="edit_image", description=describe(local, limits),
                            annotations=ANNOTATIONS, output_schema=output_schema(local),
                            task=task)
    image_field = Field(description=f"The image to edit: {source_help(local)}.", min_length=1)
    instr_field = Field(description="What to change, e.g. 'make the sky stormy'.",
                        min_length=1, max_length=8192)
    ref_field = Field(description="Extra reference images: "
                      f"{reference_limits_text(limits, taken=1)}. Each is {source_help(local)}.",
                      max_length=max(limits.values()) - 1)
    n_field = Field(description="Number of variants (the model may return fewer).", ge=1, le=4)
    res_field = Field(description="Output resolution; empty lets the model follow the "
                      "source image. '8k' needs nb3; 'flash' supports only '1k'.")
    ar_field = Field(description="Aspect ratio; empty keeps the model's choice. 4:1, 1:4, "
                     "8:1 and 1:8 need a tier that supports extreme ratios (nb2, nb3).")
    think_field = Field(description="Reasoning depth for tiers that support it (nb2, nb3).")
    cost_field = Field(description=COST_HELP, ge=0)
    bg_field = Field(description=BACKGROUND_HELP)
    mask_field = Field(description=f"{MASK_HELP} Given like image, as {source_help(local)}.",
                       min_length=1)
    size_field = Field(description=CUSTOM_SIZE_HELP)

    if local:

        @decorator
        async def edit_image(
            image: Annotated[str, image_field],
            instruction: Annotated[str, instr_field],
            mask: Annotated[str | None, mask_field] = None,
            reference_images: Annotated[list[str], ref_field] = [],  # noqa: B006
            n: Annotated[int, n_field] = 1,
            model_tier: Annotated[TierName, tier_field()] = "auto",
            resolution: Annotated[Resolution | None, res_field] = None,
            aspect_ratio: Annotated[AspectRatio | None, ar_field] = None,
            custom_size: Annotated[str | None, size_field] = None,
            background: Annotated[Background, bg_field] = "auto",
            thinking_level: Annotated[ThinkingLevel | None, think_field] = None,
            preview: Annotated[Preview, Field(description=PREVIEW_HELP)] = preview_default,
            approved_cost_usd: Annotated[float | None, cost_field] = None,
            output_path: Annotated[str | None, Field(description=OUTPUT_HELP)] = None,
            _ctx: Context | None = None,
        ) -> ToolResult | InputRequiredResult:
            return await run_edit(
                _ctx, local=True, image=image, instruction=instruction,
                reference_images=list(reference_images), n=n, model_tier=model_tier,
                resolution=resolution, aspect_ratio=aspect_ratio,
                thinking_level=thinking_level, preview=preview,
                approved_cost_usd=approved_cost_usd, output_path=output_path,
                background=background, custom_size=custom_size, mask=mask,
            )

    else:

        @decorator
        async def edit_image_remote(
            image: Annotated[str, image_field],
            instruction: Annotated[str, instr_field],
            mask: Annotated[str | None, mask_field] = None,
            reference_images: Annotated[list[str], ref_field] = [],  # noqa: B006
            n: Annotated[int, n_field] = 1,
            model_tier: Annotated[TierName, tier_field()] = "auto",
            resolution: Annotated[Resolution | None, res_field] = None,
            aspect_ratio: Annotated[AspectRatio | None, ar_field] = None,
            custom_size: Annotated[str | None, size_field] = None,
            background: Annotated[Background, bg_field] = "auto",
            thinking_level: Annotated[ThinkingLevel | None, think_field] = None,
            preview: Annotated[Preview, Field(description=PREVIEW_HELP)] = preview_default,
            approved_cost_usd: Annotated[float | None, cost_field] = None,
            _ctx: Context | None = None,
        ) -> ToolResult | InputRequiredResult:
            return await run_edit(
                _ctx, local=False, image=image, instruction=instruction,
                reference_images=list(reference_images), n=n, model_tier=model_tier,
                resolution=resolution, aspect_ratio=aspect_ratio,
                thinking_level=thinking_level, preview=preview,
                approved_cost_usd=approved_cost_usd, background=background,
                custom_size=custom_size, mask=mask,
            )
