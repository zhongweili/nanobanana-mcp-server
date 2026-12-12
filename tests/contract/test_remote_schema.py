"""Remote profile (design 3.5, 6.6): no path parameter, no path wording, no server paths.

Run as ``NANOBANANA_PROFILE=remote uv run pytest tests/contract/test_remote_schema.py``.
The repo conftest blanks NANOBANANA_* for every test, so the requested value is
captured at import and the profile is set again inside each test.
"""

from __future__ import annotations

import json
import os
from typing import TYPE_CHECKING, Any

from fastmcp import Client
import pytest

from nanobanana_mcp_server.config.settings import ServerConfig, resolve_profile
from nanobanana_mcp_server.core.server import NanoBananaMCP
from nanobanana_mcp_server.store import ImageStore
from tests._fakes import png_bytes, tool_app

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

REQUESTED_PROFILE = os.environ.get("NANOBANANA_PROFILE")
MODERN = "2026-07-28"
IMAGE_TOOLS = ("edit_image", "generate_image", "layer_image", "upscale_image")


@pytest.fixture
def remote_config(monkeypatch: pytest.MonkeyPatch) -> ServerConfig:
    monkeypatch.setenv("NANOBANANA_PROFILE", "remote")
    return ServerConfig(profile=resolve_profile(os.environ["NANOBANANA_PROFILE"], "stdio"))


async def _image_tools(server: Any, mode: str = MODERN) -> list[dict[str, Any]]:
    async with Client(server, mode=mode) as client:
        raw = await client.list_tools_mcp()
    tools = raw.model_dump(mode="json", by_alias=True, exclude_none=True)["tools"]
    return [t for t in tools if t["name"] in IMAGE_TOOLS]


def test_requested_profile_is_remote_when_given() -> None:
    if REQUESTED_PROFILE is not None:
        assert resolve_profile(REQUESTED_PROFILE, "stdio") == "remote"


@pytest.mark.parametrize("mode", ["legacy", MODERN])
async def test_remote_image_tool_schemas_never_mention_path(
    remote_config: ServerConfig, mode: str
) -> None:
    assert remote_config.profile == "remote"
    tools = await _image_tools(NanoBananaMCP(remote_config).server, mode)
    assert [t["name"] for t in tools] == list(IMAGE_TOOLS)
    for tool in tools:
        text = json.dumps(tool).lower()
        assert "path" not in text, tool["name"]
        assert "output_path" not in tool["inputSchema"]["properties"]
        assert "path" not in tool["outputSchema"]["properties"]["images"]["items"]["properties"]


async def test_local_profile_keeps_output_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NANOBANANA_PROFILE", "local")
    tools = await _image_tools(NanoBananaMCP(ServerConfig(profile="local")).server)
    for tool in tools:
        assert "output_path" in tool["inputSchema"]["properties"]


async def test_remote_results_carry_no_server_path(
    tmp_path: Path, remote_config: ServerConfig
) -> None:
    store = ImageStore(tmp_path / "store")
    try:
        server, _ = tool_app(tmp_path, store=store, profile=remote_config.profile)
        async with Client(server, mode=MODERN) as client:
            gen = await client.call_tool("generate_image", {"prompt": "a red cube"})
            image_id = gen.structured_content["images"][0]["image_id"]
            edit = await client.call_tool("edit_image", {"image": image_id,
                                                         "instruction": "bluer"})
            source = store.store_bytes(png_bytes((64, 64)), kind="generated").image_id
            upscaled = await client.call_tool("upscale_image", {"image": source})
            layers = await client.call_tool("layer_image", {"format": "png", "image": source})
        for result in (gen, edit, upscaled, layers):
            dumped = json.dumps(result.structured_content) + result.content[0].text
            assert str(tmp_path) not in dumped
            assert "path" not in result.structured_content["images"][0]
    finally:
        store.close()


# --- 0.6 T7: list_images and delete_images (design 3.6, 6.6) -----------------------------------

LIBRARY_TOOLS = ("delete_images", "list_images")


async def _tools(server: Any, names: tuple[str, ...], mode: str = MODERN) -> list[dict[str, Any]]:
    async with Client(server, mode=mode) as client:
        raw = await client.list_tools_mcp()
    tools = raw.model_dump(mode="json", by_alias=True, exclude_none=True)["tools"]
    return [t for t in tools if t["name"] in names]


@pytest.mark.parametrize("mode", ["legacy", MODERN])
async def test_remote_library_tools_never_mention_path(
    remote_config: ServerConfig, mode: str
) -> None:
    tools = await _tools(NanoBananaMCP(remote_config).server, LIBRARY_TOOLS, mode)
    assert [t["name"] for t in tools] == list(LIBRARY_TOOLS)
    for tool in tools:
        text = json.dumps(tool).lower()
        assert "path" not in text, tool["name"]
    listed = next(t for t in tools if t["name"] == "list_images")
    assert "path" not in listed["outputSchema"]["properties"]["images"]["items"]["properties"]


async def test_local_list_images_keeps_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NANOBANANA_PROFILE", "local")
    (listed,) = await _tools(NanoBananaMCP(ServerConfig(profile="local")).server,
                             ("list_images",))
    assert "path" in listed["outputSchema"]["properties"]["images"]["items"]["properties"]


async def test_remote_list_and_delete_results_carry_no_server_path(
    tmp_path: Path, remote_config: ServerConfig
) -> None:
    store = ImageStore(tmp_path / "store")
    try:
        server, _ = tool_app(tmp_path, store=store, profile=remote_config.profile)
        async with Client(server, mode=MODERN) as client:
            gen = await client.call_tool("generate_image", {"prompt": "a red cube"})
            image_id = gen.structured_content["images"][0]["image_id"]
            calls = [
                ("list_images", {}),
                ("list_images", {"cursor": "not-a-cursor"}),
                ("delete_images", {"image_ids": [image_id]}),
                ("delete_images", {}),
                ("delete_images", {"image_ids": [image_id], "dry_run": False}),
                ("delete_images", {"image_ids": [image_id], "dry_run": False}),
            ]
            results = [await client.call_tool(name, args, raise_on_error=False)
                       for name, args in calls]
    finally:
        store.close()
    assert [r.is_error for r in results] == [False, True, False, True, False, False]
    assert results[0].structured_content["images"][0]["image_id"] == image_id
    assert "path" not in results[0].structured_content["images"][0]
    assert results[4].structured_content["deleted"] == [image_id]
    assert results[5].structured_content["not_found"] == [image_id]
    for result in results:
        dumped = json.dumps(result.structured_content) + "".join(
            getattr(b, "text", "") for b in result.content)
        assert str(tmp_path) not in dumped
        assert "/store" not in dumped
