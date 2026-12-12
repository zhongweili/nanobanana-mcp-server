"""``layer_image`` (Nano Banana 3): parsing, SVG storage, layers and cost (T-P11-022).

Rules from Google's SVG layering and layer decomposition pages (read 2026-12-12); the shape
of the answers and the token counts are those of the live probe T-P11-020. Everything here
runs on fake Gemini models or on the real SDK over a mock HTTP transport.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from fastmcp import Client
from google.genai import types as gx
import jsonschema
from PIL import Image as PILImage
import pytest

from nanobanana_mcp_server.budget import BudgetPolicy, SpendLimit, layer_price
from nanobanana_mcp_server.config.settings import ModelTier, NanoBanana3Config
from nanobanana_mcp_server.core.exceptions import NoImageReturnedError, ValidationError
from nanobanana_mcp_server.engine import InputImage
from nanobanana_mcp_server.layers import DECOMPOSE, SVG_FROM_IMAGE, SVG_FROM_PROMPT, alpha_box
from nanobanana_mcp_server.models import load_registry
from nanobanana_mcp_server.store import ImageStore, is_svg
from nanobanana_mcp_server.tools.layer_image import layer_output_schema
from tests._fakes import (
    FakeModels,
    api_error_for_tests,
    fake_gemini_client,
    fake_services,
    models_of,
    png_bytes,
    tool_app,
)
from tests.test_genai_sdk import Wire, camel, error_response, on_wire  # noqa: F401  (fixture)

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

SVG = (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 90 120"><style>@import '
       b'url("https://fonts.googleapis.com/css2?family=Lora");</style>'
       b'<g id="layer-title"><text>Tea</text></g></svg>')
PREVIEW = png_bytes((90, 120))
SVG_MIME = "image/svg+xml"


def encoded(image: PILImage.Image, fmt: str = "PNG") -> bytes:
    buf = io.BytesIO()
    image.save(buf, format=fmt)
    return buf.getvalue()


def cutout(box: tuple[int, int, int, int] | None, size: tuple[int, int] = (64, 48)) -> bytes:
    """A transparent PNG with one opaque rectangle (left, top, right, bottom)."""
    image = PILImage.new("RGBA", size, (90, 90, 90, 0))
    if box:
        image.paste((200, 30, 30, 255), box)
    return encoded(image)


BACKPLATE = encoded(PILImage.new("RGB", (64, 48), (10, 80, 10)), "JPEG")  # as in the probe
LAYERS = [(BACKPLATE, "image/jpeg"), (cutout((8, 4, 24, 40)), "image/png"),
          (cutout((30, 10, 64, 48)), "image/png")]


def part(data: bytes, mime: str, **kwargs: Any) -> gx.Part:
    return gx.Part(inline_data=gx.Blob(data=data, mime_type=mime), **kwargs)


def tool_parts() -> list[gx.Part]:
    """What an SVG answer starts with (probe): a tool call and its response."""
    return [gx.Part(tool_call=gx.ToolCall(id="1")), gx.Part(tool_response=gx.ToolResponse(id="1"))]


def answer(*parts: gx.Part, usage: Any = None, finish: str = "STOP") -> gx.GenerateContentResponse:
    return gx.GenerateContentResponse(
        candidates=[gx.Candidate(finish_reason=finish, content=gx.Content(parts=list(parts)))],
        usage_metadata=usage)


def svg_answer(usage: Any = None) -> gx.GenerateContentResponse:
    return answer(*tool_parts(), part(SVG, SVG_MIME), part(PREVIEW, "image/png"), usage=usage)


def png_answer(usage: Any = None) -> gx.GenerateContentResponse:
    return answer(*[part(data, mime) for data, mime in LAYERS], usage=usage)


def usage(prompt: int, candidates: int, image: int | None, thoughts: int = 0) -> Any:
    details = (None if image is None
               else [gx.ModalityTokenCount(modality="IMAGE", token_count=image)])
    return gx.GenerateContentResponseUsageMetadata(
        prompt_token_count=prompt, candidates_token_count=candidates,
        candidates_tokens_details=details, thoughts_token_count=thoughts or None)


@pytest.fixture
def store(tmp_path: Path):
    s = ImageStore(tmp_path / "store")
    yield s
    s.close()


@pytest.fixture
def held(store: ImageStore) -> str:
    return store.store_bytes(png_bytes((64, 48)), kind="generated").image_id


def app(tmp_path: Path, store: ImageStore | None, *outcomes: Any, **config: Any) -> Any:
    models = {ModelTier.NB3: FakeModels(list(outcomes))}
    return tool_app(tmp_path, store=store, models=models, **config)


def call(server: Any, tool: str = "layer_image", **args: Any) -> Any:
    async def go() -> Any:
        async with Client(server, mode="2026-07-28") as client:
            return await client.call_tool(tool, args, raise_on_error=False)

    return asyncio.run(go())


def error_of(result: Any) -> dict[str, Any]:
    assert result.is_error, result
    return json.loads(result.content[0].text)["error"]


# --- telling the parts of an answer apart ------------------------------------------------------


@pytest.mark.parametrize(("parts", "svg", "expected"), [
    # an SVG answer as probed: the tool parts are skipped, the SVG goes last
    ([*tool_parts(), part(SVG, SVG_MIME), part(PREVIEW, "image/png")], True, [PREVIEW, SVG]),
    ([part(PREVIEW, "image/png"), part(SVG, "Image/SVG+XML; charset=utf-8")], True,
     [PREVIEW, SVG]),
    ([part(SVG, SVG_MIME)], True, [SVG]),
    ([part(PREVIEW, "image/png")], True, [PREVIEW]),
    ([part(data, mime) for data, mime in LAYERS], False, [data for data, _ in LAYERS]),
    ([part(b"draft", "image/png", thought=True), part(PREVIEW, "image/png")], False, [PREVIEW]),
    ([part(SVG, SVG_MIME, thought=True), part(PREVIEW, "image/png")], True, [PREVIEW]),
    ([part(SVG, SVG_MIME), part(PREVIEW, "image/png")], False, [PREVIEW]),  # not asked for
    ([part(b"not an svg", SVG_MIME), part(PREVIEW, "image/png")], True, [PREVIEW]),
    ([part(b"ID3", "audio/mpeg"), part(b"{}", "application/json"), part(PREVIEW, "image/webp")],
     False, [PREVIEW]),
], ids=["probe", "mime-parameters", "svg-only", "preview-only", "layers", "thought-image",
        "thought-svg", "svg-not-asked-for", "broken-svg", "other-types"])
def test_parts_are_told_apart_by_mime_type(parts: list[Any], svg: bool, expected: list) -> None:
    client = fake_gemini_client(NanoBanana3Config())
    assert client.extract_images(answer(*parts), svg=svg) == expected


@pytest.mark.parametrize(("parts", "svg"), [
    ([], True),
    (tool_parts(), True),
    ([part(PREVIEW, "image/png", thought=True)], False),
    ([part(SVG, SVG_MIME)], False),
    ([part(b"junk", SVG_MIME)], True),
    ([part(b"ID3", "audio/mpeg")], False),
    ([gx.Part(text="I cannot do that")], True),
], ids=["empty", "tools-only", "thought-only", "svg-not-asked-for", "broken-svg", "audio", "text"])
def test_an_answer_without_a_usable_image_is_an_error(parts: list[Any], svg: bool) -> None:
    with pytest.raises(NoImageReturnedError):
        fake_gemini_client(NanoBanana3Config()).extract_images(answer(*parts), svg=svg)


@pytest.mark.parametrize(("data", "expected"), [
    (SVG, True),
    (b'\xef\xbb\xbf<?xml version="1.0"?>\n<!-- x -->\n<!DOCTYPE svg PUBLIC "a" "b">\n<svg>', True),
    (b"<svg:svg xmlns:svg='x'/>", True),
    (b"<svgfoo>", False), (b"<html><svg></svg></html>", False), (b"", False),
    (PREVIEW, False), (BACKPLATE, False),
], ids=["plain", "prolog", "prefixed", "other-element", "html", "empty", "png", "jpeg"])
def test_is_svg(data: bytes, expected: bool) -> None:
    assert is_svg(data) is expected


@pytest.mark.parametrize(("data", "expected"), [
    (cutout((8, 4, 24, 40)), (8, 4, 16, 36)),
    (cutout((0, 0, 1, 1)), (0, 0, 1, 1)),
    (cutout((0, 0, 64, 48)), (0, 0, 64, 48)),
    (cutout(None), None),
    (BACKPLATE, (0, 0, 64, 48)),  # no transparency: the whole canvas
    (encoded(PILImage.new("LA", (5, 4), (9, 1))), (0, 0, 5, 4)),  # almost invisible counts
])
def test_alpha_box(data: bytes, expected: tuple[int, ...] | None) -> None:
    box = alpha_box(data)
    assert (None if box is None else tuple(box.values())) == expected


# --- requests ----------------------------------------------------------------------------------


@pytest.mark.parametrize(("args", "image_config", "text"), [
    ({"prompt": "A tea poster, 'TEA'"}, {"image_size": "1K"},
     f"{SVG_FROM_PROMPT}\n\nA tea poster, 'TEA'"),
    ({"prompt": "x", "resolution": "2k", "aspect_ratio": "3:4"},
     {"image_size": "2K", "aspect_ratio": "3:4"}, f"{SVG_FROM_PROMPT}\n\nx"),
    ({"image": True}, {"image_size": "1K"}, SVG_FROM_IMAGE),
    ({"image": True, "prompt": "  "}, {"image_size": "1K"}, SVG_FROM_IMAGE),
    ({"image": True, "prompt": "keep the logo", "aspect_ratio": "8:1"},
     {"image_size": "1K", "aspect_ratio": "8:1"}, f"{SVG_FROM_IMAGE}\n\nkeep the logo"),
])
def test_svg_request(tmp_path: Path, store, held: str, args: dict, image_config: dict,
                     text: str) -> None:
    server, services = app(tmp_path, store, svg_answer())
    args = {**args, **({"image": held} if "image" in args else {})}
    result = call(server, format="svg", **args)
    assert not result.is_error, result.content
    (sent,) = models_of(services, ModelTier.NB3).calls
    assert sent["contents"][-1] == text
    assert [p.inline_data.data for p in sent["contents"][:-1]] == (
        [png_bytes((64, 48))] if "image" in args else [])
    assert sent["config"] == gx.GenerateContentConfig(
        response_modalities=["TEXT", "IMAGE"],
        image_config=gx.ImageConfig(task="SVG_LAYERING", **image_config))


@pytest.mark.parametrize(("args", "size", "text"), [
    ({}, "1K", DECOMPOSE),
    ({"resolution": "2k", "prompt": "the cup and the book"}, "2K",
     f"{DECOMPOSE} Foreground subjects to separate: the cup and the book"),
])
def test_png_request(tmp_path: Path, store, held: str, args: dict, size: str, text: str) -> None:
    server, services = app(tmp_path, store, png_answer())
    assert not call(server, format="png", image=held, **args).is_error
    (sent,) = models_of(services, ModelTier.NB3).calls
    source, prompt = sent["contents"]
    assert source.inline_data.data == png_bytes((64, 48)) and source.image_metadata is None
    assert prompt == text
    assert sent["config"] == gx.GenerateContentConfig(  # no task and no background
        response_modalities=["TEXT", "IMAGE"], image_config=gx.ImageConfig(image_size=size),
        thinking_config=gx.ThinkingConfig(thinking_level="HIGH"))


@pytest.mark.parametrize(("args", "parameter"), [
    ({"format": "png"}, "image"),
    ({"format": "png", "prompt": "the cup"}, "image"),
    ({"format": "png", "image": True, "aspect_ratio": "1:1"}, "aspect_ratio"),
    ({"format": "svg"}, "prompt"),
    ({"format": "svg", "prompt": " \n"}, "prompt"),
])
def test_arguments_that_do_not_go_together(tmp_path: Path, store, held: str, args: dict,
                                           parameter: str) -> None:
    server, services = app(tmp_path, store)
    err = error_of(call(server, **{**args, **({"image": held} if "image" in args else {})}))
    assert (err["code"], err["details"]["parameter"]) == ("invalid_argument", parameter)
    assert not models_of(services, ModelTier.NB3).calls


@pytest.mark.parametrize("extra", [
    {"mask": "img_x"}, {"enable_image_search": True}, {"enable_grounding": True},
    {"background": "transparent"}, {"resolution": "4k"}, {"resolution": "8k"},
    {"model_tier": "pro"}, {"n": 2}, {"custom_size": "800x600"}, {"format": "pdf"},
], ids=lambda e: "-".join(map(str, next(iter(e.items())))))
def test_nothing_google_refuses_next_to_layers_is_accepted(
    tmp_path: Path, store, held: str, extra: dict
) -> None:
    server, services = app(tmp_path, store)
    assert call(server, **{"format": "svg", "image": held, **extra}).is_error
    assert not models_of(services, ModelTier.NB3).calls


def test_a_gif_is_no_source_for_an_svg(tmp_path: Path, store) -> None:
    gif = store.store_bytes(encoded(PILImage.new("P", (64, 48)), "GIF"), kind="imported").image_id
    server, services = app(tmp_path, store, png_answer())
    err = error_of(call(server, format="svg", image=gif))
    assert err["code"] == "invalid_argument" and "GIF" in err["message"]
    assert not models_of(services, ModelTier.NB3).calls
    assert not call(server, format="png", image=gif).is_error  # only the SVG task refuses it


def test_only_the_nb3_family_makes_layers(tmp_path: Path) -> None:
    engine = fake_services(tmp_path).engine
    for tier in ("nb2", "pro", "flash"):
        with pytest.raises(ValidationError, match="cannot make layers"):
            asyncio.run(engine.layer(tier=tier, fmt="svg", resolution="1k", prompt="x"))
    with pytest.raises(ValidationError, match="source image"):
        asyncio.run(engine.layer(tier="nb3", fmt="png", resolution="1k"))


# --- the real SDK --------------------------------------------------------------------------------


def wire_reply(*parts: tuple[bytes, str]) -> Any:
    import httpx2

    return httpx2.Response(200, json={"candidates": [{"finishReason": "STOP", "content": {"parts": [
        {"toolCall": {"id": "a", "toolType": "MEDIA_PROCESSING"}},
        {"toolResponse": {"id": "a", "toolType": "MEDIA_PROCESSING"}},
        *({"inlineData": {"mimeType": mime, "data": base64.b64encode(data).decode()}}
          for data, mime in parts)]}}]})


def test_the_sdk_sends_the_svg_task_and_reads_the_answer(on_wire) -> None:  # noqa: F811
    wire = Wire(wire_reply((SVG, SVG_MIME), (PREVIEW, "image/png")))
    result = asyncio.run(on_wire(wire, "nb3").layer(
        tier="nb3", fmt="svg", resolution="2k", prompt="x", aspect_ratio="3:4"))
    body = camel(json.loads(wire.requests[0].content))
    assert body["generationConfig"] == {
        "responseModalities": ["TEXT", "IMAGE"],
        "imageConfig": {"task": "SVG_LAYERING", "imageSize": "2K", "aspectRatio": "3:4"}}
    assert "tools" not in body and "systemInstruction" not in body
    assert [m["result_fields"]["role"] for m in result.metadata] == ["svg", "preview"]


def test_the_sdk_sends_the_png_layers_request(on_wire) -> None:  # noqa: F811
    wire = Wire(wire_reply(*LAYERS))
    result = asyncio.run(on_wire(wire, "nb3").layer(
        tier="nb3", fmt="png", resolution="1k", source=InputImage(data=png_bytes())))
    body = camel(json.loads(wire.requests[0].content))
    assert [list(p) for p in body["contents"][0]["parts"]] == [["inlineData"], ["text"]]
    assert body["generationConfig"] == {
        "responseModalities": ["TEXT", "IMAGE"], "imageConfig": {"imageSize": "1K"},
        "thinkingConfig": {"thinkingLevel": "HIGH"}}
    assert [m["result_fields"]["layer"] for m in result.metadata] == [0, 1, 2]


@pytest.mark.parametrize(("configured", "expected"), [(60, 300), (299, 300), (300, 300),
                                                      (600, 600)])
def test_a_layering_request_gets_at_least_300_seconds(on_wire, configured: int,  # noqa: F811
                                                      expected: int) -> None:
    wire = Wire(wire_reply((PREVIEW, "image/png")))
    engine = on_wire(wire, "nb3")
    engine.clients["nb3"].gemini_config.request_timeout = configured
    asyncio.run(engine.layer(tier="nb3", fmt="svg", resolution="1k", prompt="x"))
    assert wire.requests[0].extensions["timeout"]["read"] == expected
    assert wire.requests[0].headers["x-goog-api-key"] == "test-key"  # only the timeout changed


def test_a_retry_also_gets_the_full_time(on_wire, monkeypatch) -> None:  # noqa: F811
    wire = Wire(error_response(503), wire_reply((PREVIEW, "image/png")))
    engine = on_wire(wire, "nb3")
    client = engine.clients["nb3"]
    limits: list[float] = []
    real = asyncio.timeout
    monkeypatch.setattr("nanobanana_mcp_server.services.gemini_client.asyncio.timeout",
                        lambda seconds: limits.append(seconds) or real(seconds))
    sleep = client._sleep

    async def slow(delay: float) -> None:
        await sleep(delay + 200)

    client._sleep = slow
    asyncio.run(engine.layer(tier="nb3", fmt="svg", resolution="1k", prompt="x"))
    assert limits == [300, 300]


# --- an SVG result -------------------------------------------------------------------------------


def test_an_svg_result(tmp_path: Path, store) -> None:
    server, _ = app(tmp_path, store, svg_answer())
    result = call(server, format="svg", prompt="Tea poster", preview="full")
    assert not result.is_error, result.content
    structured = result.structured_content
    jsonschema.validate(structured, layer_output_schema(local=True))
    svg, preview = structured["images"]
    assert (svg["role"], svg["mime_type"], svg["kind"]) == ("svg", SVG_MIME, "generated")
    assert (preview["role"], preview["mime_type"]) == ("preview", "image/png")
    assert (svg["width"], svg["height"]) == (90, 120)  # the preview's
    assert svg["layer"] is None and svg["alpha_box"] is None
    assert svg["path"].endswith(".svg") and structured["warnings"] == []
    assert structured["request"]["format"] == "svg"
    # never inlined, not even with preview="full"; linked instead
    (image,) = [c for c in result.content if c.type == "image"]
    assert base64.b64decode(image.data) == PREVIEW
    links = {c.name: c.mime_type for c in result.content if c.type == "resource_link"}
    assert links == {svg["image_id"]: SVG_MIME, preview["image_id"]: "image/png"}
    assert "<svg" not in result.content[0].text
    assert "layered SVG" in result.content[0].text


def test_the_svg_is_read_from_its_resource(tmp_path: Path, store) -> None:
    server, _ = app(tmp_path, store, svg_answer())
    svg, preview = call(server, format="svg", prompt="x").structured_content["images"]

    async def read(uri: str) -> Any:
        async with Client(server, mode="2026-07-28") as client:
            return (await client.read_resource(uri))[0]

    original = asyncio.run(read(svg["uri"]))
    assert original.mime_type == SVG_MIME and base64.b64decode(original.blob) == SVG
    thumb = base64.b64decode(asyncio.run(read(f"{svg['uri']}/thumbnail")).blob)
    with PILImage.open(io.BytesIO(thumb)) as im:
        assert im.format == "JPEG" and im.size == (90, 120)
    assert store.get(svg["image_id"]).params["preview_id"] == preview["image_id"]


def test_list_and_delete_an_svg(tmp_path: Path, store) -> None:
    server, _ = app(tmp_path, store, svg_answer())
    svg, preview = call(server, format="svg", prompt="x").structured_content["images"]
    listed = call(server, "list_images")
    assert {i["image_id"]: i["mime_type"] for i in listed.structured_content["images"]} == {
        svg["image_id"]: SVG_MIME, preview["image_id"]: "image/png"}
    assert sum(line.endswith(" SVG") or " SVG " in line
               for line in listed.content[0].text.splitlines()) == 1

    # The two are separate images: without its preview the SVG keeps its thumbnail.
    call(server, "delete_images", image_ids=[preview["image_id"]], dry_run=False)
    assert store.read_thumbnail(svg["image_id"])
    report = call(server, "delete_images", image_ids=[svg["image_id"]],
                  dry_run=False).structured_content
    assert report["deleted"] == [svg["image_id"]] and report["files_kept"] == []
    assert not any(store.root.rglob("*.svg"))
    assert not list(store.blobs.thumbs_dir.iterdir())


def test_an_svg_in_the_storage_root_is_registered_in_place(tmp_path: Path) -> None:
    store = ImageStore(tmp_path / "out")  # the engine's output directory, as in production
    try:
        server, _ = app(tmp_path, store, svg_answer())
        svg = call(server, format="svg", prompt="x").structured_content["images"][0]
        (only,) = store.root.rglob("*.svg")
        assert str(only) == svg["path"] and only.read_bytes() == SVG
        assert store.check_consistency() == {"stale_rows": 0, "orphan_files": 0}
        call(server, "delete_images", image_ids=[svg["image_id"]], dry_run=False)
        assert not only.exists()
    finally:
        store.close()


@pytest.mark.parametrize(("parts", "roles", "warning"), [
    ([part(PREVIEW, "image/png")], ["preview"], "returned no SVG"),
    ([part(b"junk", SVG_MIME), part(PREVIEW, "image/png")], ["preview"], "returned no SVG"),
    ([part(SVG, SVG_MIME)], ["svg"], "without its PNG preview"),
    ([part(SVG, SVG_MIME), part(b"junk", "image/png")], ["svg"], "without its PNG preview"),
], ids=["no-svg", "broken-svg", "no-preview", "broken-preview"])
def test_a_missing_half_is_reported(tmp_path: Path, store, parts: list, roles: list,
                                    warning: str) -> None:
    server, services = app(tmp_path, store, answer(*parts))
    services.budget = local_policy()
    result = call(server, format="svg", prompt="x")
    structured = result.structured_content
    assert [i["role"] for i in structured["images"]] == roles
    assert warning in " ".join(structured["warnings"]) and warning in result.content[0].text
    assert "request(s) failed" not in result.content[0].text
    if roles == ["svg"]:
        image = structured["images"][0]
        assert image["width"] is None and image["height"] is None
        assert store.read_thumbnail(image["image_id"]) is None
        assert not [c for c in result.content if c.type == "image"]
    assert len(booked(store)) == 1  # charged


def test_neither_half_is_an_error_and_refunded(tmp_path: Path, store) -> None:
    server, services = app(tmp_path, store, answer(*tool_parts()))
    services.budget = local_policy()
    assert error_of(call(server, format="svg", prompt="x"))["code"] == "upstream_error"
    assert booked(store) == []


def test_it_works_without_a_store(tmp_path: Path) -> None:
    server, _ = app(tmp_path, None, svg_answer())
    svg, preview = call(server, format="svg", prompt="x").structured_content["images"]
    assert svg["image_id"] is None and svg["mime_type"] == SVG_MIME and svg["role"] == "svg"
    assert preview["width"] == 90


# --- an SVG as a source ----------------------------------------------------------------------------


@pytest.mark.parametrize(("tool", "args"), [
    ("edit_image", {"image": "SVG", "instruction": "x"}),
    ("upscale_image", {"image": "SVG"}),
    ("layer_image", {"image": "SVG", "format": "png"}),
    ("generate_image", {"prompt": "x", "reference_images": ["SVG"]}),
    ("edit_image", {"image": "OK", "mask": "SVG", "instruction": "x", "model_tier": "nb3"}),
])
def test_no_tool_takes_an_svg_handle(tmp_path: Path, store, held: str, tool: str,
                                     args: dict) -> None:
    server, services = app(tmp_path, store, svg_answer())
    svg, preview = call(server, format="svg", prompt="x").structured_content["images"]
    swap = {"SVG": svg["image_id"], "OK": held}
    args = {k: [swap.get(v[0], v[0])] if isinstance(v, list) else swap.get(v, v)
            for k, v in args.items()}
    err = error_of(call(server, tool, **args))
    assert err["code"] == "invalid_argument" and "is an SVG" in err["message"]
    assert err["details"]["preview_id"] == preview["image_id"]
    assert len(models_of(services, ModelTier.NB3).calls) == 1

    store.delete_images([preview["image_id"]], dry_run=False)
    err = error_of(call(server, tool, **args))
    assert "Export it as a PNG" in err["message"] and "preview_id" not in err["details"]


@pytest.mark.parametrize("name", ["a.svg", "A.SVG", "a.png"])
def test_no_tool_takes_an_svg_file(tmp_path: Path, store, name: str) -> None:
    server, _ = app(tmp_path, store)
    source = tmp_path / name
    source.write_bytes(SVG)
    err = error_of(call(server, "edit_image", image=str(source), instruction="x"))
    assert err["code"] == "invalid_argument" and "is an SVG" in err["message"]


def test_an_svg_outside_the_allowed_directories_is_still_refused_first(
    tmp_path: Path, store
) -> None:
    (tmp_path / "in").mkdir()
    server, services = app(tmp_path, store)
    services.server_config.allowed_dirs = (str(tmp_path / "in"),)
    (tmp_path / "a.svg").write_bytes(SVG)
    err = error_of(call(server, "edit_image", image=str(tmp_path / "a.svg"), instruction="x"))
    assert err["code"] == "source_not_allowed"


# --- PNG layers ------------------------------------------------------------------------------------


def test_png_layers(tmp_path: Path, store, held: str) -> None:
    server, _ = app(tmp_path, store, png_answer())
    result = call(server, format="png", image=held)
    structured = result.structured_content
    jsonschema.validate(structured, layer_output_schema(local=True))
    images = structured["images"]
    assert [(i["role"], i["layer"], i["mime_type"]) for i in images] == [
        ("layer", 0, "image/jpeg"), ("layer", 1, "image/png"), ("layer", 2, "image/png")]
    assert [i["alpha_box"] for i in images] == [
        {"x": 0, "y": 0, "width": 64, "height": 48}, {"x": 8, "y": 4, "width": 16, "height": 36},
        {"x": 30, "y": 10, "width": 34, "height": 38}]
    assert all(i["kind"] == "edited" and i["parent_ids"] == [held] for i in images)
    assert store.read_image(images[1]["image_id"])[0] == LAYERS[1][0]  # alpha kept as returned
    assert [store.get(i["image_id"]).params["layer"] for i in images] == [0, 1, 2]
    assert structured["warnings"] == []
    assert len([c for c in result.content if c.type == "image"]) == 3
    assert "layer 0 (back)" in result.content[0].text
    assert "visible 16x36 at 8,4" in result.content[0].text


def test_an_unreadable_layer_leaves_a_gap(tmp_path: Path, store, held: str) -> None:
    broken = answer(part(*LAYERS[0]), part(b"junk", "image/png"), part(*LAYERS[2]))
    server, _ = app(tmp_path, store, broken)
    structured = call(server, format="png", image=held).structured_content
    assert [i["layer"] for i in structured["images"]] == [0, 2]
    assert "1 of the images Gemini returned could not be read" in structured["warnings"][0]


@pytest.mark.parametrize(("layers", "warning"), [
    ([LAYERS[0]], "was not separated"),
    ([LAYERS[0], (cutout(None), "image/png")], "Layer 1 is fully transparent"),
])
def test_layers_worth_a_warning(tmp_path: Path, store, held: str, layers: list,
                                warning: str) -> None:
    server, _ = app(tmp_path, store, answer(*[part(*layer) for layer in layers]))
    assert warning in " ".join(call(server, format="png", image=held).structured_content["warnings"])


# --- output_path --------------------------------------------------------------------------------------


@pytest.mark.parametrize(("fmt", "reply", "suffixes"), [
    ("svg", svg_answer, [".png", ".svg"]), ("png", png_answer, [".jpg", ".png", ".png"])])
def test_output_path_is_a_directory(tmp_path: Path, store, held: str, fmt: str, reply: Any,
                                    suffixes: list[str]) -> None:
    server, _ = app(tmp_path, store, reply())
    target = tmp_path / "poster"
    result = call(server, format=fmt, image=held, output_path=f"{target}/")
    images = result.structured_content["images"]
    assert sorted(p.suffix for p in target.iterdir()) == suffixes
    assert {i["output_file"] for i in images} == {str(p) for p in target.iterdir()}
    for image in images:  # the handle has a copy of its own
        assert image["path"] != image["output_file"]
    assert result.structured_content["warnings"] == []


@pytest.mark.parametrize(("name", "code"), [
    ("a.svg", "invalid_argument"), ("a.png", "invalid_argument"), ("missing", "invalid_argument"),
    ("../a/", "source_not_allowed"), ("/usr/local/share/a/", "source_not_allowed"),
    ("/etc/a.svg", "source_not_allowed"),
])
def test_output_path_rules_are_not_relaxed(tmp_path: Path, store, name: str, code: str) -> None:
    server, services = app(tmp_path, store)
    target = name if name.startswith("/") else f"{tmp_path}/{name}"
    assert error_of(call(server, format="svg", prompt="x", output_path=target))["code"] == code
    # and the other tools still write no .svg
    if name == "a.svg":
        assert error_of(call(server, "generate_image", prompt="x",
                             output_path=target))["code"] == "invalid_argument"
    assert not models_of(services, ModelTier.NB3).calls


# --- remote profile ------------------------------------------------------------------------------------


def test_remote_profile(tmp_path: Path, store, held: str) -> None:
    server, _ = app(tmp_path, store, svg_answer(), png_answer(), profile="remote")

    async def schema() -> dict[str, Any]:
        async with Client(server, mode="2026-07-28") as client:
            return {t.name: t for t in await client.list_tools()}["layer_image"].input_schema

    assert list(asyncio.run(schema())["properties"]) == [
        "format", "image", "prompt", "resolution", "aspect_ratio", "preview", "approved_cost_usd"]
    for args in ({"format": "svg", "prompt": "x"}, {"format": "png", "image": held}):
        result = call(server, **args)
        jsonschema.validate(result.structured_content, layer_output_schema(local=False))
        assert str(tmp_path) not in json.dumps(result.structured_content) + result.content[0].text
    err = error_of(call(server, format="png", image=str(tmp_path / "a.png")))
    assert err["code"] == "source_not_allowed"


# --- cost ---------------------------------------------------------------------------------------------


def local_policy(**kwargs: Any) -> BudgetPolicy:
    return BudgetPolicy(limits=(SpendLimit("owner", "day", 10.0),), **kwargs)


def booked(store: ImageStore) -> list[float]:
    rows = store.state._conn.execute("SELECT est_usd FROM spend_ledger").fetchall()
    return [row[0] for row in rows]


@pytest.mark.parametrize(("resolution", "images", "prompt", "expected"), [
    ("1k", 0, "", 8 * 0.0336 + 0.12),
    ("2k", 0, "", 8 * 0.0504 + 0.12),
    ("1k", 1, "", 8 * 0.0336 + 0.12 + 0.00168),
    ("1k", 0, "x" * 1000, 8 * 0.0336 + 0.12 + 0.0015),
    ("2k", 1, "x" * 8192, 8 * 0.0504 + 0.12 + 0.00168 + 0.012288),
])
def test_the_estimate_assumes_eight_layers(resolution: str, images: int, prompt: str,
                                           expected: float) -> None:
    spec = load_registry({}).tiers["nb3"]
    assert layer_price(spec, resolution, input_images=images, prompt=prompt) == pytest.approx(
        expected, abs=1e-6)


def test_the_estimate_without_prices(tmp_path: Path) -> None:
    tiers = load_registry({}).tiers
    assert layer_price(tiers["flash"], "2k", input_images=0, prompt="") is None  # no 2K price
    assert layer_price(tiers["nb2"], "1k", input_images=1, prompt="x") == pytest.approx(8 * 0.067)


@pytest.mark.parametrize(("usage_metadata", "ledger"), [
    # the probe's SVG (3 embedded images, 1,392 text and 4,457 thinking tokens)
    (usage(100, 3360 + 1392, 3360, 4457), 0.1448175),
    (usage(1170, 4480, 4480, 4009), 0.1662225),  # the probe's four PNG layers
    (usage(100, 6878, None, 0), 0.20649),  # no breakdown: everything at the image price
    (usage(100, 12 * 1680, 12 * 1680, 20_000), 0.75495),  # more than the estimate
    (usage(100, 1120, 1120), 0.03375),
    (None, None),  # no counts: the estimate stands
    (usage(0, 0, 0), None),
], ids=["svg", "png", "no-breakdown", "above-estimate", "one-layer", "no-usage", "zero"])
def test_the_ledger_books_what_the_tokens_cost(
    tmp_path: Path, store, held: str, usage_metadata: Any, ledger: float | None
) -> None:
    server, services = app(tmp_path, store, png_answer(usage_metadata))
    services.budget = local_policy()
    result = call(server, format="png", image=held)
    assert not result.is_error, result.content
    if ledger is None:
        ledger = layer_price(load_registry({}).tiers["nb3"], "1k", input_images=1,
                             prompt=DECOMPOSE)
    assert booked(store) == [pytest.approx(ledger, abs=2e-6)]
    cost = result.structured_content["cost"]
    assert cost["estimated_usd"] == pytest.approx(ledger, abs=1e-4)
    assert cost["budget_remaining_usd"] == pytest.approx(10 - ledger, abs=2e-6)


def test_confirmation_quotes_the_estimate(tmp_path: Path, store, held: str) -> None:
    server, services = app(tmp_path, store, png_answer(), png_answer())
    services.budget = local_policy()  # asks above $0.50
    assert not call(server, format="png", image=held).is_error  # about $0.39
    err = error_of(call(server, format="png", image=held, resolution="2k"))
    assert err["code"] == "confirmation_required"
    estimate = err["details"]["estimated_cost_usd"]
    assert 0.52 < estimate < 0.53
    assert "assumes 8" in err["message"] and "layered picture at 2K" in err["message"]
    assert len(models_of(services, ModelTier.NB3).calls) == 1
    assert not call(server, format="png", image=held, resolution="2k",
                    approved_cost_usd=estimate).is_error


def test_the_hard_limit_counts_the_estimate_and_then_the_real_cost(
    tmp_path: Path, store, held: str
) -> None:
    dear = usage(100, 20 * 1120, 20 * 1120)  # 20 layers: $0.67, above the estimate
    server, services = app(tmp_path, store, png_answer(dear))
    services.budget = BudgetPolicy(confirm_above_usd=None,
                                   limits=(SpendLimit("owner", "day", 0.3),))
    assert error_of(call(server, format="png", image=held,
                         approved_cost_usd=5))["code"] == "budget_exceeded"
    services.budget = BudgetPolicy(confirm_above_usd=None,
                                   limits=(SpendLimit("owner", "day", 0.5),))
    assert not call(server, format="png", image=held, approved_cost_usd=5).is_error
    assert booked(store) == [pytest.approx(0.67215)]  # more than the limit: booked all the same
    assert error_of(call(server, "generate_image", prompt="x"))["code"] == "budget_exceeded"
    assert len(models_of(services, ModelTier.NB3).calls) == 1


def test_a_failed_call_is_refunded_and_calls_are_rate_limited(tmp_path: Path, store) -> None:
    server, services = app(tmp_path, store, api_error_for_tests(400))
    services.budget = local_policy(rate_per_minute=1)
    assert error_of(call(server, format="svg", prompt="x"))["code"] == "upstream_error"
    assert booked(store) == []
    assert error_of(call(server, format="svg", prompt="x"))["code"] == "rate_limited"


def test_parallel_calls_cannot_pass_the_limit_together(tmp_path: Path, store) -> None:
    server, services = app(tmp_path, store, svg_answer(), svg_answer())
    services.budget = BudgetPolicy(limits=(SpendLimit("owner", "day", 0.7),))

    async def both() -> list[Any]:
        async with Client(server, mode="2026-07-28") as client:
            return await asyncio.gather(*(
                client.call_tool("layer_image", {"format": "svg", "prompt": "x",
                                                 "approved_cost_usd": 1}, raise_on_error=False)
                for _ in range(2)))

    results = asyncio.run(both())
    assert sorted(r.is_error for r in results) == [False, True]
    assert len(models_of(services, ModelTier.NB3).calls) == 1


def test_odd_responses_do_not_crash_the_parser() -> None:
    client = fake_gemini_client(NanoBanana3Config())
    bare = SimpleNamespace(inline_data=SimpleNamespace(data=PREVIEW, mime_type=None), text=None)
    response = SimpleNamespace(prompt_feedback=None, candidates=[SimpleNamespace(
        finish_reason="STOP", content=SimpleNamespace(parts=[bare]))])
    assert client.extract_images(response) == [PREVIEW]  # no MIME type: taken as an image
