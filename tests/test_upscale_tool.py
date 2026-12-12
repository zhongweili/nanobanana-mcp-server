"""``upscale_image`` (Nano Banana 3): input limits, the request, storage and cost (T-P11-021).

Limits from Google's upscaling page (read 2026-12-12); the request shape and the token
counts are those of the live probe T-P11-020. Everything here runs on fake Gemini models or
on the real SDK over a mock HTTP transport.
"""

from __future__ import annotations

import asyncio
import io
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from fastmcp import Client
from google.genai import types as gx
import jsonschema
from PIL import Image as PILImage
import pytest

from nanobanana_mcp_server.budget import BudgetPolicy, SpendLimit
from nanobanana_mcp_server.config.settings import ModelTier
from nanobanana_mcp_server.core.exceptions import ToolCallError, ValidationError
from nanobanana_mcp_server.engine import InputImage
from nanobanana_mcp_server.models import ModelRegistryError, load_registry
from nanobanana_mcp_server.nb3_inputs import check_upscale_input
from nanobanana_mcp_server.services.gemini_client import GeminiClient, TokenUsage
from nanobanana_mcp_server.store import ImageStore
from nanobanana_mcp_server.tools.image_common import output_schema
from tests._fakes import (
    FakeModels,
    api_error_for_tests,
    fake_services,
    image_response,
    models_of,
    png_bytes,
    tool_app,
)
from tests.test_genai_sdk import Wire, camel, on_wire  # noqa: F401  (fixture)

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit


def flat(width: int, height: int, fmt: str = "PNG") -> bytes:
    """A cheap image of any size (1 bit per pixel as PNG)."""
    buf = io.BytesIO()
    PILImage.new("1" if fmt == "PNG" else "L", (width, height)).save(buf, format=fmt)
    return buf.getvalue()


# --- the input limits -----------------------------------------------------------------------


@pytest.mark.parametrize(("width", "height", "resolution"), [
    (16, 16, "2k"),  # the shortest side
    (16, 128, "2k"),  # 1:8
    (512, 512, "4k"),
    (2048, 2048, "2k"),  # exactly the target's area
    (4096, 4096, "4k"),
    (2049, 1024, "8k"),  # just above 2048x1024 pixels
    (4096, 512, "8k"),  # exactly 2048x1024 pixels, but a side of 4096
    (16384, 4096, "8k"),  # the longest side and the largest area
    (8192, 8192, "8k"),
])
def test_accepts(width: int, height: int, resolution: str) -> None:
    assert str(check_upscale_input(flat(width, height), resolution)) == f"{width}x{height}"


@pytest.mark.parametrize(("width", "height", "resolution", "code", "parameter", "why"), [
    (15, 16, "2k", "invalid_argument", "image", "short side"),
    (100, 15, "2k", "invalid_argument", "image", "short side"),
    (16, 129, "2k", "invalid_argument", "image", "aspect ratio"),
    (16385, 2100, "8k", "input_too_large", "image", "at most 16384"),
    (8193, 8192, "8k", "input_too_large", "image", "67108864 pixels"),
    (2049, 2048, "2k", "invalid_argument", "resolution", "already larger than 2K"),
    (4097, 4096, "4k", "invalid_argument", "resolution", "already larger than 4K"),
    (2048, 1024, "8k", "invalid_argument", "resolution", "2k first"),
    (4095, 512, "8k", "invalid_argument", "resolution", "2k first"),
])
def test_rejects(width: int, height: int, resolution: str, code: str, parameter: str,
                 why: str) -> None:
    with pytest.raises(ToolCallError, match=why) as exc:
        check_upscale_input(flat(width, height), resolution)
    assert (exc.value.code, exc.value.details["parameter"]) == (code, parameter)


def test_unreadable_bytes_are_an_argument_error() -> None:
    with pytest.raises(ToolCallError, match="not a readable image") as exc:
        check_upscale_input(b"nope", "2k")
    assert exc.value.code == "invalid_argument"


# --- the tool ---------------------------------------------------------------------------------


@pytest.fixture
def store(tmp_path: Path):
    s = ImageStore(tmp_path / "store")
    yield s
    s.close()


@pytest.fixture
def held(store: ImageStore) -> str:
    return store.store_bytes(png_bytes((64, 48)), kind="generated").image_id


def call(server: Any, tool: str = "upscale_image", **args: Any) -> Any:
    async def go() -> Any:
        async with Client(server, mode="2026-07-28") as client:
            return await client.call_tool(tool, args, raise_on_error=False)

    return asyncio.run(go())


