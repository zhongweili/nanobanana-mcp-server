"""The same server answers both protocol eras: handshake (≤2025-11-25) and stateless (2026-07-28)."""

from __future__ import annotations

import base64
import io
from typing import Any

from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from mcp.shared.exceptions import MCPError
from mcp.types import ImageContent, ResourceLink, TextContent
from PIL import Image as PILImage
import pytest

from nanobanana_mcp_server import __version__
from nanobanana_mcp_server.core.server import LIST_CACHE_METHODS

from .conftest import PNG_BYTES, FakeImageService

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

MODERN = "2026-07-28"
LEGACY_NEGOTIATED = "2025-11-25"
ERAS = [pytest.param("legacy", id="legacy"), pytest.param(MODERN, id="modern")]


@pytest.mark.parametrize("mode", ERAS)
async def test_generate_image_call_in_each_era(
    app_server: FastMCP, fake_backend: FakeImageService, mode: str
) -> None:
    async with Client(app_server, mode=mode) as client:
        result = await client.call_tool(
            "generate_image", {"prompt": "a red cube", "model_tier": "nb2"}
        )

    assert result.is_error is False
    text, link, image = result.content
    assert isinstance(text, TextContent)
    assert text.text.startswith("Generated 1 image with tier nb2")
    assert isinstance(link, ResourceLink)
    assert isinstance(image, ImageContent)
    # The inline block is the real engine's preview: a JPEG thumbnail of the PNG
    # Gemini returned (the 0.5 fake skipped thumbnailing and echoed the PNG).
    assert image.mime_type == "image/jpeg"
    with PILImage.open(io.BytesIO(base64.b64decode(image.data))) as im:
        assert (im.format, im.size) == ("JPEG", (8, 8))  # 512px long edge at most
    image_id = (result.structured_content or {})["images"][0]["image_id"]
    async with Client(app_server, mode=mode) as client:
        original = await client.read_resource_mcp(f"nanobanana://images/{image_id}")
    assert base64.b64decode(original.contents[0].blob) == PNG_BYTES

    structured: dict[str, Any] = result.structured_content or {}
    assert structured["model"]["tier"] == "nb2"
    assert structured["request"]["n_returned"] == 1
    image_id = structured["images"][0]["image_id"]
    assert image_id.startswith("img_") and len(image_id) == 30
    assert structured["images"][0]["uri"] == f"nanobanana://images/{image_id}"
    assert str(link.uri) == structured["images"][0]["uri"]
    assert len(fake_backend.calls) == 1
    assert fake_backend.calls[0]["prompt"] == "a red cube"


@pytest.mark.parametrize("mode", ERAS)
async def test_generate_then_edit_by_handle_in_each_era(
    app_server: FastMCP, fake_backend: FakeImageService, mode: str
) -> None:
    # Design T6 completion: each protocol era generates, then edits by image_id.
    async with Client(app_server, mode=mode) as client:
        generated = await client.call_tool("generate_image", {"prompt": "a red cube"})
        image_id = generated.structured_content["images"][0]["image_id"]
        edited = await client.call_tool(
            "edit_image", {"image": image_id, "instruction": "make it blue", "preview": "none"}
        )
    assert edited.is_error is False
    new = edited.structured_content["images"][0]
    assert new["kind"] == "edited" and new["parent_ids"] == [image_id]
    assert new["image_id"] != image_id
    assert [type(b) for b in edited.content] == [TextContent, ResourceLink]
    assert [c["instruction"] for c in fake_backend.calls[1:]] == ["make it blue"]
    assert fake_backend.calls[1]["source"].data == PNG_BYTES


@pytest.mark.parametrize("mode", ERAS)
async def test_removed_parameters_are_rejected_in_each_era(
    app_server: FastMCP, fake_backend: FakeImageService, mode: str
) -> None:
    # 0.5 reported mode/system_instruction as deprecated; 0.6 removed them (design 3.3).
    async with Client(app_server, mode=mode) as client:
        with pytest.raises(ToolError, match="Unexpected keyword argument"):
            await client.call_tool(
                "generate_image",
                {"prompt": "a red cube", "mode": "generate", "system_instruction": "moody"},
            )
    assert fake_backend.calls == []


# --- protocol negotiation edges ------------------------------------------------


async def test_legacy_client_negotiates_latest_handshake_version(app_server: FastMCP) -> None:
    async with Client(app_server, mode="legacy") as client:
        assert client.protocol_version == LEGACY_NEGOTIATED
        assert client.initialize_result is not None
        assert client.initialize_result.server_info.version == __version__


async def test_modern_client_adopts_stateless_version(app_server: FastMCP) -> None:
    async with Client(app_server, mode=MODERN) as client:
        assert client.protocol_version == MODERN
        assert client.initialize_result is None  # no handshake in the stateless era


async def test_auto_mode_prefers_modern_era(app_server: FastMCP) -> None:
    async with Client(app_server) as client:
        assert client.protocol_version == MODERN


LIST_METHODS = [
    pytest.param("list_tools_mcp", id="tools/list"),
    pytest.param("list_prompts_mcp", id="prompts/list"),
    pytest.param("list_resources_mcp", id="resources/list"),
    pytest.param("list_resource_templates_mcp", id="resources/templates/list"),
]


@pytest.mark.parametrize("method", LIST_METHODS)
@pytest.mark.parametrize(
    ("mode", "ttl_ms", "scope"),
    [
        pytest.param(MODERN, 300_000, "public", id="modern-cacheable"),
        pytest.param("legacy", 0, "private", id="legacy-not-cacheable"),
    ],
)
async def test_list_cache_hints_follow_era(
    app_server: FastMCP, method: str, mode: str, ttl_ms: int, scope: str
) -> None:
    async with Client(app_server, mode=mode) as client:
        result = await getattr(client, method)()
    raw = result.model_dump(by_alias=True, exclude_none=True)
    assert (raw["ttlMs"], raw["cacheScope"]) == (ttl_ms, scope)


