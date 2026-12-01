"""Spend confirmation in both protocol eras (design 5.3, 5.4, 8.3, appendix A.2). Offline.

The five combinations of appendix A.2 (4 images at 4K on Pro: $0.96, threshold
$0.50), each asserting how many requests reached the fake Gemini models and that
none did before the user answered:

| era    | transport             | client            | result                  | calls |
|--------|-----------------------|-------------------|-------------------------|-------|
| modern | memory / HTTP         | accepts           | confirmed (MRTR)        | 4     |
| modern | memory                | declines          | spend_declined          | 0     |
| modern | memory                | no elicitation    | confirmation_required   | 0     |
| legacy | memory / session HTTP | accepts           | confirmed (ctx.elicit)  | 4     |
| legacy | stateless HTTP        | accepts           | confirmation_required   | 0     |
"""

from __future__ import annotations

from datetime import UTC
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from fastmcp import Client
from fastmcp.client.elicitation import ElicitResult
from fastmcp.utilities.tests import asgi_server
from mcp.types import ElicitResult as WireElicitResult
from mcp.types import InputRequiredResult
import pytest

from nanobanana_mcp_server.budget import BudgetPolicy, SpendLimit
from nanobanana_mcp_server.confirm import (
    CONFIRM_KEY,
    Quote,
    client_can_elicit,
    confirm_spend,
    is_modern,
)
from nanobanana_mcp_server.core.exceptions import ToolCallError
from nanobanana_mcp_server.store import ImageStore
from tests._fakes import FakeModels, tool_app

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

MODERN = "2026-07-28"
EXPENSIVE = {"prompt": "a lighthouse", "n": 4, "model_tier": "pro", "resolution": "4k",
             "preview": "none"}
POLICY = BudgetPolicy(confirm_above_usd=0.5, limits=(SpendLimit("owner", "day", 10.0),),
                      tz=UTC, rate_per_minute=0)


@pytest.fixture
def store(tmp_path: Path):
    s = ImageStore(tmp_path / "out")
    yield s
    s.close()


@pytest.fixture
def models() -> FakeModels:
    return FakeModels()


@pytest.fixture
def server(tmp_path: Path, store: ImageStore, models: FakeModels) -> Any:
    server, services = tool_app(tmp_path, store=store, models=models)
    services.budget = POLICY
    return server


class User:
    """An elicitation handler: answers ``answer`` and records what Gemini had seen by then."""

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


def error_of(result: Any) -> dict[str, Any]:
    assert result.is_error, result
    return json.loads(result.content[0].text)["error"]


def ledger_total(store: ImageStore) -> float:
    return store.state.spend_total("0000")


# --- the five combinations (appendix A.2) ------------------------------------------------------


async def test_modern_in_memory_accept_confirms_through_mrtr(
    server: Any, models: FakeModels, store: ImageStore
) -> None:
    user = User(models)
    async with Client(server, mode=MODERN, elicitation_handler=user) as client:
        result = await client.call_tool("generate_image", EXPENSIVE, raise_on_error=False)
    assert result.is_error is False, result.content
    assert user.calls_when_asked == [0]
    assert "$0.96" in user.asked[0] and "Proceed?" in user.asked[0]
    assert len(models.calls) == 4
    cost = result.structured_content["cost"]
    assert cost == {"estimated_usd": 0.96, "confirmed": True, "budget_remaining_usd": 9.04}
    assert ledger_total(store) == pytest.approx(0.96)


async def test_modern_http_accept_confirms_through_mrtr(
    server: Any, models: FakeModels, store: ImageStore
) -> None:
    user = User(models)
    async with asgi_server(server, stateless_http=True) as http, \
            http.client(mode=MODERN, elicitation_handler=user) as client:
        await client.list_tools()  # learns the x-mcp-header mapping (Mcp-Param-Model)
        result = await client.call_tool("generate_image", EXPENSIVE, raise_on_error=False)
    assert result.is_error is False, result.content
    assert user.calls_when_asked == [0] and len(models.calls) == 4
    assert result.structured_content["cost"]["confirmed"] is True