def error_of(result: Any) -> dict[str, Any]:
    assert result.is_error, result
    return json.loads(result.content[0].text)["error"]


def usage(prompt: int, image: int, *, detailed: bool = True, thoughts: int = 0,
          text: int = 0) -> Any:
    """Usage metadata in the SDK's own types."""
    details = [gx.ModalityTokenCount(modality="IMAGE", token_count=image)] if detailed else None
    return gx.GenerateContentResponseUsageMetadata(
        prompt_token_count=prompt, candidates_token_count=image + text,
        candidates_tokens_details=details, thoughts_token_count=thoughts or None)


def answer(data: bytes, usage_metadata: Any = None) -> Any:
    response = image_response(data)
    response.usage_metadata = usage_metadata
    return response


@pytest.mark.parametrize(("args", "image_size"), [
    ({}, "2K"), ({"resolution": "2k"}, "2K"), ({"resolution": "4k"}, "4K"),
])
def test_request_holds_the_image_alone(
    tmp_path: Path, store, held: str, args: dict, image_size: str
) -> None:
    server, services = tool_app(tmp_path, store=store)
    result = call(server, image=held, **args)
    assert not result.is_error, result.content
    (sent,) = models_of(services, ModelTier.NB3).calls
    (part,) = sent["contents"]
    assert part.inline_data.data == png_bytes((64, 48)) and part.image_metadata is None
    assert sent["config"] == gx.GenerateContentConfig(
        response_modalities=["IMAGE"],
        image_config=gx.ImageConfig(task="UPSCALE", image_size=image_size))
    assert not models_of(services, ModelTier.NB2).calls


def test_8k_reaches_the_request(tmp_path: Path, store) -> None:
    source = store.store_bytes(png_bytes((2048, 2048)), kind="generated").image_id
    server, services = tool_app(tmp_path, store=store)
    assert not call(server, image=source, resolution="8k").is_error
    (sent,) = models_of(services, ModelTier.NB3).calls
    assert sent["config"].image_config.image_size == "8K"


def test_the_sdk_sends_the_upscale_task(on_wire) -> None:  # noqa: F811
    wire = Wire()
    asyncio.run(on_wire(wire, "nb3").upscale(
        tier="nb3", source=InputImage(data=png_bytes()), resolution="2k"))
    body = camel(json.loads(wire.requests[0].content))
    assert [list(part) for part in body["contents"][0]["parts"]] == [["inlineData"]]
    assert body["generationConfig"] == {
        "responseModalities": ["IMAGE"], "imageConfig": {"task": "UPSCALE", "imageSize": "2K"}}
    assert "tools" not in body and "systemInstruction" not in body


def test_the_result_reports_the_real_size(tmp_path: Path, store, held: str) -> None:
    models = FakeModels([answer(png_bytes((128, 96)))])
    server, _ = tool_app(tmp_path, store=store, models={ModelTier.NB3: models})
    result = call(server, image=held)
    structured = result.structured_content
    jsonschema.validate(structured, output_schema(local=True))
    image = structured["images"][0]
    assert (image["width"], image["height"]) == (128, 96)  # not 2K
    assert structured["request"]["resolution"] == "2k"
    assert image["kind"] == "edited" and image["parent_ids"] == [held]
    assert structured["model"]["tier"] == "nb3"
    assert store.get(image["image_id"]).params["tool"] == "upscale_image"
    assert result.content[0].text.startswith("Upscaled 1 image with tier nb3")


@pytest.mark.parametrize(("source", "args", "code"), [
    ((15, 16), {}, "invalid_argument"),
    ((64, 48), {"resolution": "8k"}, "invalid_argument"),
    ((2049, 2048), {}, "invalid_argument"),
])
def test_a_bad_input_stops_before_gemini(
    tmp_path: Path, store, source: tuple[int, int], args: dict, code: str
) -> None:
    server, services = tool_app(tmp_path, store=store)
    image = store.store_bytes(png_bytes(source), kind="generated").image_id
    assert error_of(call(server, image=image, **args))["code"] == code
    assert not models_of(services, ModelTier.NB3).calls


@pytest.mark.parametrize("extra", [
    {"resolution": "1k"}, {"prompt": "sharper"}, {"model_tier": "pro"}, {"n": 2},
])
def test_no_other_argument_is_accepted(tmp_path: Path, store, held: str, extra: dict) -> None:
    server, services = tool_app(tmp_path, store=store)
    assert call(server, image=held, **extra).is_error
    assert not models_of(services, ModelTier.NB3).calls


