"""``list_models``: the model registry with each candidate's status (design 3.6, 7.3)."""

import json
import logging
from typing import Annotated, Any

from fastmcp import Context, FastMCP
from fastmcp.tools.base import ToolResult
from mcp.types import TextContent
from pydantic import Field

from ..models import ModelStatusBook, list_models_payload
from ..services import AppServices, services_from

logger = logging.getLogger(__name__)


async def models_payload(services: AppServices, *, refresh: bool = False) -> dict[str, Any]:
    """Registry plus status for this server; probes Gemini only when ``refresh`` is true."""
    registry = services.model_registry()
    book = ModelStatusBook.for_store(services.store)
    return await list_models_payload(
        registry, book, services.prober() if refresh else None, refresh=refresh
    )


def _summary(payload: dict[str, Any]) -> str:
    lines = [f"Model tiers (default: {payload['default_tier']}; source: {payload['source']})"]
    for tier in payload["tiers"]:
        prices = ", ".join(f"{k} ${v:g}" for k, v in tier["price_usd"].items()) or "no price"
        current = tier["model_id"] or "none available"
        pinned = f", pinned by {tier['pinned_by']}" if tier["pinned_by"] else ""
        lines.append(
            f"- {tier['tier']}: {tier['display_name']} -> {current}{pinned} "
            f"(max {tier['max_resolution']}, {tier['max_reference_images']} input images; "
            f"{prices} per image)"
        )
        lines.extend(
            f"    {c['model_id']}: {c['status']}" + (f" ({c['source']})" if c["source"] else "")
            for c in tier["candidates"]
        )
    if payload["discovered_unmapped"]:
        lines.append("Image models found online but not mapped to a tier: "
                     + ", ".join(payload["discovered_unmapped"]))
    return "\n".join(lines) + "\n\n" + json.dumps(payload, ensure_ascii=False, indent=2)


def register_list_models_tool(server: FastMCP) -> None:
    @server.tool(
        annotations={
            "title": "List model tiers and their status",
            "readOnlyHint": True,
            "idempotentHint": True,
            "openWorldHint": True,
        }
    )
    async def list_models(
        refresh: Annotated[
            bool,
            Field(
                description="Probe Gemini now (models.get for each candidate, then "
                "models.list; free metadata calls). Default false: show the last "
                "known status without any network call."
            ),
        ] = False,
        ctx: Context | None = None,
    ) -> ToolResult:
        """
        List the model tiers usable as generate_image's model_tier: each tier's
        candidate model IDs with their availability, the ID the next call will
        use, capabilities and price per image. 'auto' means default_tier.
        discovered_unmapped lists image models Gemini offers that no tier uses yet.
        """
        payload = await models_payload(services_from(ctx), refresh=refresh)
        logger.info(f"list_models (refresh={refresh}): source={payload['source']}")
        return ToolResult(
            content=[TextContent(type="text", text=_summary(payload))],
            structured_content=payload,
        )
