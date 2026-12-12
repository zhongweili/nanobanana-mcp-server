"""``edit_image`` with ``mask`` (Nano Banana 3): local checks and the request (T-P11-021).

Rules from Google's mask editing page (read 2026-12-12); the request shape is the one
the live probe T-P11-020 found to work. Everything here runs on fake Gemini models or on
the real SDK over a mock HTTP transport.
"""

from __future__ import annotations

import asyncio
import io
import json
from typing import TYPE_CHECKING, Any

from fastmcp import Client
from google.genai import types as gx
import jsonschema
from PIL import Image as PILImage
from PIL import ImageDraw
import pytest

from nanobanana_mcp_server.config.settings import ModelTier
from nanobanana_mcp_server.core.exceptions import ToolCallError, ValidationError
from nanobanana_mcp_server.engine import InputImage
from nanobanana_mcp_server.nb3_inputs import check_mask_edit
from nanobanana_mcp_server.store import ImageStore
from nanobanana_mcp_server.tools.image_common import output_schema
from tests._fakes import fake_services, models_of, png_bytes, tool_app
from tests.test_genai_sdk import Wire, camel, on_wire  # noqa: F401  (fixture)

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

SIDE = (512, 512)


def encoded(im: PILImage.Image, fmt: str = "PNG", **options: Any) -> bytes:
    buf = io.BytesIO()
    im.save(buf, format=fmt, **options)
    return buf.getvalue()


def mask_image(size: tuple[int, int] = SIDE, mode: str = "L") -> PILImage.Image:
    """Black with one white rectangle."""
    im = PILImage.new("L", size, 0)
    ImageDraw.Draw(im).rectangle((10, 10, 60, 40), fill=255)
    return im.convert(mode)


def with_pixel(im: PILImage.Image, value: Any) -> PILImage.Image:
    im.putpixel((0, 0), value)
    return im


BASE = png_bytes(SIDE)
MASK = encoded(mask_image())


def turned(size: tuple[int, int], fmt: str = "JPEG") -> bytes:
    """An image whose EXIF orientation swaps width and height."""
    exif = PILImage.Exif()
    exif[0x0112] = 6
    return encoded(PILImage.new("RGB", size, (9, 9, 9)), fmt, exif=exif)


# --- the checks -----------------------------------------------------------------------------


@pytest.mark.parametrize(("base", "mask", "size"), [
    (BASE, MASK, "512x512"),  # the smallest area
    (BASE, encoded(with_pixel(PILImage.new("L", SIDE, 0), 255)), "512x512"),  # one white pixel
    (BASE, encoded(PILImage.new("L", SIDE, 255)), "512x512"),  # all white
    (BASE, encoded(mask_image(mode="1")), "512x512"),
    (BASE, encoded(mask_image(mode="P")), "512x512"),
    (BASE, encoded(mask_image(mode="RGB")), "512x512"),
    (BASE, encoded(mask_image(mode="RGBA")), "512x512"),  # an alpha channel, but opaque
    (encoded(PILImage.new("RGBA", SIDE, (1, 2, 3, 255))), MASK, "512x512"),  # opaque RGBA
    (png_bytes((2048, 2048)), encoded(mask_image((2048, 2048))), "2048x2048"),  # the largest
    (png_bytes((2048, 256)), encoded(mask_image((2048, 256))), "2048x256"),  # 8:1
    (turned((600, 800)), encoded(mask_image((800, 600))), "800x600"),  # EXIF applied
])
def test_accepts(base: bytes, mask: bytes, size: str) -> None:
    checked = check_mask_edit(base, mask)
    assert str(checked.size) == size
    with PILImage.open(io.BytesIO(checked.mask_png)) as sent:
        assert (sent.format, sent.mode, f"{sent.width}x{sent.height}") == ("PNG", "L", size)
        assert {value for _, value in sent.getcolors()} <= {0, 255}
        assert sent.getpixel((sent.width - 1, sent.height - 1)) in (0, 255)


def test_the_sent_mask_keeps_the_white_area_in_place() -> None:
    for mode in ("L", "1", "P", "RGB", "RGBA"):
        sent = check_mask_edit(BASE, encoded(mask_image(mode=mode))).mask_png
        with PILImage.open(io.BytesIO(sent)) as im:
            assert im.getbbox() == (10, 10, 61, 41), mode


ALPHA_ONLY = PILImage.new("RGBA", SIDE, (0, 0, 0, 0))
ALPHA_ONLY.paste((255, 255, 255, 255), (10, 10, 60, 40))