def test_a_registry_that_caps_nb3_rejects_larger_targets(
    tmp_path: Path, store, held: str, monkeypatch
) -> None:
    path = tmp_path / "models.toml"
    path.write_text('[tiers.nb3]\nmax_resolution = "2k"\n', encoding="utf-8")
    monkeypatch.setenv("NANOBANANA_MODELS_FILE", str(path))
    server, services = tool_app(tmp_path, store=store)
    assert error_of(call(server, image=held, resolution="4k"))["code"] == "unsupported_combination"
    assert not models_of(services, ModelTier.NB3).calls


def test_only_the_nb3_family_upscales(tmp_path: Path) -> None:
    engine = fake_services(tmp_path).engine
    for tier in ("nb2", "pro", "flash"):
        with pytest.raises(ValidationError, match="cannot upscale"):
            asyncio.run(engine.upscale(tier=tier, source=InputImage(data=png_bytes()),
                                       resolution="2k"))


def test_output_path_gets_a_copy(tmp_path: Path, store, held: str) -> None:
    server, _ = tool_app(tmp_path, store=store)
    target = tmp_path / "big.png"
    result = call(server, image=held, output_path=str(target))
    assert result.structured_content["images"][0]["output_file"] == str(target)
    assert target.is_file()


def test_remote_profile_has_no_paths(tmp_path: Path, store, held: str) -> None:
    server, _ = tool_app(tmp_path, store=store, profile="remote")

    async def schema() -> dict[str, Any]:
        async with Client(server, mode="2026-07-28") as client:
            tools = {t.name: t for t in await client.list_tools()}
            assert "file path" not in tools["upscale_image"].description
            return tools["upscale_image"].input_schema

    assert list(asyncio.run(schema())["properties"]) == ["image", "resolution", "preview",
                                                         "approved_cost_usd"]
    result = call(server, image=held)
    assert not result.is_error and "path" not in result.structured_content["images"][0]
    assert error_of(call(server, image=str(tmp_path / "a.png")))["code"] == "source_not_allowed"


# --- an 8K result (26.5 MB and 67 MP in the probe) --------------------------------------------


@pytest.fixture(scope="module")
def eight_k() -> bytes:
    """A JPEG as large as the probe's 8K result; the padding after its end is ignored."""
    return flat(8192, 8192, "JPEG").ljust(26_500_000, b"\0")


def test_an_8k_result_is_stored_and_previewed_small(tmp_path: Path, eight_k: bytes) -> None:
    store = ImageStore(tmp_path / "big")
    try:
        source = store.store_bytes(png_bytes((2048, 2048)), kind="generated").image_id
        server, services = tool_app(tmp_path, store=store,
                                    models={ModelTier.NB3: FakeModels([answer(eight_k)])})
        services.server_config.full_preview_max_bytes = 10**9  # bytes alone would allow it
        result = call(server, image=source, resolution="8k", preview="full")
        assert not result.is_error, result.content
        image = result.structured_content["images"][0]
        assert (image["width"], image["height"], image["mime_type"]) == (8192, 8192, "image/jpeg")
        assert image["size_bytes"] == len(eight_k)
        (preview,) = [c for c in result.content if c.type == "image"]
        assert len(preview.data) < 200_000 and preview.mime_type == "image/jpeg"
        with PILImage.open(io.BytesIO(store.read_thumbnail(image["image_id"]))) as thumb:
            assert thumb.size == (512, 512)
        assert "does not inline" in " ".join(result.structured_content["warnings"])

        # Passing it on: refused by handle and as a file (which has too many bytes as well).
        for tool, args, code in (
            ("edit_image", {"instruction": "x", "model_tier": "nb3"}, "input_too_large"),
            ("upscale_image", {"resolution": "4k"}, "invalid_argument"),
        ):
            by_handle = error_of(call(server, tool, image=image["image_id"], **args))
            copy = tmp_path / "copy.jpg"
            copy.write_bytes(eight_k)
            by_path = error_of(call(server, tool, image=str(copy), **args))
            assert by_handle["code"] == by_path["code"] == code
            if tool == "upscale_image":  # one limit for both
                assert by_path == by_handle
        assert len(models_of(services, ModelTier.NB3).calls) == 1
    finally:
        store.close()


# --- cost -------------------------------------------------------------------------------------


def local_policy(**kwargs: Any) -> BudgetPolicy:
    return BudgetPolicy(limits=(SpendLimit("owner", "day", 10.0),), **kwargs)


