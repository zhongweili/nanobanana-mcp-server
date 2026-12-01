"""The same server answers both protocol eras: handshake (≤2025-11-25) and stateless (2026-07-28)."""

from __future__ import annotations

import base64
import io
from typing import Any

from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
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


@pytest.mark.parametrize(
    "uri",
    [
        pytest.param("progress://operations/list", id="progress-list"),
        pytest.param("progress://operations/op-missing", id="progress-one"),
        pytest.param("nano-banana://prompt-templates", id="static-catalog"),
    ],
)
async def test_resource_reads_carry_no_shared_cache_hint(app_server: FastMCP, uri: str) -> None:
    # Reads are live (progress) or per-caller; a server-wide public hint would let
    # clients share and reuse them for five minutes.
    async with Client(app_server, mode=MODERN) as client:
        result = await client.read_resource_mcp(uri)
    raw = result.model_dump(by_alias=True, exclude_none=True)
    assert raw.get("cacheScope") != "public"
    assert raw.get("ttlMs", 0) == 0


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
            await client.call_tool("delete_images", {"image_ids": []})  # arrives in T7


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
