"""Offline stand-ins for Gemini. Nothing here opens a network connection.

``FakeModels`` replaces ``genai.Client().aio.models``; the real ``GeminiClient``,
``ImageEngine`` and ``AppServices`` run on top of it, so tests exercise the
production request building, retry, parsing and persistence code.
"""

from __future__ import annotations

import io
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from google.genai import errors as genai_errors
from PIL import Image as PILImage

from nanobanana_mcp_server.config.settings import (
    FlashImageConfig,
    ModelSelectionConfig,
    ModelTier,
    NanoBanana2Config,
    NanoBanana3Config,
    ProImageConfig,
    ServerConfig,
)
from nanobanana_mcp_server.engine import ImageEngine
from nanobanana_mcp_server.models import load_registry
from nanobanana_mcp_server.services import AppServices, model_config_for
from nanobanana_mcp_server.services.gemini_client import GeminiClient, RetryPolicy
from nanobanana_mcp_server.services.model_selector import ModelSelector

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping
    from pathlib import Path

    from nanobanana_mcp_server.store import ImageStore


def png_bytes(size: tuple[int, int] = (8, 8), color: tuple[int, int, int] = (200, 30, 30)) -> bytes:
    buf = io.BytesIO()
    PILImage.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def image_response(*images: bytes, finish_reason: Any = "STOP", text: str | None = None) -> Any:
    """A generate_content response shaped like google-genai's (first candidate only)."""
    parts = [SimpleNamespace(inline_data=SimpleNamespace(data=d, mime_type="image/png"), text=None)
             for d in images]
    if text is not None:
        parts.append(SimpleNamespace(inline_data=None, text=text))
    candidate = SimpleNamespace(finish_reason=finish_reason, content=SimpleNamespace(parts=parts))
    return SimpleNamespace(prompt_feedback=None, candidates=[candidate])


def blocked_response(reason: str = "SAFETY") -> Any:
    return SimpleNamespace(prompt_feedback=SimpleNamespace(block_reason=reason), candidates=[])


Outcome = Any  # a response, an exception to raise, or a (sync/async) callable producing one


class FakeModels:
    """Stands in for ``client.aio.models``: records each request, replays scripted outcomes."""

    def __init__(self, outcomes: list[Outcome] | None = None, default: Outcome = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.outcomes = list(outcomes or [])
        self.default = default if default is not None else (lambda: image_response(png_bytes()))

    async def generate_content(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0) if self.outcomes else self.default
        if isinstance(outcome, BaseException):
            raise outcome
        if callable(outcome):
            outcome = outcome()
            if hasattr(outcome, "__await__"):
                outcome = await outcome
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class RecordingSleep:
    """Replaces asyncio.sleep in the retry loop: records delays, advances a fake clock."""

    def __init__(self) -> None:
        self.delays: list[float] = []
        self.now = 0.0

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)
        self.now += delay

    def clock(self) -> float:
        return self.now


def fake_gemini_client(
    model_config: Any,
    models: FakeModels | None = None,
    *,
    policy: RetryPolicy | None = None,
    sleep: RecordingSleep | None = None,
) -> GeminiClient:
    sleeper = sleep or RecordingSleep()
    client = GeminiClient(
        ServerConfig(gemini_api_key="test-key"),
        model_config,
        retry_policy=policy or RetryPolicy(jitter=0.0),
        sleep=sleeper,
        clock=sleeper.clock,
        rand=lambda: 0.0,
    )
    client._client = SimpleNamespace(aio=SimpleNamespace(models=models or FakeModels()))
    return client


MODEL_CONFIGS: dict[ModelTier, Callable[[], Any]] = {
    ModelTier.FLASH: FlashImageConfig,
    ModelTier.PRO: ProImageConfig,
    ModelTier.NB2: NanoBanana2Config,
    ModelTier.NB3: NanoBanana3Config,
}


def fake_services(
    tmp_path: Path,
    *,
    store: ImageStore | None = None,
    models: FakeModels | dict[ModelTier, FakeModels] | None = None,
    return_full_image: bool = False,
) -> AppServices:
    """Real AppServices on fake Gemini models; output goes to ``tmp_path/out``."""
    configs = {tier: make() for tier, make in MODEL_CONFIGS.items()}
    shared = models if isinstance(models, FakeModels) else None
    per_tier = models if isinstance(models, dict) else {}
    clients = {
        tier: fake_gemini_client(cfg, shared or per_tier.get(tier) or FakeModels())
        for tier, cfg in configs.items()
    }
    out_dir = tmp_path / "out"
    engine = ImageEngine(clients, output_dir=str(out_dir), store=store)
    return AppServices(
        server_config=ServerConfig(
            gemini_api_key="test-key",
            image_output_dir=str(out_dir),
            return_full_image=return_full_image,
        ),
        engine=engine,
        selector=ModelSelector(ModelSelectionConfig(), configs),
        store=store,
    )


