"""NB2 and Pro images saved without output_path must persist in IMAGE_OUTPUT_DIR.

Until 0.4.7 these images went to ``IMAGE_OUTPUT_DIR/temp_images`` and were
deleted an hour later. No test here calls Gemini: the client is a stub.
"""

from io import BytesIO
import os
from pathlib import Path
import time

from PIL import Image as PILImage
import pytest

from nanobanana_mcp_server.config.settings import (
    GeminiConfig,
    NanoBanana2Config,
    ProImageConfig,
    ServerConfig,
)
from nanobanana_mcp_server.services.image_storage_service import (
    ImageStorageService,
    StoredImageInfo,
)
from nanobanana_mcp_server.services.pro_image_service import ProImageService

pytestmark = pytest.mark.unit


def _png_bytes(color: str = "red") -> bytes:
    buf = BytesIO()
    PILImage.new("RGB", (64, 48), color).save(buf, format="PNG")
    return buf.getvalue()


class _StubGeminiClient:
    """Stands in for GeminiClient; returns canned image bytes, never calls the API."""

    def __init__(self, images: list[bytes]):
        self._images = images
        self.calls = 0

    def generate_content(self, contents, config=None, aspect_ratio=None):
        self.calls += 1
        return object()

    def extract_images(self, response):
        return list(self._images)

    def create_image_parts(self, images_b64, mime_types):
        return [
            {"inline_data": {"data": b, "mime_type": m}}
            for b, m in zip(images_b64, mime_types, strict=True)
        ]


def _service(config, output_dir: Path, storage_dir: Path, images: list[bytes] | None = None):
    storage = ImageStorageService(GeminiConfig(), str(storage_dir))
    client = _StubGeminiClient(images or [_png_bytes()])
    return ProImageService(client, config, storage, output_dir=str(output_dir)), storage


@pytest.mark.parametrize(
    "config",
    [
        ProImageConfig(model_name="gemini-3-pro-image"),
        NanoBanana2Config(model_name="gemini-3.1-flash-image"),
    ],
    ids=["pro", "nb2"],
)
def test_generate_without_output_path_writes_to_output_dir(tmp_path: Path, config) -> None:
    out_dir = tmp_path / "out"
    temp_dir = out_dir / "temp_images"
    service, storage = _service(config, out_dir, temp_dir)

    _, metadata = service.generate_images(prompt="a banana", n=1)

    assert len(metadata) == 1
    full_path = Path(metadata[0]["full_path"])
    assert full_path.is_file()
    assert full_path.parent == out_dir.resolve()
    assert temp_dir not in full_path.parents
    assert "expires_at" not in metadata[0]
    assert metadata[0]["output_path_used"] is False
    assert full_path.name.startswith(f"{service._tier_label}_")
    # Nothing went into the expiring store.
    assert storage.image_registry == {}
    assert not temp_dir.exists()


@pytest.mark.parametrize(
    "config",
    [
        ProImageConfig(model_name="gemini-3-pro-image"),
        NanoBanana2Config(model_name="gemini-3.1-flash-image"),
    ],
    ids=["pro", "nb2"],
)
def test_edit_without_output_path_writes_to_output_dir(tmp_path: Path, config) -> None:
    import base64

    out_dir = tmp_path / "out"
    temp_dir = out_dir / "temp_images"
    service, storage = _service(config, out_dir, temp_dir)

    _, metadata = service.edit_images(
        instruction="make it blue",
        base_image_b64=base64.b64encode(_png_bytes()).decode(),
        mime_type="image/png",
    )

    full_path = Path(metadata[0]["full_path"])
    assert full_path.is_file()
    assert full_path.parent == out_dir.resolve()
    assert "expires_at" not in metadata[0]
    assert storage.image_registry == {}