@pytest.mark.parametrize("mode", ERAS)
async def test_removed_resources_and_prompts_are_gone_in_each_era(
    app_server: FastMCP, mode: str
) -> None:
    # Design 3.9/3.10 (0.6 T7): the 0.4 resources and all six prompts are removed.
    async with Client(app_server, mode=mode) as client:
        prompts = await client.list_prompts()
        resources = [str(r.uri) for r in await client.list_resources()]
        templates = [t.uriTemplate for t in await client.list_resource_templates()]
        for uri in ("progress://operations/list", "nano-banana://prompt-templates",
                    "gemini://files/abc", "file://images"):
            with pytest.raises(MCPError):
                await client.read_resource(uri)
    assert prompts == []
    assert resources == ["nanobanana://models"]
    assert sorted(templates) == [
        "nanobanana://images/{image_id}",
        "nanobanana://images/{image_id}/meta",
        "nanobanana://images/{image_id}/thumbnail",
    ]


async def test_model_list_read_carries_only_its_own_hint(
    app_server: FastMCP, fake_backend: FakeImageService
) -> None:
    # The server-wide list hint (5 min, public) never applies to reads; the model
    # list is the one read that sets a hint itself (design 3.9: public, 1 hour).
    async with Client(app_server, mode=MODERN) as client:
        result = await client.read_resource_mcp("nanobanana://models")
    raw = result.model_dump(by_alias=True, exclude_none=True)
    assert (raw["ttlMs"], raw["cacheScope"]) == (3_600_000, "public")


@pytest.mark.parametrize("suffix", ["", "/thumbnail", "/meta"])
async def test_image_resource_reads_are_private_never_public(
    app_server: FastMCP, fake_backend: FakeImageService, suffix: str
) -> None:
    # Images belong to one caller (design 3.9): a read may be cached privately,
    # never shared. Generate through the tool so the handle comes from the real path.
    async with Client(app_server, mode=MODERN) as client:
        generated = await client.call_tool("generate_image", {"prompt": "a red cube"})
        uri = (generated.structured_content or {})["images"][0]["uri"]
        result = await client.read_resource_mcp(uri + suffix)
    raw = result.model_dump(by_alias=True, exclude_none=True)
    assert raw.get("cacheScope") != "public"
    assert raw.get("cacheScope") == "private"
    assert raw["contents"][0]["uri"] == uri + suffix


async def test_server_hint_map_covers_list_methods_only(app_server: FastMCP) -> None:
    hints = app_server._mcp_server.cache_hints
    assert sorted(hints) == sorted(LIST_CACHE_METHODS)
    assert "resources/read" not in hints
    assert {(h.ttl_ms, h.scope) for h in hints.values()} == {(300_000, "public")}


@pytest.mark.parametrize("mode", ERAS)
async def test_invalid_argument_is_rejected_in_each_era(
    app_server: FastMCP, fake_backend: FakeImageService, mode: str
) -> None:
    async with Client(app_server, mode=mode) as client:
        with pytest.raises(ToolError):
            await client.call_tool("generate_image", {"prompt": "x", "n": 9})
    assert fake_backend.calls == []


@pytest.mark.parametrize("mode", ERAS)
async def test_unknown_tool_is_an_error_in_each_era(app_server: FastMCP, mode: str) -> None:
    async with Client(app_server, mode=mode) as client:
        with pytest.raises(ToolError):
            await client.call_tool("maintenance", {"operation": "full_cleanup"})  # gone in T7


@pytest.mark.parametrize("mode", ERAS)
async def test_unknown_argument_is_rejected_in_each_era(
    app_server: FastMCP, fake_backend: FakeImageService, mode: str
) -> None:
    # 0.4.x on FastMCP 2 rejected these too; FastMCP 4 now also says so in the
    # schema (additionalProperties: false).
    async with Client(app_server, mode=mode) as client:
        with pytest.raises(ToolError, match="Unexpected keyword argument"):
            await client.call_tool("generate_image", {"prompt": "x", "image_id": "img_1"})
    assert fake_backend.calls == []


@pytest.mark.parametrize("mode", ERAS)
async def test_list_then_delete_images_in_each_era(
    app_server: FastMCP, fake_backend: FakeImageService, mode: str
) -> None:
    # Design T7: both new tools work for both protocol generations.
    async with Client(app_server, mode=mode) as client:
        generated = await client.call_tool("generate_image", {"prompt": "a red cube",
                                                              "preview": "none"})
        image_id = generated.structured_content["images"][0]["image_id"]
        listed = await client.call_tool("list_images", {})
        dry = await client.call_tool("delete_images", {"image_ids": [image_id]})
        still = await client.call_tool("list_images", {})
        done = await client.call_tool("delete_images", {"image_ids": [image_id],
                                                        "dry_run": False})
        after = await client.call_tool("list_images", {})
        with pytest.raises(MCPError):
            await client.read_resource_mcp(f"nanobanana://images/{image_id}")
    assert [i["image_id"] for i in listed.structured_content["images"]] == [image_id]
    assert dry.structured_content["dry_run"] is True
    assert dry.structured_content["deleted"] == [image_id]
    assert still.structured_content["total_count"] == 1
    assert done.structured_content["deleted"] == [image_id]
    assert done.structured_content["freed_bytes"] > 0
    assert after.structured_content["total_count"] == 0
    assert after.structured_content["images"] == []
