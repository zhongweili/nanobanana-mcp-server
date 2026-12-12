"""Model registry, candidate fallback and model_status (design 7.2-7.4), on fake Gemini models.

Every registry is loaded from an explicit environ mapping, every store lives in
tmp_path, and nothing opens a network connection.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import json
from typing import TYPE_CHECKING, Any

from fastmcp import Client, FastMCP
from google.genai import errors as genai_errors
import pytest

from nanobanana_mcp_server.config.settings import ModelTier, ServerConfig
from nanobanana_mcp_server.core.exceptions import (
    ModelUnavailableError,
    RateLimitedError,
    SafetyBlockedError,
)
from nanobanana_mcp_server.core.server import NanoBananaMCP
from nanobanana_mcp_server.models import (
    PACKAGED_MODELS_FILE,
    SUPPORT_KEYS,
    ModelRegistryError,
    ModelStatusBook,
    load_registry,
)
from nanobanana_mcp_server.store import ImageStore
from nanobanana_mcp_server.tools.generate_image import register_generate_image_tool
from tests._fakes import (
    RegistryModels,
    blocked_response,
    ctx_for,
    fake_registry_services,
)
from tests._helpers import registered_tools

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

NB2_GA, NB2_PREVIEW = "gemini-3.1-flash-image", "gemini-3.1-flash-image-preview"
PRO_GA, PRO_PREVIEW = "gemini-3-pro-image", "gemini-3-pro-image-preview"


def run(coro: Any) -> Any:
    return asyncio.run(coro)


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def store(tmp_path: Path, clock: Clock):
    s = ImageStore(tmp_path / "store", clock=clock)
    yield s
    s.close()


def write_models(tmp_path: Path, text: str, name: str = "models.toml") -> str:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return str(path)


# --- loading and override priority ----------------------------------------------------------


def test_packaged_registry_has_the_four_tiers_and_checked_prices() -> None:
    reg = load_registry({})
    assert reg.default_tier == "nb2"
    assert reg.tier_names() == ["nb2", "nb3", "pro", "flash"]
    assert reg.tiers["nb2"].candidates == (NB2_GA, NB2_PREVIEW)
    assert reg.tiers["pro"].candidates == (PRO_GA, PRO_PREVIEW)
    assert reg.tiers["flash"].candidates == ("gemini-2.5-flash-image",)
    assert dict(reg.tiers["nb2"].price_usd) == {"1k": 0.067, "2k": 0.101, "4k": 0.151}
    assert dict(reg.tiers["pro"].price_usd) == {"1k": 0.134, "2k": 0.134, "4k": 0.24}
    assert dict(reg.tiers["flash"].price_usd) == {"1k": 0.039}
    nb3 = reg.tiers["nb3"]
    assert nb3.candidates == ("gemini-nano-banana-3",)
    assert (nb3.family, nb3.max_resolution) == ("nb3", "8k")
    assert dict(nb3.price_usd) == {"1k": 0.0336, "2k": 0.0504, "4k": 0.113, "8k": 0.3402}
    assert dict(nb3.supports) == dict.fromkeys(SUPPORT_KEYS, True)
    assert dict(reg.tiers["nb2"].supports) == {
        "thinking": True, "grounding": True, "extreme_aspect": True,
        "background": False, "custom_size": False, "image_search": True, "mask": False}
    assert reg.reference_limits() == {"nb2": 3, "nb3": 14, "pro": 3, "flash": 3}
    assert reg.tiers["nb2"].supports["thinking"] and not reg.tiers["pro"].supports["thinking"]
    assert all(spec.pinned_by is None for spec in reg.tiers.values())
    assert reg.sources == (str(PACKAGED_MODELS_FILE),)


def test_env_beats_file_beats_packaged(tmp_path: Path) -> None:
    path = write_models(tmp_path, """
