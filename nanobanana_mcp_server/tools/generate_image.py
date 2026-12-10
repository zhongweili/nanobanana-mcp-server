"""``generate_image`` (design 3.3): text, plus optional reference images, to images.

The schema depends on the deployment: ``model_tier`` lists the registry's tiers
plus ``auto``; ``output_path`` and file-path sources exist only in the local
profile; ``preview`` defaults to ``NANOBANANA_PREVIEW``. Results follow design
3.7 and errors design 3.8 (see ``image_common``).
"""

import asyncio
from collections.abc import Sequence
import logging
from typing import TYPE_CHECKING, Annotated, Any, Literal

from fastmcp import Context, FastMCP
from fastmcp.tools.base import ToolResult
from fastmcp.utilities.tasks import TaskConfig
from mcp.types import InputRequiredResult
from pydantic import Field

from ..confirm import open_spend_gate
from ..core.exceptions import ToolCallError
from ..progress import ImageProgress
from ..services import services_from
from ..sources import LOCAL, SourceResolver
from ..utils.validation_utils import validate_output_path
from .image_common import (
    COST_HELP,
    OUTPUT_HELP,
    PREVIEW_HELP,
    RETENTION_NOTE,
    TIER_HELP,
    AspectRatio,
    Preview,
    Resolution,
    ThinkingLevel,
    build_result,
    check_combination,
    client_reads_resource_links,
    error_for,
    output_schema,
    source_help,
)
from .image_common import (
    error_code as error_code_of,
)

if TYPE_CHECKING:
    TierName = str

logger = logging.getLogger(__name__)

ANNOTATIONS = {
    "title": "Generate images",
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": True,
}


def _tier_literal(tiers: Sequence[str] | None) -> Any:
    """``Literal[...]`` of the registry's tiers plus ``auto`` (design 7.2: fixed per deployment)."""
    if tiers is None:
        from ..models import load_registry

        tiers = load_registry().tier_names()
    names = tuple(dict.fromkeys([*tiers, "auto"]))
    return Literal[names]


def tier_field(description: str = TIER_HELP) -> Any:
    # x-mcp-header lets a gateway route or meter by model without parsing the body (design 2 #12).
    return Field(description=description, json_schema_extra={"x-mcp-header": "Model"})


def describe(local: bool) -> str:
    return (
        "Generate new images from a text prompt, optionally guided by up to 3 reference "
        f"images. Each reference is {source_help(local)}. Use edit_image to change an "
        f"existing image. {RETENTION_NOTE}"
    )


async def run_generate(
    ctx: Any,
    *,
    local: bool,
    prompt: str,
    n: int,
    model_tier: str,
    resolution: str,
    aspect_ratio: str | None,
    reference_images: list[str],
    negative_prompt: str | None,
    thinking_level: str | None,
    enable_grounding: bool,
    preview: str,
    approved_cost_usd: float | None,
    output_path: str | None = None,
) -> ToolResult | InputRequiredResult:
    services = services_from(ctx)
    try:
        registry = services.model_registry()
        tier = registry.resolve_tier(model_tier)
        spec = check_combination(registry, tier, resolution=resolution,
                                 aspect_ratio=aspect_ratio, thinking_level=thinking_level,
                                 grounding=enable_grounding)
        policy = services.source_policy()
        if output_path is not None:
            if not local:
                raise ToolCallError("source_not_allowed", "This server does not write files.")
            policy.check_output_path(output_path)
            validate_output_path(output_path)
        resolver = SourceResolver(services.store, policy)
        refs = await asyncio.to_thread(resolver.resolve_all, reference_images, "reference_images")
        parent_ids = [r.image_id for r in refs if r.image_id]
        request = {"n_requested": n, "resolution": resolution, "aspect_ratio": aspect_ratio,
                   "thinking_level": thinking_level, "grounding": enable_grounding}
        handle_params = {"tool": "generate_image", "requested_tier": model_tier,
                         "model_tier": tier, "model_id": None, **request,
                         "negative_prompt": negative_prompt, "reference_ids": parent_ids,
                         "approved_cost_usd": approved_cost_usd}
        gate = await open_spend_gate(ctx, services, tool="generate_image", spec=spec,
                                     resolution=resolution, n=n,
                                     approved_cost_usd=approved_cost_usd)
        if isinstance(gate, InputRequiredResult):
            return gate  # MRTR: the client asks the user and retries (design 5.3)
        try:
            result = await services.engine.generate(
                tier=tier, prompt=prompt, n=n, negative_prompt=negative_prompt,
                input_images=[r.input_image() for r in refs], aspect_ratio=aspect_ratio,
                resolution=resolution, thinking_level=thinking_level,
                enable_grounding=enable_grounding, output_path=output_path,
                handle_params=handle_params, parent_ids=parent_ids,
                progress=ImageProgress(ctx, n, verb="Generating"),
            )
        except BaseException:
            gate.refund()  # design 6.4: a failed call gives the reservation back
            raise
        await gate.settle(result)
        cost = await gate.cost()
        return await asyncio.to_thread(
            build_result, services, result, verb="Generated", spec=spec,
            requested_tier=model_tier, request=request, preview=preview, inputs=refs,
            local=local, cost=cost,
            resource_links=client_reads_resource_links(ctx),
        )
    except Exception as e:
        err = error_for(e)
        if err is None:
            raise
        logger.info(f"generate_image failed: {error_code_of(e)}")
        return err