@pytest.mark.parametrize("answer", ["decline", "cancel", "unchecked"])
async def test_modern_decline_is_spend_declined_and_never_calls_gemini(
    server: Any, models: FakeModels, store: ImageStore, answer: str
) -> None:
    user = User(models, answer)
    async with Client(server, mode=MODERN, elicitation_handler=user) as client:
        result = await client.call_tool("generate_image", EXPENSIVE, raise_on_error=False)
    err = error_of(result)
    assert err["code"] == "spend_declined" and err["retryable"] is False
    assert user.calls_when_asked == [0]
    assert models.calls == [] and ledger_total(store) == 0


async def test_modern_without_elicitation_is_confirmation_required(
    server: Any, models: FakeModels, store: ImageStore
) -> None:
    async with Client(server, mode=MODERN) as client:
        result = await client.call_tool("generate_image", EXPENSIVE, raise_on_error=False)
    err = error_of(result)
    assert err["code"] == "confirmation_required" and err["retryable"] is True
    assert err["details"]["estimated_cost_usd"] == 0.96
    assert err["details"]["reason"] == "above_confirm_threshold"
    assert "approved_cost_usd >= 0.96" in err["message"]
    assert models.calls == [] and ledger_total(store) == 0


@pytest.mark.parametrize("transport", ["memory", "session-http"])
async def test_legacy_accept_confirms_through_elicit(
    server: Any, models: FakeModels, store: ImageStore, transport: str
) -> None:
    user = User(models)
    if transport == "memory":
        async with Client(server, mode="legacy", elicitation_handler=user) as client:
            result = await client.call_tool("generate_image", EXPENSIVE, raise_on_error=False)
    else:
        async with asgi_server(server) as http, \
                http.client(mode="legacy", elicitation_handler=user) as client:
            result = await client.call_tool("generate_image", EXPENSIVE, raise_on_error=False)
    assert result.is_error is False, result.content
    assert user.calls_when_asked == [0] and len(models.calls) == 4
    assert result.structured_content["cost"]["confirmed"] is True
    assert ledger_total(store) == pytest.approx(0.96)


async def test_legacy_stateless_http_has_no_back_channel(
    server: Any, models: FakeModels, store: ImageStore
) -> None:
    user = User(models)
    async with asgi_server(server, stateless_http=True) as http, \
            http.client(mode="legacy", elicitation_handler=user) as client:
        result = await client.call_tool("generate_image", EXPENSIVE, raise_on_error=False)
    err = error_of(result)
    assert err["code"] == "confirmation_required"
    assert err["details"]["estimated_cost_usd"] == 0.96
    assert user.asked == [] and models.calls == [] and ledger_total(store) == 0


# --- around the five -----------------------------------------------------------------------------


@pytest.mark.parametrize("answer", ["decline", "cancel"])
async def test_legacy_decline_is_spend_declined(
    server: Any, models: FakeModels, store: ImageStore, answer: str
) -> None:
    user = User(models, answer)
    async with Client(server, mode="legacy", elicitation_handler=user) as client:
        result = await client.call_tool("generate_image", EXPENSIVE, raise_on_error=False)
    assert error_of(result)["code"] == "spend_declined"
    assert models.calls == [] and ledger_total(store) == 0


async def test_legacy_without_elicitation_is_confirmation_required(
    server: Any, models: FakeModels
) -> None:
    async with Client(server, mode="legacy") as client:
        result = await client.call_tool("generate_image", EXPENSIVE, raise_on_error=False)
    assert error_of(result)["code"] == "confirmation_required"
    assert models.calls == []


async def test_retry_with_approved_cost_runs_without_asking(
    server: Any, models: FakeModels, store: ImageStore
) -> None:
    async with Client(server, mode=MODERN) as client:
        first = await client.call_tool("generate_image", EXPENSIVE, raise_on_error=False)
        amount = error_of(first)["details"]["estimated_cost_usd"]
        second = await client.call_tool("generate_image", {**EXPENSIVE,
                                                           "approved_cost_usd": amount},
                                        raise_on_error=False)
    assert second.is_error is False
    assert second.structured_content["cost"]["confirmed"] is True
    assert len(models.calls) == 4 and ledger_total(store) == pytest.approx(0.96)


