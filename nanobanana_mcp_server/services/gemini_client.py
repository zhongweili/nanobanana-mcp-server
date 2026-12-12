"""Async Gemini client: one model, retries on 429/5xx, explicit block and finish handling."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
import importlib
import logging
import random
import re
import time
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

from google import genai
from google.auth import exceptions as auth_errors
from google.genai import errors as genai_errors
from google.genai import types as gx
import httpx2

from ..charge import Charge
from ..config.settings import (
    AuthMethod,
    BaseModelConfig,
    FlashImageConfig,
    GeminiConfig,
    NanoBanana2Config,
    ProImageConfig,
    ServerConfig,
)
from ..core.exceptions import (
    AuthenticationError,
    GeminiCallError,
    ModelNotFoundError,
    NoImageReturnedError,
    RateLimitedError,
    SafetyBlockedError,
    UpstreamConnectionError,
    UpstreamServerError,
    UpstreamTimeoutError,
)
from ..store import SVG_MIME, is_svg

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from contextlib import AbstractAsyncContextManager

# What a request timeout looks like. google-genai 3.x sends requests through httpx2 and
# no longer installs httpx; it goes back to httpx only when that package is present and
# GOOGLE_GENAI_HTTP_CLIENT=httpx asks for it. The two exception classes are unrelated.
_http_timeouts: list[type[Exception]] = [TimeoutError, httpx2.TimeoutException]
with contextlib.suppress(ImportError):
    _http_timeouts.append(importlib.import_module("httpx").TimeoutException)
HTTP_TIMEOUTS = tuple(_http_timeouts)

# Failures before a request leaves this machine: no connection, or no credentials to send.
_not_sent: list[type[Exception]] = [httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout,
                                    auth_errors.DefaultCredentialsError, auth_errors.RefreshError]
with contextlib.suppress(ImportError):
    _httpx = importlib.import_module("httpx")
    _not_sent += [_httpx.ConnectError, _httpx.ConnectTimeout, _httpx.PoolTimeout]
with contextlib.suppress(ImportError):  # google-genai uses aiohttp when it is installed
    _not_sent.append(importlib.import_module("aiohttp").ClientConnectorError)
NOT_SENT_ERRORS = tuple(_not_sent)

# The connection failed once the request may have been on its way: a read or write error,
# or the other side hanging up. NOT_SENT_ERRORS holds subclasses of some: catch it first.
_dropped: list[type[Exception]] = [httpx2.NetworkError, httpx2.RemoteProtocolError]
with contextlib.suppress(ImportError):
    _httpx = importlib.import_module("httpx")
    _dropped += [_httpx.NetworkError, _httpx.RemoteProtocolError]
with contextlib.suppress(ImportError):
    _aiohttp = importlib.import_module("aiohttp")
    _dropped += [_aiohttp.ServerDisconnectedError, _aiohttp.ClientOSError,
                 _aiohttp.ClientPayloadError]
DROPPED_ERRORS = tuple(_dropped)

# finish_reason / block_reason names that mean "withheld for safety or policy".
SAFETY_REASONS = frozenset(
    {
        "SAFETY",
        "BLOCKLIST",
        "PROHIBITED_CONTENT",
        "SPII",
        "IMAGE_SAFETY",
        "IMAGE_PROHIBITED_CONTENT",
        "MODEL_ARMOR",
        "JAILBREAK",
    }
)
# finish_reason names that mean "the model finished normally".
NORMAL_FINISH = frozenset({"STOP", "FINISH_REASON_UNSPECIFIED"})


@dataclass(frozen=True)
class RetryPolicy:
    """Exponential backoff for 429 and 5xx only (design 3.8: at most two retries).

    ``max_attempts`` counts the first call. The n-th retry waits
    ``min(max_delay, base_delay * 2**(n-1))`` plus up to ``jitter`` of that.
    ``total_timeout`` bounds the whole call, retries and waits included.
    """

    max_attempts: int = 3
    base_delay: float = 1.0
    max_delay: float = 8.0
    total_timeout: float = 300.0
    jitter: float = 0.1

    def delay(self, retry_number: int, rand: float) -> float:
        base = float(min(self.max_delay, self.base_delay * 2.0 ** (retry_number - 1)))
        return base + base * self.jitter * rand


@dataclass(frozen=True)
class SearchAttribution:
    """What Google requires to be shown with an image made with Google Image Search.

    ``sources`` are the web pages the results came from; ``suggestions_html`` is the
    Search Suggestions snippet, to be displayed unmodified.
    """

    queries: tuple[str, ...] = ()
    sources: tuple[tuple[str, str], ...] = ()  # (title, page URL)
    suggestions_html: str | None = None


@dataclass(frozen=True)
class TokenUsage:
    """Tokens of one response, by what they cost: input, image output, other output."""

    input: int
    image: int
    text: int  # text and thinking


class ResponseImages(list[bytes]):
    """The image bytes of one response, plus its search attribution, token and query counts."""

    search: SearchAttribution | None = None
    usage: TokenUsage | None = None
    search_queries: int = 0  # web and image searches Google bills for this response


# A tag such as ``<b>`` or ``</b>``; a lone ``<`` ("a < b") is not one.
_HTML_TAG = re.compile(r"</?[A-Za-z][^<>]*>")


def _plain_title(title: object) -> str:
    """A source title without the HTML tags Google puts around the matched words."""
    return " ".join(_HTML_TAG.sub("", str(title or "")).split())[:200]


def _tokens(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _reason_name(value: object) -> str | None:
    """Enum or string reason -> upper-case name; None when absent."""
    if value is None:
        return None
    name = getattr(value, "name", None)
    if isinstance(name, str):
        return name
    text = str(value).strip()
    return text.rsplit(".", 1)[-1].upper() or None


def is_model_not_found(error: genai_errors.APIError) -> bool:
    """A 404 that names a model (or says nothing): the model ID does not exist here.

    A 404 about something else (say, a Files API reference) does not count, so it
    never marks a model unavailable.
    """
    if getattr(error, "code", None) != 404:
        return False
    message = str(getattr(error, "message", None) or "").lower()
    return not message or "model" in message


def map_api_error(error: genai_errors.APIError, model_id: str | None = None) -> GeminiCallError:
    """Translate an SDK API error into this server's error model (no secrets included)."""
    code = getattr(error, "code", None)
    status = getattr(error, "status", None) or ""
    message = getattr(error, "message", None) or ""
    detail = f"Gemini API error {code} {status}: {message}".strip()
    if is_model_not_found(error):
        return ModelNotFoundError(detail, model_id=model_id)
    if code == 429:
        return RateLimitedError(detail, status=code)
    if isinstance(code, int) and 500 <= code < 600:
        return UpstreamServerError(detail, status=code)
    return GeminiCallError(detail, status=code if isinstance(code, int) else None)


