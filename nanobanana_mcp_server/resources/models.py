"""``nanobanana://models``: the ``list_models`` result without a refresh (design 3.9, 7.3)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Final

from fastmcp.resources import ResourceContent, ResourceResult

# Design 3.9: the model list is the same for every caller of a deployment.
MODELS_CACHE_SCOPE: Final = "public"
MODELS_CACHE_TTL_MS: Final = 60 * 60 * 1000

if TYPE_CHECKING:
    from fastmcp import FastMCP


def register_models_resource(server: FastMCP) -> None:
    @server.resource(
        "nanobanana://models",
        name="models",
        description="Model tiers, candidate IDs with their last known status, prices "
        "(same as list_models with refresh=false; never calls Gemini).",
        mime_type="application/json",
    )
    async def read_models() -> ResourceResult:
        from ..services import services_from
        from ..tools.list_models import models_payload

        payload = await models_payload(services_from(), refresh=False)
        content = ResourceContent(json.dumps(payload, ensure_ascii=False),
                                  mime_type="application/json")
        return ResourceResult([content], ttl_ms=MODELS_CACHE_TTL_MS,
                               cache_scope=MODELS_CACHE_SCOPE)
