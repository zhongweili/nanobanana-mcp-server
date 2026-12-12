"""MCP Tasks and progress (design 5.1, 5.2, 5.4, T9). Offline.

Fake Gemini models, SQLite under ``tmp_path``, the in-memory FastMCP client and
the ``memory://`` task backend; nothing leaves the process. Tests marked
``needs_tasks`` need the ``[tasks]`` extra and are skipped without it; the rest
(configuration, the inline path, progress) run either way.

Completion criteria of T9 and where they are covered:

- fast call inline ............ ``test_fast_calls_stay_inline``
- slow call becomes a task .... ``test_slow_calls_become_tasks``, ``test_slow_call_runs_as_a_task``
- confirmation inside a task .. ``test_confirmation_inside_a_task_*``
- cancellation ................ ``test_cancel_stops_images_that_have_not_started``,
                                ``test_cancel_while_waiting_for_the_confirmation``
- legacy client runs inline ... ``test_legacy_client_runs_slow_calls_inline_with_progress``
"""

from __future__ import annotations

import asyncio
from datetime import UTC
import json
from typing import TYPE_CHECKING, Any

from fastmcp import Client
from fastmcp.client.elicitation import ElicitResult
import pytest

from nanobanana_mcp_server import tasks as tasks_module
from nanobanana_mcp_server.budget import BudgetPolicy, SpendLimit
from nanobanana_mcp_server.config.settings import ServerConfig, resolve_tasks
from nanobanana_mcp_server.core.exceptions import ConfigurationError
from nanobanana_mcp_server.models import load_registry
from nanobanana_mcp_server.progress import ImageProgress
from nanobanana_mcp_server.store import ImageStore, StateStore
from nanobanana_mcp_server.tasks import POLL_INTERVAL, is_slow_call, tasks_installed
from nanobanana_mcp_server.tools.generate_image import run_generate
from tests._fakes import (
    FakeModels,
    api_error_for_tests,
    ctx_for,
    image_response,
    png_bytes,
    tool_app,
)

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

needs_tasks = pytest.mark.skipif(not tasks_installed(),
                                 reason="needs the [tasks] extra (fastmcp-tasks)")

MODERN = "2026-07-28"
PRO_4K = {"prompt": "a lighthouse", "n": 4, "model_tier": "pro", "resolution": "4k",
          "preview": "none"}
TWO = {"prompt": "a lighthouse", "n": 2, "preview": "none"}  # nb2 1K x2 = $0.134
CONFIRM = BudgetPolicy(confirm_above_usd=0.5, limits=(SpendLimit("owner", "day", 10.0),),
                       tz=UTC, rate_per_minute=0)
NO_CONFIRM = BudgetPolicy(confirm_above_usd=None, limits=(SpendLimit("owner", "day", 10.0),),
                          tz=UTC, rate_per_minute=0)


# --- fixtures and helpers -------------------------------------------------------------------


@pytest.fixture
def store(tmp_path: Path):
    s = ImageStore(tmp_path / "out")
    yield s
    s.close()


@pytest.fixture
def models() -> FakeModels:
    return FakeModels()


def app(tmp_path: Path, store: ImageStore | None, models: FakeModels,
        policy: BudgetPolicy | None = CONFIRM, tasks: str = "auto", **config: Any) -> Any:
    server, services = tool_app(tmp_path, store=store, models=models, tasks=tasks, **config)
    services.budget = policy
    return server, services