@pytest.mark.parametrize(("base", "mask", "parameter", "why"), [
    (BASE, encoded(mask_image(), "JPEG"), "mask", "must be a PNG"),
    (BASE, encoded(mask_image().convert("RGB"), "WEBP", lossless=True), "mask", "must be a PNG"),
    (BASE, encoded(mask_image((512, 511))), "mask", "same width and height"),
    (png_bytes((600, 800)), encoded(mask_image((800, 600))), "mask", "same width and height"),
    (turned((600, 800)), encoded(mask_image((600, 800))), "mask", "same width and height"),
    (BASE, encoded(PILImage.new("L", SIDE, 0)), "mask", "all black"),
    (BASE, encoded(with_pixel(mask_image(), 254)), "mask", "pure black"),
    (BASE, encoded(with_pixel(mask_image(), 1)), "mask", "pure black"),
    (BASE, encoded(with_pixel(mask_image(mode="RGB"), (255, 0, 0))), "mask", "pure black"),
    (BASE, encoded(with_pixel(mask_image(mode="RGB"), (255, 255, 0))), "mask", "pure black"),
    (BASE, encoded(ALPHA_ONLY), "mask", "transparent"),
    (BASE, encoded(PILImage.new("I;16", SIDE, 65535)), "mask", "8-bit"),
    (BASE, b"not an image", "mask", "readable"),
    (BASE, MASK[:200], "mask", "readable"),
    (b"not an image", MASK, "image", "readable"),
    (encoded(with_pixel(PILImage.new("RGBA", SIDE, (1, 2, 3, 255)), (1, 2, 3, 254))), MASK,
     "image", "opaque"),
    (encoded(PILImage.new("P", SIDE, 0), transparency=0), MASK, "image", "opaque"),
    (png_bytes((512, 511)), encoded(mask_image((512, 511))), "image", "between 262144"),
    (png_bytes((2049, 2048)), encoded(mask_image((2049, 2048))), "image", "between 262144"),
    (png_bytes((2049, 256)), encoded(mask_image((2049, 256))), "image", "aspect ratio"),
])
def test_rejects(base: bytes, mask: bytes, parameter: str, why: str) -> None:
    with pytest.raises(ToolCallError, match=why) as exc:
        check_mask_edit(base, mask)
    assert exc.value.code == "invalid_argument"
    assert exc.value.details["parameter"] == parameter


# --- the tool ---------------------------------------------------------------------------------


@pytest.fixture
def store(tmp_path: Path):
    s = ImageStore(tmp_path / "store")
    yield s
    s.close()


@pytest.fixture
def ids(store: ImageStore) -> dict[str, str]:
    return {"image": store.store_bytes(BASE, kind="generated").image_id,
            "mask": store.store_bytes(MASK, kind="imported").image_id}


def edit(server: Any, **args: Any) -> Any:
    async def go() -> Any:
        async with Client(server, mode="2026-07-28") as client:
            return await client.call_tool("edit_image", {"instruction": "a red door", **args},
                                          raise_on_error=False)

    return asyncio.run(go())


def error_of(result: Any) -> dict[str, Any]:
    assert result.is_error, result
    return json.loads(result.content[0].text)["error"]


def nothing_sent(services: Any) -> bool:
    return not any(models_of(services, t).calls for t in ModelTier if t != ModelTier.AUTO)


def test_request_marks_the_image_and_the_mask(tmp_path: Path, store, ids) -> None:
    ref = store.store_bytes(png_bytes(color=(1, 2, 3)), kind="generated").image_id
    server, services = tool_app(tmp_path, store=store)
    result = edit(server, **ids, model_tier="nb3", reference_images=[ref])
    assert not result.is_error, result.content
    (sent,) = models_of(services, ModelTier.NB3).calls
    base, mask, reference, text = sent["contents"]
    assert base.image_metadata.reference_type == gx.ImageReferenceType.BASE_IMAGE
    assert base.inline_data.data == BASE
    assert mask.image_metadata.reference_type == gx.ImageReferenceType.MASK
    assert mask.inline_data.mime_type == "image/png"
    assert reference.image_metadata is None
    assert text.startswith("a red door")
    config = sent["config"]
    assert config.image_config is None and config.system_instruction is None
    assert config.tools is None

    structured = result.structured_content
    jsonschema.validate(structured, output_schema(local=True))
    assert structured["request"]["mask"] is True
    assert [i["image_id"] for i in structured["inputs"]] == [ids["image"], ids["mask"], ref]
    image = structured["images"][0]
    assert image["parent_ids"] == [ids["image"], ref]  # the mask is not a parent
    assert store.get(image["image_id"]).params["mask_id"] == ids["mask"]


