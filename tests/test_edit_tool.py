"""``edit_image`` (design 3.4) through the MCP protocol on fake Gemini models.

Replaces tests/test_edit_routing.py (0.5 ``generate_image(mode="edit", file_id=…,
input_image_path_1=…)``); see the T6 receipt for the mapping.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from fastmcp import Client
from google.genai import types as gx
import jsonschema
import pytest

from nanobanana_mcp_server.config.settings import ModelTier
from nanobanana_mcp_server.engine import EDIT_QUALITY_SUFFIX
from nanobanana_mcp_server.store import ImageStore
from nanobanana_mcp_server.tools.image_common import output_schema
from tests._fakes import FakeModels, image_response, models_of, png_bytes, tool_app

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

MODERN = "2026-07-28"
SRC = png_bytes(color=(10, 20, 30))
OUT = png_bytes(color=(90, 90, 90))


@pytest.fixture
def store(tmp_path: Path):
    s = ImageStore(tmp_path / "store")
    yield s
    s.close()


@pytest.fixture
def held(store: ImageStore) -> str:
    return store.store_bytes(SRC, kind="generated").image_id


def app(tmp_path: Path, store: ImageStore | None, **kw: Any) -> tuple[Any, Any]:
    models = {tier: FakeModels(default=lambda: image_response(OUT))
              for tier in (ModelTier.NB2, ModelTier.PRO, ModelTier.FLASH)}
    return tool_app(tmp_path, store=store, models=models, **kw)


async def call(server: Any, args: dict[str, Any], mode: str = MODERN) -> Any:
    async with Client(server, mode=mode) as client:
        return await client.call_tool("edit_image", args, raise_on_error=False)


def error_of(result: Any) -> dict[str, Any]:
    assert result.is_error, result
    return json.loads(result.content[0].text)["error"]


def untouched(services: Any, *tiers: ModelTier) -> None:
    for tier in tiers:
        assert models_of(services, tier).calls == []


async def test_schema(tmp_path: Path) -> None:
    server, _ = tool_app(tmp_path)
    async with Client(server, mode=MODERN) as client:
        tool = next(t for t in await client.list_tools() if t.name == "edit_image")
    props = tool.input_schema["properties"]
    assert list(props) == ["image", "instruction", "mask", "reference_images", "n", "model_tier",
                           "resolution", "aspect_ratio", "custom_size", "background",
                           "thinking_level", "preview", "approved_cost_usd", "output_path"]
    assert tool.input_schema["required"] == ["image", "instruction"]
    assert props["reference_images"]["maxItems"] == 13  # nb3: 14 with the edited image
    assert props["resolution"]["default"] is None
    assert props["model_tier"]["x-mcp-header"] == "Model"
    assert tool.output_schema == output_schema(local=True)
    assert tool.annotations.destructive_hint is False
    assert tool.annotations.read_only_hint is False


@pytest.mark.parametrize(("tier", "suffix"), [("pro", EDIT_QUALITY_SUFFIX),
                                              ("nb2", EDIT_QUALITY_SUFFIX), ("flash", "")])
async def test_edit_by_handle_routes_to_the_tier(
    tmp_path: Path, store: ImageStore, held: str, tier: str, suffix: str
) -> None:
    server, services = app(tmp_path, store)
    result = await call(server, {"image": held, "instruction": "make it blue",
                                 "model_tier": tier})
    assert not result.is_error
    calls = models_of(services, ModelTier(tier)).calls
    assert len(calls) == 1
    image_part, text = calls[0]["contents"]
    assert image_part.inline_data.data == SRC and text == "make it blue" + suffix
    untouched(services, *[t for t in (ModelTier.NB2, ModelTier.PRO, ModelTier.FLASH)
                          if t != ModelTier(tier)])
    sc = result.structured_content
    jsonschema.validate(sc, output_schema(local=True))
    new = sc["images"][0]
    assert new["kind"] == "edited" and new["parent_ids"] == [held]
    assert new["image_id"] != held
    assert sc["inputs"] == [{"source": held, "image_id": held, "imported": False}]
    assert result.content[0].text.startswith(f"Edited 1 image with tier {tier} ")
    assert store.read_image(held) == (SRC, "image/png")  # the original is untouched
    assert store.read_image(new["image_id"])[0] == OUT


async def test_nb2_edit_sends_thinking_resolution_and_aspect_ratio(
    tmp_path: Path, store, held: str
) -> None:
    server, services = app(tmp_path, store)
    result = await call(server, {"image": held, "instruction": "wider", "model_tier": "nb2",
                                 "thinking_level": "low", "resolution": "2k",
                                 "aspect_ratio": "8:1", "n": 2})
    calls = models_of(services, ModelTier.NB2).calls
    assert len(calls) == 2
    config = calls[0]["config"]
    assert config.thinking_config.thinking_level == gx.ThinkingLevel.LOW
    assert config.image_config.image_size == "2K"
    assert config.image_config.aspect_ratio == "8:1"
    assert result.structured_content["request"] == {
        "n_requested": 2, "n_returned": 2, "resolution": "2k", "aspect_ratio": "8:1",
        "thinking_level": "low", "grounding": False}


async def test_resolution_left_empty_sends_none(tmp_path: Path, store, held: str) -> None:
    server, services = app(tmp_path, store)
    await call(server, {"image": held, "instruction": "x", "model_tier": "pro"})
    config = models_of(services, ModelTier.PRO).calls[0]["config"]
    assert config.image_config is None or config.image_config.image_size is None


async def test_edit_by_path_imports_the_source_and_references(
    tmp_path: Path, store: ImageStore, held: str
) -> None:
    src = tmp_path / "photo.jpg.png"
    src.write_bytes(SRC.replace(b"", b"") + b"")
    src.write_bytes(png_bytes(color=(1, 1, 1)))
    ref = tmp_path / "style.png"
    ref.write_bytes(png_bytes(color=(2, 2, 2)))
    server, services = app(tmp_path, store)
    result = await call(server, {"image": str(src), "instruction": "x",
                                 "reference_images": [str(ref), held]})
    sc = result.structured_content
    src_id, ref_id = sc["inputs"][0]["image_id"], sc["inputs"][1]["image_id"]
    assert [i["imported"] for i in sc["inputs"]] == [True, True, False]
    assert sc["images"][0]["parent_ids"] == [src_id, ref_id, held]
    parts = models_of(services, ModelTier.NB2).calls[0]["contents"]
    assert [p.inline_data.data for p in parts[:3]] == [
        png_bytes(color=(1, 1, 1)), png_bytes(color=(2, 2, 2)), SRC]
    # Next time, the returned handle works directly.
    again = await call(server, {"image": src_id, "instruction": "y"})
    assert again.structured_content["images"][0]["parent_ids"] == [src_id]


@pytest.mark.parametrize(("args", "code"), [
    ({"image": "img_7K3M9Q2XVB4NH8TR6WDJ5YCE1A"}, "image_not_found"),
    ({"image": "photo.png"}, "source_not_allowed"),
    ({"image": "/etc/passwd"}, "source_not_allowed"),
    ({"image": "https://example.com/a.png"}, "source_not_allowed"),
    ({"model_tier": "flash", "resolution": "4k"}, "unsupported_combination"),
    ({"model_tier": "pro", "thinking_level": "high"}, "unsupported_combination"),
    ({"model_tier": "pro", "aspect_ratio": "1:8"}, "unsupported_combination"),
])
async def test_errors_happen_before_any_gemini_call(
    tmp_path: Path, store, held: str, args: dict, code: str
) -> None:
    server, services = app(tmp_path, store)
    err = error_of(await call(server, {"image": held, "instruction": "x", **args}))
    assert err["code"] == code
    untouched(services, ModelTier.NB2, ModelTier.PRO, ModelTier.FLASH)


async def test_expired_handle_is_image_expired(tmp_path: Path, monkeypatch) -> None:
    from datetime import UTC, datetime, timedelta

    now = [datetime(2026, 1, 1, tzinfo=UTC)]
    s = ImageStore(tmp_path / "s", retention_days=1, clock=lambda: now[0])
    try:
        rec = s.store_bytes(SRC, kind="generated")
        now[0] += timedelta(days=3)
        monkeypatch.setattr(s, "purge_expired", lambda: 0)  # before the hourly purge runs
        server, _ = app(tmp_path, s)
        err = error_of(await call(server, {"image": rec.image_id, "instruction": "x"}))
        assert err["code"] == "image_expired"
        assert err["details"]["image_id"] == rec.image_id
    finally:
        s.close()


async def test_more_than_two_references_need_a_tier_that_takes_them(
    tmp_path: Path, store, held
) -> None:
    server, services = app(tmp_path, store)
    err = error_of(await call(server, {"image": held, "instruction": "x",
                                       "reference_images": [held, held, held]}))
    assert err["code"] == "unsupported_combination"
    assert err["details"] == {"tier": "nb2", "parameter": "reference_images", "value": 3,
                              "limit": 2, "supported_tiers": ["nb3"]}
    untouched(services, ModelTier.NB2)


async def test_output_path_copy(tmp_path: Path, store, held: str) -> None:
    server, _ = app(tmp_path, store)
    out = tmp_path / "edits" / "v2.png"
    result = await call(server, {"image": held, "instruction": "x", "output_path": str(out)})
    assert out.read_bytes() == OUT
    assert result.structured_content["images"][0]["output_file"] == str(out)
    err = error_of(await call(server, {"image": held, "instruction": "x",
                                       "output_path": "/etc/x.png"}))
    assert err["code"] == "source_not_allowed"


async def test_remote_profile(tmp_path: Path, store, held: str) -> None:
    server, _ = app(tmp_path, store, profile="remote")
    src = tmp_path / "a.png"
    src.write_bytes(SRC)
    err = error_of(await call(server, {"image": str(src), "instruction": "x"}))
    assert err["code"] == "source_not_allowed"
    ok = await call(server, {"image": held, "instruction": "x"})
    jsonschema.validate(ok.structured_content, output_schema(local=False))
    assert "path" not in ok.structured_content["images"][0]
    result = await call(server, {"image": held, "instruction": "x",
                                 "output_path": str(tmp_path / "o.png")})
    assert result.is_error and "Unexpected keyword argument" in result.content[0].text


async def test_run_edit_rejects_output_path_in_remote_profile(tmp_path: Path, held, store):
    from nanobanana_mcp_server.tools.edit_image import run_edit
    from tests._fakes import ctx_for, fake_services

    services = fake_services(tmp_path, store=store)
    result = await run_edit(
        ctx_for(services), local=False, image=held, instruction="x", reference_images=[],
        n=1, model_tier="auto", resolution=None, aspect_ratio=None, thinking_level=None,
        preview="none", approved_cost_usd=None, output_path=str(tmp_path / "a.png"))
    assert error_of(result)["code"] == "source_not_allowed"