@pytest.fixture
def created(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Names of the tools the server ran as tasks (each ``create_task``)."""
    import fastmcp_tasks.extension as ext

    names: list[str] = []
    real = ext.create_task

    async def recording(tool: Any, arguments: Any, context: Any) -> Any:
        names.append(tool.name)
        return await real(tool, arguments, context)

    monkeypatch.setattr(ext, "create_task", recording)
    return names


class User:
    """An elicitation handler: answers ``answer``; records what Gemini had seen by then."""

    def __init__(self, models: FakeModels, answer: str = "accept") -> None:
        self.models = models
        self.answer = answer
        self.asked: list[str] = []
        self.calls_when_asked: list[int] = []

    async def __call__(self, message: str, response_type: Any, params: Any, context: Any) -> Any:
        self.asked.append(message)
        self.calls_when_asked.append(len(self.models.calls))
        if self.answer == "accept":
            return {"confirm": True}
        if self.answer == "unchecked":
            return {"confirm": False}
        return ElicitResult(action=self.answer)


class NoTasksClient(Client):  # type: ignore[type-arg]
    """A 2026-07-28 client that does not declare the tasks extension."""

    _auto_internal_extensions = False


def error_of(result: Any) -> dict[str, Any]:
    assert result.is_error, result
    return json.loads(result.content[0].text)["error"]


def ledger_rows(store: ImageStore) -> list[tuple[int, float]]:
    state = StateStore(store.state.db_path)
    try:
        rows = state._conn.execute("SELECT images, est_usd FROM spend_ledger").fetchall()
    finally:
        state.close()
    return [(int(r[0]), float(r[1])) for r in rows]


def ledger_total(store: ImageStore) -> float:
    return store.state.spend_total("0000")


async def wait_for(predicate: Any, timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not await predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.01)


class Gate:
    """A fake Gemini response that waits until released."""

    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.entered = 0

    async def __call__(self) -> Any:
        self.entered += 1
        await self.release.wait()
        return image_response(png_bytes())


async def raw_tools(server: Any, mode: str) -> list[dict[str, Any]]:
    async with Client(server, mode=mode) as client:
        result = await client.list_tools_mcp()
    return result.model_dump(mode="json", by_alias=True, exclude_none=True)["tools"]


# --- configuration (no extra needed) --------------------------------------------------------


@pytest.mark.parametrize(("value", "expected"), [
    (None, "auto"), ("", "auto"), ("  ", "auto"), ("auto", "auto"), ("AUTO", "auto"),
    ("off", "off"), (" Off ", "off"),
])
def test_nanobanana_tasks_values(value: str | None, expected: str) -> None:
    assert resolve_tasks(value) == expected


@pytest.mark.parametrize("value", ["on", "true", "1", "always"])
def test_an_unknown_nanobanana_tasks_value_stops_the_server(value: str) -> None:
    with pytest.raises(ConfigurationError, match="NANOBANANA_TASKS"):
        resolve_tasks(value)


def test_from_env_defaults_to_auto_and_reads_the_variable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("IMAGE_OUTPUT_DIR", str(tmp_path / "out"))
    monkeypatch.delenv("NANOBANANA_TASKS", raising=False)
    assert ServerConfig.from_env().tasks == "auto"
    monkeypatch.setenv("NANOBANANA_TASKS", "off")
    assert ServerConfig.from_env().tasks == "off"
    assert ServerConfig().tasks == "off"  # built by hand: no tasks unless asked


@pytest.mark.parametrize(("args", "slow"), [
    ({}, False),
    ({"n": 1, "resolution": "1k", "model_tier": "nb2"}, False),
    ({"model_tier": "flash"}, False),
    ({"thinking_level": "minimal"}, False),
    ({"resolution": None}, False),  # edit_image following the source image
    ({"model_tier": "no-such-tier"}, False),  # fails validation inline, fast
    ({"n": 2}, True),
    ({"n": "3"}, True),
    ({"resolution": "2k"}, True),
    ({"resolution": "4k"}, True),
    ({"model_tier": "pro"}, True),
    ({"thinking_level": "high"}, True),
    ({"thinking_level": "HIGH"}, True),
])
def test_which_calls_are_slow(args: dict[str, Any], slow: bool) -> None:
    assert is_slow_call(args, load_registry({})) is slow


def test_auto_counts_as_pro_when_pro_is_the_default_tier() -> None:
    assert is_slow_call({"model_tier": "auto"}, load_registry({})) is False
    assert is_slow_call({"model_tier": "auto"},
                        load_registry({"NANOBANANA_MODEL": "pro"})) is True


async def test_without_the_extra_auto_serves_the_plain_server(
    tmp_path: Path, store: ImageStore, models: FakeModels, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tasks_module, "tasks_installed", lambda: False)
    server, services = app(tmp_path, store, models, NO_CONFIRM)
    from nanobanana_mcp_server.core.server import NanoBananaMCP

    assert NanoBananaMCP(services.server_config, services).tasks_enabled is False
    off, _ = app(tmp_path, store, models, NO_CONFIRM, tasks="off")
    for mode in (MODERN, "legacy"):
        assert await raw_tools(server, mode) == await raw_tools(off, mode)
    async with Client(server, mode=MODERN) as client:
        result = await client.call_tool("generate_image", TWO)
    assert len(result.structured_content["images"]) == 2


# --- progress (no extra needed) -------------------------------------------------------------


class Recorder:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.reports: list[tuple[float, float | None, str | None]] = []

    async def report_progress(self, progress: float, total: float | None = None,
                              message: str | None = None) -> None:
        self.reports.append((progress, total, message))
        if self.fail:
            raise RuntimeError("client went away")


async def test_progress_reaches_n_and_always_increases() -> None:
    rec = Recorder()
    progress = ImageProgress(rec, 3)
    await progress.started(0)
    await progress.started(1)
    await progress.started(0)  # a retry of the same request is not a new start
    await progress.finished(1, ok=True)
    await progress.started(2)
    await progress.finished(0, ok=False)
    await progress.finished(2, ok=True)
    await progress.finished(2, ok=True)  # reported once
    values = [p for p, _, _ in rec.reports]
    assert values == [0.5, 1.0, 1.5, 2.0, 2.5, 3.0]
    assert {t for _, t, _ in rec.reports} == {3.0}
    assert [m for _, _, m in rec.reports] == [
        "Generating image 1 of 3", "Generating image 2 of 3", "Image 1 of 3 done",
        "Generating image 3 of 3", "Image 2 of 3 failed", "Image 3 of 3 done"]


async def test_a_failing_progress_report_never_fails_the_call() -> None:
    rec = Recorder(fail=True)
    progress = ImageProgress(rec, 1)
    await progress.started(0)
    await progress.finished(0, ok=True)
    assert len(rec.reports) == 2
    await ImageProgress(None, 1).started(0)  # no context at all: nothing to report to


async def test_sync_call_reports_each_image_start_and_end(
    tmp_path: Path, store: ImageStore, models: FakeModels
) -> None:
    server, _ = app(tmp_path, store, models, NO_CONFIRM, tasks="off")
    seen: list[tuple[float, float | None, str | None]] = []

    async def on_progress(progress: float, total: float | None, message: str | None) -> None:
        seen.append((progress, total, message))

    async with Client(server, mode=MODERN, progress_handler=on_progress) as client:
        result = await client.call_tool("generate_image", {**TWO, "n": 3})
    assert len(result.structured_content["images"]) == 3
    values = [p for p, _, _ in seen]
    assert len(seen) == 6 and values == sorted(set(values)) and values[-1] == 3.0
    assert {t for _, t, _ in seen} == {3.0}
    assert sum(m.startswith("Generating image") for _, _, m in seen if m) == 3
    assert sum(m.endswith("done") for _, _, m in seen if m) == 3


async def test_failed_images_are_reported_as_failed(
    tmp_path: Path, store: ImageStore
) -> None:
    bad = api_error_for_tests(400)
    models = FakeModels(outcomes=[image_response(png_bytes()), bad])
    server, services = app(tmp_path, store, models, NO_CONFIRM, tasks="off")
    services.engine.max_concurrency = 1
    seen: list[str] = []

    async def on_progress(progress: float, total: float | None, message: str | None) -> None:
        seen.append(message or "")

    async with Client(server, mode=MODERN, progress_handler=on_progress) as client:
        result = await client.call_tool("generate_image", TWO)
    assert result.structured_content["request"]["n_returned"] == 1
    assert seen == ["Generating image 1 of 2", "Image 1 of 2 done",
                    "Generating image 2 of 2", "Image 2 of 2 failed"]
    assert ledger_rows(store) == [(1, 0.067)]  # the failed image was refunded


async def test_cancelling_a_sync_call_drops_images_waiting_for_a_slot(
    tmp_path: Path, store: ImageStore
) -> None:
    gate = Gate()
    models = FakeModels(default=gate)
    _, services = app(tmp_path, store, models, NO_CONFIRM, tasks="off")
    services.engine.max_concurrency = 1
    call = asyncio.ensure_future(run_generate(
        ctx_for(services), local=True, prompt="x", n=3, model_tier="nb2", resolution="1k",
        aspect_ratio=None, reference_images=[], negative_prompt=None, thinking_level=None,
        enable_grounding=False, preview="none", approved_cost_usd=None))

    async def first_sent() -> bool:
        return gate.entered == 1

    await wait_for(first_sent)
    assert ledger_total(store) == pytest.approx(0.201)  # 3 images reserved
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    gate.release.set()
    await asyncio.sleep(0.05)
    assert len(models.calls) == 1  # images 2 and 3 never reached Gemini
    assert ledger_rows(store) == [(1, 0.067)]  # image 1 was sent; 2 and 3 went back


# --- which calls become tasks ---------------------------------------------------------------


@needs_tasks
@pytest.mark.parametrize("args", [
    {"prompt": "x"},
    {"prompt": "x", "n": 1, "resolution": "1k", "model_tier": "nb2"},
    {"prompt": "x", "model_tier": "flash"},
])
async def test_fast_calls_stay_inline(
    tmp_path: Path, store: ImageStore, models: FakeModels, created: list[str],
    args: dict[str, Any]
) -> None:
    server, _ = app(tmp_path, store, models, NO_CONFIRM)
    async with Client(server, mode=MODERN, elicitation_handler=User(models)) as client:
        result = await client.call_tool("generate_image", {**args, "preview": "none"})
    assert result.is_error is False and len(result.structured_content["images"]) == 1
    assert created == []


@needs_tasks
@pytest.mark.parametrize(("tool", "args"), [
    ("generate_image", {"n": 2}),
    ("generate_image", {"resolution": "2k"}),
    ("generate_image", {"resolution": "4k"}),
    ("generate_image", {"model_tier": "pro"}),
    ("generate_image", {"thinking_level": "high"}),
    ("edit_image", {"n": 2}),
    ("edit_image", {"model_tier": "pro"}),
    ("upscale_image", {}),  # always slow, whatever the arguments
    ("upscale_image", {"resolution": "4k"}),
    ("layer_image", {"format": "png"}),
    ("layer_image", {"format": "svg"}),
])
async def test_slow_calls_become_tasks(
    tmp_path: Path, store: ImageStore, models: FakeModels, created: list[str],
    tool: str, args: dict[str, Any]
) -> None:
    server, _ = app(tmp_path, store, models, NO_CONFIRM)
    if tool == "generate_image":
        base: dict[str, Any] = {"prompt": "x", "preview": "none"}
    else:
        src = tmp_path / "src.png"
        src.write_bytes(png_bytes((64, 64)))
        base = {"image": str(src), "preview": "none"}
        if tool == "edit_image":
            base["instruction"] = "make it blue"
    async with Client(server, mode=MODERN, elicitation_handler=User(models)) as client:
        result = await client.call_tool(tool, {**base, **args})
    assert result.is_error is False, result.content
    assert created == [tool]
    assert len(models.calls) == args.get("n", 1)


@needs_tasks
async def test_slow_call_runs_as_a_task(
    tmp_path: Path, store: ImageStore, models: FakeModels
) -> None:
    from fastmcp_tasks import call_tool_task

    server, _ = app(tmp_path, store, models, NO_CONFIRM)
    async with Client(server, mode=MODERN, elicitation_handler=User(models)) as client:
        task = await call_tool_task(client, "generate_image", TWO)
        created = task.create_result
        assert created.status == "working"
        assert created.poll_interval_ms == int(POLL_INTERVAL.total_seconds() * 1000) == 2000
        assert created.ttl_ms == 15 * 60 * 1000  # the framework default (design 5.1)
        result = await task.result()
        status = await task.status()
    assert status.status == "completed"
    assert len(result.structured_content["images"]) == 2
    assert result.structured_content["cost"] == {
        "estimated_usd": 0.134, "confirmed": False, "budget_remaining_usd": 9.866}
    assert ledger_rows(store) == [(2, 0.134)]


@needs_tasks
async def test_task_progress_shows_in_the_task_status(
    tmp_path: Path, store: ImageStore
) -> None:
    from fastmcp_tasks import call_tool_task

    gate = Gate()
    models = FakeModels(default=gate)
    server, services = app(tmp_path, store, models, NO_CONFIRM)
    services.engine.max_concurrency = 1
    async with Client(server, mode=MODERN, elicitation_handler=User(models)) as client:
        task = await call_tool_task(client, "generate_image", TWO)

        async def first_sent() -> bool:
            return gate.entered == 1

        await wait_for(first_sent)

        async def message_shown() -> bool:
            return (await task.status()).status_message == "Generating image 1 of 2"

        await wait_for(message_shown)
        gate.release.set()
        result = await task.result()
    assert len(result.structured_content["images"]) == 2


@needs_tasks
async def test_tools_list_is_the_same_with_and_without_tasks(
    tmp_path: Path, store: ImageStore, models: FakeModels
) -> None:
    on, _ = app(tmp_path, store, models, NO_CONFIRM)
    off, _ = app(tmp_path, store, models, NO_CONFIRM, tasks="off")
    for mode in (MODERN, "legacy"):
        listed = await raw_tools(on, mode)
        assert listed == await raw_tools(off, mode)
        assert all("execution" not in tool for tool in listed)


@needs_tasks
async def test_compat_surface_never_runs_tasks(
    tmp_path: Path, store: ImageStore, models: FakeModels, created: list[str]
) -> None:
    server, services = app(tmp_path, store, models, NO_CONFIRM, compat="0.4")
    from nanobanana_mcp_server.core.server import NanoBananaMCP

    assert NanoBananaMCP(services.server_config, services).tasks_enabled is False
    async with Client(server, mode=MODERN, elicitation_handler=User(models)) as client:
        result = await client.call_tool("generate_image", {"prompt": "x", "n": 2})
    assert result.is_error is False and created == []


# --- clients without Tasks run inline (design 5.4) -----------------------------------------


@needs_tasks
async def test_legacy_client_runs_slow_calls_inline_with_progress(
    tmp_path: Path, store: ImageStore, models: FakeModels, created: list[str]
) -> None:
    server, _ = app(tmp_path, store, models, NO_CONFIRM)
    seen: list[float] = []

    async def on_progress(progress: float, total: float | None, message: str | None) -> None:
        seen.append(progress)

    async with Client(server, mode="legacy", progress_handler=on_progress) as client:
        result = await client.call_tool("generate_image", PRO_4K)
    assert result.is_error is False
    assert len(result.structured_content["images"]) == 4
    assert created == []  # never a task on a handshake-era connection
    assert len(seen) == 8 and seen[-1] == 4.0
    assert ledger_rows(store) == [(4, 0.96)]


@needs_tasks
async def test_modern_client_without_the_extension_runs_inline(
    tmp_path: Path, store: ImageStore, models: FakeModels, created: list[str]
) -> None:
    server, _ = app(tmp_path, store, models, NO_CONFIRM)
    seen: list[float] = []

    async def on_progress(progress: float, total: float | None, message: str | None) -> None:
        seen.append(progress)

    async with NoTasksClient(server, mode=MODERN, progress_handler=on_progress) as client:
        result = await client.call_tool("generate_image", PRO_4K)
    assert result.is_error is False and created == []
    assert len(seen) == 8 and seen[-1] == 4.0


@needs_tasks
async def test_client_without_elicitation_gets_confirmation_required_inline(
    tmp_path: Path, store: ImageStore, models: FakeModels, created: list[str]
) -> None:
    server, _ = app(tmp_path, store, models)
    async with Client(server, mode=MODERN) as client:  # tasks declared, elicitation not
        result = await client.call_tool("generate_image", PRO_4K, raise_on_error=False)
        err = error_of(result)
        assert err["code"] == "confirmation_required"
        assert err["details"]["estimated_cost_usd"] == 0.96
        assert models.calls == [] and ledger_rows(store) == []
        # ... and the documented retry with approved_cost_usd: no question asked
        result = await client.call_tool("generate_image", {**PRO_4K, "approved_cost_usd": 0.96})
    assert created == []  # a task could not ask this client anything, so both ran inline
    assert result.structured_content["cost"]["confirmed"] is True
    assert len(models.calls) == 4 and ledger_rows(store) == [(4, 0.96)]


# --- the spend gate inside a task (design 5.4, 6.4) ------------------------------------------


@needs_tasks
async def test_confirmation_inside_a_task_parks_it_before_any_spend(
    tmp_path: Path, store: ImageStore, models: FakeModels
) -> None:
    from fastmcp_tasks import call_tool_task

    server, _ = app(tmp_path, store, models)
    user = User(models)
    async with Client(server, mode=MODERN, elicitation_handler=user) as client:
        task = await call_tool_task(client, "generate_image", PRO_4K)

        async def asking() -> bool:
            return (await task.status()).status == "input_required"

        await wait_for(asking)
        status = await task.status()
        (request,) = status.input_requests.values()
        assert "$0.96" in json.dumps(request)
        assert models.calls == [] and ledger_rows(store) == []  # nothing reserved yet
        result = await task.result()  # answers through tasks/update
    assert user.calls_when_asked == [0] and len(models.calls) == 4
    assert result.structured_content["cost"] == {
        "estimated_usd": 0.96, "confirmed": True, "budget_remaining_usd": 9.04}
    assert ledger_rows(store) == [(4, 0.96)]  # one booking: no double charge


@needs_tasks
@pytest.mark.parametrize("answer", ["decline", "cancel", "unchecked"])
async def test_confirmation_inside_a_task_declined_never_calls_gemini(
    tmp_path: Path, store: ImageStore, models: FakeModels, answer: str
) -> None:
    server, _ = app(tmp_path, store, models)
    user = User(models, answer)
    async with Client(server, mode=MODERN, elicitation_handler=user) as client:
        result = await client.call_tool("generate_image", PRO_4K, raise_on_error=False)
    assert error_of(result)["code"] == "spend_declined"
    assert len(user.asked) == 1 and models.calls == [] and ledger_rows(store) == []


@needs_tasks
async def test_confirmation_inside_an_edit_task(
    tmp_path: Path, store: ImageStore, models: FakeModels, created: list[str]
) -> None:
    src = tmp_path / "src.png"
    src.write_bytes(png_bytes())
    server, _ = app(tmp_path, store, models)
    user = User(models)
    args = {"image": str(src), "instruction": "stormy sky", "n": 4, "model_tier": "pro",
            "resolution": "4k", "preview": "none"}
    async with Client(server, mode=MODERN, elicitation_handler=user) as client:
        result = await client.call_tool("edit_image", args)
    assert created == ["edit_image"] and user.calls_when_asked == [0]
    assert len(models.calls) == 4 and ledger_rows(store) == [(4, 0.96)]
    assert result.structured_content["cost"]["confirmed"] is True


@needs_tasks
async def test_hard_cap_holds_inside_a_task(
    tmp_path: Path, store: ImageStore, models: FakeModels, created: list[str]
) -> None:
    cap = BudgetPolicy(confirm_above_usd=0.5, limits=(SpendLimit("owner", "day", 0.5),),
                       tz=UTC, rate_per_minute=0)
    server, _ = app(tmp_path, store, models, cap)
    user = User(models)
    async with Client(server, mode=MODERN, elicitation_handler=user) as client:
        result = await client.call_tool(
            "generate_image", {**PRO_4K, "approved_cost_usd": 100.0}, raise_on_error=False)
    err = error_of(result)
    assert err["code"] == "budget_exceeded" and err["details"]["limit_usd"] == 0.5
    assert created == ["generate_image"]  # it ran as a task, and the cap still held
    assert user.asked == [] and models.calls == []
    assert ledger_total(store) == 0


@needs_tasks
async def test_partial_success_inside_a_task_books_only_returned_images(
    tmp_path: Path, store: ImageStore, created: list[str]
) -> None:
    bad = api_error_for_tests(400)
    models = FakeModels(outcomes=[image_response(png_bytes()), bad, bad,
                                  image_response(png_bytes((9, 9)))])
    server, _ = app(tmp_path, store, models)
    async with Client(server, mode=MODERN, elicitation_handler=User(models)) as client:
        result = await client.call_tool("generate_image", PRO_4K)
    assert created == ["generate_image"]
    assert result.structured_content["request"]["n_returned"] == 2
    assert result.structured_content["cost"]["estimated_usd"] == 0.48
    assert ledger_rows(store) == [(2, 0.48)]


@needs_tasks
async def test_a_failed_task_refunds_everything(
    tmp_path: Path, store: ImageStore, created: list[str]
) -> None:
    models = FakeModels(default=api_error_for_tests(400))
    server, _ = app(tmp_path, store, models, NO_CONFIRM)
    async with Client(server, mode=MODERN, elicitation_handler=User(models)) as client:
        result = await client.call_tool("generate_image", TWO, raise_on_error=False)
    assert result.is_error is True and created == ["generate_image"]
    assert len(models.calls) == 2 and ledger_rows(store) == []


# --- cancellation -----------------------------------------------------------------------------


@needs_tasks
async def test_cancel_stops_images_that_have_not_started(
    tmp_path: Path, store: ImageStore
) -> None:
    from fastmcp_tasks import call_tool_task

    gate = Gate()
    models = FakeModels(default=gate)
    server, services = app(tmp_path, store, models, NO_CONFIRM)
    services.engine.max_concurrency = 1  # images 2 and 3 wait for the slot
    async with Client(server, mode=MODERN, elicitation_handler=User(models)) as client:
        task = await call_tool_task(client, "generate_image", {**TWO, "n": 3})

        async def first_sent() -> bool:
            return gate.entered == 1

        await wait_for(first_sent)
        assert ledger_total(store) == pytest.approx(0.201)
        await task.cancel()

        async def settled() -> bool:
            return ledger_rows(store) == [(1, 0.067)]  # the image that was sent stays booked

        await wait_for(settled)
        assert (await task.status()).status == "cancelled"
        gate.release.set()
        await asyncio.sleep(0.1)
    assert len(models.calls) == 1  # the two images that had not started never reached Gemini
    assert ledger_rows(store) == [(1, 0.067)]
    assert not list((tmp_path / "out").glob("*.png"))


@needs_tasks
async def test_cancel_while_waiting_for_the_confirmation(
    tmp_path: Path, store: ImageStore, models: FakeModels
) -> None:
    from fastmcp_tasks import call_tool_task

    server, _ = app(tmp_path, store, models)
    async with Client(server, mode=MODERN, elicitation_handler=User(models)) as client:
        task = await call_tool_task(client, "generate_image", PRO_4K)

        async def asking() -> bool:
            return (await task.status()).status == "input_required"

        await wait_for(asking)
        await task.cancel()
        assert (await task.status()).status == "cancelled"
        await asyncio.sleep(0.1)
    assert models.calls == [] and ledger_rows(store) == []
