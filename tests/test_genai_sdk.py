"""The real ``google-genai`` SDK on a mock HTTP transport: what goes out, what comes back.

``fixtures/genai_1_59_requests.json`` holds the URL, timeout and JSON body that
google-genai 1.59.0 sent for each tier, captured offline before the move to 3.x.
The same calls through the installed SDK must send the same requests. Nothing
here opens a network connection.
"""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from google.oauth2.credentials import Credentials
import httpx2
import pytest

from nanobanana_mcp_server.config.settings import AuthMethod, ServerConfig
from nanobanana_mcp_server.core.exceptions import (
    GeminiCallError,
    ModelNotFoundError,
    RateLimitedError,
    SafetyBlockedError,
    UpstreamServerError,
    UpstreamTimeoutError,
)
from nanobanana_mcp_server.engine import ImageEngine, InputImage
from nanobanana_mcp_server.models import load_registry
from nanobanana_mcp_server.services import gemini_client as gemini_client_module
from nanobanana_mcp_server.services import model_config_for
from nanobanana_mcp_server.services.gemini_client import GeminiClient, RetryPolicy
from tests._fakes import RecordingSleep, png_bytes

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = pytest.mark.unit

BASELINE = json.loads(
    (Path(__file__).parent / "fixtures" / "genai_1_59_requests.json").read_text(encoding="utf-8")
)
CONFIGS = {
    "api_key": {"gemini_api_key": "test-key", "auth_method": AuthMethod.API_KEY},
    "vertex": {"auth_method": AuthMethod.VERTEX_AI, "gcp_project_id": "p",
               "gcp_region": "us-central1"},
}


def ok_response() -> httpx2.Response:
    data = base64.b64encode(png_bytes()).decode()
    return httpx2.Response(200, json={"candidates": [{
        "finishReason": "STOP",
        "content": {"role": "model",
                    "parts": [{"inlineData": {"mimeType": "image/png", "data": data}}]},
    }]})


def error_response(code: int, message: str = "boom") -> httpx2.Response:
    return httpx2.Response(code, json={"error": {"code": code, "message": message,
                                                 "status": "ERR"}})