def test_without_a_mask_no_part_is_marked(tmp_path: Path, store, ids) -> None:
    server, services = tool_app(tmp_path, store=store)
    result = edit(server, image=ids["image"], model_tier="nb3", reference_images=[ids["mask"]])
    assert not result.is_error, result.content
    (sent,) = models_of(services, ModelTier.NB3).calls
    assert all(part.image_metadata is None for part in sent["contents"][:-1])
    assert "mask" not in result.structured_content["request"]
    params = store.get(result.structured_content["images"][0]["image_id"]).params
    assert not {"mask", "mask_id"} & set(params)


@pytest.mark.parametrize("tier", ["auto", "nb2", "pro", "flash"])
def test_other_tiers_reject_a_mask(tmp_path: Path, store, ids, tier: str) -> None:
    server, services = tool_app(tmp_path, store=store)
    err = error_of(edit(server, **ids, model_tier=tier))
    assert err["code"] == "unsupported_combination"
    assert err["details"] == {"tier": "nb2" if tier == "auto" else tier, "parameter": "mask",
                              "value": True, "supported_tiers": ["nb3"]}
    assert nothing_sent(services)


@pytest.mark.parametrize("extra", [
    {"resolution": "4k"}, {"resolution": "8k"}, {"resolution": "1k"},
    {"aspect_ratio": "16:9"}, {"custom_size": "800x600"},
])
def test_a_mask_takes_no_output_size(tmp_path: Path, store, ids, extra: dict) -> None:
    server, services = tool_app(tmp_path, store=store)
    err = error_of(edit(server, **ids, model_tier="nb3", **extra))
    assert err["code"] == "invalid_argument" and next(iter(extra)) in err["message"]
    assert err["details"]["parameter"] == "mask"
    assert nothing_sent(services)


def test_a_bad_mask_stops_before_gemini(tmp_path: Path, store, ids) -> None:
    server, services = tool_app(tmp_path, store=store)
    err = error_of(edit(server, image=ids["image"], mask=ids["image"], model_tier="nb3"))
    assert (err["code"], err["details"]["parameter"]) == ("invalid_argument", "mask")
    assert nothing_sent(services)


def test_a_mask_file_is_imported(tmp_path: Path, store, ids) -> None:
    path = tmp_path / "mask.png"
    path.write_bytes(encoded(mask_image(mode="1")))
    server, _ = tool_app(tmp_path, store=store)
    result = edit(server, image=ids["image"], mask=str(path), model_tier="nb3")
    assert not result.is_error, result.content
    assert result.structured_content["inputs"][1]["imported"] is True


def test_the_mask_counts_as_an_input_image(tmp_path: Path, store, ids) -> None:
    server, services = tool_app(tmp_path, store=store)
    refs = [ids["image"]] * 13
    err = error_of(edit(server, **ids, model_tier="nb3", reference_images=refs))
    assert err["code"] == "unsupported_combination" and err["details"]["limit"] == 12
    assert nothing_sent(services)
    assert not edit(server, **ids, model_tier="nb3", reference_images=refs[:12]).is_error


@pytest.mark.parametrize(("size", "price"), [((1024, 1024), 0.0336), ((1025, 1024), 0.0504)])
def test_the_price_follows_the_size_of_the_image(
    tmp_path: Path, store, size: tuple[int, int], price: float
) -> None:
    server, _ = tool_app(tmp_path, store=store)
    image = store.store_bytes(png_bytes(size), kind="generated").image_id
    mask = store.store_bytes(encoded(mask_image(size)), kind="imported").image_id
    result = edit(server, image=image, mask=mask, model_tier="nb3")
    # plus the image and the mask as input, $0.00168 each
    assert result.structured_content["cost"]["estimated_usd"] == round(price + 0.00336, 4)


def test_the_engine_refuses_a_mask_on_the_flash_family(tmp_path: Path) -> None:
    engine = fake_services(tmp_path).engine
    with pytest.raises(ValidationError, match="takes no mask"):
        asyncio.run(engine.edit(tier="flash", instruction="x", source=InputImage(data=BASE),
                                mask=InputImage(data=MASK)))


def test_the_sdk_sends_the_roles(on_wire) -> None:  # noqa: F811
    wire = Wire()
    asyncio.run(on_wire(wire, "nb3").edit(
        tier="nb3", instruction="x", source=InputImage(data=BASE), mask=InputImage(data=MASK)))
    body = camel(json.loads(wire.requests[0].content))
    base, mask, text = body["contents"][0]["parts"]
    assert base["imageMetadata"] == {"referenceType": "BASE_IMAGE"}
    assert mask["imageMetadata"] == {"referenceType": "MASK"}
    assert "imageMetadata" not in text
    assert "imageConfig" not in body["generationConfig"]
