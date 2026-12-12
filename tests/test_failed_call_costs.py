"""What a failed call leaves in the spend ledger (decision D036), and the byte limit of handles
imported by ``upscale_image`` (T-P11-023). Runs on fake Gemini models."""

from __future__ import annotations

import asyncio
import io
import json
from typing import TYPE_CHECKING, Any

from fastmcp import Client
from google.auth import exceptions as auth_errors
import httpx2
from PIL import Image as PILImage
import pytest

from nanobanana_mcp_server.budget import BudgetPolicy, SpendLimit
from nanobanana_mcp_server.config.settings import ModelTier
from nanobanana_mcp_server.core.exceptions import ToolCallError
from nanobanana_mcp_server.sources import SourcePolicy, SourceResolver
from nanobanana_mcp_server.store import ImageStore
from nanobanana_mcp_server.tools.generate_image import run_generate
from nanobanana_mcp_server.tools.layer_image import run_layer
from tests._fakes import (
    FakeModels,
    api_error_for_tests,
    blocked_response,
    ctx_for,
    image_response,
    models_of,
    png_bytes,
    tool_app,
)

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

MB = 1024 * 1024
UNIT = 0.0336  # one 1K image on nb3
INPUT = 0.00168  # one input image on nb3
SEARCH = 0.042  # 3 queries, the allowance per request


@pytest.fixture
def store(tmp_path: Path):
    s = ImageStore(tmp_path / "store")
    yield s
    s.close()


def app(tmp_path: Path, store: ImageStore, *outcomes: Any, limit: float = 10.0) -> Any:
    server, services = tool_app(tmp_path, store=store,
                                models={ModelTier.NB3: FakeModels(list(outcomes))})
    services.budget = BudgetPolicy(confirm_above_usd=None, rate_per_minute=0,
                                   limits=(SpendLimit("owner", "day", limit),))
    return server, services


def call(server: Any, tool: str = "generate_image", **args: Any) -> Any:
    async def go() -> Any:
        async with Client(server, mode="2026-07-28") as client:
            return await client.call_tool(tool, args, raise_on_error=False)

    return asyncio.run(go())


def generate(server: Any, **args: Any) -> Any:
    return call(server, prompt="x", model_tier="nb3", preview="none", **args)


def error_of(result: Any) -> dict[str, Any]:
    assert result.is_error, result.content
    return json.loads(result.content[0].text)["error"]


def booked(store: ImageStore) -> list[tuple[int, float]]:
    rows = store.state._conn.execute("SELECT images, est_usd FROM spend_ledger").fetchall()
    return [(row[0], row[1]) for row in rows]


def held(store: ImageStore) -> str:
    return store.store_bytes(png_bytes((1024, 1024)), kind="generated").image_id


# Each tool that makes images, called once; with what one such call is estimated at.
TOOLS = {
    "generate_image": ({"prompt": "x", "model_tier": "nb3"}, UNIT),
    "edit_image": ({"image": "HELD", "instruction": "x", "model_tier": "nb3"}, UNIT + INPUT),
    "upscale_image": ({"image": "HELD", "resolution": "2k"}, 0.0504 + INPUT),
    "layer_image": ({"format": "png", "image": "HELD", "prompt": "x"}, None),
}


def call_tool(server: Any, store: ImageStore, tool: str) -> Any:
    args = {k: held(store) if v == "HELD" else v for k, v in TOOLS[tool][0].items()}
    return call(server, tool, **args)


# --- what stays booked, what goes back ---------------------------------------------------------


@pytest.mark.parametrize("tool", TOOLS)
def test_every_tool_keeps_the_estimate_of_a_timeout(tmp_path: Path, store, tool: str) -> None:
    server, _ = app(tmp_path, store, httpx2.ReadTimeout("slow"))
    err = error_of(call_tool(server, store, tool))
    assert err["code"] == "upstream_timeout" and err["retryable"] is True
    [(images, usd)] = booked(store)
    expected = TOOLS[tool][1]
    assert images == 1 and usd == pytest.approx(expected) if expected else usd > 0.38
    assert err["details"]["booked_usd"] == pytest.approx(usd)


@pytest.mark.parametrize("tool", TOOLS)
def test_every_tool_refunds_a_refused_call(tmp_path: Path, store, tool: str) -> None:
    server, _ = app(tmp_path, store, api_error_for_tests(400))
    err = error_of(call_tool(server, store, tool))
    assert "booked_usd" not in err["details"]
    assert booked(store) == []