async def test_approved_cost_below_the_estimate_is_not_enough(
    server: Any, models: FakeModels, store: ImageStore
) -> None:
    async with Client(server, mode=MODERN) as client:
        result = await client.call_tool("generate_image", {**EXPENSIVE,
                                                           "approved_cost_usd": 0.95},
                                        raise_on_error=False)
    err = error_of(result)
    assert err["code"] == "confirmation_required"
    assert err["details"]["reason"] == "above_approved_cost"
    assert models.calls == [] and ledger_total(store) == 0


async def test_approved_cost_below_a_cheap_estimate_still_asks(
    server: Any, models: FakeModels
) -> None:
    # The caller said the user agreed to at most $0.01; $0.067 is more, so ask.
    user = User(models)
    async with Client(server, mode=MODERN, elicitation_handler=user) as client:
        result = await client.call_tool("generate_image", {"prompt": "x", "preview": "none",
                                                           "approved_cost_usd": 0.01},
                                        raise_on_error=False)
    assert result.is_error is False and len(user.asked) == 1
    assert result.structured_content["cost"]["confirmed"] is True


async def test_cheap_call_is_not_confirmed(server: Any, models: FakeModels) -> None:
    user = User(models)
    async with Client(server, mode=MODERN, elicitation_handler=user) as client:
        result = await client.call_tool("generate_image", {"prompt": "x", "preview": "none"},
                                        raise_on_error=False)
    assert user.asked == [] and len(models.calls) == 1
    assert result.structured_content["cost"] == {
        "estimated_usd": 0.067, "confirmed": False, "budget_remaining_usd": 9.933}


async def test_edit_is_confirmed_like_generate(
    server: Any, models: FakeModels, store: ImageStore
) -> None:
    user = User(models)
    async with Client(server, mode=MODERN, elicitation_handler=user) as client:
        made = await client.call_tool("generate_image", {"prompt": "x", "preview": "none"})
        image_id = made.structured_content["images"][0]["image_id"]
        edited = await client.call_tool("edit_image", {
            "image": image_id, "instruction": "bluer", "n": 4, "model_tier": "pro",
            "resolution": "4k", "preview": "none"}, raise_on_error=False)
    assert edited.is_error is False
    assert user.calls_when_asked == [1] and len(models.calls) == 5
    assert "Edit into 4 4K images" in user.asked[0]


async def test_compat_generate_passes_the_confirmation_round_through(
    tmp_path: Path, store: ImageStore, models: FakeModels
) -> None:
    server, services = tool_app(tmp_path, store=store, models=models, compat="0.4")
    services.budget = POLICY
    user = User(models)
    async with Client(server, mode=MODERN, elicitation_handler=user) as client:
        result = await client.call_tool("generate_image", {
            "prompt": "x", "n": 4, "model_tier": "pro", "resolution": "4k"},
            raise_on_error=False)
    assert result.is_error is False and user.calls_when_asked == [0]
    assert len(models.calls) == 4


# --- confirm_spend directly -------------------------------------------------------------------


QUOTE = Quote(tool="generate_image", estimated_usd=0.96, message="Proceed?",
              reason="above_confirm_threshold")


def modern_ctx(*, answer: Any = None, state: Any = None, caps: Any = None) -> Any:
    return SimpleNamespace(
        is_background_task=False,
        request_context=SimpleNamespace(protocol_version=MODERN),
        input_responses={CONFIRM_KEY: answer} if answer is not None else None,
        request_state=json.dumps(state) if state is not None else None,
        session=SimpleNamespace(client_capabilities=caps, can_send_request=False),
    )


ACCEPT = WireElicitResult(action="accept", content={"confirm": True})
ELICIT_CAPS = SimpleNamespace(elicitation=SimpleNamespace(form=None, url=None))


async def test_mrtr_retry_with_a_different_quote_is_invalid_argument() -> None:
    # Design 5.3: confirmed the cheap call, retried an expensive one.
    ctx = modern_ctx(answer=ACCEPT, state={"v": 1, "tool": "generate_image", "quoted_usd": 0.5})
    with pytest.raises(ToolCallError) as e:
        await confirm_spend(ctx, QUOTE)
    assert e.value.code == "invalid_argument"
    assert e.value.details == {"quoted_usd": 0.5, "estimated_cost_usd": 0.96}


