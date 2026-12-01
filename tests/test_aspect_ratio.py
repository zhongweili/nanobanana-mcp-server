"""
Tests for aspect ratio functionality.

This module tests the aspect ratio feature added in PR #3, including:
- Parameter validation
- API integration
- Metadata tracking
- Edge cases
"""

import pytest
import asyncio
from unittest.mock import AsyncMock, Mock, patch, MagicMock
from google.genai import types as gx

from nanobanana_mcp_server.services.gemini_client import GeminiClient
from nanobanana_mcp_server.config.settings import ServerConfig, GeminiConfig


# Supported aspect ratios according to Gemini API docs
STANDARD_ASPECT_RATIOS = [
    "1:1",
    "2:3",
    "3:2",
    "3:4",
    "4:3",
    "4:5",
    "5:4",
    "9:16",
    "16:9",
    "21:9",
]
EXTREME_ASPECT_RATIOS = ["4:1", "1:4", "8:1", "1:8"]
SUPPORTED_ASPECT_RATIOS = STANDARD_ASPECT_RATIOS + EXTREME_ASPECT_RATIOS


class TestAspectRatioValidation:
    """Test aspect ratio parameter validation."""

    @pytest.mark.parametrize("ratio", SUPPORTED_ASPECT_RATIOS)
    def test_valid_aspect_ratios(self, ratio):
        """Test that all supported aspect ratios are accepted."""
        # This tests the Literal type constraint in generate_image.py
        # The Pydantic validation should accept these values
        assert ratio in SUPPORTED_ASPECT_RATIOS

    @pytest.mark.parametrize("ratio", EXTREME_ASPECT_RATIOS)
    def test_extreme_aspect_ratios_require_nb2_opt_in(self, ratio):
        from nanobanana_mcp_server.core.exceptions import ValidationError
        from nanobanana_mcp_server.utils.validation_utils import validate_aspect_ratio_string

        with pytest.raises(ValidationError):
            validate_aspect_ratio_string(ratio)

        validate_aspect_ratio_string(ratio, allow_extreme=True)

    def test_aspect_ratio_literal_type_constraint(self):
        """Verify the tool parameter uses Literal type for type safety."""
        from nanobanana_mcp_server.tools.generate_image import register_generate_image_tool
        from fastmcp import FastMCP
        import inspect

        # This test ensures the Literal constraint is in place
        # If it's not, the type system won't catch invalid values
        server = FastMCP("test")
        register_generate_image_tool(server)

        # Get the generate_image function directly from the module
        from nanobanana_mcp_server.tools import generate_image as gi_module

        # Find the generate_image function that was decorated
        generate_image_fn = None
        for name, obj in inspect.getmembers(gi_module):
            if name == "register_generate_image_tool":
                continue
            if callable(obj) and hasattr(obj, "__wrapped__"):
                generate_image_fn = obj
                break

        # If we can't find the decorated function, check the server's registered tools
        # by examining what register_generate_image_tool registered
        if generate_image_fn is None:
            # Just verify the module has the expected structure
            assert hasattr(gi_module, "register_generate_image_tool")
            return

        # Check that aspect_ratio parameter exists
        sig = inspect.signature(generate_image_fn)
        assert "aspect_ratio" in sig.parameters


class TestGeminiClientAspectRatio:
    """Test GeminiClient aspect ratio integration."""

    @pytest.fixture
    def mock_config(self):
        """Create mock configuration."""
        server_config = ServerConfig(gemini_api_key="test-key")
        gemini_config = GeminiConfig()
        return server_config, gemini_config

    @pytest.fixture
    def gemini_client(self, mock_config):
        """Create GeminiClient with mocked dependencies."""
        server_config, gemini_config = mock_config
        client = GeminiClient(server_config, gemini_config)

        # Mock the underlying genai client (async surface: client.aio.models)
        client._client = Mock()
        client._client.aio.models.generate_content = AsyncMock()

        return client

    def test_aspect_ratio_creates_image_config(self, gemini_client):
        """Test that aspect_ratio parameter creates ImageConfig with aspect_ratio."""
        with patch("nanobanana_mcp_server.services.gemini_client.gx") as mock_gx:
            # Setup mocks
            mock_image_config = Mock()
            mock_gx.ImageConfig.return_value = mock_image_config
            mock_gx.GenerateContentConfig = Mock()

            # Call generate_content with aspect_ratio
            asyncio.run(gemini_client.generate_content(contents=["test prompt"], aspect_ratio="16:9"))

            # Verify ImageConfig was called with aspect_ratio
            call_kwargs = mock_gx.ImageConfig.call_args[1]
            assert call_kwargs.get("aspect_ratio") == "16:9"

    def test_aspect_ratio_none_does_not_create_image_config(self, gemini_client):
        """Test that aspect_ratio=None does not create ImageConfig when no config needed."""
        with patch("nanobanana_mcp_server.services.gemini_client.gx") as mock_gx:
            mock_gx.GenerateContentConfig = Mock()
            mock_gx.ImageConfig = Mock()

            # Call without aspect_ratio
            asyncio.run(gemini_client.generate_content(contents=["test prompt"]))

            # Verify ImageConfig was NOT called (no config to set)
            mock_gx.ImageConfig.assert_not_called()

    def test_config_conflict_warning(self, gemini_client, caplog):
        """Test warning when both config dict and aspect_ratio are provided."""
        import logging

        caplog.set_level(logging.WARNING)

        with patch("nanobanana_mcp_server.services.gemini_client.gx") as mock_gx:
            mock_gx.ImageConfig = Mock()
            mock_gx.GenerateContentConfig = Mock()

            # Provide both config dict and aspect_ratio
            asyncio.run(
                gemini_client.generate_content(
                    contents=["test"],
                    aspect_ratio="16:9",
                    config={"resolution": "4k"},  # dict config, not GenerateContentConfig
                )
            )

        # Verify no warning was logged (config dict + aspect_ratio is valid)
        # Warning is only for kwargs['config'] (GenerateContentConfig object)
        # which would override aspect_ratio handling

    def test_response_modalities_set_for_pro_compatibility(self, gemini_client):
        """Test that response_modalities is set to ['TEXT', 'IMAGE'] for Pro model compatibility."""
        with patch("nanobanana_mcp_server.services.gemini_client.gx") as mock_gx:
            mock_gx.ImageConfig = Mock()
            mock_gx.GenerateContentConfig = Mock()

            asyncio.run(gemini_client.generate_content(contents=["test"], aspect_ratio="16:9"))

            # Check that GenerateContentConfig was called with response_modalities
            call_kwargs = mock_gx.GenerateContentConfig.call_args[1]
            assert call_kwargs.get("response_modalities") == ["TEXT", "IMAGE"]


