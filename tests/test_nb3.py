"""Nano Banana 3 (tier ``nb3``, ``gemini-nano-banana-3``) on fake Gemini models.

Facts checked 2026-12-08 against Google's model pages
(aistudio.google.com/docs/models/gemini-nano-banana-3,
docs.cloud.google.com/gemini/platform/models/guides/gemini-nano-banana-3):
stable ID ``gemini-nano-banana-3``, 1K/2K/4K/8K through ``generateContent``,
thinking levels MINIMAL/MEDIUM (default)/HIGH, Vertex AI only on ``global``.
Nothing here calls Gemini.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
from pathlib import Path
from typing import Any, ClassVar

from fastmcp import Client
from google.genai import types as gx
from PIL import Image as PILImage
import pytest

from nanobanana_mcp_server.budget import estimate_cost
from nanobanana_mcp_server.config.settings import (
    AuthMethod,
    ModelTier,
    NanoBanana2Config,
    NanoBanana3Config,
    ServerConfig,
)
from nanobanana_mcp_server.core.exceptions import ToolCallError
from nanobanana_mcp_server.models import (
    FAMILIES,
    TIER_MODEL_ENV,
    current_model_id,
    load_registry,
    looks_like_image_model,
)
from nanobanana_mcp_server.services import gemini_client as gemini_client_module
from nanobanana_mcp_server.services import model_config_for
from nanobanana_mcp_server.services.gemini_client import GeminiClient
from nanobanana_mcp_server.store import ImageStore
from nanobanana_mcp_server.tasks import is_slow_call
from nanobanana_mcp_server.tools.image_common import check_combination
from tests._fakes import (
    FakeModels,
    RegistryModels,
    fake_registry_services,
    image_response,
    models_of,
    png_bytes,
    tool_app,
)

pytestmark = pytest.mark.unit

NB3 = "gemini-nano-banana-3"
MODERN = "2026-07-28"


def run(coro: Any) -> Any:
    return asyncio.run(coro)


@pytest.fixture
def store(tmp_path: Path):
    s = ImageStore(tmp_path / "store")
    yield s
    s.close()


async def call(server: Any, args: dict[str, Any], tool: str = "generate_image") -> Any:
    async with Client(server, mode=MODERN) as client:
        return await client.call_tool(tool, args, raise_on_error=False)


def error_of(result: Any) -> dict[str, Any]:
    assert result.is_error, result
    return json.loads(result.content[0].text)["error"]


def rgba_png(size: tuple[int, int] = (16, 16)) -> bytes:
    """A PNG whose alpha matters: transparent left half, half-transparent right half."""
    im = PILImage.new("RGBA", size, (0, 0, 0, 0))
    for x in range(size[0] // 2, size[0]):
        for y in range(size[1]):
            im.putpixel((x, y), (10, 200, 30, 128))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


# --- registry ------------------------------------------------------------------------------


def test_nb3_is_an_opt_in_tier_of_its_own_family() -> None:
    reg = load_registry({})
    assert reg.default_tier == "nb2"  # NB3 does not become the default
    spec = reg.tiers["nb3"]
    assert spec.family == "nb3" and "nb3" in FAMILIES
    assert spec.candidates == (NB3,)
    assert spec.max_resolution == "8k"
    assert isinstance(model_config_for(spec), NanoBanana3Config)
    assert model_config_for(spec).model_name == NB3
    # 8K is only on nb3 among the packaged tiers
    assert [t.name for t in reg.tiers.values() if t.max_resolution == "8k"] == ["nb3"]


def test_nb3_timeout_covers_vertex_8k_guidance_and_other_tiers_keep_theirs() -> None:
    # Vertex AI's guide: 8K can take minutes; use a client timeout of at least 300 s.
    reg = load_registry({})
    assert reg.tiers["nb3"].timeout_s >= 300
    assert model_config_for(reg.tiers["nb3"]).request_timeout >= 300
    assert {t: reg.tiers[t].timeout_s for t in ("nb2", "pro", "flash")} == {
        "nb2": 60,
        "pro": 90,
        "flash": 60,
    }


def test_nb3_model_env_override_pins_like_the_other_tiers() -> None:
    assert TIER_MODEL_ENV["nb3"] == "NANOBANANA_NB3_MODEL"
    reg = load_registry({"NANOBANANA_NB3_MODEL": "  gemini-nano-banana-3-exp  "})
    spec = reg.tiers["nb3"]
    assert spec.candidates == ("gemini-nano-banana-3-exp",)
    assert spec.pinned_by == "NANOBANANA_NB3_MODEL"
    assert current_model_id(spec, None) == "gemini-nano-banana-3-exp"
    # the other tiers are untouched, and NB2's variable does not reach NB3
    assert reg.tiers["nb2"].pinned_by is None
    other = load_registry({"NANOBANANA_NB2_MODEL": "x-nb2"})
    assert other.tiers["nb3"].candidates == (NB3,) and other.tiers["nb3"].pinned_by is None
    # blank is ignored
    assert load_registry({"NANOBANANA_NB3_MODEL": "   "}).tiers["nb3"].candidates == (NB3,)
    # NANOBANANA_MODEL may select it as the default tier
    assert load_registry({"NANOBANANA_MODEL": "nb3"}).default_tier == "nb3"


def test_nb3_config_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("nanobanana_mcp_server.config.settings.load_dotenv", lambda *a, **k: False)
    monkeypatch.delenv("NANOBANANA_NB3_MODEL", raising=False)
    monkeypatch.setenv("NANOBANANA_NB2_MODEL", "nb2-only")
    assert NanoBanana3Config.from_env().model_name == NB3
    monkeypatch.setenv("NANOBANANA_NB3_MODEL", " nb3-custom ")
    assert NanoBanana3Config.from_env().model_name == "nb3-custom"
    assert NanoBanana2Config.from_env().model_name == "nb2-only"


@pytest.mark.parametrize("model_id", [
    NB3, "gemini-nano-banana-3-preview", "nano-banana-3", "gemini-nano-banana-3.1",
])
def test_image_model_pattern_recognises_nano_banana_3(model_id: str) -> None:
    assert looks_like_image_model(model_id)


@pytest.mark.parametrize("model_id", [
    "gemini-nano-bananas-3", "gemini-nanobanana-3", "imagen-4.0-generate-001",
    "gemini-3-flash", "gemini-banana-3",
])
def test_image_model_pattern_rejects_look_alikes(model_id: str) -> None:
    assert not looks_like_image_model(model_id)


def test_refresh_does_not_list_nb3_as_unmapped(tmp_path: Path, store: ImageStore) -> None:
    from nanobanana_mcp_server.tools.list_models import models_payload

    models = RegistryModels(existing={NB3}, listed=[NB3, "gemini-nano-banana-4"])
    services = fake_registry_services(tmp_path, models, store=store)
    payload = run(models_payload(services, refresh=True))
    assert payload["discovered_unmapped"] == ["gemini-nano-banana-4"]
    nb3 = next(t for t in payload["tiers"] if t["tier"] == "nb3")
    assert nb3["candidates"][0]["status"] == "available"


# --- 8K -----------------------------------------------------------------------------------------


def test_8k_passes_the_capability_check_only_on_nb3() -> None:
    reg = load_registry({})
    assert check_combination(reg, "nb3", resolution="8k").name == "nb3"
    for tier in ("nb2", "pro", "flash", "auto"):
        with pytest.raises(ToolCallError) as exc:
            check_combination(reg, tier, resolution="8k")
        assert exc.value.code == "unsupported_combination"
        assert exc.value.details["supported_tiers"] == ["nb3"]
        assert "Supported by: nb3" in exc.value.message


@pytest.mark.asyncio
async def test_generate_8k_on_nb3_sends_image_size_8k(tmp_path: Path, store: ImageStore) -> None:
    server, services = tool_app(tmp_path, store=store)
    result = await call(server, {"prompt": "a poster", "model_tier": "nb3", "resolution": "8k",
                                 "aspect_ratio": "1:8"})
    assert not result.is_error, result.content
    (sent,) = models_of(services, ModelTier.NB3).calls
    assert sent["model"] == NB3
    assert sent["config"].image_config.image_size == "8K"
    assert sent["config"].image_config.aspect_ratio == "1:8"
    assert result.structured_content["request"]["resolution"] == "8k"
    for tier in (ModelTier.NB2, ModelTier.PRO, ModelTier.FLASH):
        assert models_of(services, tier).calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tier", ["nb2", "pro", "flash"])
async def test_edit_8k_on_other_tiers_is_rejected_before_gemini(
    tmp_path: Path, store: ImageStore, tier: str
) -> None:
    held = store.store_bytes(png_bytes(), kind="generated").image_id
    server, services = tool_app(tmp_path, store=store)
    err = error_of(await call(server, {"image": held, "instruction": "bigger",
                                       "model_tier": tier, "resolution": "8k"},
                              tool="edit_image"))
    assert err["code"] == "unsupported_combination"
    assert err["details"] == {"tier": tier, "parameter": "resolution", "value": "8k",
                              "supported_tiers": ["nb3"]}
    assert all(models_of(services, t).calls == [] for t in ModelTier if t != ModelTier.AUTO)


@pytest.mark.asyncio
async def test_edit_8k_on_nb3_is_sent(tmp_path: Path, store: ImageStore) -> None:
    held = store.store_bytes(png_bytes(), kind="generated").image_id
    server, services = tool_app(tmp_path, store=store)
    result = await call(server, {"image": held, "instruction": "upscale", "model_tier": "nb3",
                                 "resolution": "8k"}, tool="edit_image")
    assert not result.is_error, result.content
    (sent,) = models_of(services, ModelTier.NB3).calls
    assert sent["config"].image_config.image_size == "8K"


def test_8k_is_priced_and_counts_as_slow() -> None:
    reg = load_registry({})
    assert estimate_cost(reg.tiers["nb3"], "8k", 2) == pytest.approx(0.6804)
    assert estimate_cost(reg.tiers["nb2"], "8k", 1) is None  # never reaches the spend gate
    assert is_slow_call({"model_tier": "nb3", "resolution": "8k"}, reg)
    assert not is_slow_call({"model_tier": "nb3", "resolution": "1k"}, reg)


# --- thinking ------------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(("level", "expected"), [
    ("low", gx.ThinkingLevel.MINIMAL),  # NB3 has no LOW level
    ("high", gx.ThinkingLevel.HIGH),
])
async def test_nb3_thinking_levels_map_to_its_own(
    tmp_path: Path, store: ImageStore, level: str, expected: gx.ThinkingLevel
) -> None:
    server, services = tool_app(tmp_path, store=store)
    result = await call(server, {"prompt": "x", "model_tier": "nb3", "thinking_level": level})
    assert not result.is_error, result.content
    (sent,) = models_of(services, ModelTier.NB3).calls
    assert sent["config"].thinking_config.thinking_level == expected
    assert result.structured_content["request"]["thinking_level"] == level


@pytest.mark.asyncio
async def test_nb3_without_thinking_level_leaves_the_model_default(
    tmp_path: Path, store: ImageStore
) -> None:
    server, services = tool_app(tmp_path, store=store)
    await call(server, {"prompt": "x", "model_tier": "nb3"})
    await call(server, {"prompt": "x", "model_tier": "nb2"})
    (nb3,) = models_of(services, ModelTier.NB3).calls
    (nb2,) = models_of(services, ModelTier.NB2).calls
    assert nb3["config"].thinking_config is None  # MEDIUM, the model's own default
    # NB2 is unchanged: HIGH by default, and "low" stays LOW
    assert nb2["config"].thinking_config.thinking_level == gx.ThinkingLevel.HIGH
    client = services.engine.clients[ModelTier.NB2]
    low = client.build_config({"thinking_level": "low"})
    assert low.thinking_config.thinking_level == gx.ThinkingLevel.LOW


# --- Vertex AI: global endpoint only ------------------------------------------------------


class _CapturingClient:
    instances: ClassVar[list[dict[str, Any]]] = []

    def __init__(self, **kwargs: Any) -> None:
        type(self).instances.append(kwargs)


@pytest.mark.parametrize("region", ["us-central1", "europe-west4", "global"])
def test_nb3_on_vertex_always_uses_the_global_endpoint(
    monkeypatch: pytest.MonkeyPatch, region: str
) -> None:
    _CapturingClient.instances = []
    monkeypatch.setattr(gemini_client_module.genai, "Client", _CapturingClient)
    config = ServerConfig(auth_method=AuthMethod.VERTEX_AI, gcp_project_id="p",
                          gcp_region=region)
    reg = load_registry({})
    nb3 = GeminiClient(config, model_config_for(reg.tiers["nb3"]))
    nb2 = GeminiClient(config, model_config_for(reg.tiers["nb2"]))
    _ = nb3.client, nb2.client
    nb3_kwargs, nb2_kwargs = _CapturingClient.instances
    assert nb3_kwargs["vertexai"] is True and nb3_kwargs["location"] == "global"
    assert nb2_kwargs["location"] == region  # other tiers keep the configured region
    # also when the tier is pinned to another ID through NANOBANANA_NB3_MODEL
    pinned = load_registry({"NANOBANANA_NB3_MODEL": "gemini-nano-banana-3-exp"})
    assert GeminiClient(config, model_config_for(pinned.tiers["nb3"])).vertex_location == "global"


def test_nb3_with_an_api_key_ignores_the_vertex_location(monkeypatch: pytest.MonkeyPatch) -> None:
    _CapturingClient.instances = []
    monkeypatch.setattr(gemini_client_module.genai, "Client", _CapturingClient)
    config = ServerConfig(gemini_api_key="k", auth_method=AuthMethod.API_KEY,
                          gcp_region="us-central1")
    _ = GeminiClient(config, NanoBanana3Config()).client
    (kwargs,) = _CapturingClient.instances
    assert "location" not in kwargs and "vertexai" not in kwargs


# --- alpha -----------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_transparent_png_keeps_its_alpha(tmp_path: Path, store: ImageStore) -> None:
    data = rgba_png()
    models = FakeModels(default=lambda: image_response(data))
    server, _services = tool_app(tmp_path, store=store, models={ModelTier.NB3: models})
    result = await call(server, {"prompt": "a sticker, transparent background",
                                 "model_tier": "nb3", "preview": "full"})
    assert not result.is_error, result.content
    image = result.structured_content["images"][0]
    assert image["mime_type"] == "image/png"

    # stored byte for byte: no conversion to JPEG or RGB
    stored, mime = store.read_image(image["image_id"])
    assert (stored, mime) == (data, "image/png")
    on_disk = Path(image["path"]).read_bytes()
    assert on_disk == data
    with PILImage.open(io.BytesIO(on_disk)) as im:
        assert im.format == "PNG" and im.mode == "RGBA"
        assert im.getpixel((0, 0))[3] == 0
        assert im.getpixel((15, 0))[3] == 128

    # the full preview is the original PNG, alpha included
    previews = [c for c in result.content if getattr(c, "type", None) == "image"]
    assert previews and previews[0].mimeType == "image/png"
    assert base64.b64decode(previews[0].data) == data

    # and the resource serves the same bytes
    async with Client(server, mode=MODERN) as client:
        res = await client.read_resource_mcp(image["uri"])
    (content,) = res.contents
    assert content.mime_type == "image/png" and base64.b64decode(content.blob) == data


# --- companion Skill -----------------------------------------------------------------------------


def test_skill_tells_agents_the_nb3_thinking_mapping_and_the_8k_edit_limit() -> None:
    from nanobanana_mcp_server.sources import MAX_SOURCE_PIXELS

    assert MAX_SOURCE_PIXELS == 50_000_000  # the "50 MP" the Skill quotes
    assert MAX_SOURCE_PIXELS < 8192 * 8192  # 8K (about 67 MP) cannot be an edit source
    skill = (
        Path(__file__).resolve().parents[1] / "skills" / "nanobanana-images" / "SKILL.md"
    ).read_text(encoding="utf-8")
    flat = " ".join(skill.split())
    assert "`low` is sent as MINIMAL" in flat and "MEDIUM" in flat
    assert "about 67 MP" in flat and "50 MP" in flat and "`input_too_large`" in flat