@pytest.mark.parametrize("outcomes", [
    [TimeoutError()],
    [httpx2.ReadTimeout("slow")],
    [httpx2.WriteTimeout("slow")],  # part of the request may have arrived
    [api_error_for_tests(504)] * 3,
    [api_error_for_tests(503)] * 3,
    [api_error_for_tests(503), api_error_for_tests(400)],  # the first attempt stays in doubt
    [api_error_for_tests(429), httpx2.ReadTimeout("slow")],
    [api_error_for_tests(503), httpx2.ConnectTimeout("no route")],
], ids=["timeout", "read", "write", "504", "503", "503-then-400", "429-then-timeout",
        "503-then-no-connection"])
def test_a_request_that_may_be_charged_stays_booked(tmp_path: Path, store,
                                                    outcomes: list) -> None:
    server, _ = app(tmp_path, store, *outcomes)
    assert error_of(generate(server))["details"]["booked_usd"] == pytest.approx(UNIT)
    assert booked(store) == [(1, pytest.approx(UNIT))]  # once, however many attempts


@pytest.mark.parametrize("outcomes", [
    [httpx2.ConnectTimeout("no route")],  # a timeout, but nothing was sent
    [httpx2.PoolTimeout("busy")],
    [api_error_for_tests(400)],
    [api_error_for_tests(429)] * 3,
    [api_error_for_tests(429), httpx2.ConnectTimeout("no route")],
    [blocked_response()],
    [image_response(text="no")],
    [image_response(b"not an image")],
], ids=["connect", "pool", "400", "429", "429-then-no-connection", "blocked", "text-only",
        "unreadable"])
def test_a_request_that_costs_nothing_is_refunded(tmp_path: Path, store, outcomes: list) -> None:
    server, _ = app(tmp_path, store, *outcomes)
    assert generate(server).is_error
    assert booked(store) == []


@pytest.mark.parametrize(("error", "rows"), [
    (httpx2.ConnectError("refused"), []),
    (auth_errors.RefreshError("expired"), []),  # Vertex AI: no token, so nothing was sent
    (httpx2.ReadError("reset"), [(1, pytest.approx(UNIT))]),  # dropped while waiting
], ids=["connect", "credentials", "dropped"])
def test_unexpected_errors_are_judged_the_same_way(tmp_path: Path, store, error: Exception,
                                                   rows: list) -> None:
    server, _ = app(tmp_path, store, error)
    assert generate(server).is_error
    assert booked(store) == rows


SECRET = "AIza-secret via proxy.internal:3128"


@pytest.mark.parametrize("tool", TOOLS)
def test_every_tool_reports_a_dropped_connection(tmp_path: Path, store, tool: str) -> None:
    server, services = app(tmp_path, store, httpx2.ReadError(SECRET))
    result = call_tool(server, store, tool)
    err = error_of(result)
    assert err["code"] == "upstream_error" and err["retryable"] is True
    [(_, usd)] = booked(store)
    assert err["details"] == {"booked_usd": pytest.approx(usd)}
    assert SECRET not in result.content[0].text
    assert len(models_of(services, ModelTier.NB3).calls) == 1  # not sent again


@pytest.mark.parametrize("outcomes", [
    [httpx2.ReadError(SECRET)],
    [httpx2.WriteError(SECRET)],
    [httpx2.RemoteProtocolError(SECRET)],  # the other side hung up
    [httpx2.CloseError(SECRET)],
    [api_error_for_tests(503), httpx2.ReadError(SECRET)],
    [api_error_for_tests(429), httpx2.RemoteProtocolError(SECRET)],
], ids=["read", "write", "disconnect", "close", "503-then-read", "429-then-disconnect"])
def test_a_dropped_connection_is_an_upstream_error(tmp_path: Path, store, outcomes: list,
                                                   caplog: pytest.LogCaptureFixture) -> None:
    server, _ = app(tmp_path, store, *outcomes)
    result = generate(server)
    err = error_of(result)
    assert (err["code"], err["retryable"]) == ("upstream_error", True)
    assert err["details"] == {"booked_usd": pytest.approx(UNIT)}
    assert booked(store) == [(1, pytest.approx(UNIT))]
    assert SECRET not in result.content[0].text and SECRET not in caplog.text


@pytest.mark.parametrize(("outcomes", "code"), [
    ([httpx2.ConnectError("refused")], None),  # never sent: not a dropped connection
    ([httpx2.ProxyError("no proxy")], None),
    ([httpx2.ConnectTimeout("no route")], "upstream_timeout"),
    ([httpx2.ReadTimeout("slow")], "upstream_timeout"),
    ([api_error_for_tests(400)], "upstream_error"),
    ([ValueError("bad request")], None),
], ids=["connect", "proxy", "connect-timeout", "read-timeout", "400", "other"])
def test_other_failures_are_not_reported_as_dropped(tmp_path: Path, store, outcomes: list,
                                                    code: str | None) -> None:
    server, _ = app(tmp_path, store, *outcomes)
    result = generate(server)
    assert result.is_error
    assert "after the request went out" not in result.content[0].text
    if code is None:
        assert not result.structured_content and not result.content[0].text.startswith("{")
    else:
        assert error_of(result)["code"] == code