[tiers.nb2]
candidates = ["nb2-from-file-a", "nb2-from-file-b"]
[tiers.pro]
candidates = ["pro-from-file"]
timeout_s = 120
""")
    reg = load_registry({
        "NANOBANANA_MODELS_FILE": path,
        "NANOBANANA_NB2_MODEL": "  nb2-from-env  ",
    })
    # env: exactly one ID, pinned
    assert reg.tiers["nb2"].candidates == ("nb2-from-env",)
    assert reg.tiers["nb2"].pinned_by == "NANOBANANA_NB2_MODEL"
    # file: replaces the chain, merges per field (packaged prices and display name stay)
    assert reg.tiers["pro"].candidates == ("pro-from-file",)
    assert reg.tiers["pro"].timeout_s == 120
    assert reg.tiers["pro"].price_usd["4k"] == 0.24
    assert reg.tiers["pro"].pinned_by is None
    # packaged
    assert reg.tiers["flash"].candidates == ("gemini-2.5-flash-image",)
    assert reg.sources[-1] == path


def test_blank_env_override_is_ignored() -> None:
    reg = load_registry({"NANOBANANA_PRO_MODEL": "   ", "NANOBANANA_MODEL": ""})
    assert reg.tiers["pro"].candidates == (PRO_GA, PRO_PREVIEW)
    assert reg.default_tier == "nb2"


def test_external_file_adds_a_tier_that_reaches_the_tool_schema(tmp_path: Path) -> None:
    path = write_models(tmp_path, """
