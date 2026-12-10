"""File extension and MIME type follow the bytes Gemini returned (T-P11-017, I127)."""

from __future__ import annotations

import base64
import io
from pathlib import Path
from typing import Any

from fastmcp import Client
from PIL import Image as PILImage
import pytest

from nanobanana_mcp_server import engine as engine_module
from nanobanana_mcp_server.config.settings import ModelTier, NanoBanana3Config
from nanobanana_mcp_server.core.exceptions import ImageProcessingError
from nanobanana_mcp_server.engine import InputImage
from nanobanana_mcp_server.models import load_registry
from nanobanana_mcp_server.store import ImageStore
from tests._fakes import FakeModels, fake_services, image_response, png_bytes, tool_app

FORMATS = [("PNG", ".png", "image/png"), ("JPEG", ".jpg", "image/jpeg"),
           ("WEBP", ".webp", "image/webp")]


def _bytes(fmt: str) -> bytes:
    buf = io.BytesIO()
    image = PILImage.new("RGB", (8, 8), (10, 120, 200))
    if fmt == "MPO":  # a JPEG with a second frame in an MPF segment
        second = PILImage.new("RGB", (8, 8), (200, 120, 10))
        image.save(buf, format=fmt, save_all=True, append_images=[second])
    else:
        image.save(buf, format=fmt)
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
    meta = await _run(_services(tmp_path, _bytes("PPM")), "generate")

    assert Path(meta["full_path"]).suffix == ".bin"
    assert meta["mime_type"] == "image/x-portable-anymap"


@pytest.mark.asyncio
@pytest.mark.parametrize("with_store", [True, False])
@pytest.mark.parametrize(
    ("fmt", "ext", "mime"),
    [("BMP", ".bmp", "image/bmp"), ("TIFF", ".tiff", "image/tiff"),
     ("MPO", ".jpg", "image/mpo")],
)
async def test_formats_gemini_is_not_expected_to_send_still_get_a_real_extension(
    tmp_path: Path, with_store: bool, fmt: str, ext: str, mime: str
) -> None:
    data = _bytes(fmt)
    services = _services(tmp_path, data, with_store=with_store)

    meta = await _run(services, "generate")

    assert Path(meta["full_path"]).suffix == ext
    assert Path(meta["full_path"]).read_bytes() == data
    assert meta["mime_type"] == mime


@pytest.mark.parametrize("fmt", ["BMP", "TIFF", "MPO"])
def test_the_stores_own_copy_of_those_formats_is_deleted_with_its_handle(
    tmp_path: Path, fmt: str
) -> None:
    store = ImageStore.open(tmp_path / "out")
    rec = store.store_bytes(_bytes(fmt), kind="imported")
    path = tmp_path / "out" / rec.storage_key

    report = store.delete_images([rec.image_id], dry_run=False)

    assert report.deleted == [rec.image_id]
    assert report.files_kept == []
    assert not path.exists()


def test_nb3_class_default_timeout_matches_the_registry() -> None:
    assert NanoBanana3Config().request_timeout == 300
    assert load_registry({}).tiers["nb3"].timeout_s == 300


