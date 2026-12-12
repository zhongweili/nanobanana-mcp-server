"""ImageEngine and GeminiClient on fake Gemini models: concurrency, retries, blocks, lifespan.

Gemini is faked at ``client.aio.models`` (tests/_fakes.py); the retry loop's sleep
and clock are fakes too, so backoff is asserted exactly and nothing waits.
Every store lives in ``tmp_path``.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import sqlite3
import time
from typing import Any

from fastmcp import Client
from google.genai import errors as genai_errors
import httpx2
import pytest

from nanobanana_mcp_server.config.settings import (
    FlashImageConfig,
    ModelTier,
    NanoBanana2Config,
    ProImageConfig,
    ServerConfig,
)
from nanobanana_mcp_server.core.exceptions import (
    GeminiCallError,
    NoImageReturnedError,
    RateLimitedError,
    SafetyBlockedError,
    UpstreamServerError,
    UpstreamTimeoutError,
)
from nanobanana_mcp_server.core.server import NanoBananaMCP
from nanobanana_mcp_server.engine import ImageEngine, InputImage
from nanobanana_mcp_server.services.gemini_client import RetryPolicy
from nanobanana_mcp_server.store import ImageStore
from tests._fakes import (
    FakeModels,
    RecordingSleep,
    blocked_response,
    fake_gemini_client,
    fake_services,
    image_response,
    models_of,
    png_bytes,
)

pytestmark = pytest.mark.unit


def api_error(code: int, status: str = "ERR") -> genai_errors.APIError:
    cls = genai_errors.ServerError if code >= 500 else genai_errors.ClientError
    return cls(code, {"error": {"code": code, "message": f"boom {code}", "status": status}})


def colored(i: int) -> bytes:
    return png_bytes((8, 8), (10 * i, 20, 30))


def engine_for(models: FakeModels, tmp_path: Path, **kw: Any) -> ImageEngine:
    client = fake_gemini_client(NanoBanana2Config(), models, policy=kw.pop("policy", None),
                                sleep=kw.pop("sleep", None))
    return ImageEngine({ModelTier.NB2: client}, output_dir=str(tmp_path / "out"), **kw)


def run(coro):
    return asyncio.run(coro)


# --- concurrency and ordering ---------------------------------------------------------


def test_n_requests_run_concurrently_and_keep_request_order(tmp_path: Path) -> None:
    in_flight = 0
    peak = 0
    started: list[int] = []

    async def scripted(i: int, delay: float):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        started.append(i)
        await asyncio.sleep(delay)
        in_flight -= 1
        return image_response(colored(i))

    # Later requests finish first; results must still follow request order.
    models = FakeModels([lambda i=i: scripted(i, 0.04 - 0.01 * i) for i in range(4)])
    engine = engine_for(models, tmp_path)
    result = run(engine.generate(tier=ModelTier.NB2, prompt="x", n=4))

    assert peak == 4
    assert len(models.calls) == 4
    assert [m["response_index"] for m in result.metadata] == [1, 2, 3, 4]
    stored = [Path(m["full_path"]).read_bytes() for m in result.metadata]
    assert stored == [colored(i) for i in range(4)]
    assert result.errors == []


def test_max_concurrency_bounds_requests_in_flight(tmp_path: Path) -> None:
    in_flight = 0
    peak = 0

    async def slow():
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return image_response(png_bytes())

    models = FakeModels(default=slow)
    engine = engine_for(models, tmp_path, max_concurrency=2)
    result = run(engine.generate(tier=ModelTier.NB2, prompt="x", n=4))
    assert peak == 2
    assert len(result.images) == 4


def test_one_failed_request_does_not_sink_the_others(tmp_path: Path) -> None:
    models = FakeModels(
        [image_response(colored(1)), api_error(400, "INVALID_ARGUMENT"), image_response(colored(3))]
    )
    engine = engine_for(models, tmp_path)
    result = run(engine.generate(tier=ModelTier.NB2, prompt="x", n=3))

    assert [m["response_index"] for m in result.metadata] == [1, 3]
    assert [Path(m["full_path"]).read_bytes() for m in result.metadata] == [colored(1), colored(3)]
    assert len(result.errors) == 1 and isinstance(result.errors[0], GeminiCallError)
    assert result.requested == 3


def test_every_request_failing_raises_the_first_error(tmp_path: Path) -> None:
    models = FakeModels([blocked_response("SAFETY"), api_error(400)])
    engine = engine_for(models, tmp_path)
    with pytest.raises(SafetyBlockedError):
        run(engine.generate(tier=ModelTier.NB2, prompt="x", n=2))
    assert not (tmp_path / "out").exists() or not list((tmp_path / "out").iterdir())


def test_multiple_images_in_one_response_keep_their_order(tmp_path: Path) -> None:
    models = FakeModels([image_response(colored(1), colored(2))])
    engine = engine_for(models, tmp_path)
    result = run(engine.generate(tier=ModelTier.NB2, prompt="x", n=1))
    assert [(m["response_index"], m["image_index"]) for m in result.metadata] == [(1, 1), (1, 2)]


# --- retries -----------------------------------------------------------------------------


def test_429_is_retried_with_backoff_then_succeeds(tmp_path: Path) -> None:
    sleep = RecordingSleep()
    models = FakeModels([api_error(429, "RESOURCE_EXHAUSTED"), image_response(png_bytes())])
    engine = engine_for(models, tmp_path, sleep=sleep)
    result = run(engine.generate(tier=ModelTier.NB2, prompt="x"))
    assert len(result.images) == 1
    assert len(models.calls) == 2
    assert sleep.delays == [1.0]


@pytest.mark.parametrize("code", [500, 502, 503, 504])
def test_5xx_is_retried_and_backoff_is_capped(tmp_path: Path, code: int) -> None:
    sleep = RecordingSleep()
    policy = RetryPolicy(max_attempts=5, base_delay=1.0, max_delay=3.0, jitter=0.0)
    models = FakeModels(default=lambda: api_error(code, "UNAVAILABLE"))
    engine = engine_for(models, tmp_path, sleep=sleep, policy=policy)
    with pytest.raises(UpstreamServerError) as exc:
        run(engine.generate(tier=ModelTier.NB2, prompt="x"))
    assert len(models.calls) == 5
    assert sleep.delays == [1.0, 2.0, 3.0, 3.0]  # exponential, capped at max_delay
    assert exc.value.retryable and exc.value.status == code


def test_default_policy_makes_at_most_two_retries(tmp_path: Path) -> None:
    sleep = RecordingSleep()
    models = FakeModels(default=lambda: api_error(503))
    engine = engine_for(models, tmp_path, sleep=sleep, policy=RetryPolicy(jitter=0.0))
    with pytest.raises(UpstreamServerError):
        run(engine.generate(tier=ModelTier.NB2, prompt="x"))
    assert len(models.calls) == 3
    assert sleep.delays == [1.0, 2.0]


def test_total_time_limit_stops_retrying(tmp_path: Path) -> None:
    sleep = RecordingSleep()
    policy = RetryPolicy(max_attempts=10, base_delay=1.0, max_delay=8.0, total_timeout=2.5,
                         jitter=0.0)
    models = FakeModels(default=lambda: api_error(429))
    engine = engine_for(models, tmp_path, sleep=sleep, policy=policy)
    with pytest.raises(RateLimitedError):
        run(engine.generate(tier=ModelTier.NB2, prompt="x"))
    # Waited 1s; the next wait (2s) would end past the 2.5s limit, so it stops.
    assert sleep.delays == [1.0]
    assert len(models.calls) == 2


def test_jitter_stays_within_its_bound() -> None:
    policy = RetryPolicy(base_delay=1.0, max_delay=8.0, jitter=0.1)
    assert policy.delay(1, 0.0) == 1.0
    assert policy.delay(1, 1.0) == pytest.approx(1.1)
    assert policy.delay(10, 1.0) == pytest.approx(8.8)


@pytest.mark.parametrize("code", [400, 401, 403, 404])
def test_non_retryable_errors_fail_immediately(tmp_path: Path, code: int) -> None:
    sleep = RecordingSleep()
    models = FakeModels(default=lambda: api_error(code))
    engine = engine_for(models, tmp_path, sleep=sleep)
    with pytest.raises(GeminiCallError) as exc:
        run(engine.generate(tier=ModelTier.NB2, prompt="x"))
    assert len(models.calls) == 1
    assert sleep.delays == []
    assert exc.value.retryable is False
    assert "test-key" not in str(exc.value)


def test_timeouts_are_not_retried(tmp_path: Path) -> None:
    sleep = RecordingSleep()
    models = FakeModels(default=lambda: httpx2.ReadTimeout("slow"))
    engine = engine_for(models, tmp_path, sleep=sleep)
    with pytest.raises(UpstreamTimeoutError):
        run(engine.generate(tier=ModelTier.NB2, prompt="x"))
    assert len(models.calls) == 1 and sleep.delays == []


def test_total_time_limit_bounds_a_hanging_call(tmp_path: Path) -> None:
    async def hang():
        await asyncio.sleep(10)

    client = fake_gemini_client(NanoBanana2Config(), FakeModels(default=hang),
                                policy=RetryPolicy(total_timeout=0.05))
    client._clock = time.monotonic  # real clock: asyncio.timeout uses it
    engine = ImageEngine({ModelTier.NB2: client}, output_dir=str(tmp_path / "out"))
    with pytest.raises(UpstreamTimeoutError):
        run(engine.generate(tier=ModelTier.NB2, prompt="x"))


# --- safety blocks and finish_reason ---------------------------------------------------


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(blocked_response("SAFETY"), id="prompt-blocked"),
        pytest.param(blocked_response("PROHIBITED_CONTENT"), id="prompt-prohibited"),
        pytest.param(image_response(finish_reason="IMAGE_SAFETY"), id="image-safety"),
        pytest.param(image_response(png_bytes(), finish_reason="SAFETY"), id="safety-with-image"),
    ],
)
def test_safety_blocks_raise_safety_blocked(tmp_path: Path, response: Any) -> None:
    sleep = RecordingSleep()
    engine = engine_for(FakeModels([response]), tmp_path, sleep=sleep)
    with pytest.raises(SafetyBlockedError) as exc:
        run(engine.generate(tier=ModelTier.NB2, prompt="x"))
    assert exc.value.code == "safety_blocked" and exc.value.reason
    assert sleep.delays == []  # never retried


@pytest.mark.parametrize(
    ("response", "finish", "text"),
    [
        (image_response(finish_reason="MAX_TOKENS"), "MAX_TOKENS", None),
        (image_response(finish_reason="IMAGE_OTHER"), "IMAGE_OTHER", None),
        (image_response(finish_reason="NO_IMAGE"), "NO_IMAGE", None),
        (image_response(finish_reason="STOP", text="I cannot draw that."), "STOP",
         "I cannot draw that."),
        (type("R", (), {"prompt_feedback": None, "candidates": []})(), None, None),
    ],
)
def test_abnormal_finish_is_an_error_not_an_empty_result(
    tmp_path: Path, response: Any, finish: str | None, text: str | None
) -> None:
    engine = engine_for(FakeModels([response]), tmp_path)
    with pytest.raises(NoImageReturnedError) as exc:
        run(engine.generate(tier=ModelTier.NB2, prompt="x"))
    assert exc.value.finish_reason == finish
    if text:
        assert text in str(exc.value)


def test_finish_reason_enum_values_are_understood(tmp_path: Path) -> None:
    from google.genai import types as gx

    ok = engine_for(FakeModels([image_response(png_bytes(), finish_reason=gx.FinishReason.STOP)]),
                    tmp_path)
    assert len(run(ok.generate(tier=ModelTier.NB2, prompt="x")).images) == 1
    blocked = engine_for(
        FakeModels([image_response(finish_reason=gx.FinishReason.IMAGE_PROHIBITED_CONTENT)]),
        tmp_path,
    )
    with pytest.raises(SafetyBlockedError):
        run(blocked.generate(tier=ModelTier.NB2, prompt="x"))


# --- request mapping ---------------------------------------------------------------------


def test_system_instruction_goes_into_the_config_field(tmp_path: Path) -> None:
    services = fake_services(tmp_path)
    for tier in (ModelTier.FLASH, ModelTier.PRO, ModelTier.NB2):
        run(services.engine.generate(tier=tier, prompt="a cube", system_instruction="moody"))
        call = models_of(services, tier).calls[-1]
        assert call["config"].system_instruction == "moody"
        assert "moody" not in [c for c in call["contents"] if isinstance(c, str)]


def test_no_system_instruction_leaves_the_field_empty(tmp_path: Path) -> None:
    services = fake_services(tmp_path)
    run(services.engine.generate(tier=ModelTier.NB2, prompt="a cube", enable_grounding=False))
    call = models_of(services, ModelTier.NB2).calls[-1]
    assert call["config"].system_instruction is None
    # The old prompt-prefix grounding hint is gone; grounding is a real tool now.
    assert all("real-world knowledge" not in str(c) for c in call["contents"])


@pytest.mark.parametrize(
    ("tier", "enabled", "expect_search"),
    [
        (ModelTier.NB2, True, True),
        (ModelTier.PRO, True, True),
        (ModelTier.NB2, False, False),
        (ModelTier.PRO, False, False),
        (ModelTier.FLASH, True, False),  # Flash has no grounding support
    ],
)
def test_enable_grounding_passes_the_google_search_tool(
    tmp_path: Path, tier: ModelTier, enabled: bool, expect_search: bool
) -> None:
    services = fake_services(tmp_path)
    result = run(services.engine.generate(tier=tier, prompt="x", enable_grounding=enabled))
    config = models_of(services, tier).calls[-1]["config"]
    tools = config.tools or []
    assert bool([t for t in tools if t.google_search is not None]) is expect_search
    if tier != ModelTier.FLASH:
        assert result.metadata[0]["grounding_enabled"] is expect_search


def test_tier_parameter_mapping(tmp_path: Path) -> None:
    services = fake_services(tmp_path)
    run(services.engine.generate(tier=ModelTier.PRO, prompt="x", resolution="4k",
                                 thinking_level="high", aspect_ratio="16:9"))
    run(services.engine.generate(tier=ModelTier.NB2, prompt="x", resolution="2k",
                                 thinking_level="low"))
    run(services.engine.generate(tier=ModelTier.FLASH, prompt="x", resolution="4k",
                                 negative_prompt="blur"))
    pro = models_of(services, ModelTier.PRO).calls[-1]
    nb2 = models_of(services, ModelTier.NB2).calls[-1]
    flash = models_of(services, ModelTier.FLASH).calls[-1]
    assert pro["model"] == ProImageConfig().model_name
    assert pro["config"].image_config.image_size == "4K"
    assert pro["config"].thinking_config is None
    assert nb2["config"].image_config.image_size == "2K"
    assert nb2["config"].thinking_config.thinking_level.name == "LOW"
    assert flash["model"] == FlashImageConfig().model_name
    assert flash["config"].image_config is None  # Flash takes no resolution
    assert flash["contents"][-1] == "x\n\nConstraints (avoid): blur"


def test_pro_rejects_extreme_aspect_ratio_before_calling(tmp_path: Path) -> None:
    from nanobanana_mcp_server.core.exceptions import ValidationError

    services = fake_services(tmp_path)
    with pytest.raises(ValidationError):
        run(services.engine.generate(tier=ModelTier.PRO, prompt="x", aspect_ratio="8:1"))
    assert models_of(services, ModelTier.PRO).calls == []


def test_edit_sends_image_then_instruction(tmp_path: Path) -> None:
    services = fake_services(tmp_path)
    src = png_bytes((16, 16))
    result = run(services.engine.edit(tier=ModelTier.NB2, instruction="add a hat",
                                      source=InputImage(data=src, mime_type="image/png")))
    call = models_of(services, ModelTier.NB2).calls[-1]
    assert call["contents"][0].inline_data.data == src
    assert call["contents"][1].startswith("add a hat")
    assert result.metadata[0]["type"] == "edit"


# --- cancellation --------------------------------------------------------------------------


def test_cancelling_generate_cancels_every_request_and_writes_nothing(tmp_path: Path) -> None:
    started = 0
    cancelled = 0

    async def hang():
        nonlocal started, cancelled
        started += 1
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled += 1
            raise

    engine = engine_for(FakeModels(default=hang), tmp_path)

    async def scenario():
        task = asyncio.create_task(engine.generate(tier=ModelTier.NB2, prompt="x", n=3))
        while started < 3:
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(scenario())
    assert (started, cancelled) == (3, 3)
    assert not (tmp_path / "out").exists()


def test_cancelling_during_backoff_stops_retrying(tmp_path: Path) -> None:
    models = FakeModels(default=lambda: api_error(503))
    client = fake_gemini_client(NanoBanana2Config(), models, policy=RetryPolicy(base_delay=10))
    client._sleep = asyncio.sleep  # a real, cancellable wait
    engine = ImageEngine({ModelTier.NB2: client}, output_dir=str(tmp_path / "out"))

    async def scenario():
        task = asyncio.create_task(engine.generate(tier=ModelTier.NB2, prompt="x"))
        while not models.calls:
            await asyncio.sleep(0)
        await asyncio.sleep(0.01)  # now inside the 10s backoff
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(scenario())
    assert len(models.calls) == 1


# --- handles ---------------------------------------------------------------------------------


def test_images_get_handles_in_the_store(tmp_path: Path) -> None:
    store = ImageStore(tmp_path / "out")
    try:
        services = fake_services(tmp_path, store=store)
        result = run(services.engine.generate(tier=ModelTier.NB2, prompt="x", n=2))
        for meta in result.metadata:
            rec = store.get(meta["image_id"])
            assert rec is not None and meta["uri"] == rec.uri
            assert rec.storage_key == Path(meta["full_path"]).name  # registered in place
    finally:
        store.close()


def test_without_a_store_images_are_still_written(tmp_path: Path) -> None:
    services = fake_services(tmp_path, store=None)
    result = run(services.engine.generate(tier=ModelTier.NB2, prompt="x"))
    assert Path(result.metadata[0]["full_path"]).is_file()
    assert result.metadata[0]["image_id"] is None and result.metadata[0]["uri"] is None


# --- lifespan: injection, purge task, shutdown --------------------------------------------------


def test_lifespan_opens_store_runs_purge_and_closes_it(tmp_path: Path) -> None:
    purges: list[int] = []
    opened: list[ImageStore] = []

    def opener() -> ImageStore:
        store = ImageStore(tmp_path / "root")
        real = store.purge_expired

        def counting() -> int:
            purges.append(1)
            return real()

        store.purge_expired = counting  # type: ignore[method-assign]
        opened.append(store)
        return store

    services = fake_services(tmp_path)
    services.store_opener = opener
    services.purge_interval = 0.01

    async def scenario():
        async with services.running():
            assert services.store is opened[-1] and services.engine.store is opened[-1]
            while len(purges) < 3:  # at start, then every interval
                await asyncio.sleep(0.005)
            task = services._purge_task
            assert task is not None and not task.done()
        assert task.cancelled()
        assert services.store is None and services.engine.store is None

    run(scenario())
    with pytest.raises(sqlite3.ProgrammingError):  # connection closed on exit
        opened[0].state.journal_mode()

    run(scenario())  # a second lifespan reopens a fresh store
    assert len(opened) == 2


def test_lifespan_keeps_a_caller_supplied_store_open(tmp_path: Path) -> None:
    store = ImageStore(tmp_path / "root")
    services = fake_services(tmp_path, store=store)

    async def scenario():
        async with services.running():
            pass

    run(scenario())
    assert services.store is store
    assert store.state.journal_mode() == "wal"
    store.close()


def test_store_open_failure_leaves_generation_working(tmp_path: Path) -> None:
    def broken() -> ImageStore:
        raise OSError("disk full")

    services = fake_services(tmp_path)
    services.store_opener = broken

    async def scenario():
        async with services.running():
            return await services.engine.generate(tier=ModelTier.NB2, prompt="x")

    result = run(scenario())
    assert result.metadata[0]["image_id"] is None


@pytest.mark.asyncio
async def test_tool_reaches_services_through_the_lifespan(tmp_path: Path) -> None:
    app = NanoBananaMCP(ServerConfig())
    models = FakeModels(
        [image_response(colored(1)), api_error(400), image_response(colored(3))]
    )
    app.services = fake_services(tmp_path, models=models)
    async with Client(app.server) as client:
        result = await client.call_tool(
            "generate_image", {"prompt": "x", "n": 3, "model_tier": "nb2"}
        )
    assert result.structured_content["request"]["n_requested"] == 3
    assert result.structured_content["request"]["n_returned"] == 2
    assert "1 of 3 request(s) failed" in result.content[0].text


@pytest.mark.asyncio
async def test_tool_reports_safety_block_as_an_error(tmp_path: Path) -> None:
    from fastmcp.exceptions import ToolError

    app = NanoBananaMCP(ServerConfig())
    app.services = fake_services(tmp_path, models=FakeModels([blocked_response("SAFETY")]))
    async with Client(app.server) as client:
        with pytest.raises(ToolError, match="safety"):
            await client.call_tool("generate_image", {"prompt": "x", "model_tier": "nb2"})


# --- R2: grounding off on the legacy tool path (L1c P1-1) -----------------------------------


def _search_tools(config: Any) -> list[Any]:
    return [t for t in (config.tools or []) if t.google_search is not None]


def test_engine_generate_defaults_to_no_grounding(tmp_path: Path) -> None:
    services = fake_services(tmp_path)
    for tier in (ModelTier.NB2, ModelTier.PRO):
        result = run(services.engine.generate(tier=tier, prompt="x"))
        assert _search_tools(models_of(services, tier).calls[-1]["config"]) == []
        assert result.metadata[0]["grounding_enabled"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("tier", ["nb2", "pro"])
@pytest.mark.parametrize(("extra", "searches"), [({}, 0), ({"enable_grounding": True}, 1)])
async def test_generate_image_tool_sends_google_search_only_when_asked(
    tmp_path: Path, tier: str, extra: dict[str, Any], searches: int
) -> None:
    # 0.6 T6: grounding defaults to off and enable_grounding=true really sends the
    # google_search tool (design 12.1 #7); T4 kept it off whatever the flag said.
    app = NanoBananaMCP(ServerConfig())
    app.services = fake_services(tmp_path)
    async with Client(app.server) as client:
        result = await client.call_tool(
            "generate_image", {"prompt": "a banana", "model_tier": tier, **extra}
        )
    calls = models_of(app.services, ModelTier(tier)).calls
    assert len(calls) == 1
    assert len(_search_tools(calls[0]["config"])) == searches
    assert result.structured_content["request"]["grounding"] is bool(searches)


# --- R2: legacy NB2/Pro records (L1c P2-1); 0.6 T7 removed file://images -------------------


@pytest.mark.asyncio
async def test_legacy_registry_images_are_listed_by_list_images(tmp_path: Path) -> None:
    # The 0.4.x temp_images registry used to be served by file://images. 0.6 T7 drops
    # that resource; the store migration imports the same records (design 4.7) and
    # list_images is where they show up, as kind=imported, without an error.
    import json

    root = tmp_path / "out"
    legacy_dir = root / "temp_images"
    legacy_dir.mkdir(parents=True)
    (legacy_dir / "abc.png").write_bytes(png_bytes())
    entry = {
        "id": "abc", "filename": "abc.png", "full_path": str(legacy_dir / "abc.png"),
        "thumbnail_path": str(legacy_dir / "abc_thumb.jpeg"), "size_bytes": 10,
        "thumbnail_size_bytes": 5, "mime_type": "image/png", "created_at": 1.0,
        "expires_at": 2.0, "width": 8, "height": 8, "thumbnail_width": 4,
        "thumbnail_height": 4, "metadata": {},
    }
    (legacy_dir / "image_registry.json").write_text(json.dumps({"abc": entry}))

    store = ImageStore.open(root)
    try:
        app = NanoBananaMCP(ServerConfig())
        app.services = fake_services(tmp_path, store=store)
        async with Client(app.server) as client:
            templates = [t.uriTemplate for t in await client.list_resource_templates()]
            listed = await client.call_tool("list_images", {})
    finally:
        store.close()
    assert not any(t.startswith("file://") for t in templates)
    body = listed.structured_content
    assert listed.is_error is False
    assert body["total_count"] == 1
    image = body["images"][0]
    assert image["kind"] == "imported" and image["path"] == str(legacy_dir / "abc.png")


# --- R2: one concurrency limit across calls (L1c P2-2) -----------------------------------------


def _counting_slow_models(state: dict[str, int], delay: float = 0.01) -> FakeModels:
    async def slow():
        state["now"] += 1
        state["peak"] = max(state["peak"], state["now"])
        await asyncio.sleep(delay)
        state["now"] -= 1
        return image_response(png_bytes())

    return FakeModels(default=slow)


def test_concurrency_limit_is_shared_by_concurrent_calls(tmp_path: Path) -> None:
    state = {"now": 0, "peak": 0}
    engine = engine_for(_counting_slow_models(state), tmp_path, max_concurrency=3)

    async def scenario():
        return await asyncio.gather(
            *(engine.generate(tier=ModelTier.NB2, prompt=f"p{i}", n=2) for i in range(5))
        )

    results = run(scenario())
    assert state["peak"] == 3  # 10 requests from 5 calls, never more than 3 at once
    assert [len(r.images) for r in results] == [2] * 5


def test_shared_limit_works_on_each_new_event_loop(tmp_path: Path) -> None:
    state = {"now": 0, "peak": 0}
    engine = engine_for(_counting_slow_models(state, 0.001), tmp_path, max_concurrency=2)
    for _ in range(2):  # a semaphore bound to a finished loop must not be reused
        result = run(engine.generate(tier=ModelTier.NB2, prompt="x", n=3))
        assert len(result.images) == 3
    assert state["peak"] == 2


def test_build_services_takes_the_limit_from_server_config(tmp_path: Path) -> None:
    from nanobanana_mcp_server.services import build_services

    services = build_services(
        ServerConfig(gemini_api_key="test-key", image_output_dir=str(tmp_path / "out"),
                     max_concurrent_requests=7)
    )
    assert services.engine.max_concurrency == 7


# --- R2: error collection and entry checks (L1c P3-1, P3-2, P3-3) --------------------------------


class _Abort(BaseException):
    pass


def test_base_exceptions_from_a_request_are_raised_not_collected(tmp_path: Path) -> None:
    models = FakeModels([image_response(colored(1)), _Abort("stop")])
    engine = engine_for(models, tmp_path)
    with pytest.raises(_Abort):
        run(engine.generate(tier=ModelTier.NB2, prompt="x", n=2))
    assert not (tmp_path / "out").exists()


def test_a_cancelled_request_cancels_the_call_instead_of_counting_as_failure(
    tmp_path: Path,
) -> None:
    models = FakeModels([image_response(colored(1)), asyncio.CancelledError()])
    engine = engine_for(models, tmp_path)
    with pytest.raises(asyncio.CancelledError):
        run(engine.generate(tier=ModelTier.NB2, prompt="x", n=2))
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("n", [0, -1, True])
def test_non_positive_n_is_a_validation_error(tmp_path: Path, n: Any) -> None:
    from nanobanana_mcp_server.core.exceptions import ValidationError

    models = FakeModels()
    engine = engine_for(models, tmp_path)
    with pytest.raises(ValidationError):
        run(engine.generate(tier=ModelTier.NB2, prompt="x", n=n))
    with pytest.raises(ValidationError):
        run(engine.edit(tier=ModelTier.NB2, instruction="x", n=n,
                        source=InputImage(data=png_bytes())))
    assert models.calls == []


def test_an_unreadable_image_is_an_error_and_leaves_no_orphan(tmp_path: Path) -> None:
    from nanobanana_mcp_server.core.exceptions import ImageProcessingError

    store = ImageStore(tmp_path / "out")
    try:
        models = FakeModels([image_response(colored(1)), image_response(b"not an image")])
        engine = engine_for(models, tmp_path, store=store)
        result = run(engine.generate(tier=ModelTier.NB2, prompt="x", n=2))
        assert [m["response_index"] for m in result.metadata] == [1]
        assert len(result.errors) == 1 and isinstance(result.errors[0], ImageProcessingError)
        assert [r.image_id for r in store.state.all_images()] == [result.metadata[0]["image_id"]]
    finally:
        store.close()


def test_every_image_unreadable_raises_and_writes_nothing(tmp_path: Path) -> None:
    from nanobanana_mcp_server.core.exceptions import ImageProcessingError

    store = ImageStore(tmp_path / "out")
    try:
        models = FakeModels([image_response(b"junk"), image_response(png_bytes()[:20])])
        engine = engine_for(models, tmp_path, store=store)
        with pytest.raises(ImageProcessingError):
            run(engine.generate(tier=ModelTier.NB2, prompt="x", n=2))
        assert store.state.all_images() == []
        assert not [p for p in (tmp_path / "out").iterdir() if p.suffix == ".png"]
    finally:
        store.close()


# --- R2: shutdown waits for an in-flight purge (L1c P3-4) ----------------------------------------


def test_lifespan_exit_waits_for_a_running_purge_before_closing(tmp_path: Path) -> None:
    import threading

    order: list[str] = []
    started = threading.Event()
    release = threading.Event()

    def opener() -> ImageStore:
        store = ImageStore(tmp_path / "root")
        real_close = store.close

        def slow_purge() -> int:
            started.set()
            release.wait(5)
            order.append("purge-done")
            return 0

        def close() -> None:
            order.append("close")
            real_close()

        store.purge_expired = slow_purge  # type: ignore[method-assign]
        store.close = close  # type: ignore[method-assign]
        return store

    services = fake_services(tmp_path)
    services.store_opener = opener
    services.purge_interval = 3600

    async def scenario():
        async with services.running():
            while not started.is_set():
                await asyncio.sleep(0.001)
            threading.Timer(0.05, release.set).start()
        assert services._purge_task is None

    run(scenario())
    assert order == ["purge-done", "close"]


# --- T5: the shared limit is not held during backoff (L2c P3) -----------------------------------


def test_backoff_releases_the_shared_slot_to_other_calls(tmp_path: Path) -> None:
    order: list[str] = []

    async def real_sleep(delay: float) -> None:
        order.append("backoff")
        await asyncio.sleep(0.02)  # a real wait, so another call can take the slot

    def call(name: str, outcome: Any) -> Any:
        def produce() -> Any:
            order.append(name)
            return outcome
        return produce

    models = FakeModels([call("A1", api_error(429)), call("B", image_response(colored(2))),
                         call("A2", image_response(colored(1)))])
    client = fake_gemini_client(NanoBanana2Config(), models)
    client._sleep = real_sleep
    engine = ImageEngine({ModelTier.NB2: client}, output_dir=str(tmp_path / "out"),
                         max_concurrency=1)

    async def scenario():
        first = asyncio.ensure_future(engine.generate(tier=ModelTier.NB2, prompt="a"))
        await asyncio.sleep(0)  # A takes the only slot first
        second = asyncio.ensure_future(engine.generate(tier=ModelTier.NB2, prompt="b"))
        return await asyncio.gather(first, second)

    first, second = run(scenario())
    # With the slot held through the backoff, B could only run after A2.
    assert order == ["A1", "backoff", "B", "A2"]
    assert len(first.images) == 1 and len(second.images) == 1


def test_limit_still_bounds_requests_across_retries(tmp_path: Path) -> None:
    state = {"now": 0, "peak": 0}

    async def slow_flaky():
        state["now"] += 1
        state["peak"] = max(state["peak"], state["now"])
        await asyncio.sleep(0.005)
        state["now"] -= 1
        return api_error(503)

    models = FakeModels([slow_flaky] * 6)
    engine = engine_for(models, tmp_path, max_concurrency=2)
    result = run(engine.generate(tier=ModelTier.NB2, prompt="x", n=4))
    assert state["peak"] == 2
    assert len(result.images) == 4  # 6 failed attempts retried, then defaults succeed


# --- T5: shutdown does not wait forever for a purge (L2c P3) ------------------------------------


def test_lifespan_exit_gives_up_on_a_stuck_purge_and_closes(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging
    import threading

    order: list[str] = []
    started = threading.Event()
    release = threading.Event()

    def opener() -> ImageStore:
        store = ImageStore(tmp_path / "root")
        real_close = store.close

        def stuck_purge() -> int:
            started.set()
            release.wait(5)
            order.append("purge-done")
            return 0

        def close() -> None:
            order.append("close")
            real_close()

        store.purge_expired = stuck_purge  # type: ignore[method-assign]
        store.close = close  # type: ignore[method-assign]
        return store

    services = fake_services(tmp_path)
    services.store_opener = opener
    services.purge_interval = 3600
    services.shutdown_timeout = 0.05

    async def scenario():
        async with services.running():
            while not started.is_set():
                await asyncio.sleep(0.001)
        assert services._purge_task is None
        assert order == ["close"]  # closed without waiting for the purge
        release.set()

    with caplog.at_level(logging.WARNING, logger="nanobanana_mcp_server.services"):
        run(scenario())
    assert order == ["close", "purge-done"]
    assert any("still running after 0.05s" in r.getMessage() for r in caplog.records)
    assert services.store is None


# --- R-T-P11-006 P2-2: the store is closed even if stopping the purge fails -------------------


@pytest.mark.parametrize("failure", [RuntimeError("purge exploded"), asyncio.CancelledError()])
def test_lifespan_exit_closes_the_store_when_stopping_the_purge_fails(
    tmp_path: Path, failure: BaseException
) -> None:
    closed: list[bool] = []

    def opener() -> ImageStore:
        store = ImageStore(tmp_path / "root")
        real_close = store.close

        def close() -> None:
            closed.append(True)
            real_close()

        store.close = close  # type: ignore[method-assign]
        return store

    services = fake_services(tmp_path)
    services.store_opener = opener

    async def stop(task: asyncio.Task[None]) -> None:
        task.cancel()
        raise failure

    services._stop_purge = stop  # type: ignore[method-assign]

    async def scenario() -> None:
        async with services.running():
            assert services.store is not None

    with pytest.raises(type(failure)):
        run(scenario())
    assert closed == [True]
    assert services.store is None


# --- output_path never overwrites (design 6.5) -----------------------------------------------


def test_output_path_takes_the_next_free_name(tmp_path: Path) -> None:
    from nanobanana_mcp_server.engine import _write_new

    target = tmp_path / "out.png"
    target.write_bytes(b"old")
    (tmp_path / "out-1.png").symlink_to(tmp_path / "nowhere")  # a dangling link is taken too
    written = _write_new(str(target), b"new")
    assert written == str(tmp_path / "out-2.png")
    assert target.read_bytes() == b"old" and Path(written).read_bytes() == b"new"
    assert not (tmp_path / "nowhere").exists()
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".nanobanana-")] == []


def test_output_path_without_hard_links_falls_back_to_exclusive_create(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno

    from nanobanana_mcp_server import engine as engine_mod

    def no_links(*args: Any, **kwargs: Any) -> None:
        raise OSError(errno.EPERM, "hard links unsupported")

    monkeypatch.setattr(engine_mod.os, "link", no_links)
    (tmp_path / "a.png").write_bytes(b"old")
    written = engine_mod._write_new(str(tmp_path / "a.png"), b"new")
    assert written == str(tmp_path / "a-1.png") and Path(written).read_bytes() == b"new"
    assert (tmp_path / "a.png").read_bytes() == b"old"


# --- output_path leaves no sibling thumbnail (R-T-P11-007 P1-1) ----------------------------------


def _generate_to(tmp_path: Path, out: Path, store: ImageStore | None = None) -> Any:
    services = fake_services(tmp_path, store=store)
    return run(services.engine.generate(tier=ModelTier.NB2, prompt="x", output_path=str(out)))


def test_output_path_writes_no_thumbnail_file_next_to_the_image(tmp_path: Path) -> None:
    out = tmp_path / "exports" / "out.png"
    out.parent.mkdir()
    result = _generate_to(tmp_path, out)
    assert sorted(p.name for p in out.parent.iterdir()) == ["out.png"]
    assert result.metadata[0]["thumb_path"] is None
    assert result.metadata[0]["full_path"] == str(out)


def test_output_path_preview_is_an_in_memory_jpeg_thumbnail(tmp_path: Path) -> None:
    import io

    from PIL import Image as PILImage

    out = tmp_path / "exports" / "big.png"
    out.parent.mkdir()
    services = fake_services(tmp_path, models=FakeModels(
        default=lambda: image_response(png_bytes((600, 300)))))
    result = run(services.engine.generate(tier=ModelTier.NB2, prompt="x", output_path=str(out)))
    preview = result.previews[0]
    assert preview._mime_type == "image/jpeg"
    with PILImage.open(io.BytesIO(preview.data)) as im:  # type: ignore[arg-type]
        assert im.format == "JPEG" and max(im.size) <= 256


def test_output_path_does_not_follow_a_symlinked_thumbnail_name(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "victim.txt"
    victim.write_bytes(b"precious")
    exports = tmp_path / "exports"
    exports.mkdir()
    (exports / "out_thumb.jpeg").symlink_to(victim)
    _generate_to(tmp_path, exports / "out.png")
    assert victim.read_bytes() == b"precious"
    assert (exports / "out_thumb.jpeg").is_symlink()


def test_output_path_keeps_an_existing_thumbnail_named_file(tmp_path: Path) -> None:
    exports = tmp_path / "exports"
    exports.mkdir()
    (exports / "out_thumb.jpeg").write_bytes(b"mine")
    _generate_to(tmp_path, exports / "out.png")
    assert (exports / "out_thumb.jpeg").read_bytes() == b"mine"


def test_output_path_taken_name_still_writes_no_thumbnail(tmp_path: Path) -> None:
    exports = tmp_path / "exports"
    exports.mkdir()
    (exports / "out.png").write_bytes(b"old")
    (exports / "out-1_thumb.jpeg").symlink_to(tmp_path / "nowhere")
    result = _generate_to(tmp_path, exports / "out.png")
    assert result.metadata[0]["full_path"] == str(exports / "out-1.png")
    assert not (tmp_path / "nowhere").exists()
    assert sorted(p.name for p in exports.iterdir()) == ["out-1.png", "out-1_thumb.jpeg",
                                                         "out.png"]


def test_storage_root_gets_no_sibling_thumbnail_file(tmp_path: Path) -> None:
    # R-T-P11-008 deviation 5: previews come from .nanobanana/thumbs/, so the engine
    # no longer writes <stem>_thumb.jpeg next to the image (it outlived deletes).
    import io

    from PIL import Image as PILImage

    services = fake_services(tmp_path, store=None, models=FakeModels(
        default=lambda: image_response(png_bytes((600, 300)))))
    result = run(services.engine.generate(tier=ModelTier.NB2, prompt="x"))
    meta = result.metadata[0]
    assert meta["thumb_path"] is None
    files = sorted(p.name for p in (tmp_path / "out").iterdir())
    assert files == [Path(meta["full_path"]).name]
    assert not any(name.endswith("_thumb.jpeg") for name in files)
    preview = result.previews[0]
    assert preview._mime_type == "image/jpeg"
    with PILImage.open(io.BytesIO(preview.data)) as im:  # type: ignore[arg-type]
        assert im.format == "JPEG" and max(im.size) <= 256


def test_default_names_differ_for_identical_images_in_the_same_second(tmp_path: Path) -> None:
    # R-T-P11-008 deviation 6: same second + same bytes used to give the same file
    # name, so the second call replaced the first file and two handles shared it.
    from datetime import UTC, datetime

    store = ImageStore(tmp_path / "out")
    try:
        services = fake_services(tmp_path, store=store)
        frozen = datetime(2026, 12, 1, 8, 0, 0, tzinfo=UTC)

        class _Frozen(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
                return frozen

        import nanobanana_mcp_server.engine as engine_mod

        original = engine_mod.datetime
        engine_mod.datetime = _Frozen  # type: ignore[misc]
        try:
            first = run(services.engine.generate(tier=ModelTier.NB2, prompt="x"))
            second = run(services.engine.generate(tier=ModelTier.NB2, prompt="x"))
        finally:
            engine_mod.datetime = original  # type: ignore[misc]
        a, b = first.metadata[0], second.metadata[0]
        assert a["full_path"] != b["full_path"]
        assert Path(a["full_path"]).is_file() and Path(b["full_path"]).is_file()
        ra, rb = store.get(a["image_id"]), store.get(b["image_id"])
        assert ra is not None and rb is not None and ra.storage_key != rb.storage_key
        report = store.delete_images([a["image_id"]], dry_run=False)
        assert report.files_kept == [] and Path(b["full_path"]).is_file()
    finally:
        store.close()
