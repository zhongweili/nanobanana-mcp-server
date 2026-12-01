"""Fixtures for protocol contract tests. Nothing here talks to Gemini."""

from __future__ import annotations

import io
from typing import TYPE_CHECKING, Any

from PIL import Image as PILImage
import pytest

from nanobanana_mcp_server.config.settings import ServerConfig
from nanobanana_mcp_server.core.server import NanoBananaMCP
from nanobanana_mcp_server.store import ImageStore
from tests._fakes import FakeModels, fake_services, image_response

if TYPE_CHECKING:
    from collections.abc import Iterator

    from fastmcp import FastMCP

    from nanobanana_mcp_server.engine import ImageEngine


def _png_bytes() -> bytes:
    buf = io.BytesIO()
    PILImage.new("RGB", (8, 8), (200, 30, 30)).save(buf, format="PNG")
    return buf.getvalue()


PNG_BYTES = _png_bytes()


@pytest.fixture
def app() -> NanoBananaMCP:
    """The production server wrapper; tests that call tools attach fake services to it."""
    return NanoBananaMCP(ServerConfig())


@pytest.fixture
def app_server(app: NanoBananaMCP) -> FastMCP:
    """The production FastMCP server with every tool, resource and prompt registered."""
    return app.server


class FakeImageService:
    """Records each ImageEngine.generate/edit call, then runs the real engine.

    The engine sits on fake Gemini models (tests/_fakes.py) that return one 8x8
    PNG, so everything after the Gemini request is production code.
    """

    def __init__(self, engine: ImageEngine) -> None:
        self.calls: list[dict[str, Any]] = []
        for name in ("generate", "edit"):
            setattr(engine, name, self._recording(getattr(engine, name)))

    def _recording(self, method: Any) -> Any:
        async def wrapper(**kwargs: Any) -> Any:
            self.calls.append(kwargs)
            return await method(**kwargs)

        return wrapper


@pytest.fixture
def image_store(tmp_path: Any) -> Iterator[ImageStore]:
    """A handle store rooted in tmp_path, served to the tool and the image resources."""
    store = ImageStore(tmp_path / "store")
    yield store
    store.close()


@pytest.fixture
def fake_backend(app: NanoBananaMCP, tmp_path: Any, image_store: ImageStore) -> FakeImageService:
    """Route generate_image to the engine on fake Gemini models; nothing leaves the process."""
    models = FakeModels(default=lambda: image_response(PNG_BYTES))
    services = fake_services(tmp_path, store=image_store, models=models)
    backend = FakeImageService(services.engine)
    app.services = services
    return backend