default_tier = "nb4"
[tiers.nb4]
display_name = "Next banana"
family = "nb2"
candidates = ["gemini-4-flash-image-preview"]
max_resolution = "4k"
supports = { thinking = true }
price_usd = { "1k" = 0.05 }
""")
    reg = load_registry({"NANOBANANA_MODELS_FILE": path})
    assert reg.tier_names() == ["nb2", "nb3", "pro", "flash", "nb4"]
    assert reg.default_tier == "nb4"
    assert reg.tiers["nb4"].family == "nb2"
    # written before the Nano Banana 3 keys existed: they are off, references stay at 3
    assert reg.tiers["nb4"].supports == {**dict.fromkeys(SUPPORT_KEYS, False), "thinking": True}
    assert reg.tiers["nb4"].max_reference_images == 3

    server = FastMCP("t")
    register_generate_image_tool(server, reg.tier_names())
    schema = registered_tools(server)[0].parameters["properties"]["model_tier"]
    assert schema["enum"] == ["nb2", "nb3", "pro", "flash", "nb4", "auto"]


def test_nanobanana_model_sets_the_default_tier(tmp_path: Path) -> None:
    assert load_registry({"NANOBANANA_MODEL": "PRO"}).default_tier == "pro"
    assert load_registry({"NANOBANANA_MODEL": "auto"}).default_tier == "nb2"
    # an unknown value is logged and ignored, as in 0.4.x
    assert load_registry({"NANOBANANA_MODEL": "ultra"}).default_tier == "nb2"


@pytest.mark.parametrize(
    ("text", "match"),
    [
        ("[tiers.nb2\ncandidates = [", "not valid TOML"),
        ('[tiers.nb2]\ncandidate = ["x"]', "unknown key"),
        ("[tiers.nb2]\ncandidates = []", "candidates must be a non-empty list"),
        ('[tiers.new]\nfamily = "dalle"\ncandidates = ["x"]', "family must be one of"),
        ('[tiers.nb2]\nmax_resolution = "16k"', "max_resolution"),
        ('[tiers.nb2]\nprice_usd = { "4k" = -1 }', "price_usd"),
        ("[tiers.nb2]\nsupports = { flying = true }", "supports"),
        ("[tiers.nb2]\ntimeout_s = 0", "timeout_s"),
        ("[tiers.nb2]\nmax_reference_images = 0", "max_reference_images"),
        ("[tiers.nb2]\nmax_reference_images = 15", "max_reference_images"),
        ("[tiers.nb2]\nmax_reference_images = true", "max_reference_images"),
        ('[tiers.auto]\ncandidates = ["x"]', "not 'auto'"),
        ('default_tier = "missing"', "default_tier 'missing' is not a defined tier"),
        ('colour = "blue"', "unknown top-level key"),
    ],
)
def test_bad_models_file_fails_with_the_path_and_reason(
    tmp_path: Path, text: str, match: str
) -> None:
    path = write_models(tmp_path, text)
    with pytest.raises(ModelRegistryError, match=match) as exc:
        load_registry({"NANOBANANA_MODELS_FILE": path})
    assert path in str(exc.value)


@pytest.mark.parametrize("value", ["nan", "+nan", "-nan", "inf", "+inf", "-inf"])
@pytest.mark.parametrize(
    ("template", "match"),
    [
        ("[tiers.nb2]\ntimeout_s = {value}", "timeout_s must be a finite positive number"),
        ('[tiers.nb2]\nprice_usd = {{ "1k" = {value} }}', "price_usd .* finite prices"),
    ],
)
def test_nan_and_infinity_in_the_models_file_are_rejected_at_load(
    tmp_path: Path, template: str, match: str, value: str
) -> None:
    # TOML spells them out; ``nan <= 0`` and ``inf >= 0`` used to slip past the checks and
    # crash later (``math.ceil(inf)``) or print non-JSON ``Infinity``/``NaN``.
    path = write_models(tmp_path, template.format(value=value))
    with pytest.raises(ModelRegistryError, match=match) as exc:
        load_registry({"NANOBANANA_MODELS_FILE": path})
    assert path in str(exc.value)


def test_finite_numbers_still_load(tmp_path: Path) -> None:
    path = write_models(
        tmp_path, '[tiers.nb2]\ntimeout_s = 90.5\nprice_usd = { "1k" = 0, "2k" = 0.25 }'
    )
    spec = load_registry({"NANOBANANA_MODELS_FILE": path}).tiers["nb2"]
    assert spec.timeout_s == 90.5 and spec.price_usd["1k"] == 0.0 and spec.price_usd["2k"] == 0.25


def test_missing_models_file_is_a_startup_error(tmp_path: Path) -> None:
    with pytest.raises(ModelRegistryError, match="cannot be read"):
        load_registry({"NANOBANANA_MODELS_FILE": str(tmp_path / "nope.toml")})


def test_building_the_server_makes_no_network_call(tmp_path: Path, monkeypatch) -> None:
    from nanobanana_mcp_server.services import build_services

    for var in ("NANOBANANA_MODELS_FILE", "NANOBANANA_NB2_MODEL", "NANOBANANA_PRO_MODEL",
                "NANOBANANA_FLASH_MODEL", "NANOBANANA_MODEL"):
        monkeypatch.delenv(var, raising=False)
    services = build_services(
        ServerConfig(gemini_api_key="test-key", image_output_dir=str(tmp_path / "out"))
    )
    NanoBananaMCP(services.server_config, services)
    # No genai.Client is ever constructed until the first real request.
    assert all(client._client is None for client in services.engine.clients.values())
    assert services.engine.clients["nb2"].model_name == NB2_GA
    assert services.engine.clients["pro"].gemini_config.request_timeout == 90


# --- fallback (design 7.3) ---------------------------------------------------------------------


def test_not_found_falls_back_to_the_next_candidate_and_says_so(tmp_path: Path, store) -> None:
    models = RegistryModels(missing={NB2_GA})
    services = fake_registry_services(tmp_path, models, store=store)

    result = run(services.engine.generate(tier="nb2", prompt="x"))

    assert models.models_called() == [NB2_GA, NB2_PREVIEW]
    assert result.model_id == NB2_PREVIEW
    assert result.fallback_from == NB2_GA
    assert result.metadata[0]["model"] == NB2_PREVIEW
    assert result.metadata[0]["fallback_from"] == NB2_GA
    assert len(result.warnings) == 1 and "model not found" in result.warnings[0]
    book = ModelStatusBook.for_store(store)
    assert book.get(NB2_GA).status == "unavailable" and book.get(NB2_GA).source == "generate"
    assert book.get(NB2_PREVIEW).status == "available"
    assert store.get(result.metadata[0]["image_id"]).model_id == NB2_PREVIEW

    # The next call skips the marked ID, and still reports the fallback.
    models.calls.clear()
    again = run(services.engine.generate(tier="nb2", prompt="y"))
    assert models.models_called() == [NB2_PREVIEW]
    assert again.fallback_from == NB2_GA
    assert "marked unavailable" in again.warnings[0]


def test_status_is_shared_through_the_state_db_not_process_memory(
    tmp_path: Path, clock: Clock
) -> None:
    root = tmp_path / "store"
    first = ImageStore(root, clock=clock)
    try:
        run(fake_registry_services(tmp_path, RegistryModels(missing={NB2_GA}), store=first)
            .engine.generate(tier="nb2", prompt="x"))
    finally:
        first.close()

    second = ImageStore(root, clock=clock)  # another process sharing the root
    try:
        models = RegistryModels()
        run(fake_registry_services(tmp_path, models, store=second)
            .engine.generate(tier="nb2", prompt="x"))
        assert models.models_called() == [NB2_PREVIEW]
    finally:
        second.close()


def test_exhausted_chain_is_model_unavailable_listing_the_tried_ids(tmp_path: Path, store) -> None:
    models = RegistryModels(missing={PRO_GA, PRO_PREVIEW})
    services = fake_registry_services(tmp_path, models, store=store)

    with pytest.raises(ModelUnavailableError) as exc:
        run(services.engine.generate(tier="pro", prompt="x"))
    assert exc.value.code == "model_unavailable"
    assert exc.value.tried == [PRO_GA, PRO_PREVIEW]
    assert PRO_GA in str(exc.value) and PRO_PREVIEW in str(exc.value)

    # Within the hour, nothing is called at all; the error names the skipped IDs.
    models.calls.clear()
    with pytest.raises(ModelUnavailableError) as exc:
        run(services.engine.generate(tier="pro", prompt="x"))
    assert models.calls == []
    assert exc.value.skipped == [PRO_GA, PRO_PREVIEW]
    assert not (tmp_path / "out").exists()


def test_env_pinned_model_is_not_replaced_on_404(tmp_path: Path, store) -> None:
    models = RegistryModels(missing={"my-model"})
    services = fake_registry_services(
        tmp_path, models, store=store, environ={"NANOBANANA_NB2_MODEL": "my-model"}
    )
    for _ in range(2):  # tried again even though it is marked: the user chose it
        with pytest.raises(ModelUnavailableError, match="NANOBANANA_NB2_MODEL") as exc:
            run(services.engine.generate(tier="nb2", prompt="x"))
        assert exc.value.tried == ["my-model"]
        assert exc.value.pinned_by == "NANOBANANA_NB2_MODEL"
    assert models.models_called() == ["my-model", "my-model"]
    assert NB2_GA not in models.models_called()


def test_unavailable_expires_after_one_hour(tmp_path: Path, store, clock: Clock) -> None:
    models = RegistryModels(missing={NB2_GA})
    services = fake_registry_services(tmp_path, models, store=store)
    run(services.engine.generate(tier="nb2", prompt="x"))

    clock.now += timedelta(minutes=59)
    models.calls.clear()
    run(services.engine.generate(tier="nb2", prompt="x"))
    assert models.models_called() == [NB2_PREVIEW]

    clock.now += timedelta(minutes=2)  # 61 minutes after the 404
    models.missing.clear()  # Google has shipped the GA ID meanwhile
    models.calls.clear()
    result = run(services.engine.generate(tier="nb2", prompt="x"))
    assert models.models_called() == [NB2_GA]
    assert result.fallback_from is None and result.warnings == []
    assert ModelStatusBook.for_store(store).get(NB2_GA).status == "available"


@pytest.mark.parametrize(
    ("outcome", "error"),
    [
        (lambda: genai_errors.ClientError(
            429, {"error": {"code": 429, "message": "quota", "status": "RESOURCE_EXHAUSTED"}}),
         RateLimitedError),
        (lambda: blocked_response("SAFETY"), SafetyBlockedError),
    ],
)
def test_other_errors_do_not_change_model_status(
    tmp_path: Path, store, outcome: Any, error: type[Exception]
) -> None:
    models = RegistryModels(default=outcome)
    services = fake_registry_services(tmp_path, models, store=store)
    with pytest.raises(error):
        run(services.engine.generate(tier="nb2", prompt="x"))
    assert set(models.models_called()) == {NB2_GA}  # no fallback
    assert ModelStatusBook.for_store(store).get(NB2_GA) is None


def test_a_404_about_something_else_is_not_model_not_found(tmp_path: Path, store) -> None:
    def file_gone() -> Exception:
        return genai_errors.ClientError(
            404, {"error": {"code": 404, "message": "File abc expired", "status": "NOT_FOUND"}}
        )

    models = RegistryModels(default=file_gone)
    services = fake_registry_services(tmp_path, models, store=store)
    with pytest.raises(Exception, match="File abc expired") as exc:
        run(services.engine.generate(tier="nb2", prompt="x"))
    assert not isinstance(exc.value, ModelUnavailableError)
    assert models.models_called() == [NB2_GA]
    assert ModelStatusBook.for_store(store).get(NB2_GA) is None


def test_partial_not_found_is_not_a_fallback(tmp_path: Path, store) -> None:
    from tests._fakes import image_response, not_found, png_bytes

    models = RegistryModels(outcomes=[not_found(NB2_GA), image_response(png_bytes())])
    services = fake_registry_services(tmp_path, models, store=store)
    result = run(services.engine.generate(tier="nb2", prompt="x", n=2))
    assert result.model_id == NB2_GA and len(result.images) == 1 and len(result.errors) == 1
    assert ModelStatusBook.for_store(store).get(NB2_GA).status == "available"


def test_without_a_store_fallback_still_works(tmp_path: Path) -> None:
    models = RegistryModels(missing={NB2_GA})
    services = fake_registry_services(tmp_path, models)
    result = run(services.engine.generate(tier="nb2", prompt="x"))
    assert result.model_id == NB2_PREVIEW and result.fallback_from == NB2_GA


def test_edit_uses_the_chain_too(tmp_path: Path, store) -> None:
    from nanobanana_mcp_server.engine import InputImage
    from tests._fakes import png_bytes

    models = RegistryModels(missing={PRO_GA})
    services = fake_registry_services(tmp_path, models, store=store)
    result = run(services.engine.edit(tier="pro", instruction="x",
                                      source=InputImage(data=png_bytes())))
    assert models.models_called() == [PRO_GA, PRO_PREVIEW]
    assert result.metadata[0]["model"] == PRO_PREVIEW


def test_unknown_tier_is_a_validation_error(tmp_path: Path) -> None:
    from nanobanana_mcp_server.core.exceptions import ValidationError

    services = fake_registry_services(tmp_path, RegistryModels())
    with pytest.raises(ValidationError, match="Unknown model tier"):
        run(services.engine.generate(tier="huge", prompt="x"))


# --- auto (design 7.4) -------------------------------------------------------------------------


QUALITY_PROMPTS = [
    "professional 4K HD production poster, ultra premium magazine print",
    "a blueprint of a house",  # 'print'
    "photo contest winner",  # 'test'
    "bank withdraw slip",  # 'hd'
    "ultramarine sky",  # 'ultra'
]


@pytest.mark.parametrize("prompt", QUALITY_PROMPTS)
def test_auto_never_upgrades_to_pro(tmp_path: Path, prompt: str) -> None:
    services = fake_registry_services(tmp_path, RegistryModels())
    tier = services.selector.select_tier(
        prompt=prompt, requested_tier="auto", n=1, thinking_level="high",
        input_images=["a", "b", "c"], resolution="4k", enable_grounding=True,
    )
    assert tier == "nb2"
    assert services.selector.select_tier(prompt=prompt, requested_tier=None) == "nb2"
    assert services.selector.select_tier(prompt=prompt, requested_tier=ModelTier.PRO) == "pro"


def test_auto_follows_nanobanana_model(tmp_path: Path) -> None:
    services = fake_registry_services(tmp_path, RegistryModels(),
                                      environ={"NANOBANANA_MODEL": "flash"})
    assert services.selector.select_tier(prompt="professional 4k", requested_tier="auto") == "flash"


def test_generate_image_auto_with_pro_words_runs_nb2(tmp_path: Path, store) -> None:
    models = RegistryModels()
    services = fake_registry_services(tmp_path, models, store=store)
    server = FastMCP("t")
    register_generate_image_tool(server, services.registry.tier_names())
    tool = registered_tools(server)[0].fn
    result = run(tool(prompt="professional 4K HD blueprint", model_tier="auto",
                      thinking_level="high", _ctx=ctx_for(services)))
    sc = result.structured_content
    assert sc["model"]["tier"] == "nb2" and sc["model"]["requested_tier"] == "auto"
    assert sc["model"]["model_id"] == NB2_GA
    assert models.models_called() == [NB2_GA]
    assert sc["model"]["fallback_from"] is None


# --- through the MCP protocol ----------------------------------------------------------------


def _app_with(services: Any) -> FastMCP:
    app = NanoBananaMCP(services.server_config, services)
    return app.server


@pytest.mark.asyncio
async def test_tool_result_reports_the_fallback(tmp_path: Path, store) -> None:
    services = fake_registry_services(tmp_path, RegistryModels(missing={NB2_GA}), store=store)
    async with Client(_app_with(services)) as client:
        result = await client.call_tool("generate_image", {"prompt": "x", "model_tier": "nb2"})
    sc = result.structured_content
    assert sc["model"]["model_id"] == NB2_PREVIEW
    assert sc["model"]["fallback_from"] == NB2_GA
    assert sc["warnings"] and NB2_GA in sc["warnings"][0]
    assert NB2_GA in result.content[0].text  # the summary carries the warning too


@pytest.mark.asyncio
async def test_exhausted_chain_is_a_tool_error_naming_the_ids(tmp_path: Path, store) -> None:
    services = fake_registry_services(
        tmp_path, RegistryModels(missing={PRO_GA, PRO_PREVIEW}), store=store
    )
    async with Client(_app_with(services)) as client:
        result = await client.call_tool(
            "generate_image", {"prompt": "x", "model_tier": "pro"}, raise_on_error=False
        )
    assert result.is_error
    text = result.content[0].text
    assert PRO_GA in text and PRO_PREVIEW in text
    error = json.loads(text)["error"]
    assert error["code"] == "model_unavailable" and error["retryable"] is False
    assert error["details"]["tried"] == [PRO_GA, PRO_PREVIEW]


@pytest.mark.asyncio
async def test_model_tier_outside_the_registry_is_rejected_by_the_schema(tmp_path: Path) -> None:
    services = fake_registry_services(tmp_path, RegistryModels())
    async with Client(_app_with(services)) as client:
        result = await client.call_tool(
            "generate_image", {"prompt": "x", "model_tier": "ultra"}, raise_on_error=False
        )
    assert result.is_error


def test_describe_default_model_shows_the_chain(monkeypatch) -> None:
    from nanobanana_mcp_server.config.settings import describe_default_model

    monkeypatch.setattr("nanobanana_mcp_server.config.settings.load_dotenv", lambda *a, **k: False)
    for var in ("NANOBANANA_MODELS_FILE", "NANOBANANA_NB2_MODEL", "NANOBANANA_MODEL"):
        monkeypatch.delenv(var, raising=False)
    assert describe_default_model("nb2") == f"nb2 ({NB2_GA} -> {NB2_PREVIEW})"
    assert "only when requested" in describe_default_model(ModelTier.AUTO)


def test_store_keeps_probe_rows_from_overwriting_call_results(store, clock: Clock) -> None:
    book = ModelStatusBook.for_store(store)
    book.record_call("m", available=False, detail="404")
    book.record_probe("m", found=True)
    assert book.get("m").status == "unavailable" and book.get("m").source == "generate"
    book.record_probe("n", found=False)
    assert book.get("n").source == "probe" and not book.is_unavailable("n")
    assert json.loads(json.dumps(store.state.get_model_status("m")))["detail"] == "404"


def test_expired_unavailable_call_record_is_refreshed_by_a_probe(store, clock: Clock) -> None:
    from nanobanana_mcp_server.models import UNAVAILABLE_TTL

    book = ModelStatusBook.for_store(store)
    book.record_call("m", available=False, detail="404")
    clock.now += UNAVAILABLE_TTL - timedelta(seconds=1)
    book.record_probe("m", found=True)  # still inside the TTL: the real call result stands
    assert book.get("m").source == "generate" and book.is_unavailable("m")

    clock.now += timedelta(seconds=2)  # past the TTL: ``current_model_id`` tries it again
    assert not book.is_unavailable("m")
    book.record_probe("m", found=True)
    after = book.get("m")
    assert (after.status, after.source) == ("available", "probe")
    assert after.checked_at == clock.now


def test_expired_unavailable_record_follows_a_probe_that_still_says_missing(
    store, clock: Clock
) -> None:
    from nanobanana_mcp_server.models import UNAVAILABLE_TTL

    book = ModelStatusBook.for_store(store)
    book.record_call("m", available=False, detail="404")
    clock.now += UNAVAILABLE_TTL + timedelta(minutes=1)
    book.record_probe("m", found=False)
    after = book.get("m")
    assert (after.status, after.source) == ("unavailable", "probe") and after.detail is None
    assert not book.is_unavailable("m")  # a probe never blocks a candidate


def test_probe_never_replaces_an_available_call_record_even_when_old(
    store, clock: Clock
) -> None:
    book = ModelStatusBook.for_store(store)
    book.record_call("m", available=True)
    clock.now += timedelta(days=3)
    book.record_probe("m", found=False)
    assert (book.get("m").status, book.get("m").source) == ("available", "generate")
