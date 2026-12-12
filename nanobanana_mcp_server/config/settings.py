from dataclasses import dataclass
from enum import Enum
import os
from pathlib import Path
from typing import ClassVar

from dotenv import load_dotenv

from ..core.exceptions import ADCConfigurationError, ConfigurationError
from .constants import AUTH_ERROR_MESSAGES


class ModelTier(str, Enum):
    """Model selection options."""

    FLASH = "flash"  # Speed-optimized (Gemini 2.5 Flash)
    PRO = "pro"  # Quality-optimized (Gemini 3 Pro)
    NB2 = "nb2"  # Nano Banana 2 (Gemini 3.1 Flash Image — Flash speed + Pro quality)
    NB3 = "nb3"  # Nano Banana 3 (gemini-nano-banana-3: 8K, MINIMAL/MEDIUM/HIGH thinking)
    AUTO = "auto"  # Automatic selection


class AuthMethod(Enum):
    """Authentication method options."""

    API_KEY = "api_key"  # Developer API + API Key
    VERTEX_AI = "vertex_ai"  # Vertex AI API + ADC
    AUTO = "auto"  # Auto-detect


class ThinkingLevel(str, Enum):
    """Gemini 3 thinking levels for advanced reasoning."""

    LOW = "low"  # Minimal latency, less reasoning
    HIGH = "high"  # Maximum reasoning (default for Pro)


class MediaResolution(str, Enum):
    """Media resolution for vision processing."""

    LOW = "low"  # Faster, less detail
    MEDIUM = "medium"  # Balanced
    HIGH = "high"  # Maximum detail


@dataclass
class ServerConfig:
    """Server configuration settings."""

    gemini_api_key: str | None = None
    server_name: str = "nanobanana-mcp-server"
    transport: str = "stdio"  # stdio or http
    host: str = "127.0.0.1"
    port: int = 9000
    mask_error_details: bool = False
    max_concurrent_requests: int = 10
    image_output_dir: str = ""
    return_full_image: bool = False
    auth_method: AuthMethod = AuthMethod.AUTO
    gcp_project_id: str | None = None
    gcp_region: str = "global"
    gemini_base_url: str | None = None
    # 0.6 tool surface (design 3.5, 3.7, 6.5, 10.3)
    profile: str = "local"  # local | remote (NANOBANANA_PROFILE; else by transport)
    preview_default: str = "thumbnail"  # NANOBANANA_PREVIEW; RETURN_FULL_IMAGE=true -> full
    allowed_dirs: tuple[str, ...] = ()  # NANOBANANA_ALLOWED_DIRS; empty -> defaults
    allow_https_sources: bool = False  # NANOBANANA_ALLOW_HTTPS_SOURCES
    full_preview_max_bytes: int | None = None  # None -> 8 MB local, 2 MB remote
    compat: str | None = None  # NANOBANANA_COMPAT=0.4: the 0.4 tool surface (design 10.5)
    # NANOBANANA_TASKS (design 5.1): ``auto`` serves long generate/edit calls as MCP
    # Tasks when the [tasks] extra is installed, ``off`` never does. ``from_env``
    # defaults to ``auto``; a hand-built config (tests, embedding) asks for it.
    tasks: str = "off"

    @classmethod
    def from_env(cls) -> "ServerConfig":
        """Load configuration from environment variables."""
        load_dotenv()

        # Auth method
        auth_method_str = os.getenv("NANOBANANA_AUTH_METHOD", "auto").lower()
        try:
            auth_method = AuthMethod(auth_method_str)
        except ValueError:
            auth_method = AuthMethod.AUTO

        api_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
        gcp_project = os.getenv("GCP_PROJECT_ID") or os.getenv("GOOGLE_CLOUD_PROJECT")
        # Default to "global" for gemini-3-pro-image-preview compatibility
        # Users can override via GCP_REGION or GOOGLE_CLOUD_LOCATION env vars
        gcp_region = os.getenv("GCP_REGION") or os.getenv("GOOGLE_CLOUD_LOCATION") or "global"

        # Validation logic
        if auth_method == AuthMethod.API_KEY:
            if not api_key:
                raise ValueError(AUTH_ERROR_MESSAGES["api_key_required"])

        elif auth_method == AuthMethod.VERTEX_AI:
            if not gcp_project:
                raise ADCConfigurationError(AUTH_ERROR_MESSAGES["vertex_ai_project_required"])

        else:  # AUTO
            if not api_key:
                if not gcp_project:
                    raise ValueError(AUTH_ERROR_MESSAGES["no_auth_configured"])
                auth_method = AuthMethod.VERTEX_AI
            else:
                auth_method = AuthMethod.API_KEY

        # Handle image output directory
        output_dir = os.getenv("IMAGE_OUTPUT_DIR", "").strip()
        if not output_dir:
            # Default to ~/nanobanana-images in user's home directory for better compatibility
            output_dir = str(Path.home() / "nanobanana-images")

        # Convert to absolute path and ensure it exists
        output_path = Path(output_dir).resolve()
        output_path.mkdir(parents=True, exist_ok=True)

        gemini_base_url = os.getenv("GEMINI_BASE_URL", "").strip() or None
        transport = os.getenv("FASTMCP_TRANSPORT", "stdio")
        return_full_image = os.getenv("RETURN_FULL_IMAGE", "false").strip().lower() in (
            "true",
            "1",
            "yes",
        )
        from ..sources import parse_allowed_dirs

        return cls(
            gemini_api_key=api_key,
            auth_method=auth_method,
            gcp_project_id=gcp_project,
            gcp_region=gcp_region,
            gemini_base_url=gemini_base_url,
            transport=transport,
            host=os.getenv("FASTMCP_HOST", "127.0.0.1"),
            port=int(os.getenv("FASTMCP_PORT", "9000")),
            mask_error_details=os.getenv("FASTMCP_MASK_ERRORS", "false").lower() == "true",
            image_output_dir=str(output_path),
            return_full_image=return_full_image,
            profile=resolve_profile(os.getenv("NANOBANANA_PROFILE"), transport),
            preview_default=resolve_preview_default(
                os.getenv("NANOBANANA_PREVIEW"), return_full_image
            ),
            allowed_dirs=tuple(parse_allowed_dirs(os.getenv("NANOBANANA_ALLOWED_DIRS"))),
            allow_https_sources=_env_flag("NANOBANANA_ALLOW_HTTPS_SOURCES"),
            compat=resolve_compat(os.getenv("NANOBANANA_COMPAT")),
            tasks=resolve_tasks(os.getenv("NANOBANANA_TASKS")),
        )