def ctx_for(services: AppServices) -> Any:
    """A minimal Context stand-in for calling a tool function directly."""
    return SimpleNamespace(lifespan_context={"services": services})


def models_of(services: AppServices, tier: ModelTier) -> FakeModels:
    return services.engine.clients[tier].client.aio.models


# --- model registry (design 7.2/7.3) ----------------------------------------------------


def not_found(model_id: str) -> genai_errors.ClientError:
    """The 404 Gemini sends for an unknown model ID."""
    message = f"models/{model_id} is not found for API version v1beta, or is not supported"
    return genai_errors.ClientError(
        404, {"error": {"code": 404, "message": message, "status": "NOT_FOUND"}}
    )


class RegistryModels(FakeModels):
    """FakeModels that knows which model IDs exist; also answers models.get / models.list."""

    def __init__(
        self,
        *,
        missing: Iterable[str] = (),
        existing: Iterable[str] = (),
        listed: Iterable[str] = (),
        probe_error: BaseException | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.missing = set(missing)
        self.existing = set(existing)
        self.listed = list(listed)
        self.probe_error = probe_error
        self.probed: list[str] = []
        self.list_calls = 0

    def models_called(self) -> list[str]:
        return [c["model"] for c in self.calls]

    async def generate_content(self, **kwargs: Any) -> Any:
        if kwargs["model"] in self.missing:
            self.calls.append(kwargs)
            raise not_found(kwargs["model"])
        return await super().generate_content(**kwargs)

    async def get(self, *, model: str) -> Any:
        self.probed.append(model)
        if self.probe_error is not None:
            raise self.probe_error
        if model in self.existing:
            return SimpleNamespace(name=f"models/{model}")
        raise not_found(model)

    async def list(self) -> Any:
        self.list_calls += 1
        if self.probe_error is not None:
            raise self.probe_error
        names = list(self.listed)

        async def pager():
            for name in names:
                yield SimpleNamespace(name=f"models/{name}")

        return pager()


def fake_registry_services(
    tmp_path: Path,
    models: FakeModels,
    *,
    environ: Mapping[str, str] | None = None,
    store: ImageStore | None = None,
) -> AppServices:
    """AppServices as build_services wires them (registry, per-tier clients) on fake models.

    The registry is loaded from ``environ`` only (default: empty), never from the
    real environment, so the user's NANOBANANA_* variables cannot leak in.
    """
    registry = load_registry(environ or {})
    configs = {name: model_config_for(spec) for name, spec in registry.tiers.items()}
    clients = {name: fake_gemini_client(cfg, models) for name, cfg in configs.items()}
    out_dir = tmp_path / "out"
    engine = ImageEngine(clients, output_dir=str(out_dir), store=store, registry=registry)
    return AppServices(
        server_config=ServerConfig(gemini_api_key="test-key", image_output_dir=str(out_dir)),
        engine=engine,
        selector=ModelSelector(ModelSelectionConfig(), configs, registry=registry),
        store=store,
        registry=registry,
    )


# --- 0.6 tool surface (design 3.3-3.8) ----------------------------------------------------


def tool_app(
    tmp_path: Path,
    *,
    store: ImageStore | None = None,
    models: FakeModels | dict[ModelTier, FakeModels] | None = None,
    profile: str = "local",
    **config: Any,
) -> tuple[Any, AppServices]:
    """The production server (``NanoBananaMCP``) for ``profile`` on fake Gemini models.

    Sources and ``output_path`` are limited to ``tmp_path`` (never the real home).
    Extra keyword arguments set ``ServerConfig`` fields.
    """
    from nanobanana_mcp_server.core.server import NanoBananaMCP

    services = fake_services(tmp_path, store=store, models=models)
    cfg = services.server_config
    cfg.profile = profile
    cfg.allowed_dirs = (str(tmp_path),)
    for key, value in config.items():
        setattr(cfg, key, value)
    app = NanoBananaMCP(cfg, services)
    return app.server, services


def api_error_for_tests(code: int, status: str = "ERR") -> genai_errors.APIError:
    """A google-genai API error with HTTP ``code`` (5xx is ServerError, else ClientError)."""
    cls = genai_errors.ServerError if code >= 500 else genai_errors.ClientError
    return cls(code, {"error": {"code": code, "message": f"boom {code}", "status": status}})
