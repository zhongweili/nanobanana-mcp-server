"""Tests for model ID environment overrides and config-driven metadata."""

from unittest.mock import MagicMock

import pytest

from nanobanana_mcp_server.config.settings import (
    FlashImageConfig,
    GeminiConfig,
    ModelSelectionConfig,
    ModelTier,
    NanoBanana2Config,
    ProImageConfig,
    describe_default_model,
)
from nanobanana_mcp_server.services.model_selector import ModelSelector


def _disable_dotenv(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "nanobanana_mcp_server.config.settings.load_dotenv",
        lambda *args, **kwargs: False,
    )


@pytest.mark.unit
def test_model_configs_default_when_env_unset_or_whitespace(monkeypatch: pytest.MonkeyPatch) -> None:
    _disable_dotenv(monkeypatch)
    for var in ("NANOBANANA_FLASH_MODEL", "NANOBANANA_PRO_MODEL", "NANOBANANA_NB2_MODEL"):
        monkeypatch.delenv(var, raising=False)

    assert FlashImageConfig.from_env().model_name == "gemini-2.5-flash-image"
    assert GeminiConfig.from_env().model_name == "gemini-2.5-flash-image"
    assert ProImageConfig.from_env().model_name == "gemini-3-pro-image-preview"
    assert NanoBanana2Config.from_env().model_name == "gemini-3.1-flash-image-preview"

    monkeypatch.setenv("NANOBANANA_FLASH_MODEL", "   ")
    monkeypatch.setenv("NANOBANANA_PRO_MODEL", "\t\n")
    monkeypatch.setenv("NANOBANANA_NB2_MODEL", "")

    assert FlashImageConfig.from_env().model_name == "gemini-2.5-flash-image"
    assert GeminiConfig.from_env().model_name == "gemini-2.5-flash-image"
    assert ProImageConfig.from_env().model_name == "gemini-3-pro-image-preview"
    assert NanoBanana2Config.from_env().model_name == "gemini-3.1-flash-image-preview"


@pytest.mark.unit
def test_model_configs_override_and_trim_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _disable_dotenv(monkeypatch)
    monkeypatch.setenv("NANOBANANA_FLASH_MODEL", "  gemini-2.5-flash-custom  ")
    monkeypatch.setenv("NANOBANANA_PRO_MODEL", "  gemini-3-pro-image  ")
    monkeypatch.delenv("NANOBANANA_NB2_MODEL", raising=False)

    assert FlashImageConfig.from_env().model_name == "gemini-2.5-flash-custom"
    assert GeminiConfig.from_env().model_name == "gemini-2.5-flash-custom"
    assert ProImageConfig.from_env().model_name == "gemini-3-pro-image"
    # NanoBanana2Config subclasses ProImageConfig but must NOT inherit NANOBANANA_PRO_MODEL.
    assert NanoBanana2Config.from_env().model_name == "gemini-3.1-flash-image-preview"

    monkeypatch.setenv("NANOBANANA_NB2_MODEL", "  gemini-3.1-flash-image  ")
    assert NanoBanana2Config.from_env().model_name == "gemini-3.1-flash-image"


@pytest.mark.unit
def test_describe_default_model_reflects_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    _disable_dotenv(monkeypatch)
    monkeypatch.setenv("NANOBANANA_FLASH_MODEL", "gemini-2.5-flash-custom")
    monkeypatch.setenv("NANOBANANA_PRO_MODEL", "gemini-3-pro-image")
    monkeypatch.setenv("NANOBANANA_NB2_MODEL", "gemini-3.1-flash-image")

    assert describe_default_model(ModelTier.FLASH) == "flash (gemini-2.5-flash-custom)"
    assert describe_default_model(ModelTier.PRO) == "pro (gemini-3-pro-image)"
    assert describe_default_model(ModelTier.NB2) == "nb2 (gemini-3.1-flash-image)"
    auto_desc = describe_default_model(ModelTier.AUTO)
    assert "gemini-3.1-flash-image" in auto_desc
    assert "Pro" in auto_desc


@pytest.mark.unit
def test_engine_file_prefix_uses_tier_not_model_id(tmp_path) -> None:
    """Files are named after the tier (nb2_/pro_), whatever model ID is configured."""
    import asyncio
    from pathlib import Path

    from nanobanana_mcp_server.engine import ImageEngine
    from tests._fakes import fake_gemini_client

    engine = ImageEngine(
        {
            ModelTier.NB2: fake_gemini_client(NanoBanana2Config(model_name="gemini-3.1-flash-image")),
            ModelTier.PRO: fake_gemini_client(ProImageConfig(model_name="gemini-3-pro-image")),
        },
        output_dir=str(tmp_path),
    )
    for tier in (ModelTier.NB2, ModelTier.PRO):
        result = asyncio.run(engine.generate(tier=tier, prompt="x"))
        assert Path(result.metadata[0]["full_path"]).name.startswith(f"{tier.value}_")
        assert result.metadata[0]["model_tier"] == tier.value


@pytest.mark.unit
def test_model_selector_get_model_info_reads_service_configs() -> None:
    selector = ModelSelector(
        ModelSelectionConfig(),
        {
            ModelTier.FLASH: GeminiConfig(model_name="gemini-2.5-flash-custom"),
            ModelTier.PRO: ProImageConfig(model_name="gemini-3-pro-image"),
            ModelTier.NB2: NanoBanana2Config(model_name="gemini-3.1-flash-image"),
        },
    )

    assert selector.get_model_info(ModelTier.FLASH)["model_id"] == "gemini-2.5-flash-custom"
    assert selector.get_model_info(ModelTier.PRO)["model_id"] == "gemini-3-pro-image"
    assert selector.get_model_info(ModelTier.NB2)["model_id"] == "gemini-3.1-flash-image"


@pytest.mark.unit
def test_model_selector_get_model_info_falls_back_on_mocks() -> None:
    selector = ModelSelector(
        ModelSelectionConfig(),
        {ModelTier.FLASH: MagicMock(), ModelTier.PRO: MagicMock(), ModelTier.NB2: MagicMock()},
    )

    assert selector.get_model_info(ModelTier.FLASH)["model_id"] == FlashImageConfig.model_name
    assert selector.get_model_info(ModelTier.PRO)["model_id"] == ProImageConfig.model_name
    assert selector.get_model_info(ModelTier.NB2)["model_id"] == NanoBanana2Config.model_name
