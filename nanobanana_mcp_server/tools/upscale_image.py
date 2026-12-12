"""``upscale_image``: enlarge one image to 2K, 4K or 8K with Nano Banana 3 (decision D034).

Always tier ``nb3``, the only model that upscales, and no prompt: the request holds the
image alone. Sources, spend guard, storage and result are those of ``edit_image``, except
that the booked cost comes from the token counts Gemini returns, when it returns them.
"""

import asyncio
from dataclasses import replace
import logging
from typing import Annotated, Any, Final, Literal

from fastmcp import Context, FastMCP
from fastmcp.tools.base import ToolResult
from fastmcp.utilities.tasks import TaskConfig
from mcp.types import InputRequiredResult
from pydantic import Field

from ..budget import usage_cost
from ..confirm import open_spend_gate
from ..core.exceptions import ToolCallError
from ..nb3_inputs import UPSCALE_MAX_PIXELS, check_upscale_input
from ..progress import ImageProgress
from ..services import services_from
from ..sources import LOCAL, SourceResolver
from ..utils.validation_utils import validate_output_path
from .image_common import (
    COST_HELP,
    OUTPUT_HELP,
    PREVIEW_HELP,
    RETENTION_NOTE,
    Preview,
    build_result,
    check_combination,
    client_reads_resource_links,
    error_code,
    error_for,
    output_schema,
    source_help,
)

logger = logging.getLogger(__name__)

TIER: Final = "nb3"
UpscaleResolution = Literal["2k", "4k", "8k"]

ANNOTATIONS = {
    "title": "Upscale an image",
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": True,
}


def describe(local: bool) -> str:
    return (
        "Enlarge an existing image to 2K, 4K or 8K without changing what it shows, and return "
        "a new image; the original is never modified. Takes no prompt: use edit_image to "
        "change the picture. Always uses Nano Banana 3 (tier nb3). The image is "
        f"{source_help(local)}. The result can be smaller than the resolution asked for (a "
        "512x512 source asked to 2k came back as 1024x1024): read its real width and height "
        f"from the result. {RETENTION_NOTE}"
    )


async def run_upscale(
    ctx: Any,
    *,
    local: bool,
    image: str,
    resolution: str,
    preview: str,
    approved_cost_usd: float | None,
    output_path: str | None = None,
) -> ToolResult | InputRequiredResult:
    services = services_from(ctx)
    try:
        spec = check_combination(services.model_registry(), TIER, resolution=resolution)
        policy = services.source_policy()
        if output_path is not None:
            if not local:
                raise ToolCallError("source_not_allowed", "This server does not write files.")
            policy.check_output_path(output_path)
            validate_output_path(output_path)
        # Upscaling takes larger images than editing does, from a file as well as by handle.
        resolver = SourceResolver(services.store, replace(
            policy, max_pixels=UPSCALE_MAX_PIXELS, max_bytes=policy.max_handle_bytes))
        source = await asyncio.to_thread(resolver.resolve, image, "image")
        await asyncio.to_thread(check_upscale_input, source.data, resolution)
        request = {"n_requested": 1, "resolution": resolution, "aspect_ratio": None,
                   "thinking_level": None, "grounding": False}
        handle_params = {"tool": "upscale_image", "model_tier": spec.name, "model_id": None,
                         **request, "source_id": source.image_id,
                         "approved_cost_usd": approved_cost_usd}
        gate = await open_spend_gate(ctx, services, tool="upscale_image", spec=spec,
                                     resolution=resolution, n=1,
                                     approved_cost_usd=approved_cost_usd,
                                     input_images=1)
        if isinstance(gate, InputRequiredResult):
            return gate  # MRTR: the client asks the user and retries (design 5.3)
        try:
            result = await services.engine.upscale(
                tier=spec.name, source=source.input_image(), resolution=resolution,
                output_path=output_path, handle_params=handle_params,
                parent_ids=[source.image_id] if source.image_id else [],
                progress=ImageProgress(ctx, 1, verb="Upscaling"), charges=gate.charges,
            )
        except BaseException as e:
            gate.refund(e)  # what Google may have charged for stays booked
            raise
        await gate.settle(result, actual_usd=usage_cost(spec, result.usage.get(1)))
        cost = await gate.cost()
        return await asyncio.to_thread(
            build_result, services, result, verb="Upscaled", spec=spec, requested_tier=TIER,
            request=request, preview=preview, inputs=[source], local=local, cost=cost,
            resource_links=client_reads_resource_links(ctx), price_resolution=resolution,
        )
    except Exception as e:
        err = error_for(e)
        if err is None:
            raise
        logger.info(f"upscale_image failed: {error_code(e)}")
        return err


def register_upscale_image_tool(
    server: FastMCP,
    *,
    profile: str = LOCAL,
    preview_default: Preview = "thumbnail",
    task: TaskConfig | None = None,
) -> None:
    """Register ``upscale_image`` for ``profile``."""
    local = profile == LOCAL
    decorator = server.tool(name="upscale_image", description=describe(local),
                            annotations=ANNOTATIONS, output_schema=output_schema(local), task=task)
    image_field = Field(description=f"The image to enlarge: {source_help(local)}.", min_length=1)
    res_field = Field(description="Target resolution; it must not be below the size of the image. "
                      "'8k' needs an image of more than 2048x1024 pixels of area or a side of at "
                      "least 4096: upscale a smaller one to '2k' first, then that result to '8k'.")
    cost_field = Field(description=COST_HELP, ge=0)

    if local:

        @decorator
        async def upscale_image(
            image: Annotated[str, image_field],
            resolution: Annotated[UpscaleResolution, res_field] = "2k",
            preview: Annotated[Preview, Field(description=PREVIEW_HELP)] = preview_default,
            approved_cost_usd: Annotated[float | None, cost_field] = None,
            output_path: Annotated[str | None, Field(description=OUTPUT_HELP)] = None,
            _ctx: Context | None = None,
        ) -> ToolResult | InputRequiredResult:
            return await run_upscale(
                _ctx, local=True, image=image, resolution=resolution, preview=preview,
                approved_cost_usd=approved_cost_usd, output_path=output_path,
            )

    else:

        @decorator
        async def upscale_image_remote(
            image: Annotated[str, image_field],
            resolution: Annotated[UpscaleResolution, res_field] = "2k",
            preview: Annotated[Preview, Field(description=PREVIEW_HELP)] = preview_default,
            approved_cost_usd: Annotated[float | None, cost_field] = None,
            _ctx: Context | None = None,
        ) -> ToolResult | InputRequiredResult:
            return await run_upscale(
                _ctx, local=False, image=image, resolution=resolution, preview=preview,
                approved_cost_usd=approved_cost_usd,
            )