def register_generate_image_tool(
    server: FastMCP,
    tiers: Sequence[str] | None = None,
    *,
    profile: str = LOCAL,
    preview_default: Preview = "thumbnail",
    task: TaskConfig | None = None,
) -> None:
    """Register ``generate_image`` for ``profile``; ``model_tier``'s enum comes from ``tiers``."""
    if not TYPE_CHECKING:  # the type checker sees the module-level ``str`` alias
        TierName = _tier_literal(tiers)  # noqa: N806
    local = profile == LOCAL
    # ``task``: MCP Tasks are optional for this tool (design 5.1; see ``tasks.py``).
    decorator = server.tool(name="generate_image", description=describe(local), annotations=ANNOTATIONS,
                            output_schema=output_schema(local), task=task)
    prompt_field = Field(description="What the image should show: subject, composition, "
                         "style, lighting, and any text to render.",
                         min_length=1, max_length=8192)
    n_field = Field(description="Number of images (the model may return fewer).", ge=1, le=4)
    res_field = Field(description="Output resolution. '8k' needs nb3; 'flash' supports only '1k'.")
    ar_field = Field(description="Aspect ratio. 4:1, 1:4, 8:1 and 1:8 need a tier that "
                     "supports extreme ratios (nb2, nb3).")
    ref_field = Field(description=f"Reference images (0-3). Each is {source_help(local)}.",
                      max_length=3)
    neg_field = Field(description="Things to avoid.", max_length=1024)
    think_field = Field(description="Reasoning depth for tiers that support it (nb2, nb3).")
    ground_field = Field(description="Use Google Search grounding for factual accuracy "
                         "(tiers with grounding: nb2, nb3, pro). Off by default.")
    cost_field = Field(description=COST_HELP, ge=0)

    if local:

        @decorator
        async def generate_image(
            prompt: Annotated[str, prompt_field],
            n: Annotated[int, n_field] = 1,
            model_tier: Annotated[TierName, tier_field()] = "auto",
            resolution: Annotated[Resolution, res_field] = "1k",
            aspect_ratio: Annotated[AspectRatio | None, ar_field] = None,
            reference_images: Annotated[list[str], ref_field] = [],  # noqa: B006
            negative_prompt: Annotated[str | None, neg_field] = None,
            thinking_level: Annotated[ThinkingLevel | None, think_field] = None,
            enable_grounding: Annotated[bool, ground_field] = False,
            preview: Annotated[Preview, Field(description=PREVIEW_HELP)] = preview_default,
            approved_cost_usd: Annotated[float | None, cost_field] = None,
            output_path: Annotated[str | None, Field(description=OUTPUT_HELP)] = None,
            _ctx: Context | None = None,
        ) -> ToolResult | InputRequiredResult:
            return await run_generate(
                _ctx, local=True, prompt=prompt, n=n, model_tier=model_tier,
                resolution=resolution, aspect_ratio=aspect_ratio,
                reference_images=list(reference_images), negative_prompt=negative_prompt,
                thinking_level=thinking_level, enable_grounding=enable_grounding,
                preview=preview, approved_cost_usd=approved_cost_usd, output_path=output_path,
            )

    else:

        @decorator
        async def generate_image_remote(
            prompt: Annotated[str, prompt_field],
            n: Annotated[int, n_field] = 1,
            model_tier: Annotated[TierName, tier_field()] = "auto",
            resolution: Annotated[Resolution, res_field] = "1k",
            aspect_ratio: Annotated[AspectRatio | None, ar_field] = None,
            reference_images: Annotated[list[str], ref_field] = [],  # noqa: B006
            negative_prompt: Annotated[str | None, neg_field] = None,
            thinking_level: Annotated[ThinkingLevel | None, think_field] = None,
            enable_grounding: Annotated[bool, ground_field] = False,
            preview: Annotated[Preview, Field(description=PREVIEW_HELP)] = preview_default,
            approved_cost_usd: Annotated[float | None, cost_field] = None,
            _ctx: Context | None = None,
        ) -> ToolResult | InputRequiredResult:
            return await run_generate(
                _ctx, local=False, prompt=prompt, n=n, model_tier=model_tier,
                resolution=resolution, aspect_ratio=aspect_ratio,
                reference_images=list(reference_images), negative_prompt=negative_prompt,
                thinking_level=thinking_level, enable_grounding=enable_grounding,
                preview=preview, approved_cost_usd=approved_cost_usd,
            )
