"""generate_image routes each mode and tier to the right model, through the real engine.

Gemini is faked at ``client.aio.models`` (tests/_fakes.py); nothing leaves the process.
"""

import asyncio
import os

from fastmcp import FastMCP
from google.genai import types as gx
import pytest

from nanobanana_mcp_server.config.settings import ModelTier
from tests._fakes import ctx_for, fake_services, models_of
from tests._helpers import registered_tools


class _FakeFilesAPIService:
    def __init__(self):
        self.calls = []

    def create_file_data_part(self, file_id: str):
        self.calls.append(file_id)
        return {"file_data": {"mime_type": "image/png", "uri": "https://example.test/file.png"}}


def _get_generate_image_fn():
    from nanobanana_mcp_server.tools.generate_image import register_generate_image_tool

    server = FastMCP("test")
    register_generate_image_tool(server)
    tool = registered_tools(server)[0]
    return tool.fn


def _call(services, **kwargs):
    return asyncio.run(_get_generate_image_fn()(_ctx=ctx_for(services), **kwargs))


def _other_tiers_untouched(services, tier: ModelTier) -> None:
    for other in ModelTier:
        if other not in (tier, ModelTier.AUTO):
            assert models_of(services, other).calls == []


@pytest.mark.unit
def test_edit_mode_pro_routes_to_selected_service_for_path(tmp_path):
    src = tmp_path / "src.png"
    src.write_bytes(b"not-a-real-png-but-ok-for-tool")
    out = tmp_path / "out.png"
    services = fake_services(tmp_path)

    result = _call(
        services,
        prompt="make it cooler",
        mode="edit",
        model_tier="pro",
        input_image_path_1=str(src),
        output_path=str(out),
        thinking_level="high",
    )

    calls = models_of(services, ModelTier.PRO).calls
    assert calls, "Expected the Pro model to be called"
    _other_tiers_untouched(services, ModelTier.PRO)
    assert calls[0]["model"] == "gemini-3-pro-image-preview"
    assert calls[0]["contents"][0].inline_data.data == src.read_bytes()
    assert calls[0]["config"].thinking_config is None  # Pro does not take thinking_level
    assert out.is_file()
    assert result.structured_content["images"][0]["full_path"] == str(out.resolve())
    assert result.structured_content["mode"] == "edit"
    assert result.structured_content["model_tier"] == "pro"
    assert result.structured_content["model_id"] == "gemini-3-pro-image-preview"


@pytest.mark.unit
def test_edit_mode_nb2_routes_to_selected_service_for_file_id(tmp_path):
    files_api = _FakeFilesAPIService()
    services = fake_services(tmp_path, files_api=files_api)
    out_dir = tmp_path / "edits"
    out_dir.mkdir()

    result = _call(
        services,
        prompt="add a hat",
        mode="edit",
        model_tier="nb2",
        file_id="files/abc123",
        output_path=str(out_dir) + os.sep,
        thinking_level="high",
    )

    assert files_api.calls == ["files/abc123"]
    calls = models_of(services, ModelTier.NB2).calls
    assert calls, "Expected the NB2 model to be called"
    _other_tiers_untouched(services, ModelTier.NB2)
    part = calls[0]["contents"][0]
    assert part.file_data.file_uri.startswith("https://")
    assert calls[0]["config"].thinking_config.thinking_level == gx.ThinkingLevel.HIGH
    meta = result.structured_content["images"][0]
    assert meta["full_path"].startswith(str(out_dir.resolve()))
    assert meta["parent_file_id"] == "files/abc123"
    assert result.structured_content["model_tier"] == "nb2"
    assert result.structured_content["model_id"] == "gemini-3.1-flash-image-preview"
    assert result.structured_content["thinking_level"] == "high"


@pytest.mark.unit
def test_edit_mode_flash_routes_to_enhanced_service(tmp_path):
    src = tmp_path / "src.png"
    src.write_bytes(b"x")
    out = tmp_path / "out.png"
    services = fake_services(tmp_path)

    result = _call(
        services,
        prompt="brighten it",
        mode="edit",
        model_tier="flash",
        input_image_path_1=str(src),
        output_path=str(out),
    )

    calls = models_of(services, ModelTier.FLASH).calls
    assert calls and calls[0]["contents"][1] == "brighten it"  # Flash sends the bare instruction
    _other_tiers_untouched(services, ModelTier.FLASH)
    assert out.is_file()
    assert result.structured_content["images"][0]["source_path"] == str(src.resolve())
    assert result.structured_content["model_tier"] == "flash"
    assert result.structured_content["model_id"] == "gemini-2.5-flash-image"


@pytest.mark.unit
def test_generate_mode_nb2_routes_thinking_and_extreme_aspect_ratio(tmp_path):
    services = fake_services(tmp_path)
    out_dir = tmp_path / "generated"
    out_dir.mkdir()

    result = _call(
        services,
        prompt="make a panorama",
        mode="generate",
        model_tier="nb2",
        thinking_level="high",
        aspect_ratio="4:1",
        output_path=str(out_dir) + os.sep,
    )

    calls = models_of(services, ModelTier.NB2).calls
    assert calls, "Expected the NB2 model to be called"
    config = calls[0]["config"]
    assert config.thinking_config.thinking_level == gx.ThinkingLevel.HIGH
    assert config.image_config.aspect_ratio == "4:1"
    assert result.structured_content["model_tier"] == "nb2"
    assert result.structured_content["thinking_level"] == "high"
    assert result.structured_content["aspect_ratio"] == "4:1"
