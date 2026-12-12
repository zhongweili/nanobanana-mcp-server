"""What a call is estimated at and what it books: input images, search queries, and the byte
limits of sources (T-P11-022). Runs on fake Gemini models."""

from __future__ import annotations

import asyncio
import io
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from fastmcp import Client
from google.genai import types as gx
from PIL import Image as PILImage
import pytest

from nanobanana_mcp_server.budget import BudgetPolicy, SpendLimit, request_price
from nanobanana_mcp_server.config.settings import ModelTier
from nanobanana_mcp_server.core.exceptions import ToolCallError
from nanobanana_mcp_server.models import load_registry
from nanobanana_mcp_server.services.gemini_client import GeminiClient
from nanobanana_mcp_server.sources import (
    MAX_HANDLE_BYTES,
    MAX_SOURCE_BYTES,
    SourcePolicy,
    SourceResolver,
)
from nanobanana_mcp_server.store import ImageStore
from tests._fakes import (
    FakeModels,
    api_error_for_tests,
    image_response,
    models_of,
    png_bytes,
    tool_app,
)

if TYPE_CHECKING:
    from pathlib import Path

pytestmark = pytest.mark.unit

MB = 1024 * 1024
INPUT = 0.00168  # one input image on nb3
QUERY = 0.014


@pytest.fixture
def store(tmp_path: Path):
    s = ImageStore(tmp_path / "store")
    yield s
    s.close()


def searched(web: int = 0, image: int = 0, *, metadata: bool = True) -> Any:
    response = image_response(png_bytes())
    if metadata:
        response.candidates[0].grounding_metadata = gx.GroundingMetadata(
            web_search_queries=[f"w{i}" for i in range(web)] or None,
            image_search_queries=[f"i{i}" for i in range(image)] or None)
    return response


def app(tmp_path: Path, store: ImageStore, tier: str, *outcomes: Any,
        limit: float = 10.0, confirm: float | None = 0.5) -> Any:
    server, services = tool_app(tmp_path, store=store,
                                models={ModelTier(tier): FakeModels(list(outcomes))})
    services.budget = BudgetPolicy(confirm_above_usd=confirm,
                                   limits=(SpendLimit("owner", "day", limit),))
    return server, services


def call(server: Any, tool: str = "generate_image", **args: Any) -> Any:
    async def go() -> Any:
        async with Client(server, mode="2026-07-28") as client:
            return await client.call_tool(tool, args, raise_on_error=False)

    return asyncio.run(go())


def error_of(result: Any) -> dict[str, Any]:
    assert result.is_error, result
    return json.loads(result.content[0].text)["error"]


def booked(store: ImageStore) -> list[float]:
    return [r[0] for r in store.state._conn.execute("SELECT est_usd FROM spend_ledger")]


# --- the estimate --------------------------------------------------------------------------------


@pytest.mark.parametrize(("tier", "resolution", "images", "kinds", "expected"), [
    ("nb3", "1k", 0, 0, 0.0336),
    ("nb3", None, 1, 0, 0.0336 + INPUT),
    ("nb3", "4k", 14, 0, 0.113 + 14 * INPUT),
    ("nb3", "1k", 0, 1, 0.0336 + 3 * QUERY),
    ("nb3", "1k", 2, 2, 0.0336 + 2 * INPUT + 6 * QUERY),
    ("nb2", "1k", 3, 0, 0.067),  # no token prices: the input is not counted
    ("pro", "2k", 0, 1, 0.134 + 3 * QUERY),
    ("flash", "4k", 1, 1, None),  # no price for that resolution
])
def test_the_estimate_of_one_request(tier: str, resolution: str | None, images: int, kinds: int,
                                     expected: float | None) -> None:
    got = request_price(load_registry({}).tiers[tier], resolution, input_images=images,
                        search_kinds=kinds)
    assert got == (None if expected is None else pytest.approx(expected, abs=1e-6))


@pytest.mark.parametrize(("tool", "args", "inputs"), [
    ("generate_image", {"prompt": "x"}, 0),
    ("generate_image", {"prompt": "x", "reference_images": 14}, 14),
    ("edit_image", {"instruction": "x"}, 1),
    ("edit_image", {"instruction": "x", "reference_images": 13}, 14),
    ("edit_image", {"instruction": "x", "reference_images": 2, "n": 3}, 3),
    ("upscale_image", {"resolution": "2k"}, 1),
])
def test_input_images_are_estimated_and_booked(tmp_path: Path, store, tool: str, args: dict,
                                               inputs: int) -> None:
    held = [store.store_bytes(png_bytes((64, 48 + i)), kind="generated").image_id
            for i in range(14)]
    server, services = app(tmp_path, store, "nb3", confirm=0.0001)
    if "reference_images" in args:
        args = {**args, "reference_images": held[:args["reference_images"]]}
    if tool != "generate_image":
        args = {**args, "image": held[-1]}
    if tool != "upscale_image":
        args = {**args, "model_tier": "nb3"}
    n = args.get("n", 1)
    expected = n * ((0.0504 if tool == "upscale_image" else 0.0336) + inputs * INPUT)
    err = error_of(call(server, tool, **args))
    assert err["code"] == "confirmation_required"
    assert err["details"]["estimated_cost_usd"] == pytest.approx(expected, abs=1e-6)
    assert not models_of(services, ModelTier.NB3).calls
    result = call(server, tool, **args, approved_cost_usd=1)
    assert not result.is_error, result.content
    assert booked(store) == [pytest.approx(expected, abs=1e-6)]


