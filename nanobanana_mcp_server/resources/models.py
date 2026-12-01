"""``nanobanana://models``: the ``list_models`` result without a refresh (design 3.9, 7.3)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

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
    async def read_models() -> str:
        from ..services import services_from
        from ..tools.list_models import models_payload

        payload = await models_payload(services_from(), refresh=False)
        return json.dumps(payload, ensure_ascii=False)
