"""Fixtures for protocol contract tests. Nothing here talks to Gemini."""

from __future__ import annotations

import io
from typing import TYPE_CHECKING, Any

from fastmcp.utilities.types import Image as MCPImage
from PIL import Image as PILImage
import pytest

from nanobanana_mcp_server.config.settings import ModelTier, ServerConfig
from nanobanana_mcp_server.core.server import NanoBananaMCP
from nanobanana_mcp_server.store import ImageStore

if TYPE_CHECKING:
    from collections.abc import Iterator

    from fastmcp import FastMCP


def _png_bytes() -> bytes:
    buf = io.BytesIO()
    PILImage.new("RGB", (8, 8), (200, 30, 30)).save(buf, format="PNG")
    return buf.getvalue()


PNG_BYTES = _png_bytes()


@pytest.fixture
def app_server() -> FastMCP:
    """The production FastMCP server with every tool, resource and prompt registered."""
    return NanoBananaMCP(ServerConfig()).server


class FakeImageService:
    """Stands in for the NB2/Pro service: returns one 8x8 PNG, records calls."""

    def __init__(self, tmp_path: Any) -> None:
        self.calls: list[dict[str, Any]] = []
        self._path = tmp_path / "fake-output.png"
        self._path.write_bytes(PNG_BYTES)

    def generate_images(self, **kwargs: Any) -> tuple[list[MCPImage], list[dict[str, Any]]]:
        self.calls.append(kwargs)
        meta = {
            "full_path": str(self._path),
            "width": 8,
            "height": 8,
            "size_bytes": len(PNG_BYTES),
        }
        return [MCPImage(data=PNG_BYTES, format="png")], [meta]


class FakeModelSelector:
    def __init__(self, service: FakeImageService) -> None:
        self.service = service

    def select_model(self, **kwargs: Any) -> tuple[FakeImageService, ModelTier]:
        return self.service, ModelTier.NB2

    def get_model_info(self, tier: ModelTier) -> dict[str, str]:
        return {
            "tier": tier.value,
            "name": "Fake NB2",
            "model_id": "fake-nb2-model",
            "emoji": "🧪",
        }


class _UnusedFlashService:
    """generate_image fetches the Flash service up front; using it is a test failure."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"contract tests must not reach the Flash service ({name})")


@pytest.fixture
def image_store(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Iterator[ImageStore]:
    """A handle store rooted in tmp_path, served to the tool and the image resources."""
    store = ImageStore(tmp_path / "store")
    monkeypatch.setattr("nanobanana_mcp_server.services.get_image_store", lambda: store)
    yield store
    store.close()


@pytest.fixture
def fake_backend(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, image_store: ImageStore
) -> FakeImageService:
    """Route generate_image to an in-process fake; any real service lookup fails loudly."""
    service = FakeImageService(tmp_path)
    selector = FakeModelSelector(service)
    monkeypatch.setattr("nanobanana_mcp_server.services.get_model_selector", lambda: selector)
    monkeypatch.setattr(
        "nanobanana_mcp_server.services.get_server_config",
        lambda: ServerConfig(return_full_image=False),
    )

    monkeypatch.setattr(
        "nanobanana_mcp_server.tools.generate_image._get_enhanced_image_service",
        _UnusedFlashService,
    )
    return service