PROFILES = ("local", "remote")
PREVIEW_MODES = ("thumbnail", "full", "none")


def _env_flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("true", "1", "yes")


def resolve_profile(value: str | None, transport: str) -> str:
    """``NANOBANANA_PROFILE`` if set; otherwise STDIO is local and HTTP is remote (design 10.3)."""
    name = (value or "").strip().lower()
    if not name:
        return "remote" if transport.strip().lower() == "http" else "local"
    if name not in PROFILES:
        raise ConfigurationError(f"NANOBANANA_PROFILE must be one of {PROFILES}, got {value!r}")
    return name


COMPAT_SURFACES = ("0.4",)


def resolve_compat(value: str | None) -> str | None:
    """``NANOBANANA_COMPAT``: ``0.4`` serves the 0.4 tool surface; unset or empty, the 0.6 one."""
    name = (value or "").strip().lower()
    if not name:
        return None
    if name not in COMPAT_SURFACES:
        raise ConfigurationError(
            f"NANOBANANA_COMPAT must be one of {COMPAT_SURFACES} or empty, got {value!r}"
        )
    return name


TASKS_MODES = ("auto", "off")


def resolve_tasks(value: str | None) -> str:
    """``NANOBANANA_TASKS``: ``auto`` (the default) or ``off`` (design 10.3)."""
    name = (value or "").strip().lower()
    if not name:
        return "auto"
    if name not in TASKS_MODES:
        raise ConfigurationError(f"NANOBANANA_TASKS must be one of {TASKS_MODES}, got {value!r}")
    return name


def resolve_preview_default(value: str | None, return_full_image: bool = False) -> str:
    """``NANOBANANA_PREVIEW``; the deprecated ``RETURN_FULL_IMAGE=true`` means ``full``."""
    name = (value or "").strip().lower()
    if not name:
        return "full" if return_full_image else "thumbnail"
    if name not in PREVIEW_MODES:
        raise ConfigurationError(
            f"NANOBANANA_PREVIEW must be one of {PREVIEW_MODES}, got {value!r}"
        )
    return name


def _env_model_override(env_var: str, default: str) -> str:
    """Return a trimmed non-empty model ID override from env, or the default."""
    value = os.getenv(env_var, "").strip()
    return value or default


@dataclass
class BaseModelConfig:
    """Shared base configuration for all models."""

    max_images_per_request: int = 4
    max_inline_image_size: int = 20 * 1024 * 1024  # 20MB
    default_image_format: str = "png"
    request_timeout: int = 60  # seconds


@dataclass
class FlashImageConfig(BaseModelConfig):
    """Gemini 2.5 Flash Image configuration (speed-optimized)."""

    model_name: str = "gemini-2.5-flash-image"
    max_resolution: int = 1024
    supports_thinking: bool = False
    supports_grounding: bool = False
    supports_media_resolution: bool = False

    @classmethod
    def from_env(cls) -> "FlashImageConfig":
        """Load Flash config with optional NANOBANANA_FLASH_MODEL override."""
        load_dotenv()
        return cls(model_name=_env_model_override("NANOBANANA_FLASH_MODEL", cls.model_name))


