"""``generate_image`` 0.6 (design 3.3, 3.7, 3.8) through the MCP protocol on fake Gemini models.

Replaces the 0.5 generate_image tests of the removed parameters (mode, file_id,
input_image_path_1..3, system_instruction, return_full_image); see the T6 receipt.
"""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path
from typing import Any

from fastmcp import Client
import jsonschema
from mcp.types import ImageContent, ResourceLink, TextContent
from PIL import Image as PILImage
import pytest

from nanobanana_mcp_server.config.settings import (
    ModelTier,
    ServerConfig,
    resolve_preview_default,
    resolve_profile,
)
from nanobanana_mcp_server.core.exceptions import ConfigurationError
from nanobanana_mcp_server.store import ImageStore
from nanobanana_mcp_server.tools.image_common import output_schema
from tests._fakes import (
    FakeModels,
    RegistryModels,
    api_error_for_tests,
    blocked_response,
    image_response,
    models_of,
    png_bytes,
    tool_app,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

MODERN = "2026-07-28"


@pytest.fixture
def store(tmp_path: Path):
    s = ImageStore(tmp_path / "store")
    yield s
    s.close()


async def call(server: Any, args: dict[str, Any], *, tool: str = "generate_image",
               mode: str = MODERN) -> Any:
    async with Client(server, mode=mode) as client:
        return await client.call_tool(tool, args, raise_on_error=False)


def error_of(result: Any) -> dict[str, Any]:
    assert result.is_error, result
    return json.loads(result.content[0].text)["error"]


async def schema_of(server: Any, name: str = "generate_image") -> Any:
    async with Client(server, mode=MODERN) as client:
        return next(t for t in await client.list_tools() if t.name == name)


# --- schema -----------------------------------------------------------------------------------


async def test_schema_has_the_design_parameters_and_enums(tmp_path: Path) -> None:
    server, _ = tool_app(tmp_path)
    tool = await schema_of(server)
    props = tool.input_schema["properties"]
    assert list(props) == ["prompt", "n", "model_tier", "resolution", "aspect_ratio",
                           "custom_size", "background", "reference_images", "negative_prompt",
                           "thinking_level", "enable_grounding", "enable_image_search", "preview",
                           "approved_cost_usd", "output_path"]
    assert tool.input_schema["required"] == ["prompt"]
    assert props["model_tier"]["enum"] == ["nb2", "nb3", "pro", "flash", "auto"]
    assert props["model_tier"]["x-mcp-header"] == "Model"
    assert props["resolution"] == {**props["resolution"], "enum": ["1k", "2k", "4k", "8k"],
                                   "default": "1k"}
    assert props["enable_grounding"]["default"] is False
    assert props["preview"]["enum"] == ["thumbnail", "full", "none"]
    assert props["preview"]["default"] == "thumbnail"
    assert props["reference_images"]["maxItems"] == 14  # nb3; the other tiers take 3
    assert props["custom_size"]["default"] is None
    assert props["background"]["enum"] == ["auto", "transparent", "opaque"]
    assert props["background"]["default"] == "auto"
    assert props["enable_image_search"]["default"] is False
    assert props["thinking_level"]["anyOf"][0]["enum"] == ["low", "high"]
    assert "8:1" in props["aspect_ratio"]["anyOf"][0]["enum"]
    assert tool.output_schema == output_schema(local=True)
    ann = tool.annotations
    assert (ann.read_only_hint, ann.destructive_hint, ann.idempotent_hint,
            ann.open_world_hint) == (False, False, False, True)


async def test_preview_default_follows_configuration(tmp_path: Path) -> None:
    server, _ = tool_app(tmp_path, preview_default="none")
    tool = await schema_of(server)
    assert tool.input_schema["properties"]["preview"]["default"] == "none"


@pytest.mark.parametrize("removed", [
    {"mode": "edit"}, {"file_id": "files/x"}, {"input_image_path_1": "/a.png"},
    {"system_instruction": "x"}, {"return_full_image": True},
])
async def test_removed_0_5_parameters_are_unknown(tmp_path: Path, removed: dict) -> None:
    server, services = tool_app(tmp_path)
    result = await call(server, {"prompt": "x", **removed})
    assert result.is_error and "Unexpected keyword argument" in result.content[0].text
    assert models_of(services, ModelTier.NB2).calls == []


# --- result (design 3.7) -------------------------------------------------------------------------


async def test_result_blocks_and_structured_content(tmp_path: Path, store: ImageStore) -> None:
    server, services = tool_app(tmp_path, store=store)
    result = await call(server, {"prompt": "a red cube", "n": 2, "model_tier": "nb2"})
    assert not result.is_error
    text, link1, link2, img1, _img2 = result.content
    assert isinstance(text, TextContent) and isinstance(link1, ResourceLink)
    assert isinstance(img1, ImageContent) and img1.mime_type == "image/jpeg"
    sc = result.structured_content
    jsonschema.validate(sc, output_schema(local=True))
    ids = [img["image_id"] for img in sc["images"]]
    assert [str(link1.uri), str(link2.uri)] == [f"nanobanana://images/{i}" for i in ids]
    assert link1.mime_type == "image/png" and link1.size == sc["images"][0]["size_bytes"]
    model_id = services.engine.clients[ModelTier.NB2].model_name
    assert text.text.splitlines()[0] == f"Generated 2 images with tier nb2 ({model_id})."
    assert all(i in text.text for i in ids)
    assert sc["images"][0]["path"] in text.text
    assert not any(ch in text.text for ch in "✅📊📁🖼️")  # no emoji (design 3.7)
    assert sc["model"] == {"tier": "nb2", "model_id": model_id,
                           "requested_tier": "nb2", "fallback_from": None}
    assert sc["request"] == {"n_requested": 2, "n_returned": 2, "resolution": "1k",
                             "aspect_ratio": None, "thinking_level": None, "grounding": False}
    assert sc["cost"] == {"estimated_usd": 0.134, "confirmed": False,
                          "budget_remaining_usd": None}
    assert sc["warnings"] == [] and sc["inputs"] == []
    rec = store.get(ids[0])
    assert rec is not None and rec.kind == "generated"
    assert rec.params["tool"] == "generate_image" and rec.params["model_id"] == model_id
    assert sc["images"][0]["path"] == str(store.root / rec.storage_key)
    assert len(models_of(services, ModelTier.NB2).calls) == 2


async def test_thumbnail_preview_is_a_512px_jpeg(tmp_path: Path, store: ImageStore) -> None:
    big = png_bytes(size=(1024, 768))
    server, _ = tool_app(tmp_path, store=store,
                         models=FakeModels(default=lambda: image_response(big)))
    result = await call(server, {"prompt": "x"})
    img = result.content[-1]
    with PILImage.open(io.BytesIO(base64.b64decode(img.data))) as im:
        assert (im.format, max(im.size)) == ("JPEG", 512)


async def test_full_preview_inlines_the_original(tmp_path: Path, store: ImageStore) -> None:
    server, _ = tool_app(tmp_path, store=store)
    result = await call(server, {"prompt": "x", "preview": "full"})
    img = result.content[-1]
    assert img.mime_type == "image/png" and base64.b64decode(img.data) == png_bytes()


async def test_full_preview_over_the_limit_falls_back_with_a_warning(
    tmp_path: Path, store: ImageStore
) -> None:
    server, _ = tool_app(tmp_path, store=store, full_preview_max_bytes=10)
    result = await call(server, {"prompt": "x", "preview": "full"})
    assert result.content[-1].mime_type == "image/jpeg"
    assert "thumbnails were inlined instead" in result.structured_content["warnings"][0]


async def test_preview_none_inlines_no_image(tmp_path: Path, store: ImageStore) -> None:
    server, _ = tool_app(tmp_path, store=store)
    result = await call(server, {"prompt": "x", "preview": "none"})
    assert [type(b) for b in result.content] == [TextContent, ResourceLink]


async def test_without_a_store_the_call_still_succeeds(tmp_path: Path) -> None:
    server, _ = tool_app(tmp_path)
    result = await call(server, {"prompt": "x"})
    sc = result.structured_content
    assert not result.is_error and sc["images"][0]["image_id"] is None
    assert Path(sc["images"][0]["path"]).is_file()
    assert [type(b) for b in result.content] == [TextContent, ImageContent]


async def test_partial_failure_is_a_warning(tmp_path: Path, store: ImageStore) -> None:
    models = FakeModels([image_response(png_bytes()), api_error_for_tests(400),
                         image_response(png_bytes(color=(9, 9, 9)))])
    server, _ = tool_app(tmp_path, store=store, models=models)
    result = await call(server, {"prompt": "x", "n": 3})
    sc = result.structured_content
    assert sc["request"]["n_requested"] == 3 and sc["request"]["n_returned"] == 2
    assert sc["warnings"][0].startswith("1 of 3 request(s) failed (upstream_error")
    assert "Warning: 1 of 3" in result.content[0].text


# --- grounding (design 12.1 #7) ---------------------------------------------------------------


def _search_tools(config: Any) -> list[Any]:
    return [t for t in (config.tools or []) if t.google_search is not None]


@pytest.mark.parametrize("tier", ["nb2", "pro"])
async def test_grounding_is_off_by_default(tmp_path: Path, tier: str) -> None:
    server, services = tool_app(tmp_path)
    result = await call(server, {"prompt": "a banana", "model_tier": tier})
    calls = models_of(services, ModelTier(tier)).calls
    assert _search_tools(calls[0]["config"]) == []
    assert result.structured_content["request"]["grounding"] is False


@pytest.mark.parametrize("tier", ["nb2", "pro"])
async def test_enable_grounding_sends_google_search(tmp_path: Path, tier: str) -> None:
    server, services = tool_app(tmp_path)
    result = await call(server, {"prompt": "the Eiffel tower", "model_tier": tier,
                                 "enable_grounding": True})
    calls = models_of(services, ModelTier(tier)).calls
    assert len(_search_tools(calls[0]["config"])) == 1
    assert result.structured_content["request"]["grounding"] is True


# --- unsupported combinations (design 3.3, capabilities from the registry) ------------------------


@pytest.mark.parametrize(("args", "parameter", "supported"), [
    ({"model_tier": "flash", "resolution": "4k"}, "resolution", ["nb2", "nb3", "pro"]),
    ({"model_tier": "flash", "resolution": "2k"}, "resolution", ["nb2", "nb3", "pro"]),
    ({"model_tier": "nb2", "resolution": "8k"}, "resolution", ["nb3"]),
    ({"model_tier": "pro", "resolution": "8k"}, "resolution", ["nb3"]),
    ({"model_tier": "flash", "resolution": "8k"}, "resolution", ["nb3"]),
    ({"model_tier": "auto", "resolution": "8k"}, "resolution", ["nb3"]),
    ({"model_tier": "pro", "aspect_ratio": "8:1"}, "aspect_ratio", ["nb2", "nb3"]),
    ({"model_tier": "flash", "aspect_ratio": "1:4"}, "aspect_ratio", ["nb2", "nb3"]),
    ({"model_tier": "pro", "thinking_level": "low"}, "thinking_level", ["nb2", "nb3"]),
    ({"model_tier": "flash", "thinking_level": "high"}, "thinking_level", ["nb2", "nb3"]),
    ({"model_tier": "flash", "enable_grounding": True}, "enable_grounding",
     ["nb2", "nb3", "pro"]),
])
async def test_unsupported_combination_names_the_supporting_tiers(
    tmp_path: Path, args: dict, parameter: str, supported: list[str]
) -> None:
    server, services = tool_app(tmp_path)
    err = error_of(await call(server, {"prompt": "x", **args}))
    assert err["code"] == "unsupported_combination" and err["retryable"] is False
    assert err["details"]["parameter"] == parameter
    assert err["details"]["supported_tiers"] == supported
    assert f"Supported by: {', '.join(supported)}" in err["message"]
    assert all(models_of(services, t).calls == [] for t in (ModelTier.NB2, ModelTier.NB3,
                                                            ModelTier.PRO, ModelTier.FLASH))


async def test_capabilities_come_from_the_registry(tmp_path: Path, monkeypatch) -> None:
    models_file = tmp_path / "models.toml"
    models_file.write_text("[tiers.pro]\nsupports = { thinking = true }\n")
    monkeypatch.setenv("NANOBANANA_MODELS_FILE", str(models_file))
    server, _ = tool_app(tmp_path)
    result = await call(server, {"prompt": "x", "model_tier": "pro", "thinking_level": "low"})
    assert not result.is_error


async def test_auto_resolves_to_the_default_tier_for_the_check(tmp_path: Path) -> None:
    server, services = tool_app(tmp_path)
    result = await call(server, {"prompt": "professional 4K HD", "resolution": "4k",
                                 "aspect_ratio": "8:1", "thinking_level": "high"})
    sc = result.structured_content
    assert sc["model"]["tier"] == "nb2" and sc["model"]["requested_tier"] == "auto"
    assert len(models_of(services, ModelTier.NB2).calls) == 1
    assert models_of(services, ModelTier.PRO).calls == []


# --- errors (design 3.8) ------------------------------------------------------------------------


async def test_safety_block_is_safety_blocked(tmp_path: Path) -> None:
    server, _ = tool_app(tmp_path, models=FakeModels([blocked_response("SAFETY")]))
    err = error_of(await call(server, {"prompt": "x"}))
    assert err["code"] == "safety_blocked" and err["retryable"] is False


async def test_rate_limit_is_retryable(tmp_path: Path) -> None:
    server, _ = tool_app(tmp_path, models=FakeModels(default=api_error_for_tests(429)))
    err = error_of(await call(server, {"prompt": "x"}))
    assert err["code"] == "rate_limited" and err["retryable"] is True
    assert err["details"]["status"] == 429


async def test_unexpected_errors_are_not_disguised(tmp_path: Path, monkeypatch) -> None:
    server, services = tool_app(tmp_path)

    async def broken(**kwargs: Any) -> Any:
        raise RuntimeError("bug")

    monkeypatch.setattr(services.engine, "generate", broken)
    result = await call(server, {"prompt": "x"})
    assert result.is_error and "bug" in result.content[0].text
    with pytest.raises(json.JSONDecodeError):
        json.loads(result.content[0].text)


async def test_fallback_is_reported_in_model_fallback_from(tmp_path: Path, store) -> None:
    from nanobanana_mcp_server.core.server import NanoBananaMCP
    from tests._fakes import fake_registry_services

    services = fake_registry_services(
        tmp_path, RegistryModels(missing={"gemini-3.1-flash-image"}), store=store)
    services.server_config.allowed_dirs = (str(tmp_path),)
    server = NanoBananaMCP(services.server_config, services).server
    result = await call(server, {"prompt": "x", "model_tier": "nb2"})
    sc = result.structured_content
    assert sc["model"]["model_id"] == "gemini-3.1-flash-image-preview"
    assert sc["model"]["fallback_from"] == "gemini-3.1-flash-image"
    assert "gemini-3.1-flash-image" in sc["warnings"][0]
    assert "Warning: Model fallback" in result.content[0].text


_CUSTOM_TIERS = """
[tiers.nb3]
family = "nb2"
candidates = ["custom-nb3"]
max_resolution = "4k"
supports = { thinking = true, extreme_aspect = true }
[tiers.mini]
family = "flash"
candidates = ["custom-mini"]
"""


def _custom_tier_app(tmp_path: Path, store, models: FakeModels):
    from nanobanana_mcp_server.core.server import NanoBananaMCP
    from tests._fakes import fake_registry_services

    models_file = tmp_path / "custom-models.toml"
    models_file.write_text(_CUSTOM_TIERS)
    services = fake_registry_services(
        tmp_path, models, store=store, environ={"NANOBANANA_MODELS_FILE": str(models_file)})
    services.server_config.allowed_dirs = (str(tmp_path),)
    return NanoBananaMCP(services.server_config, services).server


async def test_custom_nb2_family_tier_reports_and_sends_what_builtin_nb2_does(
    tmp_path: Path, store
) -> None:
    # R-T-P11-006-L1c P3-2: the result once branched on the tier *name* (== NB2), so a
    # custom ``family = "nb2"`` tier lost its thinking level and resolution. Since T6 the
    # result is built from the request and the registry; this pins parity with ``nb2``.
    args = {"prompt": "x", "resolution": "2k", "thinking_level": "low", "aspect_ratio": "8:1"}
    outcomes = {}
    for name in ("nb2", "nb3"):
        models = FakeModels()
        server = _custom_tier_app(tmp_path, store, models)
        result = await call(server, {**args, "model_tier": name})
        assert not result.is_error, result.content[0].text
        outcomes[name] = (result, models.calls[0])
    (nb2, nb2_call), (nb3, nb3_call) = outcomes["nb2"], outcomes["nb3"]
    assert nb3.structured_content["request"] == nb2.structured_content["request"]
    assert nb3.structured_content["request"]["thinking_level"] == "low"
    assert nb3.structured_content["request"]["resolution"] == "2k"
    assert nb3.structured_content["model"]["tier"] == "nb3"
    assert nb3.structured_content["model"]["model_id"] == "custom-nb3"
    assert nb3_call["config"].thinking_config == nb2_call["config"].thinking_config
    assert nb3_call["config"].thinking_config.thinking_level.value == "LOW"
    assert nb3_call["config"].image_config == nb2_call["config"].image_config
    assert nb3_call["config"].image_config.image_size == "2K"
    assert "with tier nb3 (custom-nb3)" in nb3.content[0].text


async def test_custom_flash_family_tier_sends_no_nb2_only_parameters(
    tmp_path: Path, store
) -> None:
    models = FakeModels()
    server = _custom_tier_app(tmp_path, store, models)
    result = await call(server, {"prompt": "x", "model_tier": "mini"})
    assert not result.is_error, result.content[0].text
    assert result.structured_content["request"]["thinking_level"] is None
    assert result.structured_content["model"]["tier"] == "mini"
    config = models.calls[0]["config"]
    assert config is None or (config.thinking_config is None and config.image_config is None)
    # the check follows the registry's capabilities, not the tier name
    err = error_of(await call(server, {"prompt": "x", "model_tier": "mini",
                                       "thinking_level": "low"}))
    assert err["code"] == "unsupported_combination"
    assert err["details"]["supported_tiers"] == ["nb2", "nb3"]


async def test_approved_cost_without_a_spend_guard_changes_nothing(tmp_path: Path, store) -> None:
    # Services built by hand have no BudgetPolicy (the guard is tested in test_budget.py
    # and test_confirm.py); the schema still rejects a negative amount.
    server, _ = tool_app(tmp_path, store=store)
    result = await call(server, {"prompt": "x", "approved_cost_usd": 0.0})
    assert not result.is_error
    assert result.structured_content["cost"]["confirmed"] is False
    err = await call(server, {"prompt": "x", "approved_cost_usd": -1})
    assert err.is_error


# --- reference images ----------------------------------------------------------------------------


async def test_reference_paths_are_imported_and_become_parents(tmp_path: Path, store) -> None:
    ref = tmp_path / "ref.png"
    ref.write_bytes(png_bytes(color=(5, 6, 7)))
    held = store.store_bytes(png_bytes(color=(8, 8, 8)), kind="generated")
    server, services = tool_app(tmp_path, store=store)
    result = await call(server, {"prompt": "x", "reference_images": [str(ref), held.image_id]})
    sc = result.structured_content
    imported = sc["inputs"][0]
    assert imported["source"] == str(ref) and imported["imported"] is True
    assert sc["inputs"][1] == {"source": held.image_id, "image_id": held.image_id,
                               "imported": False}
    assert sc["images"][0]["parent_ids"] == [imported["image_id"], held.image_id]
    assert f"Imported {ref} as {imported['image_id']}." in result.content[0].text
    contents = models_of(services, ModelTier.NB2).calls[0]["contents"]
    assert [p.inline_data.data for p in contents[:2]] == [ref.read_bytes(), png_bytes(
        color=(8, 8, 8))]
    again = await call(server, {"prompt": "y", "reference_images": [str(ref)]})
    assert again.structured_content["inputs"][0] == {**imported, "imported": False}


@pytest.mark.parametrize(("source", "code"), [
    ("img_7K3M9Q2XVB4NH8TR6WDJ5YCE1A", "image_not_found"),
    ("relative.png", "source_not_allowed"),
    ("/etc/hosts", "source_not_allowed"),
    ("https://example.com/a.png", "source_not_allowed"),
])
async def test_bad_reference_is_an_error_before_any_call(
    tmp_path: Path, store, source: str, code: str
) -> None:
    server, services = tool_app(tmp_path, store=store)
    err = error_of(await call(server, {"prompt": "x", "reference_images": [source]}))
    assert err["code"] == code
    assert models_of(services, ModelTier.NB2).calls == []


async def test_more_than_three_references_need_a_tier_that_takes_them(tmp_path: Path) -> None:
    server, services = tool_app(tmp_path)
    err = error_of(await call(server, {"prompt": "x", "reference_images": ["img_a"] * 4}))
    assert err["code"] == "unsupported_combination"
    assert err["details"] == {"tier": "nb2", "parameter": "reference_images", "value": 4,
                              "limit": 3, "supported_tiers": ["nb3"]}
    assert models_of(services, ModelTier.NB2).calls == []


async def test_more_references_than_any_tier_takes_is_a_schema_error(tmp_path: Path) -> None:
    server, _ = tool_app(tmp_path)
    result = await call(server, {"prompt": "x", "model_tier": "nb3",
                                 "reference_images": ["img_a"] * 15})
    assert result.is_error and "error" not in result.content[0].text[:10]


# --- output_path (local only, design 6.5) --------------------------------------------------------


async def test_output_path_copy_never_overwrites(tmp_path: Path, store) -> None:
    out = tmp_path / "exports" / "logo.png"
    out.parent.mkdir()
    out.write_bytes(b"keep me")
    server, _ = tool_app(tmp_path, store=store)
    result = await call(server, {"prompt": "x", "output_path": str(out)})
    img = result.structured_content["images"][0]
    assert out.read_bytes() == b"keep me"
    assert img["output_file"] == str(tmp_path / "exports" / "logo-1.png")
    assert Path(img["output_file"]).read_bytes() == png_bytes()
    assert img["path"] != img["output_file"] and Path(img["path"]).is_file()
    assert "(copy: " in result.content[0].text


async def test_output_path_outside_allowed_dirs_is_rejected(tmp_path: Path, store) -> None:
    server, services = tool_app(tmp_path, store=store)
    for bad in ("/etc/evil.png", str(tmp_path.parent / "x.png")):
        err = error_of(await call(server, {"prompt": "x", "output_path": bad}))
        assert err["code"] == "source_not_allowed"
    err = error_of(await call(server, {"prompt": "x", "output_path": str(tmp_path / "noext")}))
    assert err["code"] == "invalid_argument"
    assert models_of(services, ModelTier.NB2).calls == []


async def test_remote_profile_has_no_output_path_and_no_paths(tmp_path: Path, store) -> None:
    server, services = tool_app(tmp_path, store=store, profile="remote")
    tool = await schema_of(server)
    assert "output_path" not in tool.input_schema["properties"]
    assert "path" not in json.dumps(tool.model_dump(mode="json")).lower()
    result = await call(server, {"prompt": "x", "output_path": str(tmp_path / "a.png")})
    assert result.is_error
    ref = tmp_path / "r.png"
    ref.write_bytes(png_bytes())
    err = error_of(await call(server, {"prompt": "x", "reference_images": [str(ref)]}))
    assert err["code"] == "source_not_allowed"
    ok = await call(server, {"prompt": "x"})
    jsonschema.validate(ok.structured_content, output_schema(local=False))
    assert "path" not in ok.structured_content["images"][0]
    assert str(tmp_path) not in ok.content[0].text
    assert models_of(services, ModelTier.NB2).calls  # only the last call reached Gemini


async def test_run_generate_rejects_output_path_in_remote_profile(tmp_path: Path) -> None:
    from nanobanana_mcp_server.tools.generate_image import run_generate
    from tests._fakes import ctx_for, fake_services

    services = fake_services(tmp_path)
    result = await run_generate(
        ctx_for(services), local=False, prompt="x", n=1, model_tier="auto", resolution="1k",
        aspect_ratio=None, reference_images=[], negative_prompt=None, thinking_level=None,
        enable_grounding=False, preview="none", approved_cost_usd=None,
        output_path=str(tmp_path / "a.png"))
    assert error_of(result)["code"] == "source_not_allowed"


# --- configuration --------------------------------------------------------------------------------


def test_profile_resolution() -> None:
    assert resolve_profile(None, "stdio") == "local"
    assert resolve_profile("", "http") == "remote"
    assert resolve_profile(" Remote ", "stdio") == "remote"
    assert resolve_profile("local", "http") == "local"
    with pytest.raises(ConfigurationError):
        resolve_profile("cloud", "stdio")


def test_preview_default_resolution() -> None:
    assert resolve_preview_default(None) == "thumbnail"
    assert resolve_preview_default("", return_full_image=True) == "full"
    assert resolve_preview_default("none", return_full_image=True) == "none"
    with pytest.raises(ConfigurationError):
        resolve_preview_default("huge")


def test_server_config_reads_the_new_variables(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("IMAGE_OUTPUT_DIR", str(tmp_path / "o"))
    monkeypatch.setenv("FASTMCP_TRANSPORT", "http")
    monkeypatch.setenv("NANOBANANA_PREVIEW", "none")
    monkeypatch.setenv("NANOBANANA_ALLOWED_DIRS", f"{tmp_path}")
    monkeypatch.setenv("NANOBANANA_ALLOW_HTTPS_SOURCES", "true")
    cfg = ServerConfig.from_env()
    assert (cfg.profile, cfg.preview_default, cfg.allowed_dirs, cfg.allow_https_sources) == (
        "remote", "none", (str(tmp_path),), True)


# --- R-T-P11-007 R2 -----------------------------------------------------------------------------


async def test_output_path_never_touches_a_symlinked_thumb_name(tmp_path: Path, store) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    victim = outside / "victim.txt"
    victim.write_bytes(b"precious")
    exports = tmp_path / "exports"
    exports.mkdir()
    (exports / "out_thumb.jpeg").symlink_to(victim)
    (exports / "keep_thumb.jpeg").write_bytes(b"mine")
    server, _ = tool_app(tmp_path, store=store)
    for name in ("out.png", "keep.png"):
        result = await call(server, {"prompt": "a cube", "output_path": str(exports / name)})
        assert not result.is_error
        assert result.content[-1].mime_type == "image/jpeg"  # thumbnail still inlined
    assert victim.read_bytes() == b"precious"
    assert (exports / "keep_thumb.jpeg").read_bytes() == b"mine"
    assert sorted(p.name for p in exports.iterdir()) == [
        "keep.png", "keep_thumb.jpeg", "out.png", "out_thumb.jpeg"]


@pytest.mark.parametrize("bad", ["out.png", "./out.png", "{allowed}/sub/../out.png"])
async def test_output_path_relative_or_dotdot_is_rejected_from_the_working_dir(
    tmp_path: Path, store, monkeypatch, bad: str
) -> None:
    (tmp_path / "sub").mkdir()
    monkeypatch.chdir(tmp_path)
    server, services = tool_app(tmp_path, store=store)
    err = error_of(await call(server, {"prompt": "x",
                                       "output_path": bad.format(allowed=tmp_path)}))
    assert err["code"] == "source_not_allowed"
    assert not (tmp_path / "out.png").exists()
    assert models_of(services, ModelTier.NB2).calls == []


@pytest.mark.parametrize(("ref", "code"), [
    ("https://:secret@images.example/a.png", "source_not_allowed"),
    ("https://images.example:99999/a.png", "invalid_argument"),
    ("https://images.example:abc/a.png", "invalid_argument"),
    ("https://images.example:0/a.png", "invalid_argument"),
    ("https://[secret/a.png", "invalid_argument"),  # L2c P3-1: urlsplit ValueError
])
async def test_bad_https_references_fail_cleanly_without_echoing_secrets(
    tmp_path: Path, store, ref: str, code: str
) -> None:
    server, services = tool_app(tmp_path, store=store, allow_https_sources=True)
    result = await call(server, {"prompt": "x", "reference_images": [ref]})
    assert error_of(result)["code"] == code
    assert "secret" not in json.dumps([b.model_dump() for b in result.content])
    assert models_of(services, ModelTier.NB2).calls == []


async def test_full_preview_limit_zero_means_zero(tmp_path: Path, store: ImageStore) -> None:
    server, _ = tool_app(tmp_path, store=store, full_preview_max_bytes=0)
    result = await call(server, {"prompt": "x", "preview": "full"})
    assert result.content[-1].mime_type == "image/jpeg"
    assert "limit 0" in result.structured_content["warnings"][0]


def test_original_bytes_without_a_store_falls_back_to_the_result_mime_type(
    tmp_path: Path
) -> None:
    from nanobanana_mcp_server.tools.image_common import _original_bytes
    from tests._fakes import fake_services

    services = fake_services(tmp_path, store=None)
    p = tmp_path / "a.webp"
    p.write_bytes(b"data")
    assert _original_bytes(services, {"full_path": str(p), "result_mime_type": "image/webp"}) \
        == (b"data", "image/webp")
    assert _original_bytes(services, {"full_path": str(p), "mime_type": "image/jpeg",
                                      "result_mime_type": "image/webp"}) \
        == (b"data", "image/jpeg")
    assert _original_bytes(services, {"full_path": None}) is None