def test_a_dropped_image_among_successes_is_named(tmp_path: Path, store) -> None:
    server, _ = app(tmp_path, store, image_response(png_bytes()), httpx2.ReadError(SECRET))
    structured = generate(server, n=2).structured_content
    warnings = " ".join(structured["warnings"])
    assert "upstream_error" in warnings and SECRET not in warnings
    assert booked(store) == [(2, pytest.approx(2 * UNIT))]


def test_images_that_could_not_be_saved_stay_booked(tmp_path: Path, store,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    server, services = app(tmp_path, store)

    def full(*args: Any, **kwargs: Any) -> Any:
        raise OSError("disk full")

    monkeypatch.setattr(services.engine, "_persist_all", full)
    assert generate(server).is_error
    assert booked(store) == [(1, pytest.approx(UNIT))]


# --- several images --------------------------------------------------------------------------------


def test_each_image_is_judged_on_its_own(tmp_path: Path, store) -> None:
    server, _ = app(tmp_path, store, image_response(png_bytes()), api_error_for_tests(400),
                    httpx2.ReadTimeout("slow"), image_response(png_bytes((9, 9))))
    structured = generate(server, n=4).structured_content
    assert structured["request"]["n_returned"] == 2
    assert booked(store) == [(3, pytest.approx(3 * UNIT))]  # 2 images and the timeout
    assert structured["cost"]["estimated_usd"] == pytest.approx(3 * UNIT)
    assert structured["cost"]["budget_remaining_usd"] == pytest.approx(10 - 3 * UNIT)
    assert "Google may still charge for 1 of them" in " ".join(structured["warnings"])


def test_a_refused_image_gives_no_such_warning(tmp_path: Path, store) -> None:
    server, _ = app(tmp_path, store, image_response(png_bytes()), api_error_for_tests(400))
    structured = generate(server, n=2).structured_content
    assert booked(store) == [(1, pytest.approx(UNIT))]
    assert "may still charge" not in " ".join(structured["warnings"])


def test_when_every_image_fails_only_those_in_doubt_stay(tmp_path: Path, store) -> None:
    server, _ = app(tmp_path, store, api_error_for_tests(400), httpx2.ReadTimeout("slow"),
                    httpx2.ReadTimeout("slow"))
    assert generate(server, n=3).is_error
    assert booked(store) == [(2, pytest.approx(2 * UNIT))]


def test_the_search_allowance_stays_with_an_image_in_doubt(tmp_path: Path, store) -> None:
    server, _ = app(tmp_path, store, image_response(png_bytes()), httpx2.ReadTimeout("slow"))
    generate(server, n=2, enable_image_search=True)
    # The image that came back made no queries; the other one may have.
    assert booked(store) == [(2, pytest.approx(UNIT + UNIT + SEARCH))]


def test_a_series_of_timeouts_reaches_the_daily_limit(tmp_path: Path, store) -> None:
    server, services = app(tmp_path, store, *[httpx2.ReadTimeout("slow")] * 5, limit=2.5 * UNIT)
    codes = [error_of(generate(server, approved_cost_usd=1))["code"] for _ in range(3)]
    assert codes == ["upstream_timeout", "upstream_timeout", "budget_exceeded"]
    assert len(models_of(services, ModelTier.NB3).calls) == 2


# --- cancellation ---------------------------------------------------------------------------------


async def cancel_when(task: asyncio.Task, ready: Any) -> None:
    for _ in range(500):
        if ready():
            break
        await asyncio.sleep(0.01)
    assert ready()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


def start_generate(services: Any, n: int) -> asyncio.Task:
    return asyncio.ensure_future(run_generate(
        ctx_for(services), local=True, prompt="x", n=n, model_tier="nb3", resolution="1k",
        aspect_ratio=None, reference_images=[], negative_prompt=None, thinking_level=None,
        enable_grounding=False, preview="none", approved_cost_usd=None))


async def hang() -> Any:
    await asyncio.sleep(3600)


@pytest.mark.asyncio
async def test_cancelling_keeps_what_was_sent_and_refunds_what_was_not(
    tmp_path: Path, store
) -> None:
    _, services = app(tmp_path, store, hang, hang, hang)
    services.engine.max_concurrency = 2
    models = models_of(services, ModelTier.NB3)
    await cancel_when(start_generate(services, 3), lambda: len(models.calls) == 2)
    assert booked(store) == [(2, pytest.approx(2 * UNIT))]


@pytest.mark.asyncio
async def test_cancelling_a_layering_call_keeps_its_estimate(tmp_path: Path, store) -> None:
    _, services = app(tmp_path, store, hang)
    models = models_of(services, ModelTier.NB3)
    task = asyncio.ensure_future(run_layer(
        ctx_for(services), local=True, fmt="svg", image=None, prompt="x", resolution="1k",
        aspect_ratio=None, preview="none", approved_cost_usd=None))
    await cancel_when(task, lambda: len(models.calls) == 1)
    [(images, usd)] = booked(store)
    assert images == 1 and usd == pytest.approx(0.3888, abs=1e-3)


@pytest.mark.asyncio
async def test_cancelling_before_anything_is_sent_refunds_everything(
    tmp_path: Path, store
) -> None:
    _, services = app(tmp_path, store)
    services.engine.max_concurrency = 1
    slot = services.engine._semaphore()
    await slot.acquire()  # another call has the only slot
    await cancel_when(start_generate(services, 2), lambda: booked(store) != [])
    assert booked(store) == [] and models_of(services, ModelTier.NB3).calls == []


@pytest.mark.parametrize(("code", "rows"), [(429, []), (503, [(1, pytest.approx(UNIT))])])
@pytest.mark.asyncio
async def test_cancelling_between_two_attempts(tmp_path: Path, store, code: int,
                                               rows: list) -> None:
    _, services = app(tmp_path, store, api_error_for_tests(code))
    waiting: list[float] = []

    async def backoff(delay: float) -> None:
        waiting.append(delay)
        await asyncio.sleep(3600)

    services.engine.clients[ModelTier.NB3]._sleep = backoff
    await cancel_when(start_generate(services, 1), lambda: waiting)
    assert booked(store) == rows


# --- the byte limit of imported handles -----------------------------------------------------------


def jpeg(size: int, side: int = 64) -> bytes:
    buf = io.BytesIO()
    PILImage.new("RGB", (side, 48), (9, 9, 9)).save(buf, format="JPEG")
    return buf.getvalue().ljust(size, b"\0")


@pytest.mark.parametrize(("kind", "size", "limit"), [
    ("imported", 20 * MB, None), ("imported", 20 * MB + 1, 20 * MB),
    ("generated", 20 * MB + 1, None), ("edited", 20 * MB + 1, None),
    ("edited", 50 * MB, None), ("edited", 50 * MB + 1, 50 * MB),
])
def test_only_images_made_here_may_exceed_20_mb(store, kind: str, size: int,
                                                limit: int | None) -> None:
    image_id = store.store_bytes(jpeg(size), kind=kind).image_id
    resolver = SourceResolver(store, SourcePolicy())
    if limit is None:
        assert len(resolver.resolve(image_id).data) == size
        return
    with pytest.raises(ToolCallError) as e:
        resolver.resolve(image_id)
    assert e.value.code == "input_too_large" and e.value.details["max_bytes"] == limit


@pytest.mark.parametrize("paid", [False, True])
def test_an_upscale_does_not_open_a_large_file_to_the_other_tools(tmp_path: Path, store,
                                                                  paid: bool) -> None:
    """R-T-P11-022 P2-1: an unpaid upscale left a 25 MB handle that edit_image accepted."""
    server, services = app(tmp_path, store)
    if not paid:
        services.budget = BudgetPolicy(confirm_above_usd=0.01)
    path = tmp_path / "big.jpg"
    path.write_bytes(jpeg(25 * MB))
    result = call(server, "upscale_image", image=str(path))
    if paid:
        assert not result.is_error, result.content
    else:
        assert error_of(result)["code"] == "confirmation_required"
    sent = len(models_of(services, ModelTier.NB3).calls)
    services.budget = None
    [handle] = [r.image_id for r in store.list_page(kind="imported", limit=10)[0]]
    nb3 = {"model_tier": "nb3"}
    for tool, args in (
        ("edit_image", {"image": handle, "instruction": "x", **nb3}),
        ("edit_image", {"image": held(store), "reference_images": [handle], "instruction": "x",
                        **nb3}),
        ("edit_image", {"image": held(store), "mask": handle, "instruction": "x", **nb3}),
        ("generate_image", {"prompt": "x", "reference_images": [handle], **nb3}),
        ("layer_image", {"format": "png", "image": handle}),
    ):
        err = error_of(call(server, tool, **args))
        assert err["code"] == "input_too_large" and err["details"]["max_bytes"] == 20 * MB
    assert len(models_of(services, ModelTier.NB3).calls) == sent
    assert not call(server, "upscale_image", image=handle).is_error  # still good for upscaling