async def test_mrtr_retry_for_another_tool_is_invalid_argument() -> None:
    ctx = modern_ctx(answer=ACCEPT, state={"v": 1, "tool": "edit_image", "quoted_usd": 0.96})
    with pytest.raises(ToolCallError, match="no longer matches"):
        await confirm_spend(ctx, QUOTE)


async def test_mrtr_answer_without_request_state_asks_again() -> None:
    ctx = modern_ctx(answer=ACCEPT, state=None, caps=ELICIT_CAPS)
    asked = await confirm_spend(ctx, QUOTE)
    assert isinstance(asked, InputRequiredResult)
    assert json.loads(asked.request_state) == {"v": 1, "tool": "generate_image",
                                               "quoted_usd": 0.96}
    assert list(asked.input_requests) == [CONFIRM_KEY]


async def test_mrtr_matching_answer_is_accepted() -> None:
    ctx = modern_ctx(answer=ACCEPT, state={"v": 1, "tool": "generate_image",
                                           "quoted_usd": 0.96})
    assert await confirm_spend(ctx, QUOTE) is None


async def test_background_task_asks_through_mrtr_without_a_capability_check() -> None:
    ctx = modern_ctx()
    ctx.is_background_task = True
    assert isinstance(await confirm_spend(ctx, QUOTE), InputRequiredResult)


async def test_legacy_elicit_failure_degrades_to_confirmation_required() -> None:
    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("client went away")

    ctx = SimpleNamespace(
        is_background_task=False,
        request_context=SimpleNamespace(protocol_version="2025-11-25"),
        session=SimpleNamespace(client_capabilities=ELICIT_CAPS, can_send_request=True),
        elicit=broken,
    )
    with pytest.raises(ToolCallError) as e:
        await confirm_spend(ctx, QUOTE)
    assert e.value.code == "confirmation_required"


def test_capability_probes_tolerate_missing_context() -> None:
    assert is_modern(None) is False
    assert client_can_elicit(None) is False
    url_only = SimpleNamespace(session=SimpleNamespace(client_capabilities=SimpleNamespace(
        elicitation=SimpleNamespace(form=None, url=object()))))
    assert client_can_elicit(url_only) is False


# --- the spend gate settles every MRTR answer (R-T-P11-009 P1-1) and approved_cost_usd ---------


def gate_services(tmp_path: Path, store: ImageStore) -> Any:
    _, services = tool_app(tmp_path, store=store, models=FakeModels())
    services.budget = POLICY
    return services


def nb2() -> Any:
    from nanobanana_mcp_server.models import load_registry

    return load_registry({}).get("nb2")


@pytest.mark.parametrize("answer", [
    WireElicitResult(action="decline"),
    WireElicitResult(action="cancel"),
    WireElicitResult(action="accept", content={"confirm": False}),
])
async def test_gate_honours_a_decline_even_when_no_confirmation_is_needed_any_more(
    tmp_path: Path, store: ImageStore, answer: Any
) -> None:
    # A cheap call ($0.067, nothing to confirm now) retried with the user's "no".
    services = gate_services(tmp_path, store)
    ctx = modern_ctx(answer=answer, state={"v": 1, "tool": "generate_image",
                                           "quoted_usd": 0.067})
    from nanobanana_mcp_server.confirm import open_spend_gate

    with pytest.raises(ToolCallError) as e:
        await open_spend_gate(ctx, services, tool="generate_image", spec=nb2(),
                              resolution="1k", n=1, approved_cost_usd=None)
    assert e.value.code == "spend_declined"
    assert ledger_total(store) == 0


async def test_gate_rejects_a_retry_whose_parameters_changed_under_an_accept(
    tmp_path: Path, store: ImageStore
) -> None:
    # Confirmed $0.96, retried as a cheap call that would not ask by itself.
    services = gate_services(tmp_path, store)
    ctx = modern_ctx(answer=ACCEPT, state={"v": 1, "tool": "generate_image",
                                           "quoted_usd": 0.96})
    from nanobanana_mcp_server.confirm import open_spend_gate

    with pytest.raises(ToolCallError) as e:
        await open_spend_gate(ctx, services, tool="generate_image", spec=nb2(),
                              resolution="1k", n=1, approved_cost_usd=None)
    assert e.value.code == "invalid_argument"
    assert ledger_total(store) == 0


