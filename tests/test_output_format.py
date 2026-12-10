"""File extension and MIME type follow the bytes Gemini returned (T-P11-017, I127)."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

from PIL import Image as PILImage
import pytest

from nanobanana_mcp_server.config.settings import ModelTier, NanoBanana3Config
from nanobanana_mcp_server.core.exceptions import ImageProcessingError
from nanobanana_mcp_server.engine import InputImage
from nanobanana_mcp_server.models import load_registry
from nanobanana_mcp_server.store import ImageStore
from tests._fakes import FakeModels, fake_services, image_response, png_bytes

FORMATS = [("PNG", ".png", "image/png"), ("JPEG", ".jpg", "image/jpeg"),
           ("WEBP", ".webp", "image/webp")]


def _bytes(fmt: str) -> bytes:
    buf = io.BytesIO()
    PILImage.new("RGB", (8, 8), (10, 120, 200)).save(buf, format=fmt)
    return buf.getvalue()


def _services(tmp_path: Path, data: bytes, *, with_store: bool = True) -> Any:
    store = ImageStore.open(tmp_path / "out") if with_store else None
    models = FakeModels(default=lambda: image_response(data))
    return fake_services(tmp_path, store=store, models=models)


async def _run(services: Any, operation: str, **kwargs: Any) -> dict[str, Any]:
    if operation == "generate":
        result = await services.engine.generate(tier=ModelTier.NB2, prompt="a fox", **kwargs)
    else:
        result = await services.engine.edit(
            tier=ModelTier.NB2, instruction="bluer",
            source=InputImage(data=png_bytes(), mime_type="image/png"), **kwargs)
    return result.metadata[0]


def _reported_mime(meta: dict[str, Any]) -> str:
    return meta["result_mime_type" if meta.get("type") == "edit" else "mime_type"]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["generate", "edit"])
@pytest.mark.parametrize(("fmt", "ext", "mime"), FORMATS)
async def test_default_file_extension_and_mime_match_the_bytes(
    tmp_path: Path, operation: str, fmt: str, ext: str, mime: str
) -> None:
    data = _bytes(fmt)
    services = _services(tmp_path, data)

    meta = await _run(services, operation)

    path = Path(meta["full_path"])
    assert path.suffix == ext
    assert path.read_bytes() == data  # never transcoded
    assert _reported_mime(meta) == mime
    rec = services.store.get(meta["image_id"])
    assert rec.mime_type == mime
    assert Path(rec.storage_key).suffix == ext


@pytest.mark.asyncio
async def test_without_a_store_the_metadata_alone_is_right(tmp_path: Path) -> None:
    meta = await _run(_services(tmp_path, _bytes("JPEG"), with_store=False), "generate")

    assert Path(meta["full_path"]).suffix == ".jpg"
    assert meta["mime_type"] == "image/jpeg"


@pytest.mark.asyncio
async def test_output_path_directory_names_the_file_by_its_bytes(tmp_path: Path) -> None:
    services = _services(tmp_path, _bytes("JPEG"))

    meta = await _run(services, "generate", output_path=f"{tmp_path / 'shots'}/")

    assert Path(meta["full_path"]).parent == (tmp_path / "shots").resolve()
    assert Path(meta["full_path"]).suffix == ".jpg"


@pytest.mark.asyncio
async def test_output_path_file_name_is_kept_while_mime_and_stored_copy_follow_the_bytes(
    tmp_path: Path,
) -> None:
    data = _bytes("JPEG")
    services = _services(tmp_path, data)

    meta = await _run(services, "generate", output_path=str(tmp_path / "icon.png"))

    assert Path(meta["full_path"]) == (tmp_path / "icon.png").resolve()  # as the caller wrote it
    assert Path(meta["full_path"]).read_bytes() == data
    assert meta["mime_type"] == "image/jpeg"
    rec = services.store.get(meta["image_id"])
    assert (Path(rec.storage_key).suffix, rec.mime_type) == (".jpg", "image/jpeg")


@pytest.mark.asyncio
async def test_unknown_bytes_are_rejected_and_nothing_is_written(tmp_path: Path) -> None:
    services = _services(tmp_path, b"not an image at all", with_store=False)

    with pytest.raises(ImageProcessingError):
        await _run(services, "generate")

    assert not list((tmp_path / "out").glob("*"))


@pytest.mark.asyncio
async def test_readable_but_unlisted_format_is_not_labelled_png(tmp_path: Path) -> None:
    meta = await _run(_services(tmp_path, _bytes("BMP")), "generate")

    assert Path(meta["full_path"]).suffix == ".bin"
    assert meta["mime_type"] == "image/bmp"


def test_nb3_class_default_timeout_matches_the_registry() -> None:
    assert NanoBanana3Config().request_timeout == 300
    assert load_registry({}).tiers["nb3"].timeout_s == 300