# --- searches --------------------------------------------------------------------------------------


@pytest.mark.parametrize(("web", "image", "expected"), [
    (None, None, 0), ([], [], 0), (["a"], None, 1), (None, ["a", "b"], 2),
    (["a", "", "  "], ["a"], 2), (["a", "a"], [], 2),
])
def test_search_queries_are_counted(web: Any, image: Any, expected: int) -> None:
    response = searched()
    response.candidates[0].grounding_metadata = gx.GroundingMetadata(
        web_search_queries=web, image_search_queries=image)
    assert GeminiClient.count_search_queries(response) == expected


@pytest.mark.parametrize("response", [
    None, SimpleNamespace(candidates=None), SimpleNamespace(candidates=[]),
    SimpleNamespace(candidates=[SimpleNamespace()]), searched(metadata=False),
])
def test_a_response_without_grounding_has_no_queries(response: Any) -> None:
    assert GeminiClient.count_search_queries(response) == 0


WEB, IMAGE = {"enable_grounding": True}, {"enable_image_search": True}


@pytest.mark.parametrize(("tier", "args", "outcomes", "queries"), [
    ("nb3", WEB, [searched(web=2)], 2),  # enable_grounding is billed as well
    ("nb2", WEB, [searched(web=1)], 1),
    ("pro", WEB, [searched(metadata=False)], 0),
    ("nb3", IMAGE, [searched(image=3)], 3),
    ("nb3", {**WEB, **IMAGE}, [searched(web=2, image=2)], 4),
    ("nb3", IMAGE, [searched(image=9)], 9),  # more than the estimate: booked in full
    ("nb3", {**IMAGE, "n": 2}, [searched(image=1), searched(image=4)], 5),
    ("nb3", {}, [searched(web=2)], 0),  # the call did not ask for search
])
def test_the_ledger_books_the_queries_that_were_made(
    tmp_path: Path, store, tier: str, args: dict, outcomes: list, queries: int
) -> None:
    server, _ = app(tmp_path, store, tier, *outcomes)
    result = call(server, prompt="x", model_tier=tier, **args)
    assert not result.is_error, result.content
    price = load_registry({}).tiers[tier].price_usd["1k"] * len(outcomes) + queries * QUERY
    assert booked(store) == [pytest.approx(price, abs=1e-6)]
    cost = result.structured_content["cost"]
    assert cost["estimated_usd"] == pytest.approx(price, abs=1e-4)
    assert cost["budget_remaining_usd"] == pytest.approx(10 - price, abs=1e-6)
    if not args:
        assert "note" not in cost
    elif queries:
        assert cost["note"].startswith(f"Includes {queries} search quer")
    else:
        assert "no search queries" in cost["note"]


@pytest.mark.parametrize(("args", "estimate"), [
    (WEB, 0.0336 + 3 * QUERY), (IMAGE, 0.0336 + 3 * QUERY), ({**WEB, **IMAGE}, 0.0336 + 6 * QUERY),
    ({**IMAGE, "n": 4}, 4 * (0.0336 + 3 * QUERY)),
    ({**IMAGE, "custom_size": "1920x1080"}, 0.0504 + 3 * QUERY),
])
def test_the_hard_limit_counts_the_search_allowance(tmp_path: Path, store, args: dict,
                                                    estimate: float) -> None:
    outcomes = [searched(image=1) for _ in range(4)]
    server, services = app(tmp_path, store, "nb3", *outcomes, limit=estimate - 0.001, confirm=None)
    err = error_of(call(server, prompt="x", model_tier="nb3", approved_cost_usd=9, **args))
    assert err["code"] == "budget_exceeded"
    assert err["details"]["estimated_cost_usd"] == pytest.approx(estimate, abs=1e-6)
    assert not models_of(services, ModelTier.NB3).calls and booked(store) == []
    services.budget = BudgetPolicy(confirm_above_usd=None,
                                   limits=(SpendLimit("owner", "day", estimate + 0.001),))
    assert not call(server, prompt="x", model_tier="nb3", approved_cost_usd=9, **args).is_error


