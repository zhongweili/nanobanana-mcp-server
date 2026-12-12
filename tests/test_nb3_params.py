"""Transparent background, custom pixel size, 14 references and image search (T-P11-019).

Google's limits were read on 2026-12-12 from the Developer API and Vertex AI image
generation pages; the requests here have not been tried on the real API. Everything
runs on fake Gemini models, or on the real SDK over a mock HTTP transport.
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

from nanobanana_mcp_server.budget import BudgetPolicy
from nanobanana_mcp_server.config.settings import ModelTier
from nanobanana_mcp_server.core.exceptions import ToolCallError, ValidationError
from nanobanana_mcp_server.engine import InputImage
from nanobanana_mcp_server.models import load_registry
from nanobanana_mcp_server.services import model_config_for
from nanobanana_mcp_server.services.gemini_client import GeminiClient
from nanobanana_mcp_server.sizes import parse_custom_size, resolve_custom_size
from nanobanana_mcp_server.store import ImageStore, make_thumbnail
from nanobanana_mcp_server.tasks import is_slow_call
from nanobanana_mcp_server.tools.image_common import output_schema
from tests._fakes import (
    FakeModels,
    fake_gemini_client,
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

MODERN = "2026-07-28"
SEARCH_HTML = '<div class="container"><a class="chip" href="https://www.google.com/search">x</a></div>'


@pytest.fixture
def store(tmp_path: Path):
    s = ImageStore(tmp_path / "store")
    yield s
    s.close()


@pytest.fixture
def held(store: ImageStore) -> str:
    return store.store_bytes(png_bytes(), kind="generated").image_id


def call(server: Any, args: dict[str, Any], tool: str = "generate_image",
         mode: str = MODERN) -> Any:
    async def go() -> Any:
        async with Client(server, mode=mode) as client:
            return await client.call_tool(tool, args, raise_on_error=False)

    return asyncio.run(go())


def error_of(result: Any) -> dict[str, Any]:
    assert result.is_error, result
    return json.loads(result.content[0].text)["error"]


def calls_of(services: Any) -> list[dict[str, Any]]:
    return [c for t in ModelTier if t != ModelTier.AUTO for c in models_of(services, t).calls]


def image_args(tool: str, held: str, **extra: Any) -> dict[str, Any]:
    base = {"prompt": "a cat"} if tool == "generate_image" else {"image": held,
                                                                "instruction": "add a hat"}
    return {**base, **extra}


BOTH = pytest.mark.parametrize("tool", ["generate_image", "edit_image"])


# --- custom_size: parsing -----------------------------------------------------------------


@pytest.mark.parametrize(("text", "size", "billed"), [
    ("1920x1080", (1920, 1080), "2k"),
    ("1080X1920", (1080, 1920), "2k"),  # upper-case X
    (" 800x600 ", (800, 600), "1k"),
    ("512x512", (512, 512), "1k"),  # smallest area
    ("1024x1024", (1024, 1024), "1k"),  # last area billed as 1K
    ("1025x1024", (1025, 1024), "2k"),
    ("2048x2048", (2048, 2048), "2k"),  # largest area
    ("5792x724", (5792, 724), "2k"),  # 8:1 exactly
    ("256x2048", (256, 2048), "1k"),  # 1:8 exactly
])
def test_custom_size_accepts(text: str, size: tuple[int, int], billed: str) -> None:
    parsed = parse_custom_size(text)
    assert (parsed.width, parsed.height) == size
    assert str(parsed) == f"{size[0]}x{size[1]}"
    assert parsed.billed_as == billed


@pytest.mark.parametrize(("text", "why"), [
    ("", "WIDTHxHEIGHT"), ("big", "WIDTHxHEIGHT"), ("1920", "WIDTHxHEIGHT"),
    ("1920x", "WIDTHxHEIGHT"), ("1920*1080", "WIDTHxHEIGHT"), ("1920\u00d71080", "WIDTHxHEIGHT"),
    ("1920.5x1080", "WIDTHxHEIGHT"), ("-1920x1080", "WIDTHxHEIGHT"),
    ("1920 x 1080", "WIDTHxHEIGHT"), ("1920x1080x3", "WIDTHxHEIGHT"),
    ("\u0661\u0660\u0662\u0664x1024", "WIDTHxHEIGHT"),  # digits, but not ASCII ones
    ("9999999x9999999", "WIDTHxHEIGHT"),
    ("0x1080", "above 0"), ("1920x0", "above 0"),
    ("512x511", "area"), ("2049x2048", "area"),  # just outside the bounds
    ("2049x256", "aspect ratio"), ("256x2049", "aspect ratio"),  # just over 8:1
])
def test_custom_size_rejects(text: str, why: str) -> None:
    with pytest.raises(ToolCallError, match=why) as exc:
        parse_custom_size(text)
    assert exc.value.code == "invalid_argument"
    assert exc.value.details["parameter"] == "custom_size"
    assert exc.value.details["value"] == text


def test_custom_size_replaces_aspect_ratio_and_resolution() -> None:
    assert resolve_custom_size(None, resolution="4k", aspect_ratio="16:9") is None
    for default in (None, "1k"):  # edit_image's and generate_image's defaults
        assert resolve_custom_size("800x600", resolution=default, aspect_ratio=None) is not None
    with pytest.raises(ToolCallError, match="leave aspect_ratio out"):
        resolve_custom_size("800x600", resolution="1k", aspect_ratio="4:3")
    for resolution in ("2k", "4k", "8k"):
        with pytest.raises(ToolCallError, match="replaces resolution"):
            resolve_custom_size("800x600", resolution=resolution, aspect_ratio=None)


# --- requests: the new fields, and nothing new by default -----------------------------------


@BOTH
def test_defaults_send_no_new_field(tmp_path: Path, store, held: str, tool: str) -> None:
    server, services = tool_app(tmp_path, store=store)
    for tier in ("nb3", "nb2"):
        result = call(server, image_args(tool, held, model_tier=tier, background="auto"), tool)
        assert not result.is_error, result.content
        (sent,) = models_of(services, ModelTier(tier)).calls
        image_config = sent["config"].image_config
        assert image_config is None or image_config.background is None
        assert sent["config"].tools is None
        structured = result.structured_content
        assert "search" not in structured and "note" not in structured["cost"]
        assert not {"background", "custom_size", "image_search"} & set(structured["request"])
        meta = store.get(structured["images"][0]["image_id"]).params
        assert not {"background", "custom_size", "image_search"} & set(meta)


@BOTH
def test_custom_size_and_background_reach_the_request(
    tmp_path: Path, store, held: str, tool: str
) -> None:
    server, services = tool_app(tmp_path, store=store)
    result = call(server, image_args(tool, held, model_tier="nb3", custom_size="1920X1080",
                                     background="transparent"), tool)
    assert not result.is_error, result.content
    (sent,) = models_of(services, ModelTier.NB3).calls
    image_config = sent["config"].image_config
    assert image_config.image_size == "1920x1080"
    assert image_config.aspect_ratio is None
    assert image_config.background == gx.Background.TRANSPARENT
    request = result.structured_content["request"]
    assert request["custom_size"] == "1920x1080" and request["resolution"] is None
    assert request["background"] == "transparent"
    jsonschema.validate(result.structured_content, output_schema(local=True))


@BOTH
def test_opaque_background_keeps_resolution_and_ratio(
    tmp_path: Path, store, held: str, tool: str
) -> None:
    server, services = tool_app(tmp_path, store=store)
    result = call(server, image_args(tool, held, model_tier="nb3", background="opaque",
                                     resolution="4k", aspect_ratio="16:9"), tool)
    assert not result.is_error, result.content
    image_config = models_of(services, ModelTier.NB3).calls[0]["config"].image_config
    assert image_config.background == gx.Background.OPAQUE
    assert (image_config.image_size, image_config.aspect_ratio) == ("4K", "16:9")


@BOTH
@pytest.mark.parametrize("extra", [
    {"aspect_ratio": "16:9"}, {"resolution": "2k"}, {"custom_size": "100x100"},
])
def test_a_bad_custom_size_stops_before_gemini(
    tmp_path: Path, store, held: str, tool: str, extra: dict
) -> None:
    server, services = tool_app(tmp_path, store=store)
    err = error_of(call(server, image_args(tool, held, **{
        "model_tier": "nb3", "custom_size": "1920x1080", **extra}), tool))
    assert err["code"] == "invalid_argument"
    assert err["details"]["parameter"] == "custom_size"
    assert calls_of(services) == []


@BOTH
@pytest.mark.parametrize("tier", ["auto", "nb2", "pro", "flash"])
@pytest.mark.parametrize(("parameter", "value"), [
    ("background", "transparent"), ("background", "opaque"), ("custom_size", "1920x1080"),
])
def test_other_tiers_reject_background_and_custom_size(
    tmp_path: Path, store, held: str, tool: str, tier: str, parameter: str, value: str
) -> None:
    server, services = tool_app(tmp_path, store=store)
    err = error_of(call(server, image_args(tool, held, model_tier=tier, **{parameter: value}),
                        tool))
    assert err["code"] == "unsupported_combination"
    assert err["details"] == {"tier": "nb2" if tier == "auto" else tier, "parameter": parameter,
                              "value": value, "supported_tiers": ["nb3"]}
    assert calls_of(services) == []


def test_a_tier_capped_below_2k_rejects_a_2k_custom_size(tmp_path: Path) -> None:
    from nanobanana_mcp_server.tools.image_common import check_combination

    path = tmp_path / "models.toml"
    path.write_text('[tiers.nb3]\nmax_resolution = "1k"\n', encoding="utf-8")
    reg = load_registry({"NANOBANANA_MODELS_FILE": str(path)})
    assert check_combination(reg, "nb3", custom_size=parse_custom_size("800x600"))
    with pytest.raises(ToolCallError) as exc:
        check_combination(reg, "nb3", custom_size=parse_custom_size("1920x1080"))
    assert exc.value.code == "unsupported_combination"


def test_the_prompt_only_family_never_drops_the_options_silently(tmp_path: Path) -> None:
    engine = fake_services(tmp_path).engine
    source = InputImage(data=png_bytes(), mime_type="image/png")
    for options in ({"background": "transparent"}, {"custom_size": "800x600"},
                    {"image_search": True}):
        with pytest.raises(ValidationError, match="flash"):
            asyncio.run(engine.generate(tier="flash", prompt="x", **options))
    with pytest.raises(ValidationError, match="flash"):
        asyncio.run(engine.edit(tier="flash", instruction="x", source=source,
                                background="opaque"))


def test_remote_profile_has_the_new_parameters(tmp_path: Path, store) -> None:
    server, services = tool_app(tmp_path, store=store, profile="remote")
    result = call(server, {"prompt": "x", "model_tier": "nb3", "custom_size": "800x600",
                           "background": "transparent", "enable_image_search": True})
    assert not result.is_error, result.content
    (sent,) = models_of(services, ModelTier.NB3).calls
    assert sent["config"].image_config.image_size == "800x600"
    jsonschema.validate(result.structured_content, output_schema(local=False))


# --- what the real SDK puts on the wire -------------------------------------------------------


@pytest.mark.parametrize("auth", ["api_key", "vertex"])
def test_wire_format_of_the_new_fields(on_wire: Any, auth: str) -> None:  # noqa: F811
    wire = Wire()
    engine = on_wire(wire, "nb3", auth)
    source = InputImage(data=png_bytes(), mime_type="image/png")
    asyncio.run(engine.generate(tier="nb3", prompt="a cat", custom_size="1920x1080",
                                background="transparent", image_search=True))
    asyncio.run(engine.generate(tier="nb3", prompt="a cat", image_search=True,
                                enable_grounding=True))
    asyncio.run(engine.edit(tier="nb3", instruction="x", source=source, background="opaque"))
    first, second, third = (camel(json.loads(r.content)) for r in wire.requests)
    version = "/v1beta/" if auth == "api_key" else "/v1beta1/"
    assert all(version in str(r.url) for r in wire.requests)  # background needs the beta API
    assert first["generationConfig"]["imageConfig"] == {"imageSize": "1920x1080",
                                                        "background": "TRANSPARENT"}
    assert first["tools"] == [{"googleSearch": {"searchTypes": {"imageSearch": {}}}}]
    assert second["tools"] == [
        {"googleSearch": {"searchTypes": {"webSearch": {}, "imageSearch": {}}}}]
    assert third["generationConfig"]["imageConfig"]["background"] == "OPAQUE"
    assert "tools" not in third


# --- sampling parameters ----------------------------------------------------------------------


def test_nb3_never_sends_sampling_parameters(caplog: pytest.LogCaptureFixture) -> None:
    sampling = {"temperature": 0.5, "top_p": 0.9, "top_k": 10, "seed": 7,
                "max_output_tokens": 100}
    registry = load_registry({})
    nb3 = fake_gemini_client(model_config_for(registry.tiers["nb3"]))
    sent = nb3.build_config({**sampling, "resolution": "2k"}).model_dump(exclude_none=True)
    assert not set(sampling) & set(sent)
    assert sent["image_config"]["image_size"] == "2K"
    assert "does not accept" in caplog.text
    # the other tiers still pass on what they accept
    nb2 = fake_gemini_client(model_config_for(registry.tiers["nb2"]))
    assert nb2.build_config(sampling).temperature == 0.5


# --- transparent results ----------------------------------------------------------------------


def transparent_png() -> bytes:
    im = PILImage.new("RGBA", (64, 64), (0, 0, 0, 0))
    im.paste((10, 200, 30, 255), (32, 0, 64, 64))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


@BOTH
def test_transparent_result_is_stored_as_is_with_a_white_thumbnail(
    tmp_path: Path, store, held: str, tool: str
) -> None:
    data = transparent_png()
    models = {ModelTier.NB3: FakeModels(default=lambda: image_response(data))}
    server, _ = tool_app(tmp_path, store=store, models=models)
    result = call(server, image_args(tool, held, model_tier="nb3", background="transparent"), tool)
    assert not result.is_error, result.content
    image = result.structured_content["images"][0]
    assert image["mime_type"] == "image/png" and image["path"].endswith(".png")
    assert store.read_image(image["image_id"]) == (data, "image/png")
    with PILImage.open(io.BytesIO(store.read_thumbnail(image["image_id"]))) as thumb:
        assert thumb.mode == "RGB"
        assert min(thumb.getpixel((4, 32))) > 240  # transparent area: white, not black


def test_thumbnail_of_grey_and_palette_transparency_is_white() -> None:
    for image in (PILImage.new("LA", (32, 32), (0, 0)), PILImage.new("P", (32, 32), 0)):
        buf = io.BytesIO()
        image.save(buf, format="PNG", **({"transparency": 0} if image.mode == "P" else {}))
        with PILImage.open(io.BytesIO(make_thumbnail(buf.getvalue()))) as thumb:
            assert min(thumb.getpixel((16, 16))) > 240


# --- price -----------------------------------------------------------------------------------


@pytest.mark.parametrize(("size", "price"), [("1024x1024", 0.0336), ("1920x1080", 0.0504)])
@BOTH
def test_custom_size_is_estimated_by_area(
    tmp_path: Path, store, held: str, tool: str, size: str, price: float
) -> None:
    server, services = tool_app(tmp_path, store=store)
    price += 0.00168 if tool == "edit_image" else 0  # the edited image as input
    result = call(server, image_args(tool, held, model_tier="nb3", custom_size=size, n=2), tool)
    assert result.structured_content["cost"]["estimated_usd"] == pytest.approx(2 * price, abs=1e-4)
    # and the same without a spend guard
    services.budget = None
    result = call(server, image_args(tool, held, model_tier="nb3", custom_size=size, n=2), tool)
    assert result.structured_content["cost"]["estimated_usd"] == pytest.approx(2 * price, abs=1e-4)


def test_confirmation_names_the_size_and_the_search_charges(tmp_path: Path, store) -> None:
    server, services = tool_app(tmp_path, store=store)
    services.budget = BudgetPolicy(confirm_above_usd=0.01)
    args = {"prompt": "x", "model_tier": "nb3", "custom_size": "1920x1080",
            "enable_image_search": True}
    err = error_of(call(server, args))
    assert err["code"] == "confirmation_required"
    assert err["details"]["estimated_cost_usd"] == pytest.approx(0.0504 + 3 * 0.014)
    assert "1920x1080" in err["message"]
    assert "allowance for Google's search queries ($0.014 each)" in err["message"]
    assert calls_of(services) == []
    err = error_of(call(server, {"prompt": "x", "model_tier": "nb3"}))
    assert "search" not in err["message"]


def test_a_custom_size_billed_as_2k_counts_as_slow() -> None:
    reg = load_registry({})
    assert is_slow_call({"model_tier": "nb3", "custom_size": "1920x1080"}, reg)
    assert not is_slow_call({"model_tier": "nb3", "custom_size": "800x600"}, reg)
    assert not is_slow_call({"model_tier": "nb3", "custom_size": "nonsense"}, reg)


# --- reference images ----------------------------------------------------------------------------


def test_nb3_takes_14_references_and_13_next_to_an_edited_image(
    tmp_path: Path, store, held: str
) -> None:
    server, services = tool_app(tmp_path, store=store)
    sent = models_of(services, ModelTier.NB3).calls
    result = call(server, {"prompt": "x", "model_tier": "nb3", "reference_images": [held] * 14})
    assert not result.is_error, result.content
    assert sum(getattr(p, "inline_data", None) is not None for p in sent[0]["contents"]) == 14
    result = call(server, {"image": held, "instruction": "x", "model_tier": "nb3",
                           "reference_images": [held] * 13}, "edit_image")
    assert not result.is_error, result.content
    assert sum(getattr(p, "inline_data", None) is not None for p in sent[1]["contents"]) == 14
    assert call(server, {"image": held, "instruction": "x", "model_tier": "nb3",
                         "reference_images": [held] * 14}, "edit_image").is_error
    assert len(sent) == 2


@pytest.mark.parametrize("tier", ["nb2", "pro", "flash"])
def test_the_other_tiers_keep_three(tmp_path: Path, store, held: str, tier: str) -> None:
    server, services = tool_app(tmp_path, store=store)
    assert not call(server, {"prompt": "x", "model_tier": tier,
                             "reference_images": [held] * 3}).is_error
    err = error_of(call(server, {"prompt": "x", "model_tier": tier,
                                 "reference_images": [held] * 4}))
    assert (err["code"], err["details"]["limit"]) == ("unsupported_combination", 3)
    assert "at most 3" in err["message"] and "nb3" in err["message"]
    err = error_of(call(server, {"image": held, "instruction": "x", "model_tier": tier,
                                 "reference_images": [held] * 3}, "edit_image"))
    assert (err["code"], err["details"]["limit"]) == ("unsupported_combination", 2)
    assert len(calls_of(services)) == 1


def test_the_reference_limit_comes_from_the_registry(tmp_path: Path) -> None:
    from fastmcp import FastMCP

    from nanobanana_mcp_server.tools.generate_image import register_generate_image_tool

    server = FastMCP("t")
    register_generate_image_tool(server, ["a", "b"], reference_limits={"a": 5, "b": 5})

    async def schema() -> Any:
        async with Client(server, mode=MODERN) as client:
            return (await client.list_tools())[0]

    tool = asyncio.run(schema())
    assert tool.input_schema["properties"]["reference_images"]["maxItems"] == 5
    assert "up to 5." in tool.description


# --- image search ---------------------------------------------------------------------------------


def searched_response(**metadata: Any) -> Any:
    response = image_response(png_bytes())
    response.candidates[0].grounding_metadata = gx.GroundingMetadata(**metadata)
    return response


def full_search() -> Any:
    image = gx.GroundingChunk(image=gx.GroundingChunkImage(
        source_uri="https://birds.example/quetzal", image_uri="https://cdn.example/q.jpg",
        title="Resplendent\nquetzal", domain="birds.example"))
    web = gx.GroundingChunk(web=gx.GroundingChunkWeb(uri="https://wiki.example/q", title="Wiki"))
    bad = gx.GroundingChunk(web=gx.GroundingChunkWeb(uri="javascript:alert(1)", title="no"))
    return searched_response(
        image_search_queries=["quetzal"], web_search_queries=["quetzal", "quetzal habitat"],
        grounding_chunks=[image, image, web, bad],
        search_entry_point=gx.SearchEntryPoint(rendered_content=SEARCH_HTML))


@pytest.mark.parametrize("tier", ["nb2", "nb3"])
def test_image_search_is_attached_only_when_asked(tmp_path: Path, store, tier: str) -> None:
    server, services = tool_app(tmp_path, store=store)
    for args in ({"enable_grounding": True}, {"enable_image_search": True},
                 {"enable_image_search": True, "enable_grounding": True}):
        assert not call(server, {"prompt": "x", "model_tier": tier, **args}).is_error
    web, image, both = (c["config"].tools[0].google_search
                        for c in models_of(services, ModelTier(tier)).calls)
    assert web.search_types is None  # enable_grounding is what it was
    assert image.search_types.image_search is not None and image.search_types.web_search is None
    assert both.search_types.image_search is not None and both.search_types.web_search is not None


@pytest.mark.parametrize("tier", ["pro", "flash"])
def test_image_search_is_rejected_on_other_tiers(tmp_path: Path, tier: str) -> None:
    server, services = tool_app(tmp_path)
    err = error_of(call(server, {"prompt": "x", "model_tier": tier, "enable_image_search": True}))
    assert err["code"] == "unsupported_combination"
    assert err["details"] == {"tier": tier, "parameter": "enable_image_search", "value": True,
                              "supported_tiers": ["nb2", "nb3"]}
    assert calls_of(services) == []


@pytest.mark.parametrize(("title", "domain", "shown"), [
    ("<b>Resplendent</b> quetzal", None, "Resplendent quetzal"),
    ('Quetzal <a href="https://x.example">photos</a><br/> | <B>Birds</B>', None,
     "Quetzal photos | Birds"),
    ("wings < 1 m > tail <3", None, "wings < 1 m > tail <3"),  # no tags
    ("<b></b>", "birds.example", "birds.example"),
    (None, None, "https://birds.example/q"),
])
def test_source_titles_have_no_html_tags(title: str | None, domain: str | None,
                                         shown: str) -> None:
    chunk = gx.GroundingChunk(image=gx.GroundingChunkImage(
        source_uri="https://birds.example/q", title=title, domain=domain))
    search = GeminiClient.extract_search(searched_response(grounding_chunks=[chunk]))
    assert search is not None and search.sources == ((shown, "https://birds.example/q"),)


def test_search_attribution_is_returned_per_response_and_not_stored(
    tmp_path: Path, store
) -> None:
    models = {ModelTier.NB3: FakeModels([full_search(), image_response(png_bytes())])}
    server, _ = tool_app(tmp_path, store=store, models=models)
    result = call(server, {"prompt": "a quetzal", "model_tier": "nb3", "n": 2,
                           "enable_image_search": True})
    structured = result.structured_content
    jsonschema.validate(structured, output_schema(local=True))
    ids = [i["image_id"] for i in structured["images"]]
    (entry,) = structured["search"]
    assert len(entry["image_ids"]) == 1 and entry["image_ids"][0] in ids
    assert entry["queries"] == ["quetzal", "quetzal habitat"]
    assert entry["sources"] == [
        {"title": "Resplendent quetzal", "url": "https://birds.example/quetzal"},
        {"title": "Wiki", "url": "https://wiki.example/q"}]
    assert entry["suggestions_html"] == SEARCH_HTML  # unmodified
    assert structured["cost"]["note"] == "Includes 3 search queries at $0.014 each."
    assert structured["request"]["image_search"] is True
    text = result.content[0].text
    assert "https://birds.example/quetzal" in text and "javascript" not in text
    # Google does not allow keeping grounded results: only the flag is stored
    for image_id in ids:
        record = json.dumps(store.get(image_id).params)
        assert "image_search" in record
        assert "birds.example" not in record and "chip" not in record


def test_image_search_that_found_nothing_gives_an_empty_list(tmp_path: Path, store) -> None:
    models = {ModelTier.NB3: FakeModels([image_response(png_bytes()), searched_response()])}
    server, _ = tool_app(tmp_path, store=store, models=models)
    for _i in range(2):
        result = call(server, {"prompt": "x", "model_tier": "nb3", "enable_image_search": True})
        assert result.structured_content["search"] == []
        assert "Google Image Search was used" not in result.content[0].text


def test_clients_without_structured_content_get_the_suggestions_as_text(
    tmp_path: Path, store, monkeypatch: pytest.MonkeyPatch
) -> None:
    import mcp.client.session

    monkeypatch.setattr(mcp.client.session, "LATEST_HANDSHAKE_VERSION", "2025-03-26")
    models = {ModelTier.NB3: FakeModels(default=full_search)}
    server, _ = tool_app(tmp_path, store=store, models=models)
    result = call(server, {"prompt": "x", "model_tier": "nb3", "enable_image_search": True},
                  mode="legacy")
    assert SEARCH_HTML in [c.text for c in result.content if c.type == "text"]


def test_extract_search_survives_odd_responses() -> None:
    from nanobanana_mcp_server.services.gemini_client import GeminiClient

    assert GeminiClient.extract_search(SimpleNamespace(candidates=None)) is None
    assert GeminiClient.extract_search(SimpleNamespace(candidates=[SimpleNamespace()])) is None
    assert GeminiClient.extract_search(searched_response(
        grounding_chunks=[gx.GroundingChunk()])) is None


# --- an external registry from before these fields ---------------------------------------------


def test_an_old_models_file_still_loads(tmp_path: Path) -> None:
    path = tmp_path / "models.toml"
    path.write_text("""
[tiers.nb2]
candidates = ["my-nb2"]
supports = { thinking = true, grounding = true, extreme_aspect = true }
[tiers.mine]
family = "nb3"
candidates = ["my-nb3"]
price_usd = { "1k" = 0.05 }
""", encoding="utf-8")
    reg = load_registry({"NANOBANANA_MODELS_FILE": str(path)})
    assert reg.tiers["nb2"].candidates == ("my-nb2",)
    assert reg.tiers["mine"].max_reference_images == 3
    assert not reg.tiers["mine"].supports["background"]
    assert reg.tiers["nb3"].max_reference_images == 14  # untouched tiers keep theirs
    path.write_text("[tiers.mine2]\nfamily = 'nb3'\ncandidates = ['x']\n"
                    "max_reference_images = 6\n", encoding="utf-8")
    assert load_registry({"NANOBANANA_MODELS_FILE": str(path)}).reference_limits()["mine2"] == 6