def test_explicit_output_path_still_wins(tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    target = tmp_path / "elsewhere" / "pic.png"
    service, _ = _service(ProImageConfig(), out_dir, out_dir / "temp_images")

    _, metadata = service.generate_images(prompt="a banana", output_path=str(target))

    assert Path(metadata[0]["full_path"]) == target.resolve()
    assert target.is_file()
    assert metadata[0]["output_path_used"] is True


def test_initialize_services_routes_pro_and_nb2_to_output_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import nanobanana_mcp_server.services as services

    monkeypatch.setattr("nanobanana_mcp_server.config.settings.load_dotenv", lambda *a, **k: False)
    # Restore the module-level singletons afterwards.
    for name in list(vars(services)):
        if name.startswith("_") and name.endswith(("_service", "_client", "_selector", "_config")):
            monkeypatch.setattr(services, name, getattr(services, name))

    server_config = ServerConfig(gemini_api_key="test-key", image_output_dir=str(tmp_path))
    services.initialize_services(server_config, GeminiConfig())

    assert services.get_pro_image_service().output_dir == str(tmp_path)
    assert services.get_nb2_image_service().output_dir == str(tmp_path)


def _registry_entry(storage: ImageStorageService, image_id: str, expired_at: float) -> Path:
    storage.base_dir.mkdir(parents=True, exist_ok=True)
    storage.thumbnails_dir.mkdir(parents=True, exist_ok=True)
    full = storage.base_dir / f"{image_id}.png"
    thumb = storage.thumbnails_dir / f"{image_id}_thumb.jpg"
    full.write_bytes(_png_bytes())
    thumb.write_bytes(b"thumb")
    storage.image_registry[image_id] = StoredImageInfo(
        id=image_id,
        filename=full.name,
        full_path=str(full),
        thumbnail_path=str(thumb),
        size_bytes=full.stat().st_size,
        thumbnail_size_bytes=5,
        mime_type="image/png",
        created_at=expired_at - 3600,
        expires_at=expired_at,
        width=64,
        height=48,
        thumbnail_width=64,
        thumbnail_height=48,
        metadata={},
    )
    storage._save_registry()
    return full


def test_storage_service_never_deletes_expired_images(tmp_path: Path) -> None:
    base = tmp_path / "temp_images"
    storage = ImageStorageService(GeminiConfig(), str(base))
    expired = _registry_entry(storage, "old", expired_at=time.time() - 86400)

    # Every path that used to trigger expiry cleanup.
    reopened = ImageStorageService(GeminiConfig(), str(base))
    assert reopened.get_image_info("old") is not None
    assert [i.id for i in reopened.list_images()] == ["old"]
    assert reopened.get_storage_stats()["total_images"] == 1
    assert reopened.get_image_bytes("old") == expired.read_bytes()
    assert expired.is_file()


def test_storage_service_does_not_create_dirs_until_used(tmp_path: Path) -> None:
    base = tmp_path / "temp_images"
    ImageStorageService(GeminiConfig(), str(base))
    assert not base.exists()


def test_storage_service_store_still_works(tmp_path: Path) -> None:
    base = tmp_path / "temp_images"
    storage = ImageStorageService(GeminiConfig(), str(base))
    info = storage.store_image(_png_bytes(), "image/png")
    assert os.path.isfile(info.full_path)
    assert storage.get_thumbnail_base64(info.id)


@pytest.mark.parametrize(
    "config",
    [
        ProImageConfig(model_name="gemini-3-pro-image"),
        NanoBanana2Config(model_name="gemini-3.1-flash-image"),
    ],
    ids=["pro", "nb2"],
)
def test_use_storage_false_returns_in_memory_without_writing(tmp_path: Path, config) -> None:
    import base64

    out_dir = tmp_path / "out"
    temp_dir = out_dir / "temp_images"
    service, storage = _service(config, out_dir, temp_dir)

    images, metadata = service.generate_images(prompt="a banana", n=1, use_storage=False)
    assert len(images) == 1
    assert "full_path" not in metadata[0]

    images, metadata = service.edit_images(
        instruction="make it blue",
        base_image_b64=base64.b64encode(_png_bytes()).decode(),
        mime_type="image/png",
        use_storage=False,
    )
    assert len(images) == 1
    assert "full_path" not in metadata[0]

    assert not out_dir.exists()
    assert storage.image_registry == {}


def test_use_storage_false_still_honours_explicit_output_path(tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    target = tmp_path / "elsewhere" / "pic.png"
    service, _ = _service(ProImageConfig(), out_dir, out_dir / "temp_images")

    _, metadata = service.generate_images(
        prompt="a banana", output_path=str(target), use_storage=False
    )

    assert target.is_file()
    assert metadata[0]["output_path_used"] is True
