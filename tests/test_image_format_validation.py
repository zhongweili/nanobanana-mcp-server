"""Callers of utils.image_utils.validate_image_format must act on its result.

The function returns a bool; before 0.4.8 every caller ignored it, so an
unsupported MIME type was sent to Gemini anyway. No test here calls Gemini.
"""

import asyncio
import base64
from io import BytesIO

from PIL import Image as PILImage
import pytest

from nanobanana_mcp_server.config.settings import ModelTier
from nanobanana_mcp_server.core.exceptions import ValidationError
from nanobanana_mcp_server.engine import InputImage
from nanobanana_mcp_server.utils.image_utils import validate_image_format
from tests._fakes import fake_services, models_of

pytestmark = pytest.mark.unit


def _b64_png() -> str:
    buf = BytesIO()
    PILImage.new("RGB", (8, 8), "red").save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode()


def _no_gemini_calls(services) -> None:
    for tier in (ModelTier.FLASH, ModelTier.PRO, ModelTier.NB2):
        assert models_of(services, tier).calls == []


def test_validate_image_format_returns_bool() -> None:
    assert validate_image_format("image/png") is True
    assert validate_image_format("IMAGE/JPEG") is True
    assert validate_image_format("image/bmp") is False
    assert validate_image_format("text/plain") is False
    assert validate_image_format(None) is False
    assert validate_image_format("") is False


@pytest.mark.parametrize("mime_type", ["image/bmp", "application/pdf", "", None])
def test_pro_edit_rejects_unsupported_mime_before_calling_gemini(tmp_path, mime_type) -> None:
    services = fake_services(tmp_path)
    source = InputImage(data=base64.b64decode(_b64_png()), mime_type=mime_type)
    with pytest.raises(ValidationError, match="Unsupported image format"):
        asyncio.run(services.engine.edit(tier=ModelTier.PRO, instruction="x", source=source))
    _no_gemini_calls(services)


def test_pro_edit_rejects_unsupported_file_data_mime(tmp_path) -> None:
    services = fake_services(tmp_path)
    part = {"file_data": {"file_uri": "files/abc", "mime_type": "image/tiff"}}
    source = InputImage.from_file_data_part(part)
    with pytest.raises(ValidationError, match="image/tiff"):
        asyncio.run(services.engine.edit(tier=ModelTier.PRO, instruction="x", source=source))
    _no_gemini_calls(services)


@pytest.mark.parametrize("mime_type", ["image/bmp", "", None])
def test_flash_edit_rejects_unsupported_mime(tmp_path, mime_type) -> None:
    services = fake_services(tmp_path)
    source = InputImage(data=base64.b64decode(_b64_png()), mime_type=mime_type)
    with pytest.raises(ValidationError, match="Unsupported image format"):
        asyncio.run(services.engine.edit(tier=ModelTier.FLASH, instruction="x", source=source))
    _no_gemini_calls(services)


@pytest.mark.parametrize("mime_type", ["image/bmp", "", None])
def test_generate_rejects_unsupported_reference_mime(tmp_path, mime_type) -> None:
    services = fake_services(tmp_path)
    ref = InputImage(data=base64.b64decode(_b64_png()), mime_type=mime_type)
    with pytest.raises(ValidationError, match="Unsupported image format"):
        asyncio.run(
            services.engine.generate(tier=ModelTier.NB2, prompt="x", input_images=[ref])
        )
    _no_gemini_calls(services)


def test_edit_by_path_rejects_unsupported_mime(tmp_path, monkeypatch) -> None:
    # The path validator only allows image extensions, so force an unsupported
    # MIME type at detection to exercise the format check itself.
    src = tmp_path / "in.png"
    src.write_bytes(base64.b64decode(_b64_png()))
    monkeypatch.setattr(
        "nanobanana_mcp_server.engine.mimetypes.guess_type",
        lambda path: ("image/x-icon", None),
    )
    services = fake_services(tmp_path)
    with pytest.raises(ValidationError, match="image/x-icon"):
        asyncio.run(
            services.engine.edit(
                tier=ModelTier.FLASH, instruction="x", source=InputImage.from_path(str(src))
            )
        )
    _no_gemini_calls(services)
