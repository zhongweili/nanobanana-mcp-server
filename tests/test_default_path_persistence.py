"""NB2 and Pro images saved without output_path must persist in IMAGE_OUTPUT_DIR.

Until 0.4.7 these images went to ``IMAGE_OUTPUT_DIR/temp_images`` and were
deleted an hour later. No test here calls Gemini: the models are faked at
``client.aio.models`` (tests/_fakes.py) under the real ``ImageEngine``.
"""

import asyncio
from dataclasses import asdict
import json
from pathlib import Path
import time

import pytest

from nanobanana_mcp_server.config.settings import (
    GeminiConfig,
    ModelTier,
    NanoBanana2Config,
    ProImageConfig,
    ServerConfig,
)
from nanobanana_mcp_server.engine import ImageEngine, InputImage
from nanobanana_mcp_server.services.image_storage_service import (
    ImageStorageService,
    StoredImageInfo,
)
from tests._fakes import FakeModels, fake_gemini_client, image_response, png_bytes

pytestmark = pytest.mark.unit


def _png_bytes(color: str = "red") -> bytes:
    return png_bytes((64, 48), (255, 0, 0) if color == "red" else (0, 0, 255))


def _engine(config, output_dir: Path) -> tuple[ImageEngine, ModelTier, FakeModels]:
    tier = ModelTier.NB2 if isinstance(config, NanoBanana2Config) else ModelTier.PRO
    models = FakeModels(default=lambda: image_response(_png_bytes()))
    engine = ImageEngine({tier: fake_gemini_client(config, models)}, output_dir=str(output_dir))
    return engine, tier, models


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
    engine, tier, _ = _engine(config, out_dir)

    result = asyncio.run(engine.generate(tier=tier, prompt="a banana", n=1))
    metadata = result.metadata

    assert len(metadata) == 1
    full_path = Path(metadata[0]["full_path"])
    assert full_path.is_file()
    assert full_path.parent == out_dir.resolve()
    assert temp_dir not in full_path.parents
    assert "expires_at" not in metadata[0]
    assert metadata[0]["output_path_used"] is False
    assert full_path.name.startswith(f"{tier.value}_")
    # Nothing went into the old expiring store.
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
    out_dir = tmp_path / "out"
    temp_dir = out_dir / "temp_images"
    engine, tier, _ = _engine(config, out_dir)

    result = asyncio.run(
        engine.edit(
            tier=tier,
            instruction="make it blue",
            source=InputImage(data=_png_bytes(), mime_type="image/png"),
        )
    )
    metadata = result.metadata

    full_path = Path(metadata[0]["full_path"])
    assert full_path.is_file()
    assert full_path.parent == out_dir.resolve()
    assert "expires_at" not in metadata[0]
    assert not temp_dir.exists()


def test_explicit_output_path_still_wins(tmp_path: Path) -> None:
    out_dir = tmp_path / "out"
    target = tmp_path / "elsewhere" / "pic.png"
    engine, tier, _ = _engine(ProImageConfig(), out_dir)

    result = asyncio.run(engine.generate(tier=tier, prompt="a banana", output_path=str(target)))
    metadata = result.metadata

    assert Path(metadata[0]["full_path"]) == target.resolve()
    assert target.is_file()
    assert metadata[0]["output_path_used"] is True


def test_build_services_routes_every_tier_to_output_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nanobanana_mcp_server.services import build_services

    monkeypatch.setattr("nanobanana_mcp_server.config.settings.load_dotenv", lambda *a, **k: False)

    server_config = ServerConfig(gemini_api_key="test-key", image_output_dir=str(tmp_path))
    services = build_services(server_config, GeminiConfig())

    assert services.engine.output_dir == str(tmp_path)
    assert set(services.engine.clients) == {ModelTier.FLASH, ModelTier.PRO, ModelTier.NB2, ModelTier.NB3}
    # Nothing is opened until the lifespan runs.
    assert services.store is None
    assert not (tmp_path / ".nanobanana").exists()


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
    # Write the registry file the way 0.4.7 did; nothing writes it since 0.4.8.
    storage.metadata_file.write_text(
        json.dumps({k: asdict(v) for k, v in storage.image_registry.items()})
    )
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
