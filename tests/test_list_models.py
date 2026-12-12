"""``list_models`` and ``nanobanana://models`` (design 3.6, 7.3) on fake Gemini models.

Probes go to a fake ``client.aio.models`` (``get``/``list``); nothing opens a
network connection, and every store lives in tmp_path.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import json
from typing import TYPE_CHECKING, Any

from fastmcp import Client
from google.genai import errors as genai_errors
import pytest

from nanobanana_mcp_server.core.server import NanoBananaMCP
from nanobanana_mcp_server.models import ModelStatusBook, list_models_payload, load_registry
from nanobanana_mcp_server.store import ImageStore
from nanobanana_mcp_server.tools.list_models import models_payload
from tests._fakes import RegistryModels, fake_registry_services

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

NB2_GA, NB2_PREVIEW = "gemini-3.1-flash-image", "gemini-3.1-flash-image-preview"
PRO_GA, PRO_PREVIEW = "gemini-3-pro-image", "gemini-3-pro-image-preview"
FLASH = "gemini-2.5-flash-image"
NB3 = "gemini-nano-banana-3"
ALL_IDS = [NB2_GA, NB2_PREVIEW, NB3, PRO_GA, PRO_PREVIEW, FLASH]


def run(coro: Any) -> Any:
    return asyncio.run(coro)


@pytest.fixture
def store(tmp_path: Path):
    s = ImageStore(tmp_path / "store", clock=lambda: datetime(2026, 12, 1, tzinfo=UTC))
    yield s
    s.close()


def tier(payload: dict[str, Any], name: str) -> dict[str, Any]:
    return next(t for t in payload["tiers"] if t["tier"] == name)


def statuses(payload: dict[str, Any], name: str) -> dict[str, tuple[str, str | None]]:
    return {c["model_id"]: (c["status"], c["source"]) for c in tier(payload, name)["candidates"]}


def test_cached_listing_makes_no_call_and_matches_the_design_shape(tmp_path: Path, store) -> None:
    models = RegistryModels()
    services = fake_registry_services(tmp_path, models, store=store)
    payload = run(models_payload(services, refresh=False))

    assert models.probed == [] and models.list_calls == 0 and models.calls == []
    assert payload["source"] == "cached"
    assert payload["default_tier"] == "nb2"
    assert payload["discovered_unmapped"] == []
    nb2 = tier(payload, "nb2")
    assert nb2["model_id"] == NB2_GA
    assert nb2["display_name"].startswith("Nano Banana 2")
    assert nb2["max_resolution"] == "4k"
    assert nb2["supports"] == {"thinking": True, "grounding": True, "extreme_aspect": True,
                               "background": False, "custom_size": False, "image_search": True,
                               "mask": False}
    assert nb2["max_reference_images"] == 3
    assert nb2["price_usd"] == {"1k": 0.067, "2k": 0.101, "4k": 0.151}
    assert nb2["candidates"] == [
        {"model_id": NB2_GA, "status": "unknown", "checked_at": None, "source": None},
        {"model_id": NB2_PREVIEW, "status": "unknown", "checked_at": None, "source": None},
    ]
    nb3 = tier(payload, "nb3")
    assert nb3["model_id"] == "gemini-nano-banana-3"
    assert nb3["family"] == "nb3" and nb3["max_resolution"] == "8k"
    assert all(nb3["supports"].values()) and nb3["max_reference_images"] == 14
    assert nb3["price_usd"] == {"1k": 0.0336, "2k": 0.0504, "4k": 0.113, "8k": 0.3402}
    assert [t["tier"] for t in payload["tiers"]] == ["nb2", "nb3", "pro", "flash"]


def test_listing_reflects_generation_results(tmp_path: Path, store) -> None:
    services = fake_registry_services(tmp_path, RegistryModels(missing={NB2_GA}), store=store)
    run(services.engine.generate(tier="nb2", prompt="x"))
    payload = run(models_payload(services))
    assert tier(payload, "nb2")["model_id"] == NB2_PREVIEW
    assert statuses(payload, "nb2") == {
        NB2_GA: ("unavailable", "generate"),
        NB2_PREVIEW: ("available", "generate"),
    }
    assert tier(payload, "nb2")["candidates"][0]["checked_at"] == "2026-12-01T00:00:00Z"


def test_refresh_probes_each_candidate_and_reports_unmapped_image_models(
    tmp_path: Path, store
) -> None:
    models = RegistryModels(
        existing={NB2_GA, PRO_GA, FLASH},
        listed=[NB2_GA, NB2_PREVIEW, "gemini-nano-banana-2.1", "gemini-3.1-flash-lite-image",
                "imagen-4.0-generate-001", "gemini-2.5-flash"],
    )
    services = fake_registry_services(tmp_path, models, store=store)
    payload = run(models_payload(services, refresh=True))

    assert payload["source"] == "live"
    assert sorted(models.probed) == sorted(ALL_IDS)
    assert models.list_calls == 1
    assert payload["discovered_unmapped"] == [
        "gemini-3.1-flash-lite-image", "gemini-nano-banana-2.1"
    ]
    assert statuses(payload, "nb2") == {
        NB2_GA: ("available", "probe"),
        NB2_PREVIEW: ("available", "probe"),  # models.get said 404, but ListModels has it
    }
    assert statuses(payload, "pro")[PRO_PREVIEW] == ("unavailable", "probe")

    # A later cached read shows the same, without calling Gemini again.
    models.probed.clear()
    cached = run(models_payload(services))
    assert cached["source"] == "cached" and models.probed == []
    assert cached["discovered_unmapped"] == payload["discovered_unmapped"]
    assert statuses(cached, "pro")[PRO_PREVIEW] == ("unavailable", "probe")


def test_gemini_nano_banana_ids_count_as_unmapped_image_models() -> None:
    from nanobanana_mcp_server.models import looks_like_image_model

    assert looks_like_image_model("gemini-4-flash-image-preview")
    assert looks_like_image_model("gemini-nano-banana-2.1")
    assert not looks_like_image_model("imagen-4.0-generate-001")
    assert not looks_like_image_model("gemini-2.5-flash")


def test_a_probe_never_blocks_a_candidate(tmp_path: Path, store) -> None:
    models = RegistryModels(existing=set())  # models.get says 404 for every ID
    services = fake_registry_services(tmp_path, models, store=store)
    run(models_payload(services, refresh=True))
    result = run(services.engine.generate(tier="nb2", prompt="x"))
    assert models.models_called() == [NB2_GA]  # tried first anyway
    assert result.fallback_from is None
    # ...and the real call result replaces the probe's guess.
    assert ModelStatusBook.for_store(store).get(NB2_GA).source == "generate"


def test_a_probe_does_not_overwrite_a_real_call_result(tmp_path: Path, store) -> None:
    models = RegistryModels(missing={NB2_GA}, existing=set(ALL_IDS))
    services = fake_registry_services(tmp_path, models, store=store)
    run(services.engine.generate(tier="nb2", prompt="x"))
    payload = run(models_payload(services, refresh=True))
    assert statuses(payload, "nb2")[NB2_GA] == ("unavailable", "generate")
    assert tier(payload, "nb2")["model_id"] == NB2_PREVIEW


@pytest.mark.parametrize(
    "error",
    [
        genai_errors.ClientError(
            401, {"error": {"code": 401, "message": "bad key", "status": "UNAUTHENTICATED"}}
        ),
        ConnectionError("offline"),
    ],
)
def test_failed_refresh_is_static_unknown_and_does_not_affect_generation(
    tmp_path: Path, store, error: Exception
) -> None:
    models = RegistryModels(probe_error=error)
    services = fake_registry_services(tmp_path, models, store=store)
    payload = run(models_payload(services, refresh=True))

    assert payload["source"] == "static"
    assert all(c["status"] == "unknown" for t in payload["tiers"] for c in t["candidates"])
    assert payload["discovered_unmapped"] == []
    assert store.state.get_model_status(NB2_GA) is None  # nothing written

    result = run(services.engine.generate(tier="nb2", prompt="x"))
    assert result.model_id == NB2_GA and len(result.images) == 1


def test_failed_refresh_still_shows_real_call_results(tmp_path: Path, store) -> None:
    models = RegistryModels(missing={NB2_GA})
    services = fake_registry_services(tmp_path, models, store=store)
    run(services.engine.generate(tier="nb2", prompt="x"))
    models.probe_error = ConnectionError("offline")
    payload = run(models_payload(services, refresh=True))
    assert payload["source"] == "static"
    assert statuses(payload, "nb2")[NB2_GA] == ("unavailable", "generate")


def test_a_hanging_probe_times_out_to_static(store) -> None:
    class Hanging:
        async def probe_model(self, model_id: str) -> bool:
            await asyncio.sleep(10)
            return True

        async def list_model_ids(self) -> list[str]:
            return []

    payload = run(list_models_payload(
        load_registry({}), ModelStatusBook.for_store(store), Hanging(), refresh=True, timeout=0.01
    ))
    assert payload["source"] == "static"


def test_without_a_store_the_listing_is_static(tmp_path: Path) -> None:
    services = fake_registry_services(tmp_path, RegistryModels())
    payload = run(models_payload(services))
    assert payload["source"] == "static"
    assert tier(payload, "pro")["model_id"] == PRO_GA

    live = run(models_payload(services, refresh=True))  # nothing to persist into
    assert live["source"] == "live"
    assert statuses(live, "nb2")[NB2_GA] == ("unavailable", "probe")


def test_env_pinned_tier_is_listed_as_pinned(tmp_path: Path, store) -> None:
    services = fake_registry_services(
        tmp_path, RegistryModels(), store=store, environ={"NANOBANANA_PRO_MODEL": "my-pro"}
    )
    pro = tier(run(models_payload(services)), "pro")
    assert pro["pinned_by"] == "NANOBANANA_PRO_MODEL"
    assert pro["model_id"] == "my-pro"
    assert [c["model_id"] for c in pro["candidates"]] == ["my-pro"]


def test_refresh_without_any_client_is_static(store) -> None:
    payload = run(list_models_payload(
        load_registry({}), ModelStatusBook.for_store(store), None, refresh=True
    ))
    assert payload["source"] == "static"


# --- through the MCP protocol ----------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["2026-07-28", "legacy"])
async def test_list_models_tool_and_resource_over_mcp(tmp_path: Path, store, mode: str) -> None:
    models = RegistryModels(existing=set(ALL_IDS), listed=["gemini-4-flash-image-preview"])
    services = fake_registry_services(tmp_path, models, store=store)
    server = NanoBananaMCP(services.server_config, services).server
    async with Client(server, mode=mode) as client:
        tools = {t.name: t for t in await client.list_tools()}
        tool = tools["list_models"]
        assert tool.input_schema["properties"]["refresh"]["default"] is False
        assert tool.annotations.readOnlyHint is True

        cached = await client.call_tool("list_models", {})
        assert cached.structured_content["source"] == "cached"
        assert models.probed == []

        live = await client.call_tool("list_models", {"refresh": True})
        assert live.structured_content["source"] == "live"
        assert live.structured_content["discovered_unmapped"] == ["gemini-4-flash-image-preview"]
        assert "gemini-4-flash-image-preview" in live.content[0].text

        contents = await client.read_resource("nanobanana://models")
        body = json.loads(contents[0].text)
        assert body["source"] == "cached"
        assert body["discovered_unmapped"] == ["gemini-4-flash-image-preview"]
        assert body["tiers"] == live.structured_content["tiers"]


@pytest.mark.asyncio
async def test_models_resource_is_public_for_an_hour(tmp_path: Path, store) -> None:
    # R-T-P11-006 P2-1 / design 3.9: the same for every caller, cacheable for 1 hour.
    services = fake_registry_services(tmp_path, RegistryModels(), store=store)
    server = NanoBananaMCP(services.server_config, services).server
    async with Client(server, mode="2026-07-28") as client:
        result = await client.read_resource_mcp("nanobanana://models")
    raw = result.model_dump(by_alias=True, exclude_none=True)
    assert (raw["cacheScope"], raw["ttlMs"]) == ("public", 3_600_000)
    assert raw["contents"][0]["mimeType"] == "application/json"
    assert json.loads(raw["contents"][0]["text"])["source"] == "cached"
    async with Client(server, mode="legacy") as client:
        legacy = await client.read_resource_mcp("nanobanana://models")
    assert legacy.model_dump(by_alias=True, exclude_none=True).get("ttlMs", 0) == 0


def test_refresh_updates_a_generate_unavailable_record_older_than_the_ttl(
    tmp_path: Path,
) -> None:
    from datetime import timedelta

    now = [datetime(2026, 12, 1, tzinfo=UTC)]
    store = ImageStore(tmp_path / "store", clock=lambda: now[0])
    try:
        models = RegistryModels(missing={NB2_GA}, existing=set(ALL_IDS))
        services = fake_registry_services(tmp_path, models, store=store)
        run(services.engine.generate(tier="nb2", prompt="x"))  # 404 on NB2_GA is recorded
        assert statuses(run(models_payload(services, refresh=True)), "nb2")[NB2_GA] == (
            "unavailable", "generate")  # inside the hour the call result stands

        now[0] += timedelta(hours=1, minutes=1)
        models.missing.clear()  # the model now exists
        payload = run(models_payload(services, refresh=True))
        assert tier(payload, "nb2")["model_id"] == NB2_GA  # tried again...
        assert statuses(payload, "nb2")[NB2_GA] == ("available", "probe")  # ...and shown so
    finally:
        store.close()
