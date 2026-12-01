"""Callers of utils.image_utils.validate_image_format must act on its result.

The function returns a bool; before 0.4.8 every caller ignored it, so an
unsupported MIME type was sent to Gemini anyway. No test here calls Gemini.
"""

import base64
from io import BytesIO
from unittest.mock import MagicMock

from PIL import Image as PILImage
import pytest

from nanobanana_mcp_server.config.settings import GeminiConfig, ProImageConfig, ServerConfig
from nanobanana_mcp_server.core.exceptions import ValidationError
from nanobanana_mcp_server.services.enhanced_image_service import EnhancedImageService
from nanobanana_mcp_server.services.file_image_service import FileImageService
from nanobanana_mcp_server.services.image_service import ImageService
from nanobanana_mcp_server.services.pro_image_service import ProImageService
from nanobanana_mcp_server.utils.image_utils import validate_image_format

pytestmark = pytest.mark.unit


def _b64_png() -> str:
    buf = BytesIO()
    PILImage.new("RGB", (8, 8), "red").save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode()


def test_validate_image_format_returns_bool() -> None:
    assert validate_image_format("image/png") is True
    assert validate_image_format("IMAGE/JPEG") is True
    assert validate_image_format("image/bmp") is False
    assert validate_image_format("text/plain") is False
    assert validate_image_format(None) is False
    assert validate_image_format("") is False


@pytest.mark.parametrize("mime_type", ["image/bmp", "application/pdf", "", None])
def test_pro_edit_rejects_unsupported_mime_before_calling_gemini(mime_type) -> None:
    client = MagicMock()
    service = ProImageService(client, ProImageConfig())
    with pytest.raises(ValidationError, match="Unsupported image format"):
        service.edit_images(instruction="x", base_image_b64=_b64_png(), mime_type=mime_type)
    client.generate_content.assert_not_called()


def test_pro_edit_rejects_unsupported_file_data_mime() -> None:
    client = MagicMock()
    service = ProImageService(client, ProImageConfig())
    part = {"file_data": {"file_uri": "files/abc", "mime_type": "image/tiff"}}
    with pytest.raises(ValidationError, match="image/tiff"):
        service.edit_images(instruction="x", file_data_part=part)
    client.generate_content.assert_not_called()


@pytest.mark.parametrize("mime_type", ["image/bmp", "", None])
def test_file_image_service_edit_rejects_unsupported_mime(tmp_path, mime_type) -> None:
    client = MagicMock()
    service = FileImageService(
        client, GeminiConfig(), ServerConfig(gemini_api_key="k", image_output_dir=str(tmp_path))
    )
    with pytest.raises(ValidationError, match="Unsupported image format"):
        service.edit_image("x", _b64_png(), mime_type=mime_type)
    client.generate_content.assert_not_called()


@pytest.mark.parametrize("mime_type", ["image/bmp", "", None])
def test_image_service_edit_rejects_unsupported_mime(mime_type) -> None:
    client = MagicMock()
    service = ImageService(client, GeminiConfig())
    with pytest.raises(ValidationError, match="Unsupported image format"):
        service.edit_image("x", _b64_png(), mime_type=mime_type)
    client.generate_content.assert_not_called()


def test_enhanced_edit_by_path_rejects_unsupported_mime(tmp_path, monkeypatch) -> None:
    # The path validator only allows image extensions, so force an unsupported
    # MIME type at detection to exercise the format check itself.
    src = tmp_path / "in.png"
    src.write_bytes(base64.b64decode(_b64_png()))
    monkeypatch.setattr(
        "nanobanana_mcp_server.services.enhanced_image_service.mimetypes.guess_type",
        lambda path: ("image/x-icon", None),
    )
    client = MagicMock()
    service = EnhancedImageService(
        client, MagicMock(), MagicMock(), GeminiConfig(), str(tmp_path / "out")
    )
    with pytest.raises(ValidationError, match="image/x-icon"):
        service.edit_image_by_path("x", str(src))
    client.generate_content.assert_not_called()