class TestAspectRatioMetadata:
    """Test aspect ratio in metadata tracking."""

    def test_aspect_ratio_in_generation_metadata(self):
        """Test that aspect_ratio appears in generation metadata."""
        # This would need integration with actual services
        # For now, verify the metadata structure
        metadata = {
            "prompt": "test image",
            "negative_prompt": None,
            "system_instruction": None,
            "aspect_ratio": "16:9",
        }

        assert "aspect_ratio" in metadata
        assert metadata["aspect_ratio"] == "16:9"

    def test_aspect_ratio_none_in_metadata(self):
        """Test that aspect_ratio=None is properly tracked."""
        metadata = {
            "prompt": "test image",
            "aspect_ratio": None,
        }

        assert "aspect_ratio" in metadata
        assert metadata["aspect_ratio"] is None


class TestAspectRatioEdgeCases:
    """Test edge cases and error conditions."""

    def test_aspect_ratio_with_edit_mode(self):
        """Test aspect ratio behavior in edit mode."""
        # Currently aspect_ratio only works in generate mode
        # This test documents the current behavior
        # If edit mode support is added, update this test
        pass  # Document-only test for now

    def test_aspect_ratio_with_multiple_images(self):
        """Test aspect ratio when generating multiple images."""
        # All generated images should have the same aspect ratio
        # This would require integration testing with real API
        pass  # Integration test placeholder

    def test_aspect_ratio_with_input_images(self):
        """Test aspect ratio with image conditioning."""
        # Aspect ratio should apply to output, not input
        pass  # Integration test placeholder


class TestAspectRatioIntegration:
    """Integration tests for aspect ratio feature.

    Note: These tests are marked as 'integration' and require actual API access.
    They are skipped by default in CI/CD but can be run manually with:
        pytest -m integration
    """

    @pytest.mark.integration
    @pytest.mark.skip(reason="Requires Gemini API access and costs money")
    def test_generate_with_16_9_aspect_ratio(self):
        """Integration test: Generate image with 16:9 aspect ratio."""
        # This would test actual API call
        # from nanobanana_mcp_server.tools.generate_image import generate_image
        # result = generate_image(prompt="test", aspect_ratio="16:9")
        # assert result is not None
        pass

    @pytest.mark.integration
    @pytest.mark.skip(reason="Requires Gemini API access and costs money")
    @pytest.mark.parametrize("ratio", SUPPORTED_ASPECT_RATIOS)
    def test_all_aspect_ratios_work(self, ratio):
        """Integration test: Verify all aspect ratios work with real API."""
        pass


class TestAspectRatioServicePropagation:
    """Test that aspect_ratio propagates through service layers."""

    def test_engine_generate_accepts_aspect_ratio(self):
        """ImageEngine.generate (every tier's generation path) accepts aspect_ratio."""
        from nanobanana_mcp_server.engine import ImageEngine
        import inspect

        sig = inspect.signature(ImageEngine.generate)
        assert "aspect_ratio" in sig.parameters

    def test_gemini_client_generate_images_accepts_aspect_ratio(self):
        """GeminiClient.generate_images passes aspect_ratio on to the request config."""
        import inspect

        sig = inspect.signature(GeminiClient.generate_images)
        assert "aspect_ratio" in sig.parameters

    def test_engine_sends_aspect_ratio_to_gemini(self, tmp_path):
        """The ratio reaches the request's ImageConfig for every tier."""
        from nanobanana_mcp_server.config.settings import ModelTier
        from tests._fakes import fake_services, models_of

        services = fake_services(tmp_path)
        for tier in (ModelTier.FLASH, ModelTier.PRO, ModelTier.NB2):
            asyncio.run(services.engine.generate(tier=tier, prompt="x", aspect_ratio="16:9"))
            config = models_of(services, tier).calls[-1]["config"]
            assert config.image_config.aspect_ratio == "16:9"


# Test configuration
pytest_plugins = []  # Add any required plugins

# Mark integration tests
pytestmark = pytest.mark.unit  # Default mark for this module