def test_queries_above_the_allowance_count_against_the_next_call(tmp_path: Path, store) -> None:
    server, services = app(tmp_path, store, "nb3", searched(image=8), searched(), limit=0.13)
    assert not call(server, prompt="x", model_tier="nb3", enable_image_search=True).is_error
    assert booked(store) == [pytest.approx(0.0336 + 8 * QUERY)]  # $0.1456, over the limit
    assert error_of(call(server, prompt="x", model_tier="nb3"))["code"] == "budget_exceeded"
    assert len(models_of(services, ModelTier.NB3).calls) == 1


def test_failed_requests_book_no_image_and_no_allowance(tmp_path: Path, store) -> None:
    server, _ = app(tmp_path, store, "nb3", api_error_for_tests(400), searched(image=1))
    result = call(server, prompt="x", model_tier="nb3", n=2, enable_image_search=True)
    assert not result.is_error and len(result.structured_content["images"]) == 1
    assert booked(store) == [pytest.approx(0.0336 + QUERY)]


def test_a_failed_call_is_refunded(tmp_path: Path, store) -> None:
    server, _ = app(tmp_path, store, "nb3", api_error_for_tests(400))
    assert call(server, prompt="x", model_tier="nb3", enable_grounding=True).is_error
    assert booked(store) == []


# --- byte limits of sources ------------------------------------------------------------------------


def jpeg(size: int, pixels: tuple[int, int] = (64, 48)) -> bytes:
    """A small JPEG padded to ``size`` bytes; what follows its end is ignored."""
    buf = io.BytesIO()
    PILImage.new("RGB", pixels, (9, 9, 9)).save(buf, format="JPEG")
    return buf.getvalue().ljust(size, b"\0")


class Fetcher:
    """An ``HttpsFetcher`` that has the bytes already."""

    def __init__(self, data: bytes) -> None:
        self.data = data

    def fetch(self, url: str, policy: SourcePolicy) -> bytes:
        return self.data


def test_the_limits() -> None:
    policy = SourcePolicy()
    assert (policy.max_bytes, policy.max_handle_bytes) == (20 * MB, 50 * MB)
    assert (MAX_SOURCE_BYTES, MAX_HANDLE_BYTES) == (20 * MB, 50 * MB)


@pytest.mark.parametrize(("kind", "size", "limit"), [
    ("path", 20 * MB, None), ("path", 20 * MB + 1, 20 * MB),
    ("https", 20 * MB, None), ("https", 20 * MB + 1, 20 * MB),
    ("handle", 20 * MB + 1, None), ("handle", 50 * MB, None), ("handle", 50 * MB + 1, 50 * MB),
])
def test_the_byte_limit_depends_on_the_kind_of_source(
    tmp_path: Path, store, kind: str, size: int, limit: int | None
) -> None:
    data = jpeg(size)
    path = tmp_path / "a.jpg"
    path.write_bytes(data)
    source = {"path": str(path), "https": "https://example.com/a.jpg",
              "handle": store.store_bytes(data, kind="generated").image_id
              if kind == "handle" else ""}[kind]
    resolver = SourceResolver(store, SourcePolicy(allowed_dirs=(str(tmp_path),), allow_https=True),
                              fetcher=Fetcher(data))  # type: ignore[arg-type]
    if limit is None:
        assert len(resolver.resolve(source).data) == size
        return
    with pytest.raises(ToolCallError) as e:
        resolver.resolve(source)
    assert e.value.code == "input_too_large" and e.value.details["max_bytes"] == limit


@pytest.mark.parametrize(("tool", "args"), [
    ("generate_image", {"prompt": "x", "model_tier": "nb3"}),
    ("edit_image", {"instruction": "x", "model_tier": "nb3"}),
    ("layer_image", {"format": "png"}),
    ("upscale_image", {"resolution": "2k"}),
])
def test_only_upscale_takes_a_file_over_20_mb(tmp_path: Path, store, tool: str,
                                              args: dict) -> None:
    server, services = app(tmp_path, store, "nb3")
    path = tmp_path / "big.jpg"

    def send(source: str) -> Any:
        if tool == "generate_image":
            return call(server, tool, **args, reference_images=[source])
        return call(server, tool, **args, image=source)

    path.write_bytes(jpeg(21 * MB))
    if tool == "upscale_image":
        assert not send(str(path)).is_error
        path.write_bytes(jpeg(50 * MB + 1))
    err = error_of(send(str(path)))
    assert err["code"] == "input_too_large"
    assert err["details"]["max_bytes"] == (50 if tool == "upscale_image" else 20) * MB
    held = store.store_bytes(jpeg(21 * MB, (64, 50)), kind="generated").image_id
    assert not send(held).is_error  # by handle every tool takes it
    assert models_of(services, ModelTier.NB3).calls
