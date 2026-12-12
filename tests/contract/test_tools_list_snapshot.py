"""Lock the complete tools/list output.

Any change to a tool name, parameter, schema, description or annotation shows
up as a snapshot diff. 0.6 T5 added ``list_models`` and made ``model_tier`` an
enum generated from the model registry. 0.6 T6 rewrote ``generate_image`` and added
``edit_image`` (design 3.3/3.4; local profile shown here, see test_remote_schema.py).
0.6 T7 added ``list_images`` and ``delete_images`` and removed ``upload_file``,
``show_output_stats`` and ``maintenance`` (the 0.4 surface is in tests/compat/).
Regenerate deliberately with ``UPDATE_SNAPSHOTS=1 uv run pytest tests/contract``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from fastmcp import Client, FastMCP
import pytest

from nanobanana_mcp_server import __version__

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

SNAPSHOT = Path(__file__).parent / "snapshots" / "tools_list.json"
MODERN = "2026-07-28"


async def _raw_tools_list(server: FastMCP, mode: str) -> dict[str, Any]:
    async with Client(server, mode=mode) as client:
        result = await client.list_tools_mcp()
    return result.model_dump(mode="json", by_alias=True, exclude_none=True)


async def test_tools_list_matches_snapshot(app_server: FastMCP) -> None:
    raw = await _raw_tools_list(app_server, MODERN)
    # serverInfo carries the package version, which is checked separately below;
    # keeping it out of the snapshot means a version bump is not a surface change.
    snapshot = {k: v for k, v in raw.items() if k != "_meta"}
    rendered = json.dumps(snapshot, indent=2, ensure_ascii=False, sort_keys=True) + "\n"

    if os.environ.get("UPDATE_SNAPSHOTS") == "1":
        SNAPSHOT.write_text(rendered, encoding="utf-8")

    assert SNAPSHOT.exists(), "snapshot missing; run with UPDATE_SNAPSHOTS=1 to create it"
    assert rendered == SNAPSHOT.read_text(encoding="utf-8")


async def test_tools_list_is_sorted_by_name(app_server: FastMCP) -> None:
    raw = await _raw_tools_list(app_server, MODERN)
    names = [tool["name"] for tool in raw["tools"]]
    assert names == sorted(names)
    assert names == [
        "delete_images", "edit_image", "generate_image", "layer_image", "list_images",
        "list_models", "upscale_image",
    ]


async def test_tools_list_is_stable_across_calls_and_eras(app_server: FastMCP) -> None:
    first = await _raw_tools_list(app_server, MODERN)
    second = await _raw_tools_list(app_server, MODERN)
    legacy = await _raw_tools_list(app_server, "legacy")
    assert first["tools"] == second["tools"]
    assert legacy["tools"] == first["tools"]


async def test_modern_tools_list_carries_server_info_version(app_server: FastMCP) -> None:
    raw = await _raw_tools_list(app_server, MODERN)
    server_info = raw["_meta"]["io.modelcontextprotocol/serverInfo"]
    assert server_info == {"name": "nanobanana-mcp-server", "version": __version__}