@dataclass
class ProImageConfig(BaseModelConfig):
    """Gemini 3 Pro Image configuration (quality-optimized)."""

    model_name: str = "gemini-3-pro-image-preview"
    max_resolution: int = 3840  # 4K
    default_resolution: str = "high"  # low/medium/high
    default_thinking_level: ThinkingLevel = ThinkingLevel.HIGH
    default_media_resolution: MediaResolution = MediaResolution.HIGH
    supports_thinking: bool = False
    supports_grounding: bool = True
    supports_media_resolution: bool = True
    supports_extreme_aspect_ratios: bool = False
    enable_search_grounding: bool = True
    request_timeout: int = 90  # Pro model needs more time for 4K

    @classmethod
    def from_env(cls) -> "ProImageConfig":
        """Load Pro config with optional NANOBANANA_PRO_MODEL override."""
        load_dotenv()
        return cls(model_name=_env_model_override("NANOBANANA_PRO_MODEL", cls.model_name))


@dataclass
class NanoBanana2Config(ProImageConfig):
    """Gemini 3.1 Flash Image configuration (Flash speed + Pro quality)."""

    model_name: str = "gemini-3.1-flash-image-preview"
    request_timeout: int = 60  # Flash-speed model
    supports_thinking: bool = True  # Supports Minimal/High/Dynamic thinking
    supports_extreme_aspect_ratios: bool = True  # 4:1, 1:4, 8:1, 1:8
    # Tool-level thinking_level -> the SDK's ThinkingLevel member name.
    THINKING_LEVELS: ClassVar[dict[str, str]] = {"low": "LOW", "high": "HIGH"}
    # Vertex AI: the configured region (GCP_REGION) is used as is.
    vertex_global_only: ClassVar[bool] = False
    # Sampling parameters may be sent (nothing in this server sets them by itself).
    accepts_sampling_params: ClassVar[bool] = True

    @classmethod
    def from_env(cls) -> "NanoBanana2Config":
        """Load NB2 config with optional NANOBANANA_NB2_MODEL override."""
        load_dotenv()
        return cls(model_name=_env_model_override("NANOBANANA_NB2_MODEL", cls.model_name))


@dataclass
class NanoBanana3Config(NanoBanana2Config):
    """Nano Banana 3 (``gemini-nano-banana-3``): the NB2 request shape plus 8K output.

    Its thinking levels are MINIMAL, MEDIUM (the model's default) and HIGH, so the
    tool's ``low`` is sent as MINIMAL, and nothing is sent unless the caller asks
    (``thinking_default`` False: the model's MEDIUM default applies). On Vertex AI
    the model is served only on the ``global`` endpoint; regional ones answer 404.
    Google rejects ``temperature``, ``topP``, ``topK`` and ``seed`` with 400 and asks
    to leave ``maxOutputTokens`` out, so none of them is ever sent.
    """

    model_name: str = "gemini-nano-banana-3"
    max_resolution: int = 8192  # 8K
    request_timeout: int = 300  # 8K output; same as models.toml's timeout_s for nb3
    thinking_default: bool = False
    THINKING_LEVELS: ClassVar[dict[str, str]] = {"low": "MINIMAL", "high": "HIGH"}
    vertex_global_only: ClassVar[bool] = True
    accepts_sampling_params: ClassVar[bool] = False

    @classmethod
    def from_env(cls) -> "NanoBanana3Config":
        """Load NB3 config with optional NANOBANANA_NB3_MODEL override."""
        load_dotenv()
        return cls(model_name=_env_model_override("NANOBANANA_NB3_MODEL", cls.model_name))


@dataclass
class ModelSelectionConfig:
    """Which tier ``auto`` means (design 7.4: no keyword scoring, no upgrade to Pro).

    ``AUTO`` defers to the model registry's ``default_tier`` (``nb2``).
    """

    default_tier: ModelTier = ModelTier.AUTO

    @classmethod
    def from_env(cls) -> "ModelSelectionConfig":
        """Load model selection config from environment."""
        load_dotenv()

        model_tier_str = os.getenv("NANOBANANA_MODEL", "auto").lower()
        try:
            default_tier = ModelTier(model_tier_str)
        except ValueError:
            default_tier = ModelTier.AUTO

        return cls(default_tier=default_tier)


def describe_default_model(tier: ModelTier | str) -> str:
    """One line for the startup log: the tier and its candidate chain, from the registry."""
    from ..models import describe_tier, load_registry

    load_dotenv()
    registry = load_registry()
    name = str(getattr(tier, "value", tier))
    if name == ModelTier.AUTO:
        return (
            f"auto (= default tier {describe_tier(registry, registry.default_tier)}; "
            "Pro and other tiers only when requested)"
        )
    return describe_tier(registry, name)


@dataclass
class GeminiConfig:
    """Legacy Gemini API configuration (backward compatibility)."""

    model_name: str = "gemini-2.5-flash-image"
    max_images_per_request: int = 4
    max_inline_image_size: int = 20 * 1024 * 1024  # 20MB
    default_image_format: str = "png"
    request_timeout: int = 60  # seconds - increased for image generation

    @classmethod
    def from_env(cls) -> "GeminiConfig":
        """Load legacy Flash config with optional NANOBANANA_FLASH_MODEL override."""
        load_dotenv()
        return cls(model_name=_env_model_override("NANOBANANA_FLASH_MODEL", cls.model_name))
