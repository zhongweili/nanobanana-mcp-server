"""Model tier selection for image requests (design 7.4).

``auto`` is the configured default tier (``NANOBANANA_MODEL``, else the
registry's ``default_tier``, ``nb2``). It no longer scores prompt keywords or
parameters to upgrade a request to Pro: the caller picks Pro explicitly.
"""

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

    from ..models import ModelRegistry

BUILTIN_TIERS = (ModelTier.NB2, ModelTier.PRO, ModelTier.FLASH)


class ModelSelector:
    """Resolve a requested tier (or ``auto``) to a tier name; report what a tier runs."""

    def __init__(
        self,
        selection_config: ModelSelectionConfig,
        model_configs: Mapping[Any, Any] | None = None,
        *,
        registry: ModelRegistry | None = None,
    ):
        """
        Args:
            selection_config: ``default_tier`` used for ``auto`` when there is no registry
            model_configs: Per-tier model configuration (``model_name`` is reported)
            registry: Merged model registry; its tiers and default tier take precedence
        """
        self.config = selection_config
        self.model_configs = dict(model_configs or {})
        self.registry = registry
        self.logger = logging.getLogger(__name__)

    def tier_names(self) -> list[str]:
        if self.registry is not None:
            return self.registry.tier_names()
        return [t.value for t in BUILTIN_TIERS]

    def default_tier(self) -> str:
        if self.registry is not None:
            return self.registry.default_tier
        configured = self.config.default_tier
        if configured in BUILTIN_TIERS:
            return str(configured.value)
        return ModelTier.NB2.value

    def select_tier(
        self, prompt: str, requested_tier: ModelTier | str | None = None, **_context: Any
    ) -> str:
        """The tier to run: the requested one, or the default tier for ``auto``/None.

        The prompt and the other request parameters are accepted for logging and
        compatibility only; they never change the choice.
        """
        name = str(getattr(requested_tier, "value", requested_tier) or "auto").strip().lower()
        if name in self.tier_names():
            self.logger.info(f"Explicit {name} model selection")
            return name
        default = self.default_tier()
        if name != "auto":
            self.logger.warning(f"Unknown model tier {requested_tier!r}, using {default}")
        else:
            self.logger.info(f"auto -> default tier {default} (prompt: {prompt[:50]!r})")
        return default

    def _configured_model_id(self, tier: str, default: str) -> str:
        """Configured model_name for a tier, or the built-in default."""
        model_name = getattr(self.model_configs.get(tier), "model_name", None)
        return model_name if isinstance(model_name, str) and model_name.strip() else default

    def get_model_info(self, tier: ModelTier | str) -> dict[str, Any]:
        """Display information about a tier; ``model_id`` is the tier's configured first ID."""
        name = str(getattr(tier, "value", tier))
        if name == ModelTier.PRO:
            return {
                "tier": "pro",
                "name": "Gemini 3 Pro Image",
                "model_id": self._configured_model_id(name, ProImageConfig.model_name),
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
        if name == ModelTier.NB2:
            return {
                "tier": "nb2",
                "name": "Gemini 3.1 Flash Image",
                "model_id": self._configured_model_id(name, NanoBanana2Config.model_name),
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
        if name == ModelTier.FLASH:
            return {
                "tier": "flash",
                "name": "Gemini 2.5 Flash Image",
                "model_id": self._configured_model_id(name, FlashImageConfig.model_name),
                "max_resolution": "1024px",
                "features": ["Very fast generation", "Low latency", "High-volume support"],
                "best_for": "Rapid prototyping, quick iterations",
                "emoji": "⚡",
            }
        spec = self.registry.tiers.get(name) if self.registry is not None else None
        return {
            "tier": name,
            "name": spec.display_name if spec else name,
            "model_id": spec.candidates[0] if spec else self._configured_model_id(name, name),
            "max_resolution": spec.max_resolution.upper() if spec else "unknown",
            "features": [k for k, v in (spec.supports.items() if spec else []) if v],
            "best_for": "Configured in the model registry",
            "emoji": "🧩",
        }