class GeminiClient:
    """Wrapper for one Gemini image model."""

    def __init__(
        self,
        config: ServerConfig,
        gemini_config: GeminiConfig | BaseModelConfig | FlashImageConfig | ProImageConfig,
        *,
        retry_policy: RetryPolicy | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        rand: Callable[[], float] = random.random,
    ):
        self.config = config
        self.gemini_config = gemini_config
        self.retry_policy = retry_policy or RetryPolicy()
        self.logger = logging.getLogger(__name__)
        self._client: Any = None
        self._sleep = sleep
        self._clock = clock
        self._rand = rand

    @property
    def model_name(self) -> str:
        return str(getattr(self.gemini_config, "model_name", ""))

    @property
    def supports_grounding(self) -> bool:
        return bool(getattr(self.gemini_config, "supports_grounding", False))

    @property
    def vertex_location(self) -> str:
        """Vertex AI location: ``global`` for models served only there (Nano Banana 3)."""
        if getattr(self.gemini_config, "vertex_global_only", False):
            return "global"
        return self.config.gcp_region

    @property
    def client(self) -> genai.Client:
        """Lazy initialization of Gemini client."""
        if self._client is None:
            http_options: dict[str, Any] = {}
            if self.config.gemini_base_url:
                http_options["base_url"] = self.config.gemini_base_url
                safe_url = self._get_safe_base_url_for_log(self.config.gemini_base_url)
                self.logger.info(f"Using custom base URL: {safe_url}")

            # Set request timeout (in milliseconds) to prevent indefinite hangs.
            # Without this, the HTTP client gets timeout=None, which disables timeouts entirely.
            timeout_seconds = getattr(self.gemini_config, "request_timeout", 60)
            http_options["timeout"] = timeout_seconds * 1000
            self.logger.debug(f"Request timeout: {timeout_seconds}s")

            if self.config.auth_method == AuthMethod.API_KEY:
                if not self.config.gemini_api_key:
                    raise AuthenticationError("API key is required for API_KEY auth method")
                # google-genai 3.x changed the Developer API default from v1beta
                # to v1. The image models (including the -preview IDs) are served
                # on v1beta, so pin it explicitly instead of relying on the SDK
                # default. Vertex AI keeps the SDK's own default (v1beta1).
                self._client = genai.Client(
                    api_key=self.config.gemini_api_key,
                    http_options=cast("Any", {**http_options, "api_version": "v1beta"}),
                )
                self._log_auth_method("API Key (Developer API)")
            else:  # VERTEX_AI
                location = self.vertex_location
                if location != self.config.gcp_region:
                    self.logger.info(
                        f"{self.model_name} is served only on the Vertex AI global endpoint; "
                        f"using location=global instead of {self.config.gcp_region!r}"
                    )
                self._client = genai.Client(
                    vertexai=True,
                    project=self.config.gcp_project_id,
                    location=location,
                    http_options=cast("Any", http_options),
                )
                self._log_auth_method(f"ADC (Vertex AI - {location})")
        return cast("genai.Client", self._client)

    @staticmethod
    def _get_safe_base_url_for_log(raw_url: str) -> str:
        """Return a sanitized base URL for logs (no credentials/query/fragment/path)."""
        parsed = urlsplit(raw_url.strip())
        if parsed.scheme and parsed.hostname:
            host = parsed.hostname
            if parsed.port:
                host = f"{host}:{parsed.port}"
            return f"{parsed.scheme}://{host}"
        return "[invalid-base-url]"

    def _log_auth_method(self, method: str) -> None:
        """Log the authentication method in use."""
        self.logger.info(f"Authentication method: {method}")

    # --- request building ------------------------------------------------------

    def build_config(
        self,
        config: dict[str, Any] | None = None,
        aspect_ratio: str | None = None,
        *,
        system_instruction: str | None = None,
        enable_grounding: bool = False,
        image_search: bool = False,
    ) -> gx.GenerateContentConfig:
        """GenerateContentConfig for this model.

        ``system_instruction`` goes into the config field (not the contents), and
        ``enable_grounding`` attaches the ``google_search`` tool when the model
        supports grounding. ``image_search`` attaches it with the image search type,
        alone or next to web search. ``config`` may hold ``custom_size``
        (``"1920x1080"``, instead of ``resolution`` and ``aspect_ratio``) and
        ``background`` (``transparent`` | ``opaque``); callers check that the tier
        supports them. ``{"upscale": "4k"}`` is a request of its own kind: only the task
        and the target size (``build_upscale_config``). ``{"svg_layers": True}`` asks for a
        layered SVG.
        """
        if config and config.get("upscale"):
            return self.build_upscale_config(config["upscale"])
        config_kwargs: dict[str, Any] = {"response_modalities": ["TEXT", "IMAGE"]}

        image_config_kwargs: dict[str, Any] = {}
        if aspect_ratio:
            image_config_kwargs["aspect_ratio"] = aspect_ratio
        resolution = config.get("resolution") if config else None
        if resolution:
            resolution_map = {"8k": "8K", "4k": "4K", "2k": "2K", "1k": "1K", "high": "1K"}
            image_size = resolution_map.get(resolution.lower(), "1K")
            image_config_kwargs["image_size"] = image_size
            self.logger.info(f"Setting image_size={image_size} for resolution={resolution}")
        custom_size = config.get("custom_size") if config else None
        if custom_size:
            image_config_kwargs["image_size"] = custom_size
        background = config.get("background") if config else None
        if background:
            image_config_kwargs["background"] = gx.Background[background.upper()]
        if config and config.get("svg_layers"):
            image_config_kwargs["task"] = gx.ImageTask.SVG_LAYERING
        if image_config_kwargs:
            config_kwargs["image_config"] = gx.ImageConfig(**image_config_kwargs)

        config_kwargs.update(self._filter_parameters(config or {}))

        if system_instruction:
            config_kwargs["system_instruction"] = system_instruction
        if enable_grounding and not self.supports_grounding:
            self.logger.info(f"Grounding is not supported by {self.model_name}, ignoring")
            enable_grounding = False
        if image_search:
            search_types = gx.SearchTypes(
                web_search=gx.WebSearch() if enable_grounding else None,
                image_search=gx.ImageSearch(),
            )
            config_kwargs["tools"] = [
                gx.Tool(google_search=gx.GoogleSearch(search_types=search_types))
            ]
        elif enable_grounding:
            config_kwargs["tools"] = [gx.Tool(google_search=gx.GoogleSearch())]
        return gx.GenerateContentConfig(**config_kwargs)

    @staticmethod
    def build_upscale_config(resolution: str) -> gx.GenerateContentConfig:
        """The config of an upscale request, whose contents are the image alone.

        Google rejects a prompt, an aspect ratio, a system instruction and tools next to
        the task; thinking is ignored.
        """
        return gx.GenerateContentConfig(
            response_modalities=["IMAGE"],
            image_config=gx.ImageConfig(task=gx.ImageTask.UPSCALE, image_size=resolution.upper()),
        )

    def _filter_parameters(self, config: dict[str, Any]) -> dict[str, Any]:
        """Keep only the parameters the current model supports."""
        if not config:
            return {}

        filtered: dict[str, Any] = {}
        sampling = [p for p in ("temperature", "top_p", "top_k", "max_output_tokens")
                    if p in config]
        if getattr(self.gemini_config, "accepts_sampling_params", True):
            filtered.update({p: config[p] for p in sampling})
        elif sampling:
            self.logger.warning(f"{self.model_name} does not accept {sampling}; not sent")

        if isinstance(self.gemini_config, NanoBanana2Config):
            if "thinking_level" in config:
                # NB3 has no LOW level: its config maps "low" to MINIMAL.
                level = str(config["thinking_level"]).lower()
                name = self.gemini_config.THINKING_LEVELS.get(level, level.upper())
                filtered["thinking_config"] = gx.ThinkingConfig(
                    thinking_level=gx.ThinkingLevel[name]
                )
        elif isinstance(self.gemini_config, ProImageConfig):
            # gemini-3-pro-image-preview does not accept thinking_level.
            if "thinking_level" in config:
                self.logger.info(
                    f"Note: thinking_level is not supported by {self.model_name}, ignoring"
                )
        else:
            pro_params = ["thinking_level", "media_resolution", "output_resolution"]
            used_pro_params = [p for p in pro_params if p in config]
            if used_pro_params:
                self.logger.warning(f"Pro-only parameters ignored for Flash model: {used_pro_params}")

        return filtered

    # --- calls -------------------------------------------------------------------

    async def generate_content(
        self,
        contents: list[Any],
        config: dict[str, Any] | None = None,
        aspect_ratio: str | None = None,
        *,
        system_instruction: str | None = None,
        enable_grounding: bool = False,
        image_search: bool = False,
        model: str | None = None,
        limiter: AbstractAsyncContextManager[Any] | None = None,
        min_timeout: float = 0.0,
        charge: Charge | None = None,
    ) -> Any:
        """Call ``models.generate_content`` through ``client.aio``, with retries.

        Retries only 429 and 5xx answers, with exponential backoff capped by
        ``RetryPolicy.max_delay``; the whole call, waits included, is bounded by
        ``RetryPolicy.total_timeout``. Cancellation propagates at once.
        ``model`` replaces the configured model ID for this call (candidate
        fallback). ``limiter`` (the engine's shared semaphore) is held only while a
        request is in flight: it is released for each backoff wait and taken again
        before the retry, so a waiting call never blocks other calls. ``min_timeout``
        (seconds) is what every attempt gets at least, even when the tier's timeout or
        what is left of ``total_timeout`` is shorter. ``charge`` is told what went out.
        """
        request_config = self.build_config(
            config,
            aspect_ratio,
            system_instruction=system_instruction,
            enable_grounding=enable_grounding,
            image_search=image_search,
        )
        if min_timeout > getattr(self.gemini_config, "request_timeout", 60):
            request_config = request_config.model_copy(
                update={"http_options": gx.HttpOptions(timeout=int(min_timeout * 1000))})
        model_id = model or self.model_name
        api_kwargs = {"model": model_id, "contents": contents, "config": request_config}
        self.logger.debug(f"Calling Gemini API: model={model_id}")
        return await self._call_with_retry(api_kwargs, limiter, min_timeout, charge or Charge())

    async def _call_with_retry(
        self,
        api_kwargs: dict[str, Any],
        limiter: AbstractAsyncContextManager[Any] | None,
        min_timeout: float,
        charge: Charge,
    ) -> Any:
        models = self.client.aio.models  # missing credentials fail here, before anything is sent
        policy = self.retry_policy
        deadline: float | None = None  # starts once the first request may go out
        attempt = 0
        while True:
            attempt += 1
            async with limiter if limiter is not None else contextlib.nullcontext():
                if deadline is None:
                    deadline = self._clock() + policy.total_timeout
                remaining = deadline - self._clock()
                if remaining <= 0:
                    raise UpstreamTimeoutError(
                        f"Gemini call exceeded its {policy.total_timeout:g}s time limit"
                    )
                limit = max(remaining, min_timeout)
                try:
                    async with asyncio.timeout(limit):
                        charge.sent()
                        return await models.generate_content(**api_kwargs)
                except HTTP_TIMEOUTS as e:
                    if isinstance(e, NOT_SENT_ERRORS):
                        charge.cleared()
                    raise UpstreamTimeoutError(
                        f"Gemini call timed out (limit {max(policy.total_timeout, min_timeout):g}s)"
                    ) from e
                except NOT_SENT_ERRORS:
                    charge.cleared()
                    raise
                except DROPPED_ERRORS as e:
                    # Not retried, and the charge stays possible. The exception's text can
                    # name hosts or proxies, so only its type is logged.
                    self.logger.error(f"Connection to Gemini failed: {type(e).__name__}")
                    raise UpstreamConnectionError(
                        "The connection to Gemini failed after the request went out, "
                        "so there is no answer"
                    ) from e
                except genai_errors.APIError as e:
                    if isinstance(e.code, int) and 400 <= e.code < 500:
                        charge.cleared()
                    mapped = map_api_error(e, api_kwargs.get("model"))
                    if not mapped.retryable or attempt >= policy.max_attempts:
                        self.logger.error(f"{mapped} (attempt {attempt}/{policy.max_attempts})")
                        raise mapped from e
                    delay = policy.delay(attempt, self._rand())
                    if self._clock() + delay >= deadline:
                        self.logger.error(f"{mapped}; no time left for another attempt")
                        raise mapped from e
                    self.logger.warning(
                        f"{mapped}; retry {attempt}/{policy.max_attempts - 1} in {delay:.1f}s"
                    )
            # Back off outside the limiter: the slot goes to another request meanwhile.
            await self._sleep(delay)

    async def generate_images(
        self,
        contents: list[Any],
        config: dict[str, Any] | None = None,
        aspect_ratio: str | None = None,
        *,
        system_instruction: str | None = None,
        enable_grounding: bool = False,
        image_search: bool = False,
        model: str | None = None,
        limiter: AbstractAsyncContextManager[Any] | None = None,
        min_timeout: float = 0.0,
        charge: Charge | None = None,
    ) -> ResponseImages:
        """One request; returns its image bytes or raises a ``GeminiCallError``.

        With ``image_search`` the result's ``search`` holds what must be shown with them.
        With ``config["svg_layers"]`` the SVG, if there is one, comes after the PNG preview.
        """
        charge = charge or Charge()
        response = await self.generate_content(
            contents,
            config,
            aspect_ratio,
            system_instruction=system_instruction,
            enable_grounding=enable_grounding,
            image_search=image_search,
            model=model,
            limiter=limiter,
            min_timeout=min_timeout,
            charge=charge,
        )
        try:
            images = ResponseImages(
                self.extract_images(response, svg=bool(config and config.get("svg_layers"))))
        except GeminiCallError:
            charge.cleared()
            raise
        images.usage = self.extract_usage(response)
        images.search_queries = self.count_search_queries(response)
        if image_search:
            images.search = self.extract_search(response)
        return images

    @staticmethod
    def extract_usage(response: Any) -> TokenUsage | None:
        """Token counts of ``usage_metadata``, or None when it holds no output count.

        Output tokens without a breakdown by modality count as image tokens, the dearer kind.
        """
        metadata = getattr(response, "usage_metadata", None)
        output = _tokens(getattr(metadata, "candidates_token_count", None))
        if not output:
            return None
        image = sum(_tokens(getattr(d, "token_count", None))
                    for d in getattr(metadata, "candidates_tokens_details", None) or []
                    if _reason_name(getattr(d, "modality", None)) == "IMAGE")
        image = min(image, output) or output
        return TokenUsage(
            input=_tokens(getattr(metadata, "prompt_token_count", None)), image=image,
            text=output - image + _tokens(getattr(metadata, "thoughts_token_count", None)))

    @staticmethod
    def count_search_queries(response: Any) -> int:
        """The queries a response reports, web and image. Google does not bill empty ones; a
        repeated one counts again, so that the ledger errs on the high side."""
        candidates = getattr(response, "candidates", None) or [None]
        metadata = getattr(candidates[0], "grounding_metadata", None)
        queries = [*(getattr(metadata, "image_search_queries", None) or []),
                   *(getattr(metadata, "web_search_queries", None) or [])]
        return sum(1 for q in queries if isinstance(q, str) and q.strip())

    @staticmethod
    def extract_search(response: Any) -> SearchAttribution | None:
        """Queries, source pages and Search Suggestions of a grounded response, or None."""
        candidates = getattr(response, "candidates", None) or [None]
        metadata = getattr(candidates[0], "grounding_metadata", None)
        if metadata is None:
            return None
        queries = [*(getattr(metadata, "image_search_queries", None) or []),
                   *(getattr(metadata, "web_search_queries", None) or [])]
        pages: dict[str, str] = {}  # page URL -> title, in order
        for chunk in getattr(metadata, "grounding_chunks", None) or []:
            image, web = getattr(chunk, "image", None), getattr(chunk, "web", None)
            source = image or web
            url = getattr(image, "source_uri", None) or getattr(web, "uri", None)
            if url and urlsplit(url).scheme in ("http", "https"):
                title = (_plain_title(getattr(source, "title", None))
                         or _plain_title(getattr(source, "domain", None)) or url[:200])
                pages.setdefault(url, title)
        entry = getattr(metadata, "search_entry_point", None)
        html = getattr(entry, "rendered_content", None) or None
        if not queries and not pages and html is None:
            return None
        return SearchAttribution(
            queries=tuple(dict.fromkeys(queries)),
            sources=tuple((title, url) for url, title in pages.items()),
            suggestions_html=html,
        )

    def extract_images(self, response: Any, *, svg: bool = False) -> list[bytes]:
        """Image bytes of the first candidate: raster images, then with ``svg`` the SVG.

        Parts are told apart by MIME type. Thoughts, tool calls and their responses, SVG
        that was not asked for and any other kind of data are left out.

        Raises ``SafetyBlockedError`` when the prompt was blocked or the candidate
        was withheld for safety, and ``NoImageReturnedError`` when the model
        finished abnormally or answered with text only. Never returns ``[]``.
        """
        feedback = getattr(response, "prompt_feedback", None)
        block = _reason_name(getattr(feedback, "block_reason", None))
        if block and block != "BLOCKED_REASON_UNSPECIFIED":
            raise SafetyBlockedError(
                f"Gemini blocked the prompt for safety or policy reasons (block_reason={block})", reason=block
            )

        candidates = getattr(response, "candidates", None) or []
        if not candidates:
            raise NoImageReturnedError("Gemini returned no candidates and no image")
        candidate = candidates[0]
        finish = _reason_name(getattr(candidate, "finish_reason", None))
        if finish in SAFETY_REASONS:
            raise SafetyBlockedError(
                f"Gemini withheld the image for safety reasons (finish_reason={finish})",
                reason=finish,
            )

        images: list[bytes] = []
        svgs: list[bytes] = []
        texts: list[str] = []
        content = getattr(candidate, "content", None)
        for part in getattr(content, "parts", None) or []:
            if any(getattr(part, kind, None) for kind in ("thought", "tool_call", "tool_response")):
                continue
            inline_data = getattr(part, "inline_data", None)
            data = getattr(inline_data, "data", None) if inline_data else None
            if data:
                mime = str(getattr(inline_data, "mime_type", None) or "image/png")
                mime = mime.partition(";")[0].strip().lower()
                if mime == SVG_MIME:
                    if svg and is_svg(data):
                        svgs.append(data)
                    else:
                        self.logger.warning("Left out an SVG part (not asked for or unreadable)")
                elif mime.startswith("image/"):
                    images.append(data)
                else:
                    self.logger.info(f"Left out a response part of type {mime}")
            text = getattr(part, "text", None)
            if isinstance(text, str) and text.strip():
                texts.append(text.strip())
        if images or svgs:
            return images + svgs

        if finish is not None and finish not in NORMAL_FINISH:
            raise NoImageReturnedError(
                f"Gemini stopped without an image (finish_reason={finish})",
                finish_reason=finish,
            )
        said = " ".join(texts)[:200]
        raise NoImageReturnedError(
            "Gemini returned no image" + (f"; it replied: {said}" if said else ""),
            finish_reason=finish,
        )

    # --- model probes (list_models refresh; free metadata calls, never at startup) ---

    async def probe_model(self, model_id: str) -> bool:
        """``models.get``: True if the ID exists, False on 404; other errors propagate."""
        try:
            await self.client.aio.models.get(model=model_id)
        except genai_errors.APIError as e:
            if getattr(e, "code", None) == 404:
                return False
            raise map_api_error(e, model_id) from e
        return True

    async def list_model_ids(self) -> list[str]:
        """``models.list``: bare model IDs (``models/x`` and ``publishers/…/models/x`` -> ``x``)."""
        try:
            pager = await self.client.aio.models.list()
            names = [str(getattr(m, "name", "") or "") async for m in pager]
        except genai_errors.APIError as e:
            raise map_api_error(e) from e
        return [name.rsplit("/", 1)[-1] for name in names if name]