def booked(store: ImageStore) -> list[tuple[str, float]]:
    rows = store.state._conn.execute("SELECT tool, est_usd FROM spend_ledger").fetchall()
    return [(row[0], row[1]) for row in rows]


@pytest.mark.parametrize(("usage_metadata", "ledger"), [
    (usage(1120, 1120), 0.03528),  # 512x512 to "2K": a 1K image came back
    (usage(1120, 1680), 0.05208),  # 1024x1024 to 2K
    (usage(1120, 1680, detailed=False), 0.05208),  # no breakdown: all image tokens
    (usage(1120, 1680, thoughts=100, text=20), 0.05298),
    (None, 0.05208),  # no counts: the estimate stands
    (usage(0, 0), 0.05208),
])
def test_the_ledger_books_what_the_tokens_cost(
    tmp_path: Path, store, held: str, usage_metadata: Any, ledger: float
) -> None:
    models = FakeModels([answer(png_bytes(), usage_metadata)])
    server, services = tool_app(tmp_path, store=store, models={ModelTier.NB3: models})
    services.budget = local_policy()
    result = call(server, image=held)
    assert not result.is_error, result.content
    assert booked(store) == [("upscale_image", pytest.approx(ledger))]
    cost = result.structured_content["cost"]
    assert cost["estimated_usd"] == round(ledger, 4)
    assert cost["budget_remaining_usd"] == pytest.approx(10 - ledger)


def test_a_failed_call_is_refunded(tmp_path: Path, store, held: str) -> None:
    models = FakeModels([api_error_for_tests(400)])
    server, services = tool_app(tmp_path, store=store, models={ModelTier.NB3: models})
    services.budget = local_policy()
    assert error_of(call(server, image=held))["code"] == "upstream_error"
    assert booked(store) == []


def test_confirmation_and_hard_limit_use_the_requested_resolution(
    tmp_path: Path, store
) -> None:
    source = store.store_bytes(png_bytes((2048, 2048)), kind="generated").image_id
    server, services = tool_app(tmp_path, store=store)
    services.budget = local_policy(confirm_above_usd=0.3)
    assert not call(server, image=source, resolution="4k").is_error
    err = error_of(call(server, image=source, resolution="8k"))
    assert err["code"] == "confirmation_required"
    assert err["details"]["estimated_cost_usd"] == pytest.approx(0.34188)
    assert err["message"].startswith("Upscale 1 image to 8K with Nano Banana 3")
    assert not call(server, image=source, resolution="8k", approved_cost_usd=0.35).is_error

    services.budget = BudgetPolicy(limits=(SpendLimit("owner", "day", 0.5),))
    err = error_of(call(server, image=source, resolution="8k", approved_cost_usd=1))
    assert err["code"] == "budget_exceeded"
    assert len(models_of(services, ModelTier.NB3).calls) == 2


def test_upscaling_counts_towards_the_rate_limit(tmp_path: Path, store, held: str) -> None:
    server, services = tool_app(tmp_path, store=store)
    services.budget = local_policy(rate_per_minute=1)
    assert not call(server, image=held).is_error
    assert error_of(call(server, image=held))["code"] == "rate_limited"


def test_usage_of_a_response() -> None:
    def read(metadata: Any) -> TokenUsage | None:
        return GeminiClient.extract_usage(SimpleNamespace(usage_metadata=metadata))

    assert read(None) is None
    assert GeminiClient.extract_usage(SimpleNamespace()) is None
    assert read(usage(5, 100, text=7, thoughts=3)) == TokenUsage(input=5, image=100, text=10)
    assert read(usage(5, 100, detailed=False)) == TokenUsage(input=5, image=100, text=0)


def test_token_prices_in_the_registry(tmp_path: Path) -> None:
    tiers = load_registry({}).tiers
    assert tiers["nb3"].token_price_usd == {"input": 1.5, "text": 7.5, "image": 30.0}
    assert tiers["nb2"].token_price_usd is None
    path = tmp_path / "models.toml"
    for bad in ("{ input = 1 }", "{ input = 1, text = 1, image = nan }",
                "{ input = 1, text = 1, image = 1, audio = 1 }", "3"):
        path.write_text(f"[tiers.nb3]\ntoken_price_usd = {bad}\n", encoding="utf-8")
        with pytest.raises(ModelRegistryError, match="token_price_usd"):
            load_registry({"NANOBANANA_MODELS_FILE": str(path)})
