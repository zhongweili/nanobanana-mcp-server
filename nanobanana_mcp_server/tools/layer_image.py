"""``layer_image``: a picture as editable layers, with Nano Banana 3 (decision D034).

``format="svg"`` draws a layered SVG from a prompt, an image or both; ``format="png"`` splits
an image into a background and transparent foreground layers. Always tier ``nb3``. Sources,
spend guard and storage are those of ``edit_image``, with two differences: the number of
images is the model's choice, so the estimate assumes 8 and the booked cost comes from the
token counts; and a call writes several files, so ``output_path`` is a directory.
"""

import asyncio
import logging
import os
from pathlib import Path
from typing import Annotated, Any, Final, Literal

from fastmcp import Context, FastMCP
from fastmcp.tools.base import ToolResult
from fastmcp.utilities.tasks import TaskConfig
from mcp.types import InputRequiredResult
from pydantic import Field

from ..budget import layer_price, usage_cost
from ..confirm import open_spend_gate
from ..core.exceptions import ToolCallError
from ..layers import layer_prompt
from ..progress import ImageProgress
from ..services import services_from
from ..sources import LOCAL, SourceResolver
from ..utils.validation_utils import validate_output_path
from .image_common import (
    COST_HELP,
    PREVIEW_HELP,
    RETENTION_NOTE,
    AspectRatio,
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
LayerFormat = Literal["svg", "png"]
LayerResolution = Literal["1k", "2k"]

ANNOTATIONS = {
    "title": "Make a layered SVG or split an image into layers",
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": True,
}

COST_NOTE: Final = ("The number of layers is the model's choice and each is billed as an image: "
                    "this assumes 8, and the amount booked follows what comes back.")


def describe(local: bool) -> str:
    return (
        "Make a picture as separate layers. format='svg' returns one layered SVG with live, "
        "editable text and embedded images, drawn from prompt or converted from image, plus a "
        "flattened PNG preview. format='png' splits image into a background with the subjects "
        "removed and one transparent PNG per subject, listed back to front. The order is all "
        "that is guaranteed for PNG layers: their number varies and a layer can be moved or "
        "resized against the original, so check alpha_box and look at the result before "
        "stacking them. The original image is never modified. Always uses Nano Banana 3 (tier "
        "nb3), takes half a minute to several minutes, and costs several images. The SVG is "
        "never inlined: read it from its resource link"
        f"{' or its local file' if local else ''}. Showing it fetches its fonts from Google "
        "Fonts. Other tools do not accept the SVG as a source; give them the PNG preview. "
        f"{RETENTION_NOTE}"
    )


def layer_output_schema(local: bool) -> dict[str, Any]:
    """``output_schema`` plus what each returned file is."""
    schema = output_schema(local)
    image = schema["properties"]["images"]["items"]
    image["properties"].update({
        "role": {"type": "string", "enum": ["svg", "preview", "layer"]},
        "layer": {"type": ["integer", "null"]},  # 0 is the back; null unless role is layer
        "alpha_box": {"type": ["object", "null"], "properties": {
            key: {"type": "integer"} for key in ("x", "y", "width", "height")}},
    })
    image["required"] = sorted(image["properties"])
    schema["properties"]["request"]["properties"]["format"] = {"type": "string"}
    return schema


def _invalid(parameter: str, message: str) -> ToolCallError:
    return ToolCallError("invalid_argument", message, details={"parameter": parameter})


def check_arguments(fmt: str, *, image: str | None, prompt: str | None,
                    aspect_ratio: str | None) -> None:
    """The combinations of arguments that make no sense, before anything is read or sent."""
    if fmt == "png":
        if image is None:
            raise _invalid("image", "format='png' splits an existing picture: give image.")
        if aspect_ratio is not None:
            raise _invalid("aspect_ratio", "With format='png' the layers follow image; leave "
                           f"aspect_ratio={aspect_ratio!r} out.")
    elif image is None and prompt is None:
        raise _invalid("prompt", "format='svg' needs prompt (what to draw), image (what to "
                       "convert) or both.")


async def run_layer(
    ctx: Any,
    *,
    local: bool,
    fmt: str,
    image: str | None,
    prompt: str | None,
    resolution: str,
    aspect_ratio: str | None,
    preview: str,
    approved_cost_usd: float | None,
    output_path: str | None = None,
) -> ToolResult | InputRequiredResult:
    services = services_from(ctx)
    try:
        prompt = (prompt or "").strip() or None
        check_arguments(fmt, image=image, prompt=prompt, aspect_ratio=aspect_ratio)
        spec = check_combination(services.model_registry(), TIER, resolution=resolution,
                                 aspect_ratio=aspect_ratio)
        policy = services.source_policy()
        if output_path is not None:
            if not local:
                raise ToolCallError("source_not_allowed", "This server does not write files.")
            policy.check_output_path(output_path)
            if not output_path.endswith(("/", os.sep)) \
                    and not Path(output_path).expanduser().is_dir():
                raise _invalid("output_path", "layer_image writes several files: output_path must "
                               "be a directory (an existing one, or ending with '/').")
            validate_output_path(output_path)
        source = None
        if image is not None:
            resolver = SourceResolver(services.store, policy)
            source = await asyncio.to_thread(resolver.resolve, image, "image")
            if fmt == "svg" and source.mime_type == "image/gif":
                raise _invalid("image", "format='svg' converts PNG, JPEG and WebP images; from a "
                               "GIF Gemini makes no SVG. Save it as a PNG first.")
        sources = [] if source is None else [source]
        parent_ids = [s.image_id for s in sources if s.image_id]
        request = {"n_requested": 1, "format": fmt, "resolution": resolution,
                   "aspect_ratio": aspect_ratio,
                   "thinking_level": "high" if fmt == "png" else None, "grounding": False}
        handle_params = {"tool": "layer_image", "model_tier": spec.name, "model_id": None,
                         **request, "source_id": parent_ids[0] if parent_ids else None,
                         "approved_cost_usd": approved_cost_usd}
        sent = layer_prompt(fmt, prompt, has_image=source is not None)
        gate = await open_spend_gate(
            ctx, services, tool="layer_image", spec=spec, resolution=resolution, n=1,
            approved_cost_usd=approved_cost_usd, note=COST_NOTE,
            unit_usd=layer_price(spec, resolution, input_images=len(sources), prompt=sent))
        if isinstance(gate, InputRequiredResult):
            return gate  # MRTR: the client asks the user and retries (design 5.3)
        try:
            result = await services.engine.layer(
                tier=spec.name, fmt=fmt, resolution=resolution, prompt=prompt,
                source=None if source is None else source.input_image(),
                aspect_ratio=aspect_ratio, output_path=output_path, handle_params=handle_params,
                parent_ids=parent_ids, progress=ImageProgress(ctx, 1, verb="Layering"),
                charges=gate.charges,
            )
        except BaseException as e:
            gate.refund(e)  # what Google may have charged for stays booked
            raise
        await gate.settle(result, actual_usd=usage_cost(spec, result.usage.get(1)))
        cost = await gate.cost()
        return await asyncio.to_thread(
            build_result, services, result,
            verb="Separated into" if fmt == "png" else "Made a layered SVG:", spec=spec,
            requested_tier=TIER, request=request, preview=preview, inputs=sources, local=local,
            cost=cost, resource_links=client_reads_resource_links(ctx),
            price_resolution=resolution,
        )
    except Exception as e:
        err = error_for(e)
        if err is None:
            raise
        logger.info(f"layer_image failed: {error_code(e)}")
        return err


def register_layer_image_tool(
    server: FastMCP,
    *,
    profile: str = LOCAL,
    preview_default: Preview = "thumbnail",
    task: TaskConfig | None = None,
) -> None:
    """Register ``layer_image`` for ``profile``."""
    local = profile == LOCAL
    decorator = server.tool(name="layer_image", description=describe(local),
                            annotations=ANNOTATIONS, output_schema=layer_output_schema(local),
                            task=task)
    format_field = Field(description="'svg': one layered SVG with editable text, for posters, "
                         "banners and infographics. 'png': the picture split into raster "
                         "layers, for photos and scenes.")
    image_field = Field(description="The image to split ('png', required) or to convert ('svg', "
                        f"optional; not a GIF): {source_help(local)}.", min_length=1)
    prompt_field = Field(description="For 'svg': what to draw, with every text to show in quotes; "
                         "with image, what to keep or change. For 'png': the foreground subjects "
                         "to separate, such as 'the cup, the apple and the book'; naming them "
                         "is recommended.", max_length=8192)
    res_field = Field(description="Resolution of each raster layer. '2k' is sharper and Google "
                      "recommends it for aligned PNG layers; it costs half as much again. Text "
                      "and shapes in an SVG scale to any size.")
    ar_field = Field(description="Aspect ratio of the SVG; only with format='svg'.")
    out_field = Field(description="Also save copies of all files in this local directory (an "
                      "existing one, or a value ending with '/'), under generated names. A file "
                      "name is an error. Must be inside the allowed directories; existing files "
                      "are never overwritten.")
    cost_field = Field(description=COST_HELP, ge=0)

    if local:

        @decorator
        async def layer_image(
            format: Annotated[LayerFormat, format_field],
            image: Annotated[str | None, image_field] = None,
            prompt: Annotated[str | None, prompt_field] = None,
            resolution: Annotated[LayerResolution, res_field] = "1k",
            aspect_ratio: Annotated[AspectRatio | None, ar_field] = None,
            preview: Annotated[Preview, Field(description=PREVIEW_HELP)] = preview_default,
            approved_cost_usd: Annotated[float | None, cost_field] = None,
            output_path: Annotated[str | None, out_field] = None,
            _ctx: Context | None = None,
        ) -> ToolResult | InputRequiredResult:
            return await run_layer(
                _ctx, local=True, fmt=format, image=image, prompt=prompt, resolution=resolution,
                aspect_ratio=aspect_ratio, preview=preview, approved_cost_usd=approved_cost_usd,
                output_path=output_path,
            )

    else:

        @decorator
        async def layer_image_remote(
            format: Annotated[LayerFormat, format_field],
            image: Annotated[str | None, image_field] = None,
            prompt: Annotated[str | None, prompt_field] = None,
            resolution: Annotated[LayerResolution, res_field] = "1k",
            aspect_ratio: Annotated[AspectRatio | None, ar_field] = None,
            preview: Annotated[Preview, Field(description=PREVIEW_HELP)] = preview_default,
            approved_cost_usd: Annotated[float | None, cost_field] = None,
            _ctx: Context | None = None,
        ) -> ToolResult | InputRequiredResult:
            return await run_layer(
                _ctx, local=False, fmt=format, image=image, prompt=prompt, resolution=resolution,
                aspect_ratio=aspect_ratio, preview=preview, approved_cost_usd=approved_cost_usd,
            )
