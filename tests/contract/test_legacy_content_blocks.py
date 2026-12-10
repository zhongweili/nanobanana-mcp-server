"""Content blocks follow the negotiated protocol version.

``resource_link`` blocks entered MCP in 2025-06-18. A client that negotiated
2024-11-05 or 2025-03-26 does not know the type, and a strict one rejects the
whole result. Those clients get each image's URI in the text summary instead;
every later version, and the stateless 2026-07-28 era, keeps the link blocks.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastmcp import Client, FastMCP
import mcp.client.session
from mcp.types import ImageContent, ResourceLink, TextContent
import pytest

from nanobanana_mcp_server.tools.image_common import (
    PROTOCOLS_WITHOUT_RESOURCE_LINKS,
    client_reads_resource_links,
)

if TYPE_CHECKING:
    from .conftest import FakeImageService

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

MODERN = "2026-07-28"
WITHOUT_LINKS = ["2024-11-05", "2025-03-26"]
WITH_LINKS = ["2025-06-18", "2025-11-25"]


def client_for(server: FastMCP, version: str, monkeypatch: pytest.MonkeyPatch) -> Client:
    """A client of the stateless era, or a handshake client that asks for ``version``."""
    if version == MODERN:
        return Client(server, mode=MODERN)
    monkeypatch.setattr(mcp.client.session, "LATEST_HANDSHAKE_VERSION", version)
    return Client(server, mode="legacy")


def negotiated(client: Client) -> str | None:
    result = client.initialize_result
    return None if result is None else str(result.protocol_version)


def uri_of(image: dict[str, Any]) -> str:
    assert image["uri"] == f"nanobanana://images/{image['image_id']}"
    return str(image["uri"])


def test_the_versions_without_resource_links_are_the_two_before_2025_06_18() -> None:
    assert sorted(WITHOUT_LINKS) == sorted(PROTOCOLS_WITHOUT_RESOURCE_LINKS)


@pytest.mark.parametrize("version", WITHOUT_LINKS)
async def test_generate_image_sends_no_resource_link_to_old_handshake_clients(
    app_server: FastMCP, fake_backend: FakeImageService, monkeypatch: pytest.MonkeyPatch,
    version: str,
) -> None:
    async with client_for(app_server, version, monkeypatch) as client:
        assert negotiated(client) == version
        result = await client.call_tool("generate_image", {"prompt": "a red cube", "n": 2})

    assert result.is_error is False
    text, *previews = result.content
    assert isinstance(text, TextContent)
    assert [type(b) for b in previews] == [ImageContent, ImageContent]
    images = result.structured_content["images"]
    lines = text.text.splitlines()
    assert lines[0].startswith("Generated 2 images with tier ")
    for image, line in zip(images, lines[1:3], strict=True):
        # The handle, the size, then the URI the link block would have carried.
        assert line.startswith(f"{image['image_id']} 8x8 {uri_of(image)}")
    assert len(fake_backend.calls) == 1


@pytest.mark.parametrize("version", [*WITH_LINKS, MODERN])
async def test_generate_image_keeps_resource_links_from_2025_06_18_on(
    app_server: FastMCP, fake_backend: FakeImageService, monkeypatch: pytest.MonkeyPatch,
    version: str,
) -> None:
    async with client_for(app_server, version, monkeypatch) as client:
        if version != MODERN:
            assert negotiated(client) == version
        result = await client.call_tool("generate_image", {"prompt": "a red cube"})

    text, link, image = result.content
    assert isinstance(text, TextContent) and isinstance(image, ImageContent)
    assert isinstance(link, ResourceLink)
    (meta,) = result.structured_content["images"]
    assert str(link.uri) == uri_of(meta)
    assert "nanobanana://" not in text.text  # the summary is the one 0.6.0 shipped


@pytest.mark.parametrize("version", WITHOUT_LINKS)
async def test_edit_image_sends_no_resource_link_to_old_handshake_clients(
    app_server: FastMCP, fake_backend: FakeImageService, monkeypatch: pytest.MonkeyPatch,
    version: str,
) -> None:
    async with client_for(app_server, version, monkeypatch) as client:
        generated = await client.call_tool("generate_image", {"prompt": "a red cube"})
        source = generated.structured_content["images"][0]["image_id"]
        edited = await client.call_tool(
            "edit_image", {"image": source, "instruction": "make it blue", "preview": "none"}
        )

    assert edited.is_error is False
    (text,) = edited.content
    assert isinstance(text, TextContent)
    (new,) = edited.structured_content["images"]
    assert new["parent_ids"] == [source]
    assert f"{new['image_id']} 8x8 {uri_of(new)}" in text.text.splitlines()[1]


@pytest.mark.parametrize("version", [*WITHOUT_LINKS, *WITH_LINKS, MODERN])
async def test_list_images_follows_the_negotiated_version(
    app_server: FastMCP, fake_backend: FakeImageService, monkeypatch: pytest.MonkeyPatch,
    version: str,
) -> None:
    async with client_for(app_server, version, monkeypatch) as client:
        await client.call_tool("generate_image", {"prompt": "a red cube", "n": 2,
                                                  "preview": "none"})
        listed = await client.call_tool("list_images", {})

    assert listed.is_error is False
    images = listed.structured_content["images"]
    assert len(images) == 2
    text, *links = listed.content
    assert isinstance(text, TextContent)
    if version in WITHOUT_LINKS:
        assert links == []
        for image, line in zip(images, text.text.splitlines()[1:], strict=True):
            assert line.startswith(f"{image['image_id']} generated 8x8 ")
            assert f" {uri_of(image)}" in line
    else:
        assert all(isinstance(link, ResourceLink) for link in links)
        assert [str(link.uri) for link in links] == [uri_of(image) for image in images]
        assert "nanobanana://" not in text.text


def without_per_call_values(content: dict[str, Any]) -> dict[str, Any]:
    """``structuredContent`` minus what differs between two identical calls.

    The handle and what is derived from it (URI, file name) are checked against
    each other first; ``created_at`` only has to be set.
    """
    images = []
    for image in content["images"]:
        image = dict(image)
        uri_of(image)
        handle = image.pop("image_id")
        del image["uri"]
        assert image.pop("path").endswith(f"-{handle[-6:]}.png")
        assert image.pop("created_at")
        images.append(image)
    return {**content, "images": images}


@pytest.mark.parametrize("version", WITHOUT_LINKS)
async def test_structured_content_is_the_same_with_and_without_links(
    app_server: FastMCP, fake_backend: FakeImageService, monkeypatch: pytest.MonkeyPatch,
    version: str,
) -> None:
    async with client_for(app_server, version, monkeypatch) as client:
        old = await client.call_tool("generate_image", {"prompt": "a red cube"})
    async with client_for(app_server, "2025-11-25", monkeypatch) as client:
        new = await client.call_tool("generate_image", {"prompt": "a red cube"})

    assert without_per_call_values(old.structured_content) == without_per_call_values(
        new.structured_content)


# --- the decision itself -----------------------------------------------------------------------


class _Request:
    def __init__(self, protocol_version: str | None) -> None:
        self.protocol_version = protocol_version


class _Ctx:
    def __init__(self, protocol_version: str | None, *, background: bool = False) -> None:
        self.request_context = _Request(protocol_version)
        self.is_background_task = background


class _NoRequest:
    is_background_task = False

    @property
    def request_context(self) -> Any:
        raise RuntimeError("no active request")


@pytest.mark.parametrize(("ctx", "expected"), [
    pytest.param(_Ctx("2024-11-05"), False, id="2024-11-05"),
    pytest.param(_Ctx("2025-03-26"), False, id="2025-03-26"),
    pytest.param(_Ctx("2025-06-18"), True, id="2025-06-18"),
    pytest.param(_Ctx("2025-11-25"), True, id="2025-11-25"),
    pytest.param(_Ctx(MODERN), True, id="stateless"),
    pytest.param(_Ctx(None), True, id="version-unknown"),
    pytest.param(_Ctx("2025-03-26", background=True), True, id="background-task"),
    pytest.param(_NoRequest(), True, id="no-request-context"),
    pytest.param(None, True, id="no-context"),
])
async def test_client_reads_resource_links(ctx: Any, expected: bool) -> None:
    assert client_reads_resource_links(ctx) is expected