class Wire:
    """Answers every HTTP request of the SDK from ``replies`` (default: one image)."""

    def __init__(self, *replies: Any) -> None:
        self.requests: list[httpx2.Request] = []
        self.replies = list(replies)

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        reply = self.replies.pop(0) if self.replies else ok_response()
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.fixture
def on_wire(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[..., ImageEngine]:
    """An engine for one tier whose SDK client talks to a ``Wire`` instead of the network."""
    for name in ("GOOGLE_API_KEY", "GEMINI_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI",
                 "GOOGLE_GENAI_API_VERSION", "GOOGLE_GENAI_HTTP_CLIENT",
                 "GOOGLE_GEMINI_BASE_URL", "GOOGLE_VERTEX_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    real = gemini_client_module.genai.Client

    def build(wire: Wire, tier: str, auth: str = "api_key") -> ImageEngine:
        def client(**kwargs: Any) -> Any:
            kwargs["http_options"] = {
                **kwargs["http_options"],
                "httpx_async_client": httpx2.AsyncClient(transport=httpx2.MockTransport(wire)),
            }
            if kwargs.get("vertexai"):
                kwargs["credentials"] = Credentials(token="t")
            return real(**kwargs)

        monkeypatch.setattr(gemini_client_module.genai, "Client", client)
        registry = load_registry({})
        sleep = RecordingSleep()
        gemini = GeminiClient(ServerConfig(**CONFIGS[auth]), model_config_for(registry.tiers[tier]),
                              retry_policy=RetryPolicy(jitter=0.0), sleep=sleep,
                              clock=sleep.clock, rand=lambda: 0.0)
        return ImageEngine({tier: gemini}, output_dir=str(tmp_path / "out"), registry=registry)

    return build


def camel(value: Any) -> Any:
    """The API reads ``inline_data`` and ``inlineData`` as one field; SDK versions differ."""
    if isinstance(value, dict):
        return {key.split("_")[0] + "".join(w.title() for w in key.split("_")[1:]): camel(v)
                for key, v in value.items()}
    return [camel(v) for v in value] if isinstance(value, list) else value


async def send(engine: ImageEngine, tier: str, call: str) -> Any:
    source = InputImage(data=png_bytes(), mime_type="image/png")
    if call == "edit_default":
        return await engine.edit(tier=tier, instruction="make it blue", source=source)
    if call == "gen_default":
        return await engine.generate(tier=tier, prompt="a cat", resolution="1k")
    assert call == "gen_full"
    return await engine.generate(
        tier=tier, prompt="a cat", resolution="2k", aspect_ratio="16:9", input_images=[source],
        negative_prompt="dogs", enable_grounding=True,
        thinking_level="low" if tier in ("nb2", "nb3") else None)


@pytest.mark.parametrize("case", sorted(BASELINE))
def test_requests_are_those_of_the_previous_sdk(on_wire: Any, case: str) -> None:
    tier, auth, call = case.split("/")
    wire = Wire()
    result = asyncio.run(send(on_wire(wire, tier, auth), tier, call))
    assert len(result.images) == 1
    (request,) = wire.requests
    expected = BASELINE[case]
    assert request.method == "POST"
    assert str(request.url) == expected["url"]
    assert request.extensions["timeout"]["read"] == expected["timeout"]
    assert camel(json.loads(request.content)) == camel(expected["body"])


def test_the_baseline_covers_every_tier_and_both_auth_methods() -> None:
    assert {tuple(case.split("/")[:2]) for case in BASELINE} == {
        (tier, auth) for tier in load_registry({}).tiers for auth in CONFIGS}


def test_developer_api_stays_on_v1beta(on_wire: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """3.x defaults to v1, and reads GOOGLE_GENAI_API_VERSION; our pin beats both."""
    for version in (None, "v1"):
        wire = Wire()
        engine = on_wire(wire, "nb3")
        if version:
            monkeypatch.setenv("GOOGLE_GENAI_API_VERSION", version)
        asyncio.run(send(engine, "nb3", "gen_default"))
        assert wire.requests[0].url.path.startswith("/v1beta/models/")


def test_the_sdk_does_not_retry_on_its_own(on_wire: Any) -> None:
    """Retries are this server's (RetryPolicy): three requests, not three times the SDK's."""
    wire = Wire(*[error_response(503) for _ in range(9)])
    with pytest.raises(UpstreamServerError):
        asyncio.run(send(on_wire(wire, "nb3"), "nb3", "gen_default"))
    assert len(wire.requests) == 3


def test_a_retried_call_succeeds(on_wire: Any) -> None:
    wire = Wire(error_response(429), error_response(500))
    result = asyncio.run(send(on_wire(wire, "nb2"), "nb2", "gen_default"))
    assert len(result.images) == 1 and len(wire.requests) == 3


@pytest.mark.parametrize(("code", "error"), [
    (400, GeminiCallError), (403, GeminiCallError), (429, RateLimitedError),
])
def test_http_errors_map_to_this_servers_errors(on_wire: Any, code: int, error: type) -> None:
    wire = Wire(*[error_response(code, "nope") for _ in range(3)])
    with pytest.raises(error) as exc:
        asyncio.run(send(on_wire(wire, "pro"), "pro", "gen_default"))
    assert exc.value.status == code
    assert "nope" in str(exc.value) and "test-key" not in str(exc.value)


def test_model_not_found_still_falls_back(on_wire: Any) -> None:
    wire = Wire(error_response(404, "models/gemini-3.1-flash-image is not found"))
    result = asyncio.run(send(on_wire(wire, "nb2"), "nb2", "gen_default"))
    assert result.fallback_from == "gemini-3.1-flash-image"
    with pytest.raises(ModelNotFoundError):
        gemini = on_wire(Wire(error_response(404, "model not found")), "nb3").clients["nb3"]
        asyncio.run(gemini.generate_images(["x"]))


@pytest.mark.parametrize("exception", [httpx2.ReadTimeout, httpx2.ConnectTimeout])
def test_sdk_timeouts_are_upstream_timeouts(on_wire: Any, exception: type) -> None:
    """3.x raises httpx2 exceptions, unrelated to httpx's; a timed-out call is not resent."""
    wire = Wire(exception("slow"))
    with pytest.raises(UpstreamTimeoutError):
        asyncio.run(send(on_wire(wire, "nb3"), "nb3", "gen_default"))
    assert len(wire.requests) == 1


def test_blocked_prompts_are_parsed(on_wire: Any) -> None:
    wire = Wire(httpx2.Response(200, json={"promptFeedback": {"blockReason": "PROHIBITED_CONTENT"}}))
    with pytest.raises(SafetyBlockedError) as exc:
        asyncio.run(send(on_wire(wire, "nb3"), "nb3", "gen_default"))
    assert exc.value.reason == "PROHIBITED_CONTENT"
