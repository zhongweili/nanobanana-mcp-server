"""nanobanana://images/{id}[/thumbnail|/meta] through the MCP protocol, in both eras."""

from __future__ import annotations

import base64
import io
import json
from typing import TYPE_CHECKING

from fastmcp import Client, FastMCP
from mcp.shared.exceptions import MCPError
from PIL import Image as PILImage
import pytest

from nanobanana_mcp_server.config.settings import ServerConfig
from nanobanana_mcp_server.core.server import NanoBananaMCP
from nanobanana_mcp_server.store import ImageRecord, ImageStore, new_image_id
from tests._fakes import fake_services

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

ERAS = ["legacy", "2026-07-28"]
INVALID_PARAMS = -32602


def _png() -> bytes:
    buf = io.BytesIO()
    PILImage.new("RGB", (64, 32), (5, 6, 7)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def app() -> NanoBananaMCP:
    return NanoBananaMCP(ServerConfig())


@pytest.fixture
def store(tmp_path: Path, app: NanoBananaMCP) -> Iterator[ImageStore]:
    s = ImageStore(tmp_path / "images")
    app.services = fake_services(tmp_path, store=s)  # injected by the server lifespan
    yield s
    s.close()


@pytest.fixture
def server(app: NanoBananaMCP) -> FastMCP:
    return app.server


@pytest.fixture
def rec(store: ImageStore) -> ImageRecord:
    return store.store_bytes(_png(), prompt="resource test", params={"resolution": "1k"})


async def test_templates_are_listed(server: FastMCP) -> None:
    async with Client(server) as client:
        templates = await client.list_resource_templates()
    uris = {t.uri_template for t in templates}
    assert {
        "nanobanana://images/{image_id}",
        "nanobanana://images/{image_id}/thumbnail",
        "nanobanana://images/{image_id}/meta",
    } <= uris


@pytest.mark.parametrize("mode", ERAS)
async def test_read_original(server: FastMCP, rec: ImageRecord, mode: str) -> None:
    async with Client(server, mode=mode) as client:
        result = await client.read_resource_mcp(rec.uri)
    (content,) = result.contents
    assert content.mime_type == "image/png"
    assert base64.b64decode(content.blob) == _png()


@pytest.mark.parametrize("mode", ERAS)
async def test_read_thumbnail(server: FastMCP, rec: ImageRecord, mode: str) -> None:
    async with Client(server, mode=mode) as client:
        result = await client.read_resource_mcp(f"{rec.uri}/thumbnail")
    (content,) = result.contents
    assert content.mime_type == "image/jpeg"
    with PILImage.open(io.BytesIO(base64.b64decode(content.blob))) as im:
        assert im.format == "JPEG"


@pytest.mark.parametrize("mode", ERAS)
async def test_read_meta(server: FastMCP, rec: ImageRecord, mode: str) -> None:
    async with Client(server, mode=mode) as client:
        result = await client.read_resource_mcp(f"{rec.uri}/meta")
    (content,) = result.contents
    assert content.mime_type == "application/json"
    meta = json.loads(content.text)
    assert meta["image_id"] == rec.image_id
    assert meta["prompt"] == "resource test"
    assert meta["width"] == 64 and meta["height"] == 32


async def test_modern_reads_are_private(server: FastMCP, rec: ImageRecord) -> None:
    async with Client(server, mode="2026-07-28") as client:
        for suffix in ("", "/thumbnail", "/meta"):
            raw = (await client.read_resource_mcp(rec.uri + suffix)).model_dump(
                by_alias=True, exclude_none=True
            )
            assert raw["cacheScope"] == "private"


@pytest.mark.parametrize("mode", ERAS)
@pytest.mark.parametrize("suffix", ["", "/thumbnail", "/meta"])
@pytest.mark.parametrize(
    "image_id",
    [
        pytest.param("unknown", id="well-formed-unknown"),
        pytest.param("img_short", id="malformed"),
        pytest.param("img_" + "i" * 26, id="lowercase"),
    ],
)
async def test_unknown_id_is_invalid_params(
    server: FastMCP, store: ImageStore, mode: str, suffix: str, image_id: str
) -> None:
    if image_id == "unknown":
        image_id = new_image_id()
    async with Client(server, mode=mode) as client:
        with pytest.raises(MCPError) as exc:
            await client.read_resource_mcp(f"nanobanana://images/{image_id}{suffix}")
    assert exc.value.error.code == INVALID_PARAMS


async def test_expired_id_is_invalid_params(
    tmp_path: Path, app: NanoBananaMCP, server: FastMCP
) -> None:
    from datetime import UTC, datetime, timedelta

    now = [datetime(2026, 1, 1, tzinfo=UTC)]
    s = ImageStore(tmp_path / "images", retention_days=1, clock=lambda: now[0])
    app.services = fake_services(tmp_path, store=s)
    rec = s.store_bytes(_png())
    now[0] += timedelta(days=1)
    async with Client(server) as client:
        with pytest.raises(MCPError) as exc:
            await client.read_resource_mcp(rec.uri)
    assert exc.value.error.code == INVALID_PARAMS
    s.close()


@pytest.mark.parametrize("services", ["none", "store_failed"])
async def test_store_unavailable_is_invalid_params(
    tmp_path: Path, app: NanoBananaMCP, server: FastMCP, services: str
) -> None:
    # No services at all, or services whose store failed to open.
    app.services = None if services == "none" else fake_services(tmp_path, store=None)
    async with Client(server) as client:
        with pytest.raises(MCPError) as exc:
            await client.read_resource_mcp(f"nanobanana://images/{new_image_id()}")
    assert exc.value.error.code == INVALID_PARAMS