async def _warnings(
    tmp_path: Path, fmt: str, *, operation: str = "generate", n: int = 1, **kwargs: Any
) -> list[str]:
    services = _services(tmp_path, _bytes(fmt))
    if operation == "generate":
        result = await services.engine.generate(
            tier=ModelTier.NB2, prompt="a fox", n=n, **kwargs)
    else:
        result = await services.engine.edit(
            tier=ModelTier.NB2, instruction="bluer", n=n,
            source=InputImage(data=png_bytes(), mime_type="image/png"), **kwargs)
    return result.warnings


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["generate", "edit"])
@pytest.mark.parametrize(
    ("fmt", "name", "mime"),
    [("JPEG", "icon.png", "image/jpeg"), ("PNG", "icon.jpg", "image/png"),
     ("WEBP", "icon.jpeg", "image/webp"), ("JPEG", "icon.gif", "image/jpeg"),
     ("BMP", "icon.png", "image/bmp"), ("JPEG", "ICON.PNG", "image/jpeg")],
)
async def test_warns_when_the_callers_extension_does_not_match_the_bytes(
    tmp_path: Path, operation: str, fmt: str, name: str, mime: str
) -> None:
    target = tmp_path / name

    warnings = await _warnings(
        tmp_path, fmt, operation=operation, output_path=str(target))

    assert len(warnings) == 1
    assert str(target.resolve()) in warnings[0] and mime in warnings[0]
    assert target.read_bytes() == _bytes(fmt)  # same name, not converted
    assert not target.with_suffix(".jpg" if target.suffix != ".jpg" else ".png").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fmt", "name"),
    [("PNG", "icon.png"), ("JPEG", "icon.jpg"), ("JPEG", "icon.jpeg"),
     ("JPEG", "ICON.JPG"), ("PNG", "ICON.PNG"), ("WEBP", "icon.webp"), ("MPO", "icon.jpg")],
)
async def test_no_warning_when_the_callers_extension_matches(
    tmp_path: Path, fmt: str, name: str
) -> None:
    assert await _warnings(tmp_path, fmt, output_path=str(tmp_path / name)) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["JPEG", "BMP"])
async def test_no_warning_for_names_the_server_chose(tmp_path: Path, fmt: str) -> None:
    assert await _warnings(tmp_path, fmt) == []
    assert await _warnings(tmp_path, fmt, output_path=f"{tmp_path / 'shots'}/") == []


@pytest.mark.asyncio
async def test_each_mismatched_file_is_named_in_its_own_warning(tmp_path: Path) -> None:
    warnings = await _warnings(tmp_path, "JPEG", n=2, output_path=str(tmp_path / "out.png"))

    assert len(warnings) == 2
    assert str((tmp_path / "out.png").resolve()) in warnings[0]
    assert str((tmp_path / "out_2.png").resolve()) in warnings[1]


@pytest.mark.asyncio
async def test_after_a_name_collision_the_warning_names_the_file_actually_written(
    tmp_path: Path,
) -> None:
    taken = tmp_path / "icon.png"
    taken.write_bytes(b"the caller's own file")

    warnings = await _warnings(tmp_path, "JPEG", output_path=str(taken))

    written = (tmp_path / "icon-1.png").resolve()
    assert len(warnings) == 1
    assert warnings[0].startswith(f"{written} ends in .png")
    assert written.read_bytes() == _bytes("JPEG")
    assert taken.read_bytes() == b"the caller's own file"


@pytest.mark.asyncio
@pytest.mark.parametrize(("fmt", "ext", "mime"), FORMATS)
async def test_preview_falls_back_to_the_full_image_in_its_own_format(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fmt: str, ext: str, mime: str
) -> None:
    def no_thumbnail(*args: Any, **kwargs: Any) -> bytes:
        raise OSError("no thumbnail")

    monkeypatch.setattr(engine_module, "thumbnail_bytes", no_thumbnail)
    data = _bytes(fmt)
    services = _services(tmp_path, data)

    result = await services.engine.generate(tier=ModelTier.NB2, prompt="a fox")

    (image,) = result.images
    preview = image.preview.to_image_content()
    assert preview.mime_type == mime
    assert base64.b64decode(preview.data) == data


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "expected"), [("icon.png", 1), ("icon.jpg", 0)])
async def test_the_tool_result_carries_the_warning(
    tmp_path: Path, name: str, expected: int
) -> None:
    models = FakeModels(default=lambda: image_response(_bytes("JPEG")))
    server, _ = tool_app(tmp_path, store=ImageStore.open(tmp_path / "out"), models=models)

    async with Client(server) as client:
        result = await client.call_tool(
            "generate_image", {"prompt": "a fox", "output_path": str(tmp_path / name)})

    warnings = result.structured_content["warnings"]
    assert len(warnings) == expected
    text = result.content[0].text
    assert all(f"Warning: {w}" in text for w in warnings)
    assert ("Warning:" in text) is bool(expected)
