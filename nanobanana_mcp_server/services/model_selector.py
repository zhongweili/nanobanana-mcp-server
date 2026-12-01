"""Model tier selection for image requests."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from ..config.settings import (
    FlashImageConfig,
    ModelSelectionConfig,
    ModelTier,
    NanoBanana2Config,
    ProImageConfig,
)

if TYPE_CHECKING:
    from collections.abc import Mapping


class ModelSelector:
    """
    Model tier selection.

    Picks Flash, NB2 or Pro for a request from the explicit tier or, for
    ``auto``, from prompt analysis. The generation itself runs in ``ImageEngine``.
    """

    def __init__(
        self,
        selection_config: ModelSelectionConfig,
        model_configs: Mapping[ModelTier, Any] | None = None,
    ):
        """
        Args:
            selection_config: Selection strategy configuration
            model_configs: Per-tier model configuration (``model_name`` is reported)
        """
        self.config = selection_config
        self.model_configs = dict(model_configs or {})
        self.logger = logging.getLogger(__name__)

    def select_tier(self, prompt: str, requested_tier: ModelTier | None = None, **kwargs) -> ModelTier:
        """
        Select the model tier for a request.

        Args:
            prompt: User's image generation/edit prompt
            requested_tier: Explicit model tier request (or None for auto)
            **kwargs: Additional context (n, resolution, input_images, etc.)
        """
        if requested_tier in (ModelTier.FLASH, ModelTier.PRO, ModelTier.NB2):
            self.logger.info(f"Explicit {requested_tier.value.upper()} model selection")
            return requested_tier

        if requested_tier == ModelTier.AUTO or requested_tier is None:
            tier = self._auto_select(prompt, **kwargs)
            self.logger.info(
                f"Auto-selected {tier.value.upper()} model for prompt: '{prompt[:50]}...'"
            )
            return tier

        self.logger.warning(f"Unknown model tier '{requested_tier}', falling back to NB2")
        return ModelTier.NB2

    def _auto_select(self, prompt: str, **kwargs) -> ModelTier:
        """
        Automatic model selection based on prompt and context analysis.

        Decision factors:
        1. Quality keywords in prompt (4k, professional, etc.)
        2. Speed keywords in prompt (quick, draft, etc.)
        3. Resolution requirements
        4. Multi-image conditioning
        5. Batch size

        Args:
            prompt: User's prompt text
            **kwargs: Additional context

        Returns:
            Selected ModelTier (FLASH or PRO)
        """
        quality_score = 0
        speed_score = 0

        prompt_lower = prompt.lower()

        # Analyze prompt for quality indicators
        quality_score = sum(
            1 for keyword in self.config.auto_quality_keywords if keyword in prompt_lower
        )

        # Analyze prompt for speed indicators
        speed_score = sum(
            1 for keyword in self.config.auto_speed_keywords if keyword in prompt_lower
        )

        # Strong quality indicators (weighted heavily)
        strong_quality_keywords = ["4k", "professional", "production", "high-res", "hd"]
        strong_quality_matches = sum(
            1 for keyword in strong_quality_keywords if keyword in prompt_lower
        )
        quality_score += strong_quality_matches * 2  # Double weight

        # Resolution parameter analysis
        # NB2 supports 4K natively, so resolution alone is not a PRO signal.
        # PRO is only favoured by strong quality keywords or thinking_level=high.

        # Batch size consideration
        n = kwargs.get("n", 1)
        if n > 2:
            # Multiple images favor speed
            speed_score += 1
            self.logger.debug(f"Multiple images requested (n={n}), favoring speed")

        # Multi-image conditioning
        input_images = kwargs.get("input_images")
        if input_images and len(input_images) > 1:
            # Pro model handles multi-image conditioning better
            quality_score += 1
            self.logger.debug(
                f"Multi-image conditioning ({len(input_images)} images), favoring quality"
            )

        # Thinking level hint — PRO-only feature, strong signal
        thinking_level = (kwargs.get("thinking_level") or "").lower()
        if thinking_level == "high":
            quality_score += 3
            self.logger.debug("thinking_level=high requested - favoring Pro model")

        # Note: enable_grounding no longer boosts Pro — NB2 also supports grounding

        # Decision logic
        self.logger.debug(
            f"Model selection scores - Quality: {quality_score}, Speed: {speed_score}"
        )

        if quality_score > speed_score:
            self.logger.info(
                f"Selected PRO model (quality_score={quality_score} > speed_score={speed_score})"
            )
            return ModelTier.PRO
        else:
            self.logger.info(
                f"Selected NB2 model (speed_score={speed_score} >= quality_score={quality_score})"
            )
            return ModelTier.NB2

    def _configured_model_id(self, tier: ModelTier, default: str) -> str:
        """Configured model_name for a tier, or the built-in default."""
        model_name = getattr(self.model_configs.get(tier), "model_name", None)
        return model_name if isinstance(model_name, str) and model_name.strip() else default

    def get_model_info(self, tier: ModelTier) -> dict:
        """
        Get information about a specific model tier.

        Args:
            tier: Model tier to query

        Returns:
            Dictionary with model information
        """
        if tier == ModelTier.PRO:
            return {
                "tier": "pro",
                "name": "Gemini 3 Pro Image",
                "model_id": self._configured_model_id(ModelTier.PRO, ProImageConfig.model_name),
                "max_resolution": "4K (3840px)",
                "features": [
                    "4K resolution",
                    "Google Search grounding",
                    "Advanced reasoning",
                    "High-quality text rendering",
                ],
                "best_for": "Professional assets, production-ready images",
                "emoji": "🏆",
            }
        elif tier == ModelTier.NB2:
            return {
                "tier": "nb2",
                "name": "Gemini 3.1 Flash Image",
                "model_id": self._configured_model_id(ModelTier.NB2, NanoBanana2Config.model_name),
                "max_resolution": "4K (3840px)",
                "features": [
                    "Flash-speed generation",
                    "4K resolution",
                    "Google Search grounding",
                    "Subject consistency (5 chars, 14 objects)",
                    "Precision text rendering",
                ],
                "best_for": "Production images at Flash speed",
                "emoji": "🍌",
            }
        else:  # FLASH
            return {
                "tier": "flash",
                "name": "Gemini 2.5 Flash Image",
                "model_id": self._configured_model_id(ModelTier.FLASH, FlashImageConfig.model_name),
                "max_resolution": "1024px",
                "features": ["Very fast generation", "Low latency", "High-volume support"],
                "best_for": "Rapid prototyping, quick iterations",
                "emoji": "⚡",
            }
