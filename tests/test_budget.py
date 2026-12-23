"""Spend guard (design 6.4): estimates, reservation and refund, caps, windows, rate limit.

All offline: fake Gemini models, SQLite under ``tmp_path``, injected clocks.
Windows are tested in explicit time zones (``UTC``, ``Asia/Shanghai``) and in
the machine's local zone with ``TZ`` set for the test.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
import json
import threading
import time
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from fastmcp import Client
import pytest

from nanobanana_mcp_server.budget import (
    BudgetPolicy,
    GenerationRateLimit,
    SpendLedger,
    SpendLimit,
    caller_owner,
    estimate_cost,
    period_start,
)
from nanobanana_mcp_server.config.settings import ServerConfig
from nanobanana_mcp_server.confirm import open_spend_gate
from nanobanana_mcp_server.core.exceptions import ConfigurationError, ToolCallError
from nanobanana_mcp_server.models import load_registry
from nanobanana_mcp_server.services import build_services
from nanobanana_mcp_server.store import ImageStore, StateStore, format_ts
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

pytestmark = [pytest.mark.integration]

MODERN = "2026-07-28"
T0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
SHANGHAI = ZoneInfo("Asia/Shanghai")
PRO_4K = {"prompt": "x", "n": 4, "model_tier": "pro", "resolution": "4k", "preview": "none"}


class Clock:
    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def policy(*limits: SpendLimit, confirm: float | None = None, tz: Any = UTC,
           rate: int = 0) -> BudgetPolicy:
    return BudgetPolicy(confirm_above_usd=confirm, limits=limits, tz=tz, rate_per_minute=rate)


DAY10 = SpendLimit("owner", "day", 10.0)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def store(tmp_path: Path, clock: Clock):
    s = ImageStore(tmp_path / "out", clock=clock)
    yield s
    s.close()


def ledger(store: ImageStore, *limits: SpendLimit, tz: Any = UTC) -> SpendLedger:
    return SpendLedger(store.state, policy(*limits, tz=tz), clock=store.clock)


def book(store: ImageStore, usd: float, *, owner: str = "local", at: datetime | None = None,
         tool: str = "generate_image") -> None:
    """A past booking, written straight into spend_ledger."""
    store.state.reserve_spend(ts=format_ts(at or store.clock()), owner=owner,
                              model_id="m", images=1, est_usd=usd, tool=tool, checks=[])


def total(store: ImageStore, owner: str | None = None) -> float:
    return store.state.spend_total("0000", owner)


def guarded(tmp_path: Path, store: ImageStore | None, guard: BudgetPolicy,
            models: FakeModels | None = None) -> tuple[Any, Any, FakeModels]:
    models = models or FakeModels()
    server, services = tool_app(tmp_path, store=store, models=models)
    services.budget = guard
    return server, services, models


async def call(server: Any, args: dict[str, Any], *, tool: str = "generate_image",
               **client: Any) -> Any:
    async with Client(server, mode=MODERN, **client) as c:
        return await c.call_tool(tool, args, raise_on_error=False)


def error_of(result: Any) -> dict[str, Any]:
    assert result.is_error, result
    return json.loads(result.content[0].text)["error"]


# --- estimates and policy -------------------------------------------------------------------------


def test_estimate_is_registry_price_times_images() -> None:
    registry = load_registry({})
    assert estimate_cost(registry.get("pro"), "4k", 4) == 0.96  # design 5.3 example
    assert estimate_cost(registry.get("nb2"), "1k", 1) == 0.067
    assert estimate_cost(registry.get("nb2"), None, 2) == 0.134  # None = the 1K default
    assert estimate_cost(registry.get("flash"), "4k", 1) is None  # flash has no 4K price


def test_defaults_follow_design_question_5() -> None:
    local = BudgetPolicy.from_env("local", {})
    assert local.confirm_above_usd == 0.5 and local.rate_per_minute == 10
    assert local.limits == (SpendLimit("owner", "day", 10.0),)
    remote = BudgetPolicy.from_env("remote", {})
    assert remote.limits == (SpendLimit("owner", "day", 5.0), SpendLimit("global", "day", 10.0),
                             SpendLimit("global", "month", 50.0))
    assert BudgetPolicy.defaults("local") == replace(local, tz=None)
    assert BudgetPolicy.defaults("remote").limits == remote.limits


def test_environment_overrides_and_zero_turns_limits_off() -> None:
    env = {"NANOBANANA_CONFIRM_ABOVE_USD": "0", "NANOBANANA_DAILY_BUDGET_USD": "0",
           "NANOBANANA_MONTHLY_BUDGET_USD": "30", "NANOBANANA_RATE_LIMIT_PER_MINUTE": "0",
           "NANOBANANA_BUDGET_TZ": "Asia/Shanghai"}
    local = BudgetPolicy.from_env("local", env)
    assert local.confirm_above_usd is None and local.rate_per_minute == 0
    assert local.limits == (SpendLimit("owner", "month", 30.0),)
    assert local.tz == SHANGHAI
    remote = BudgetPolicy.from_env("remote", {"NANOBANANA_GLOBAL_DAILY_BUDGET_USD": "0",
                                              "NANOBANANA_DAILY_BUDGET_USD": "2.5"})
    assert remote.limits == (SpendLimit("owner", "day", 2.5), SpendLimit("global", "month", 50.0))
    assert "daily limit $2.50 per caller" in remote.describe()


@pytest.mark.parametrize(("name", "value"), [
    ("NANOBANANA_DAILY_BUDGET_USD", "-1"), ("NANOBANANA_DAILY_BUDGET_USD", "ten"),
    ("NANOBANANA_CONFIRM_ABOVE_USD", "nan"), ("NANOBANANA_MONTHLY_BUDGET_USD", "inf"),
    ("NANOBANANA_RATE_LIMIT_PER_MINUTE", "2.5"), ("NANOBANANA_BUDGET_TZ", "Mars/Olympus"),
])
def test_invalid_settings_stop_the_server(name: str, value: str) -> None:
    with pytest.raises(ConfigurationError, match=name):
        BudgetPolicy.from_env("local", {name: value})


def test_build_services_installs_the_guard_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NANOBANANA_DAILY_BUDGET_USD", "3")
    config = ServerConfig(gemini_api_key="k", image_output_dir=str(tmp_path), profile="remote")
    services = build_services(config)
    assert services.budget is not None
    assert services.budget.limits[0] == SpendLimit("owner", "day", 3.0)
    assert SpendLimit("global", "day", 10.0) in services.budget.limits


# --- windows (time zones written out) ------------------------------------------------------------


def test_day_window_in_an_explicit_zone() -> None:
    # 2026-12-01 15:59:59Z is 23:59:59 on Dec 1 in Shanghai (UTC+8); 16:00Z is Dec 2.
    assert period_start("day", datetime(2026, 12, 1, 15, 59, 59, tzinfo=UTC), SHANGHAI) == \
        datetime(2026, 11, 30, 16, 0, tzinfo=UTC)
    assert period_start("day", datetime(2026, 12, 1, 16, 0, 0, tzinfo=UTC), SHANGHAI) == \
        datetime(2026, 12, 1, 16, 0, tzinfo=UTC)
    assert period_start("month", datetime(2026, 11, 30, 16, 0, tzinfo=UTC), SHANGHAI) == \
        datetime(2026, 11, 30, 16, 0, tzinfo=UTC)  # already December in Shanghai
    assert period_start("month", datetime(2026, 11, 30, 15, 59, tzinfo=UTC), UTC) == \
        datetime(2026, 11, 1, tzinfo=UTC)


def test_day_window_in_the_machine_local_zone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        # 2026-03-08 is the US DST switch: midnight is still EST (UTC-5).
        assert period_start("day", datetime(2026, 3, 8, 12, 0, tzinfo=UTC), None) == \
            datetime(2026, 3, 8, 5, 0, tzinfo=UTC)
        assert period_start("month", datetime(2026, 7, 1, 3, 0, tzinfo=UTC), None) == \
            datetime(2026, 6, 1, 4, 0, tzinfo=UTC)  # still June 30 in New York (EDT)
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()


def test_yesterday_does_not_count_today(store: ImageStore, clock: Clock) -> None:
    clock.now = datetime(2026, 12, 1, 16, 30, tzinfo=UTC)  # 00:30 Dec 2 in Shanghai
    book(store, 9.0, at=datetime(2026, 12, 1, 15, 59, 59, tzinfo=UTC))  # 23:59:59 Dec 1
    shanghai = ledger(store, DAY10, tz=SHANGHAI)
    assert shanghai.check("local", 5.0).exceeded is None
    utc = ledger(store, DAY10, tz=UTC)  # still Dec 1 in UTC: 9 + 5 > 10
    assert utc.check("local", 5.0).exceeded is not None


def test_month_window_and_monthly_cap(store: ImageStore, clock: Clock) -> None:
    month = SpendLimit("owner", "month", 20.0)
    book(store, 15.0, at=datetime(2026, 11, 30, 23, 0, tzinfo=UTC))
    book(store, 15.0, at=datetime(2026, 12, 1, 0, 0, tzinfo=UTC))
    led = ledger(store, month)
    assert led.check("local", 5.0).exceeded is None  # 15 + 5 = 20: at the cap is allowed
    with pytest.raises(ToolCallError) as e:
        led.reserve(owner="local", tool="generate_image", model_id="m", images=1,
                    unit_usd=5.01)
    assert e.value.code == "budget_exceeded"
    assert e.value.details["period"] == "month" and e.value.details["spent_usd"] == 15.0


# --- reservation, refund, settle -----------------------------------------------------------------


def test_reserve_refund_and_partial_settle(store: ImageStore) -> None:
    led = ledger(store, DAY10)
    r = led.reserve(owner="local", tool="generate_image", model_id="m", images=4,
                    unit_usd=0.24)
    assert total(store) == pytest.approx(0.96)
    led.refund(r)
    assert total(store) == 0
    r2 = led.reserve(owner="local", tool="edit_image", model_id="m", images=4, unit_usd=0.24)
    assert led.settle(r2, images=2, model_id="gemini-3-pro-image") == pytest.approx(0.48)
    assert total(store) == pytest.approx(0.48)
    r3 = led.reserve(owner="local", tool="edit_image", model_id="m", images=1, unit_usd=0.1)
    assert led.settle(r3, images=0, model_id=None) == 0.0
    assert total(store) == pytest.approx(0.48)
    assert led.remaining_today("local") == pytest.approx(9.52)


@pytest.mark.asyncio
async def test_failed_call_is_refunded(tmp_path: Path, store: ImageStore) -> None:
    models = FakeModels(default=lambda: api_error_for_tests(400))
    server, _, models = guarded(tmp_path, store, policy(DAY10), models)
    result = await call(server, {"prompt": "x", "n": 2})
    assert error_of(result)["code"] == "upstream_error"
    assert models.calls and total(store) == 0


@pytest.mark.asyncio
async def test_partial_success_keeps_only_the_returned_images(
    tmp_path: Path, store: ImageStore
) -> None:
    bad = api_error_for_tests(400)
    models = FakeModels(outcomes=[image_response(png_bytes()), bad, bad,
                                  image_response(png_bytes((9, 9)))])
    server, _, _ = guarded(tmp_path, store, policy(DAY10), models)
    result = await call(server, PRO_4K)
    assert result.is_error is False
    assert result.structured_content["request"]["n_returned"] == 2
    assert result.structured_content["cost"] == {
        "estimated_usd": 0.48, "confirmed": False, "budget_remaining_usd": 9.52}
    assert total(store) == pytest.approx(0.48)


@pytest.mark.asyncio
async def test_cancelled_call_stays_booked(tmp_path: Path, store: ImageStore) -> None:
    async def hang() -> Any:
        await asyncio.sleep(3600)

    _, services, models = guarded(tmp_path, store, policy(DAY10), FakeModels(default=hang))
    task = asyncio.ensure_future(run_generate(
        ctx_for(services), local=True, prompt="x", n=1, model_tier="nb2", resolution="1k",
        aspect_ratio=None, reference_images=[], negative_prompt=None, thinking_level=None,
        enable_grounding=False, preview="none", approved_cost_usd=None))
    for _ in range(100):
        await asyncio.sleep(0.01)
        if models.calls:  # booked is not enough: a call cancelled before it goes out is refunded
            break
    assert models.calls and total(store) == pytest.approx(0.067)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert total(store) == pytest.approx(0.067)  # it had gone out: Google may charge for it


# --- hard caps -------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_hard_cap_rejects_without_asking_or_calling_gemini(
    tmp_path: Path, store: ImageStore
) -> None:
    book(store, 9.5)
    server, _, models = guarded(tmp_path, store, policy(DAY10, confirm=0.5))
    asked: list[str] = []

    async def user(message: str, *args: Any) -> Any:
        asked.append(message)
        return {"confirm": True}

    result = await call(server, {**PRO_4K, "approved_cost_usd": 100.0}, elicitation_handler=user)
    err = error_of(result)
    assert err["code"] == "budget_exceeded" and err["retryable"] is False
    assert err["details"] == {"estimated_cost_usd": 0.96, "spent_usd": 9.5, "limit_usd": 10.0,
                              "period": "day", "scope": "owner"}
    assert asked == [] and models.calls == []
    assert total(store) == pytest.approx(9.5)


@pytest.mark.asyncio
async def test_spending_up_to_the_cap_exactly_is_allowed(tmp_path: Path, store: ImageStore) -> None:
    book(store, 9.04)
    server, _, models = guarded(tmp_path, store, policy(DAY10))
    result = await call(server, PRO_4K)
    assert result.is_error is False and len(models.calls) == 4
    assert result.structured_content["cost"]["budget_remaining_usd"] == 0.0
    again = await call(server, {"prompt": "x", "preview": "none"})
    assert error_of(again)["code"] == "budget_exceeded"
    assert len(models.calls) == 4


@pytest.mark.asyncio
async def test_without_a_ledger_the_caps_fail_closed(tmp_path: Path) -> None:
    server, _, models = guarded(tmp_path, None, policy(DAY10))
    result = await call(server, {"prompt": "x"})
    assert error_of(result)["code"] == "budget_exceeded"
    assert "ledger is unavailable" in error_of(result)["message"]
    assert models.calls == []


@pytest.mark.asyncio
async def test_a_tier_without_a_price_cannot_run_under_a_guard(
    tmp_path: Path, store: ImageStore
) -> None:
    _, services, _ = guarded(tmp_path, store, policy(DAY10))
    spec = replace(load_registry({}).get("nb2"), price_usd={})
    with pytest.raises(ToolCallError, match="no price"):
        await open_spend_gate(None, services, tool="generate_image", spec=spec,
                              resolution="1k", n=1, approved_cost_usd=None)


# --- 80 % of the daily cap ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_first_crossing_of_80_percent_asks_once(tmp_path: Path, store: ImageStore) -> None:
    book(store, 7.95)
    server, _, models = guarded(tmp_path, store, policy(DAY10, confirm=0.5))
    crossing = await call(server, {"prompt": "x", "preview": "none"})  # 7.95 + 0.067 >= 8
    err = error_of(crossing)
    assert err["code"] == "confirmation_required"
    assert err["details"] == {"estimated_cost_usd": 0.067, "reason": "daily_limit_80_percent",
                              "spent_today_usd": 7.95, "daily_limit_usd": 10.0}
    assert "Spent today: $7.95 of the $10.00 daily limit." in err["message"]
    assert models.calls == []
    approved = await call(server, {"prompt": "x", "preview": "none", "approved_cost_usd": 0.07})
    assert approved.structured_content["cost"]["confirmed"] is True
    after = await call(server, {"prompt": "x", "preview": "none"})  # already past 80 %
    assert after.is_error is False
    assert after.structured_content["cost"]["confirmed"] is False
    assert len(models.calls) == 2


@pytest.mark.asyncio
async def test_staying_below_80_percent_does_not_ask(tmp_path: Path, store: ImageStore) -> None:
    book(store, 7.0)
    server, _, models = guarded(tmp_path, store, policy(DAY10, confirm=0.5))
    result = await call(server, {"prompt": "x", "preview": "none"})
    assert result.is_error is False and len(models.calls) == 1


# --- a MRTR answer is final, whatever changed meanwhile (R-T-P11-009 P1-1) ---------------------


class ChangingUser:
    """Answers the confirmation after something changed the ledger or the clock meanwhile."""

    def __init__(self, models: FakeModels, answer: str, change: Any) -> None:
        self.models, self.answer, self.change = models, answer, change
        self.asked = 0

    async def __call__(self, message: str, response_type: Any, params: Any, context: Any) -> Any:
        from fastmcp.client.elicitation import ElicitResult

        self.asked += 1
        assert self.models.calls == []
        self.change()
        if self.answer == "accept":
            return {"confirm": True}
        if self.answer == "unchecked":
            return {"confirm": False}
        return ElicitResult(action=self.answer)


def concurrent_spend(store: ImageStore) -> Any:
    return lambda: book(store, 0.1)  # another call pushed the day past 80 % meanwhile


def past_midnight(clock: Clock) -> Any:
    def change() -> None:
        clock.now = datetime(2026, 12, 2, 0, 0, 5, tzinfo=UTC)  # the day reset meanwhile
    return change


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["decline", "cancel", "unchecked"])
@pytest.mark.parametrize("change", ["concurrent_spend", "past_midnight"])
async def test_mrtr_decline_after_the_state_changed_never_calls_gemini(
    tmp_path: Path, store: ImageStore, clock: Clock, answer: str, change: str
) -> None:
    clock.now = datetime(2026, 12, 1, 23, 59, 55, tzinfo=UTC)
    book(store, 7.95)
    server, _, models = guarded(tmp_path, store, policy(DAY10, confirm=0.5))
    before = total(store)
    user = ChangingUser(models, answer,
                        concurrent_spend(store) if change == "concurrent_spend"
                        else past_midnight(clock))
    result = await call(server, {"prompt": "x", "preview": "none"}, elicitation_handler=user)
    err = error_of(result)
    assert err["code"] == "spend_declined"
    assert user.asked == 1 and models.calls == []
    expected = before + (0.1 if change == "concurrent_spend" else 0.0)
    assert total(store) == pytest.approx(expected)  # no reservation left behind
    rows = store.state._conn.execute("SELECT COUNT(*) FROM spend_ledger").fetchone()[0]
    assert rows == (2 if change == "concurrent_spend" else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["concurrent_spend", "past_midnight"])
async def test_mrtr_accept_after_the_state_changed_runs_once_confirmed(
    tmp_path: Path, store: ImageStore, clock: Clock, change: str
) -> None:
    clock.now = datetime(2026, 12, 1, 23, 59, 55, tzinfo=UTC)
    book(store, 7.95)
    server, _, models = guarded(tmp_path, store, policy(DAY10, confirm=0.5))
    user = ChangingUser(models, "accept",
                        concurrent_spend(store) if change == "concurrent_spend"
                        else past_midnight(clock))
    result = await call(server, {"prompt": "x", "preview": "none"}, elicitation_handler=user)
    assert result.is_error is False, result.content
    assert result.structured_content["cost"]["confirmed"] is True
    assert user.asked == 1 and len(models.calls) == 1


@pytest.mark.asyncio
async def test_remote_global_cap_crossing_80_percent_is_the_one_shown(
    tmp_path: Path, store: ImageStore
) -> None:
    # R-T-P11-009 P3-1: alice is at $3.50 of her $5 (70 %), everyone at $7.95 of
    # the global $10; the global cap is the one this call takes past 80 %.
    remote = replace(BudgetPolicy.from_env("remote", {"NANOBANANA_BUDGET_TZ": "UTC"}),
                     rate_per_minute=0)
    book(store, 3.5)  # the caller (local owner)
    book(store, 4.45, owner="bob")
    server, _, models = guarded(tmp_path, store, remote)
    err = error_of(await call(server, {"prompt": "x", "preview": "none"}))
    assert err["code"] == "confirmation_required"
    assert err["details"] == {"estimated_cost_usd": 0.067, "reason": "daily_limit_80_percent",
                              "spent_today_usd": 7.95, "daily_limit_usd": 10.0}
    assert "Spent today: $7.95 of the $10.00 daily limit." in err["message"]
    assert models.calls == []


# --- concurrency -------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_two_concurrent_calls_cannot_both_spend_the_rest(
    tmp_path: Path, store: ImageStore
) -> None:
    book(store, 8.5)  # 1.5 left; each call wants 0.96
    server, _, models = guarded(tmp_path, store, policy(DAY10))
    async with Client(server, mode=MODERN) as client:
        results = await asyncio.gather(
            client.call_tool("generate_image", PRO_4K, raise_on_error=False),
            client.call_tool("generate_image", PRO_4K, raise_on_error=False))
    ok = [r for r in results if not r.is_error]
    failed = [error_of(r)["code"] for r in results if r.is_error]
    assert len(ok) == 1 and failed == ["budget_exceeded"]
    assert len(models.calls) == 4
    assert total(store) == pytest.approx(9.46)


def test_two_connections_reserving_at_once_never_pass_the_cap(tmp_path: Path) -> None:
    # Two processes sharing state.db: BEGIN IMMEDIATE serialises check and booking.
    root = tmp_path / "shared"
    first, second = ImageStore(root), ImageStore(root)
    try:
        cap = SpendLimit("global", "day", 1.0)
        barrier = threading.Barrier(8)
        outcomes: list[str] = []

        def spend(s: ImageStore, owner: str) -> None:
            led = ledger(s, cap)
            barrier.wait()
            try:
                led.reserve(owner=owner, tool="generate_image", model_id="m", images=1,
                            unit_usd=0.3)
                outcomes.append("ok")
            except ToolCallError as e:
                outcomes.append(e.code)

        threads = [threading.Thread(target=spend, args=(s, f"o{i}"))
                   for i, s in enumerate([first, second] * 4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert outcomes.count("ok") == 3 and outcomes.count("budget_exceeded") == 5
        assert total(first) == pytest.approx(0.9)
    finally:
        first.close()
        second.close()


# --- remote: per-caller and global caps ------------------------------------------------------------


def test_callers_have_separate_daily_caps_under_a_global_one(store: ImageStore) -> None:
    remote = BudgetPolicy.from_env("remote", {"NANOBANANA_BUDGET_TZ": "UTC"})
    led = SpendLedger(store.state, remote, clock=store.clock)

    def spend(owner: str, usd: float) -> str:
        try:
            led.reserve(owner=owner, tool="generate_image", model_id="m", images=1,
                        unit_usd=usd)
        except ToolCallError as e:
            return f"{e.details['scope']}-{e.details['period']}"
        return "ok"

    assert spend("alice", 4.9) == "ok"
    assert spend("alice", 0.24) == "owner-day"  # alice: 4.9 + 0.24 > 5
    assert spend("bob", 4.9) == "ok"  # bob's own $5 is untouched by alice
    assert spend("carol", 0.24) == "global-day"  # 9.8 + 0.24 > 10 for everyone
    assert spend("carol", 0.2) == "ok"
    assert total(store, "alice") == pytest.approx(4.9) and total(store) == pytest.approx(10.0)
    assert led.remaining_today("bob") == 0.0  # the global cap is the tighter one
    assert led.remaining_today("dave") == 0.0


def test_global_monthly_cap_spans_days_and_callers(store: ImageStore, clock: Clock) -> None:
    remote = BudgetPolicy.from_env("remote", {"NANOBANANA_BUDGET_TZ": "UTC"})
    led = SpendLedger(store.state, remote, clock=store.clock)
    for day in range(1, 11):  # $4.9 a day by different callers: $49 by Dec 10
        book(store, 4.9, owner=f"u{day}", at=datetime(2026, 12, day, 1, tzinfo=UTC))
    clock.now = datetime(2026, 12, 11, 9, tzinfo=UTC)
    with pytest.raises(ToolCallError) as e:
        led.reserve(owner="new", tool="generate_image", model_id="m", images=1, unit_usd=1.5)
    assert (e.value.details["scope"], e.value.details["period"]) == ("global", "month")
    clock.now = datetime(2027, 1, 1, 0, 0, 1, tzinfo=UTC)
    led.reserve(owner="new", tool="generate_image", model_id="m", images=1, unit_usd=1.5)


@pytest.mark.asyncio
async def test_tool_books_spend_under_the_callers_owner(
    tmp_path: Path, store: ImageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    import nanobanana_mcp_server.confirm as confirm_mod

    who = {"owner": "alice"}
    monkeypatch.setattr(confirm_mod, "caller_owner", lambda ctx=None: who["owner"])
    remote = BudgetPolicy.from_env("remote", {"NANOBANANA_BUDGET_TZ": "UTC",
                                              "NANOBANANA_CONFIRM_ABOVE_USD": "0"})
    server, _, models = guarded(tmp_path, store, remote)
    book(store, 4.5, owner="alice")
    over = await call(server, PRO_4K)
    assert error_of(over)["details"]["scope"] == "owner"
    who["owner"] = "bob"
    ok = await call(server, PRO_4K)
    assert ok.is_error is False
    assert ok.structured_content["cost"]["budget_remaining_usd"] == pytest.approx(4.04)
    assert total(store, "bob") == pytest.approx(0.96) and len(models.calls) == 4


def test_owner_is_local_without_an_access_token() -> None:
    assert caller_owner() == "local"


def test_owner_comes_from_the_access_token(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    import fastmcp.server.dependencies as deps

    monkeypatch.setattr(deps, "get_access_token",
                        lambda: SimpleNamespace(claims={"owner": "alice"}, client_id="c1"))
    assert caller_owner() == "alice"
    monkeypatch.setattr(deps, "get_access_token",
                        lambda: SimpleNamespace(claims={}, client_id="laptop"))
    assert caller_owner() == "laptop"


# --- rate limit ------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rate_limit_answers_rate_limited_before_the_tool_runs(
    tmp_path: Path, store: ImageStore
) -> None:
    server, _, models = guarded(tmp_path, store, policy(DAY10, rate=2))
    async with Client(server, mode=MODERN) as client:
        first = await client.call_tool("generate_image", {"prompt": "x", "preview": "none"})
        second = await client.call_tool("generate_image", {"prompt": "x", "preview": "none"})
        image_id = first.structured_content["images"][0]["image_id"]
        third = await client.call_tool("edit_image", {"image": image_id, "instruction": "y"},
                                       raise_on_error=False)
        listed = await client.call_tool("list_images", {})
        models_list = await client.call_tool("list_models", {})
    assert not first.is_error and not second.is_error
    err = error_of(third)
    assert err["code"] == "rate_limited" and err["retryable"] is True
    assert err["details"] == {"limit_per_minute": 2}
    assert not listed.is_error and not models_list.is_error  # only generation is limited
    assert len(models.calls) == 2 and total(store) == pytest.approx(0.134)


@pytest.mark.asyncio
async def test_rate_limit_is_per_caller_and_off_at_zero() -> None:
    owner = {"name": "alice"}
    limit = {"n": 1}
    middleware = GenerationRateLimit(lambda ctx: limit["n"], owner_of=lambda ctx: owner["name"])

    class Ctx:
        def __init__(self, name: str) -> None:
            from types import SimpleNamespace

            self.message = SimpleNamespace(name=name)
            self.fastmcp_context = None

    async def ok(context: Any) -> str:
        return "ran"

    assert await middleware.on_call_tool(Ctx("generate_image"), ok) == "ran"
    limited = await middleware.on_call_tool(Ctx("generate_image"), ok)
    assert limited.is_error
    owner["name"] = "bob"
    assert await middleware.on_call_tool(Ctx("edit_image"), ok) == "ran"
    assert await middleware.on_call_tool(Ctx("list_images"), ok) == "ran"
    limit["n"] = 0
    owner["name"] = "alice"
    assert await middleware.on_call_tool(Ctx("generate_image"), ok) == "ran"


@pytest.mark.asyncio
async def test_rate_limit_window_slides_after_60_seconds() -> None:
    # R-T-P11-009 P3-3: an injected monotonic clock; the slot frees 60 s after use.
    now = {"t": 1000.0}
    middleware = GenerationRateLimit(lambda ctx: 2, owner_of=lambda ctx: "alice",
                                     clock=lambda: now["t"])

    class Ctx:
        def __init__(self) -> None:
            from types import SimpleNamespace

            self.message = SimpleNamespace(name="generate_image")
            self.fastmcp_context = None

    async def ok(context: Any) -> str:
        return "ran"

    async def run() -> bool:
        return await middleware.on_call_tool(Ctx(), ok) == "ran"

    assert await run()  # t=1000
    now["t"] = 1030.0
    assert await run()  # t=1030: window full
    assert not await run()
    now["t"] = 1059.9
    assert not await run()  # the first call is still inside the last 60 s
    now["t"] = 1060.0
    assert await run()  # t=1000 left the window
    assert not await run()  # 1030 and 1060 fill it again
    now["t"] = 1090.0
    assert await run()  # 1030 left
    now["t"] = 1200.0
    assert await run() and await run()  # everything expired
    assert not await run()


@pytest.mark.asyncio
async def test_server_without_a_guard_has_no_rate_limit(tmp_path: Path, store: ImageStore) -> None:
    server, services = tool_app(tmp_path, store=store)
    assert services.budget is None
    async with Client(server, mode=MODERN) as client:
        results = [await client.call_tool("generate_image", {"prompt": "x", "preview": "none"})
                   for _ in range(12)]
    assert all(not r.is_error for r in results)


def test_ledger_rows_record_tool_model_and_images(store: ImageStore, clock: Clock) -> None:
    led = ledger(store, DAY10)
    r = led.reserve(owner="local", tool="edit_image", model_id="gemini-3-pro-image", images=3,
                    unit_usd=0.134)
    led.settle(r, images=2, model_id="gemini-3-pro-image-preview")
    state = StateStore(store.state.db_path)
    try:
        row = state._conn.execute(
            "SELECT ts, owner, model_id, images, est_usd, tool FROM spend_ledger").fetchone()
    finally:
        state.close()
    assert tuple(row) == (format_ts(clock.now), "local", "gemini-3-pro-image-preview", 2,
                          0.268, "edit_image")