async def test_gate_answer_without_state_asks_again_instead_of_passing(
    tmp_path: Path, store: ImageStore
) -> None:
    services = gate_services(tmp_path, store)
    ctx = modern_ctx(answer=WireElicitResult(action="decline"), caps=ELICIT_CAPS)
    from nanobanana_mcp_server.confirm import open_spend_gate

    asked = await open_spend_gate(ctx, services, tool="generate_image", spec=nb2(),
                                  resolution="1k", n=1, approved_cost_usd=None)
    assert isinstance(asked, InputRequiredResult)
    assert ledger_total(store) == 0


async def test_gate_accepted_answer_still_confirms_a_call_that_needs_none_now(
    tmp_path: Path, store: ImageStore
) -> None:
    services = gate_services(tmp_path, store)
    ctx = modern_ctx(answer=ACCEPT, state={"v": 1, "tool": "generate_image",
                                           "quoted_usd": 0.067})
    from nanobanana_mcp_server.confirm import SpendGate, open_spend_gate

    gate = await open_spend_gate(ctx, services, tool="generate_image", spec=nb2(),
                                 resolution="1k", n=1, approved_cost_usd=None)
    assert isinstance(gate, SpendGate) and gate.confirmed is True
    gate.refund()


@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan"), -1.0, -0.01])
async def test_gate_rejects_non_finite_or_negative_approved_cost(
    tmp_path: Path, store: ImageStore, value: float
) -> None:
    services = gate_services(tmp_path, store)
    from nanobanana_mcp_server.confirm import open_spend_gate

    with pytest.raises(ToolCallError) as e:
        await open_spend_gate(None, services, tool="generate_image", spec=nb2(),
                              resolution="1k", n=1, approved_cost_usd=value)
    assert e.value.code == "invalid_argument"
    assert ledger_total(store) == 0


async def test_gate_rejects_bad_approved_cost_even_without_a_spend_guard(
    tmp_path: Path, store: ImageStore
) -> None:
    _, services = tool_app(tmp_path, store=store, models=FakeModels())
    assert services.budget is None
    from nanobanana_mcp_server.confirm import open_spend_gate

    with pytest.raises(ToolCallError, match="finite"):
        await open_spend_gate(None, services, tool="generate_image", spec=nb2(),
                              resolution="1k", n=1, approved_cost_usd=float("inf"))


@pytest.mark.parametrize("value", ["inf", "Infinity", "1e999", "-inf", "nan", -1])
@pytest.mark.parametrize("tool", ["generate_image", "edit_image"])
async def test_tools_reject_non_finite_or_negative_approved_cost(
    server: Any, models: FakeModels, store: ImageStore, value: Any, tool: str
) -> None:
    async with Client(server, mode=MODERN) as client:
        if tool == "edit_image":
            first = await client.call_tool("generate_image", {"prompt": "x", "preview": "none"})
            args: dict[str, Any] = {"image": first.structured_content["images"][0]["image_id"],
                                    "instruction": "y"}
        else:
            args = {"prompt": "x"}
        before_calls = len(models.calls)
        before_rows = store.state._conn.execute("SELECT COUNT(*) FROM images").fetchone()[0]
        before_spend = ledger_total(store)
        result = await client.call_tool(tool, {**args, "preview": "none",
                                               "approved_cost_usd": value},
                                        raise_on_error=False)
    assert result.is_error
    text = result.content[0].text
    if isinstance(value, str) and value.lstrip("-").lower() in {"inf", "infinity", "1e999"} \
            and not value.startswith("-"):
        # Passes the schema's minimum, stopped by the gate.
        assert json.loads(text)["error"]["code"] == "invalid_argument"
    else:
        # Below the schema's minimum (or NaN): the arguments never reach the tool.
        assert "approved_cost_usd" in text
    assert len(models.calls) == before_calls
    assert ledger_total(store) == before_spend
    rows = store.state._conn.execute("SELECT params FROM images").fetchall()
    assert len(rows) == before_rows
    for (params,) in rows:  # strict JSON: no Infinity / NaN ever written
        json.loads(params, parse_constant=lambda c: pytest.fail(f"non-standard JSON {c}"))
