"""``NANOBANANA_COMPAT=0.4``: the 0.4 tool surface on the 0.6 engine (design 10.4, 10.5).

Calls that use the old parameter names still succeed (T7 completion criterion);
the old ``mode``/``file_id``/``system_instruction``/``upload_file``/``show_output_stats``
uses report a deprecation; ``maintenance`` stays gone.
"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastmcp import Client
import pytest

from nanobanana_mcp_server.config.settings import ServerConfig, resolve_compat
from nanobanana_mcp_server.core.exceptions import ConfigurationError
from nanobanana_mcp_server.core.server import NanoBananaMCP
from nanobanana_mcp_server.tools.compat import COMPAT_TOOLS
from tests._fakes import FakeModels, png_bytes, tool_app

from .conftest import REQUESTED_COMPAT

if TYPE_CHECKING:
    from nanobanana_mcp_server.store import ImageStore

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

MODERN = "2026-07-28"
ERAS = [pytest.param("legacy", id="legacy"), pytest.param(MODERN, id="modern")]
SNAPSHOT = Path(__file__).parent / "snapshots" / "tools_list_compat.json"


async def call(server: Any, name: str, args: dict[str, Any], mode: str = MODERN) -> Any:
    async with Client(server, mode=mode) as client:
        return await client.call_tool(name, args, raise_on_error=False)


def error_of(result: Any) -> dict[str, Any]:
    assert result.is_error is True
    return json.loads(result.content[0].text)["error"]


def features(result: Any) -> list[str]:
    return [d["feature"] for d in (result.structured_content or {}).get("deprecations", [])]


def write_png(path: Path, color: tuple[int, int, int] = (1, 2, 3)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png_bytes((10, 10), color))
    return path


def calls_of(models: FakeModels) -> list[dict[str, Any]]:
    return models.calls


def search_tools(config: Any) -> list[Any]:
    return [t for t in (config.tools or []) if t.google_search is not None]


# --- switching ---------------------------------------------------------------------------------


def test_requested_compat_is_04_when_given() -> None:
    if REQUESTED_COMPAT is not None:
        assert resolve_compat(REQUESTED_COMPAT) == "0.4"


@pytest.mark.parametrize(("value", "expected"), [(None, None), ("", None), (" 0.4 ", "0.4")])
def test_resolve_compat(value: str | None, expected: str | None) -> None:
    assert resolve_compat(value) == expected


@pytest.mark.parametrize("value", ["0.5", "true", "0.4.7", "1"])
def test_unknown_compat_value_fails_fast(value: str) -> None:
    with pytest.raises(ConfigurationError, match="NANOBANANA_COMPAT"):
        resolve_compat(value)


def test_from_env_reads_nanobanana_compat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("NANOBANANA_AUTH_METHOD", "api_key")
    monkeypatch.setenv("IMAGE_OUTPUT_DIR", str(tmp_path / "images"))
    monkeypatch.setenv("FASTMCP_TRANSPORT", "stdio")
    monkeypatch.setenv("NANOBANANA_COMPAT", "0.4")
    assert ServerConfig.from_env().compat == "0.4"
    monkeypatch.setenv("NANOBANANA_COMPAT", "")
    assert ServerConfig.from_env().compat is None


@pytest.mark.parametrize("mode", ERAS)
async def test_compat_serves_exactly_the_old_tools(mode: str) -> None:
    server = NanoBananaMCP(ServerConfig(compat="0.4")).server
    async with Client(server, mode=mode) as client:
        names = [t.name for t in await client.list_tools()]
        prompts = await client.list_prompts()
    assert names == sorted(COMPAT_TOOLS) == ["generate_image", "show_output_stats",
                                             "upload_file"]
    assert prompts == []  # the six prompts are gone in compat too (design 3.10)


async def test_compat_tools_list_matches_snapshot() -> None:
    server = NanoBananaMCP(ServerConfig(compat="0.4")).server
    async with Client(server, mode=MODERN) as client:
        raw = await client.list_tools_mcp()
    dumped = raw.model_dump(mode="json", by_alias=True, exclude_none=True)
    rendered = json.dumps({k: v for k, v in dumped.items() if k != "_meta"}, indent=2,
                          ensure_ascii=False, sort_keys=True) + "\n"
    if os.environ.get("UPDATE_SNAPSHOTS") == "1":
        SNAPSHOT.write_text(rendered, encoding="utf-8")
    assert rendered == SNAPSHOT.read_text(encoding="utf-8")
    generate = next(t for t in dumped["tools"] if t["name"] == "generate_image")
    # The 16 parameters of 0.5's generate_image, by their old names.
    assert sorted(generate["inputSchema"]["properties"]) == sorted([
        "prompt", "n", "negative_prompt", "system_instruction", "input_image_path_1",
        "input_image_path_2", "input_image_path_3", "file_id", "mode", "model_tier",
        "resolution", "thinking_level", "enable_grounding", "aspect_ratio", "output_path",
        "return_full_image",
    ])


async def test_remote_profile_ignores_compat() -> None:
    server = NanoBananaMCP(ServerConfig(profile="remote", compat="0.4")).server
    async with Client(server) as client:
        names = [t.name for t in await client.list_tools()]
    assert names == ["delete_images", "edit_image", "generate_image", "layer_image",
                     "list_images", "list_models", "upscale_image"]


# --- generate_image with the old parameter names -------------------------------------------


@pytest.mark.parametrize("mode", ERAS)
async def test_old_style_generate_call_succeeds(compat_app: Any, models: FakeModels,
                                                mode: str) -> None:
    server, _ = compat_app
    result = await call(server, "generate_image", {
        "prompt": "a red cube", "n": 2, "resolution": "high", "model_tier": "nb2",
        "negative_prompt": "blur", "aspect_ratio": "16:9", "enable_grounding": True,
    }, mode)
    assert result.is_error is False
    body = result.structured_content
    assert body["mode"] == "generate"
    assert body["request"]["resolution"] == "1k"  # 'high' always meant 1K
    assert body["request"]["grounding"] is False  # a no-op, as in 0.5
    assert len(body["images"]) == 2 and all(i["image_id"].startswith("img_")
                                            for i in body["images"])
    assert body["file_paths"] == [i["path"] for i in body["images"]]
    assert all(Path(p).is_file() for p in body["file_paths"])
    assert features(result) == []
    assert all(search_tools(c["config"]) == [] for c in calls_of(models))


async def test_one_input_path_in_auto_mode_edits(compat_app: Any, tmp_path: Path) -> None:
    server, _ = compat_app
    src = write_png(tmp_path / "in" / "photo.png")
    result = await call(server, "generate_image", {"prompt": "make it blue",
                                                   "input_image_path_1": str(src)})
    body = result.structured_content
    assert result.is_error is False and body["mode"] == "edit"
    (image,) = body["images"]
    assert image["kind"] == "edited"
    assert image["parent_ids"] == [body["inputs"][0]["image_id"]]
    assert features(result) == []  # mode stayed 'auto'


async def test_three_input_paths_condition_a_generation(compat_app: Any, tmp_path: Path,
                                                        models: FakeModels) -> None:
    server, _ = compat_app
    paths = [write_png(tmp_path / "in" / f"{i}.png", (i, i, i)) for i in range(3)]
    result = await call(server, "generate_image", {
        "prompt": "combine", **{f"input_image_path_{i + 1}": str(p) for i, p in enumerate(paths)},
    })
    body = result.structured_content
    assert body["mode"] == "generate" and len(body["inputs"]) == 3
    assert len(body["images"][0]["parent_ids"]) == 3


async def test_upload_then_edit_by_file_id(compat_app: Any, tmp_path: Path,
                                           store: ImageStore) -> None:
    server, _ = compat_app
    src = write_png(tmp_path / "in" / "photo.png", (7, 8, 9))
    uploaded = await call(server, "upload_file", {"path": str(src), "display_name": "photo"})
    assert uploaded.is_error is False
    file_info = uploaded.structured_content["file"]
    assert file_info["name"] == file_info["image_id"]
    assert file_info["display_name"] == "photo" and file_info["imported"] is True
    assert features(uploaded) == ["upload_file"]
    assert store.get(file_info["image_id"]).kind == "imported"

    edited = await call(server, "generate_image", {"prompt": "bluer", "mode": "edit",
                                                   "file_id": file_info["name"]})
    assert edited.is_error is False
    assert edited.structured_content["images"][0]["parent_ids"] == [file_info["image_id"]]
    assert features(edited) == ["file_id", "mode"]


async def test_files_api_file_id_is_rejected_without_calling_gemini(
    compat_app: Any, models: FakeModels
) -> None:
    server, _ = compat_app
    result = await call(server, "generate_image", {"prompt": "x", "file_id": "files/abc123"})
    err = error_of(result)
    assert err["code"] == "invalid_argument" and "image_id" in err["message"]
    assert features(result) == ["file_id"]
    assert result.structured_content["error"]["code"] == "invalid_argument"
    assert calls_of(models) == []


async def test_system_instruction_goes_into_the_prompt(compat_app: Any,
                                                       models: FakeModels) -> None:
    server, _ = compat_app
    result = await call(server, "generate_image", {"prompt": "a cube",
                                                   "system_instruction": "moody lighting"})
    assert result.is_error is False
    sent = str(calls_of(models)[0]["contents"])
    assert "a cube" in sent and "moody lighting" in sent
    assert features(result) == ["system_instruction"]


async def test_return_full_image_inlines_the_original(compat_app: Any) -> None:
    server, _ = compat_app
    result = await call(server, "generate_image", {"prompt": "x", "return_full_image": True})
    image = result.content[-1]
    assert image.mime_type == "image/png"
    assert base64.b64decode(image.data).startswith(b"\x89PNG")


async def test_output_path_still_writes_the_copy(compat_app: Any, tmp_path: Path) -> None:
    server, _ = compat_app
    target = tmp_path / "user" / "out.png"
    target.parent.mkdir()
    result = await call(server, "generate_image", {"prompt": "x", "output_path": str(target)})
    body = result.structured_content
    assert target.is_file() and body["images"][0]["output_file"] == str(target)
    assert body["file_paths"] == [str(target)]


async def test_values_0_5_ignored_are_adjusted_with_a_warning(compat_app: Any) -> None:
    server, _ = compat_app
    result = await call(server, "generate_image", {
        "prompt": "x", "model_tier": "flash", "resolution": "4k", "thinking_level": "high",
    })
    assert result.is_error is False
    body = result.structured_content
    assert body["model"]["tier"] == "flash" and body["request"]["resolution"] == "1k"
    assert body["request"]["thinking_level"] is None
    assert any("maximum" in w for w in body["warnings"])
    assert any("thinking_level is ignored" in w for w in body["warnings"])


async def test_unknown_thinking_level_becomes_high_as_in_0_5(compat_app: Any) -> None:
    server, _ = compat_app
    result = await call(server, "generate_image", {"prompt": "x", "model_tier": "nb2",
                                                   "thinking_level": "maximum"})
    body = result.structured_content
    assert body["request"]["thinking_level"] == "high"
    assert any("used 'high'" in w for w in body["warnings"])


@pytest.mark.parametrize(("args", "fragment"), [
    ({"mode": "bogus"}, "mode must be"),
    ({"mode": "edit"}, "Edit mode requires"),
    ({"resolution": "8k"}, "resolution must be"),
])
async def test_bad_old_values_are_invalid_argument(compat_app: Any, models: FakeModels,
                                                   args: dict, fragment: str) -> None:
    server, _ = compat_app
    result = await call(server, "generate_image", {"prompt": "x", **args})
    err = error_of(result)
    assert err["code"] == "invalid_argument" and fragment in err["message"]
    assert calls_of(models) == []


async def test_negative_prompt_on_an_edit_is_reported(compat_app: Any, tmp_path: Path) -> None:
    server, _ = compat_app
    src = write_png(tmp_path / "in" / "a.png")
    result = await call(server, "generate_image", {"prompt": "x", "input_image_path_1": str(src),
                                                   "negative_prompt": "blur"})
    assert "negative_prompt is ignored when editing." in result.structured_content["warnings"]


# --- upload_file and show_output_stats ---------------------------------------------------------


@pytest.mark.parametrize(("path", "code"), [
    ("../not-allowed.png", "source_not_allowed"),
    ("/etc/hosts", "source_not_allowed"),
])
async def test_upload_of_a_rejected_path_is_an_error_with_the_notice(
    compat_app: Any, path: str, code: str
) -> None:
    server, _ = compat_app
    result = await call(server, "upload_file", {"path": path})
    assert error_of(result)["code"] == code
    assert features(result) == ["upload_file"]


async def test_upload_and_stats_without_a_store(tmp_path: Path) -> None:
    server, _ = tool_app(tmp_path, store=None, compat="0.4")
    src = write_png(tmp_path / "in" / "a.png")
    uploaded = await call(server, "upload_file", {"path": str(src)})
    stats = await call(server, "show_output_stats", {})
    assert "unavailable" in error_of(uploaded)["message"]
    assert "unavailable" in error_of(stats)["message"]
    assert features(uploaded) == ["upload_file"] and features(stats) == ["show_output_stats"]


async def test_show_output_stats_reports_the_store(compat_app: Any, store: ImageStore) -> None:
    server, _ = compat_app
    empty = await call(server, "show_output_stats", {})
    assert empty.structured_content["total_images"] == 0
    for _ in range(2):
        await call(server, "generate_image", {"prompt": "a cube"})
    stats = await call(server, "show_output_stats", {})
    body = stats.structured_content
    assert stats.is_error is False
    assert body["output_directory"] == str(store.root)
    assert body["total_images"] == 2
    assert body["total_size_bytes"] == sum(store.get(i).size_bytes
                                           for i in body["recent_image_ids"])
    assert len(body["recent_images"]) == 2
    assert features(stats) == ["show_output_stats"]


async def test_upload_never_fetches_a_url_even_when_https_sources_are_on(
    tmp_path: Path, store: ImageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # R-T-P11-008 P3-3: upload_file is a local import (openWorldHint false).
    import socket

    def no_network(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("upload_file resolved a host name")

    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    server, _ = tool_app(tmp_path, store=store, compat="0.4", allow_https_sources=True)
    result = await call(server, "upload_file", {"path": "https://images.example/a.png"})
    assert error_of(result)["code"] == "source_not_allowed"
    assert features(result) == ["upload_file"]
    assert store.usage() == (0, 0)
