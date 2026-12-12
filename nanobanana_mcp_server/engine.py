"""ImageEngine: the one generation core (design T4).

``generate()``, ``edit()``, ``upscale()`` and ``layer()`` send ``n`` requests to Gemini concurrently, keep
the results in request order, write each image (``output_path`` or
``IMAGE_OUTPUT_DIR``) and give it a handle in the store. A failed request does
not discard the others; only when every request fails is the first error
raised. Nothing here prints: logs go through ``logging`` (stderr).
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
import functools
import hashlib
from io import BytesIO
import logging
import mimetypes
import os
import secrets
import tempfile
from typing import TYPE_CHECKING, Any, Protocol
import weakref

from fastmcp.utilities.types import Image as MCPImage
from google.genai import types as gx
from PIL import Image as PILImage

from .charge import Charge
from .config.constants import TEMP_FILE_SUFFIX, THUMBNAIL_SIZE
from .core.exceptions import (
    ImageProcessingError,
    ModelNotFoundError,
    ModelUnavailableError,
    ValidationError,
)
from .layers import LAYER_TIMEOUT_SECONDS, layer_fields, layer_prompt
from .models import ModelStatusBook
from .store import SVG_MIME, PathEscapeError, extension_for_mime, is_svg
from .utils.image_utils import thumbnail_bytes, validate_image_format
from .utils.validation_utils import resolve_output_path, validate_aspect_ratio_string

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence
    from types import TracebackType

    from .config.settings import ModelTier, ThinkingLevel
    from .core.progress_tracker import ProgressTracker
    from .models import ModelRegistry
    from .services.gemini_client import GeminiClient, SearchAttribution, TokenUsage
    from .store import ImageStore

logger = logging.getLogger(__name__)

class ProgressHook(Protocol):
    """Told when each of a call's ``n`` requests goes out and comes back (design 5.2)."""

    async def started(self, slot: int) -> None: ...

    async def finished(self, slot: int, *, ok: bool) -> None: ...


class _StartedSlot:
    """The shared concurrency limit for one request, announcing when the request starts.

    A request counts as started once it holds a slot of the limit, right before
    it is sent to Gemini. A request still waiting for a slot has not started, so
    cancelling the call then never reaches Gemini for it.
    """

    def __init__(self, limiter: Any, slot: int, progress: ProgressHook | None) -> None:
        self._limiter = limiter
        self._slot = slot
        self._progress = progress
        self.started = False

    async def __aenter__(self) -> None:
        if self._limiter is not None:
            await self._limiter.__aenter__()
        self.started = True
        if self._progress is not None:
            try:
                await self._progress.started(self._slot)
            except BaseException:
                if self._limiter is not None:
                    await self._limiter.__aexit__(None, None, None)
                raise

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._limiter is not None:
            await self._limiter.__aexit__(exc_type, exc, tb)


EDIT_QUALITY_SUFFIX = (
    "\n\nMaintain the original image's quality and style. Make precise, high-quality edits."
)


@dataclass(frozen=True)
class InputImage:
    """An input image: inline bytes, or a Gemini Files API reference (deprecated ``file_id``)."""

    data: bytes | None = None
    mime_type: str | None = "image/png"
    file_uri: str | None = None
    file_id: str | None = None
    path: str | None = None

    @classmethod
    def from_path(cls, path: str) -> InputImage:
        """Read a local image; the MIME type comes from the extension (PNG if unknown)."""
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError as e:
            raise ValidationError(f"Failed to load input image {path}: {e}") from e
        mime_type, _ = mimetypes.guess_type(path)
        if not mime_type or not mime_type.startswith("image/"):
            mime_type = "image/png"
        return cls(data=data, mime_type=mime_type, path=path)

    @classmethod
    def from_file_data_part(cls, part: Mapping[str, Any], file_id: str | None = None) -> InputImage:
        """From ``{"file_data": {"mime_type": ..., "uri"|"file_uri": ...}}``."""
        file_data = part.get("file_data") or {}
        return cls(
            mime_type=file_data.get("mime_type"),
            file_uri=file_data.get("file_uri") or file_data.get("uri"),
            file_id=file_id,
        )

    def to_part(self) -> gx.Part:
        mime = self.mime_type or ""
        if not validate_image_format(mime):
            raise ValidationError(f"Unsupported image format: {self.mime_type}")
        if self.file_uri:
            return gx.Part.from_uri(file_uri=self.file_uri, mime_type=mime)
        if not self.data:
            raise ValidationError("Input image is empty")
        return gx.Part.from_bytes(data=self.data, mime_type=mime)


@dataclass
class EngineImage:
    """One result image: the preview block for the response (None for an SVG) and its metadata."""

    preview: MCPImage | None
    metadata: dict[str, Any]


@dataclass
class EngineResult:
    tier: str
    model_id: str
    requested: int
    images: list[EngineImage] = field(default_factory=list)
    errors: list[Exception] = field(default_factory=list)
    # Set when a candidate other than the first in the tier's chain served the call.
    fallback_from: str | None = None
    warnings: list[str] = field(default_factory=list)
    # Image search only: what must be shown with the images of each response
    # (key: the images' ``response_index``). Never stored.
    search: dict[int, SearchAttribution] = field(default_factory=dict)
    # Token counts by ``response_index``, for the responses that carried them.
    usage: dict[int, TokenUsage] = field(default_factory=dict)
    # Search queries of all responses that brought images.
    search_queries: int = 0
    # Failed requests that Google may charge for all the same (a timeout, say).
    uncertain: int = 0

    @property
    def previews(self) -> list[MCPImage]:
        return [img.preview for img in self.images if img.preview is not None]

    @property
    def metadata(self) -> list[dict[str, Any]]:
        return [img.metadata for img in self.images]


@dataclass(frozen=True)
class _Target:
    """Where a call goes: the tier's client and its candidate chain.

    ``legacy`` (no registry) keeps the 0.6 T4 behaviour: the client's own model ID,
    no fallback, no status. ``pinned_by`` names the env var that fixed the only ID.
    """

    tier: str
    family: str
    client: GeminiClient
    chain: tuple[str, ...]
    pinned_by: str | None = None
    legacy: bool = False


def _output_options(
    target: _Target,
    background: str | None,
    custom_size: str | None,
    *,
    image_search: bool = False,
) -> dict[str, Any]:
    """The request options that are sent only when asked for; ``auto`` sends nothing."""
    options: dict[str, Any] = {}
    if background and background != "auto":
        options["background"] = background
    if custom_size:
        options["custom_size"] = custom_size
    if target.family == "flash" and (options or image_search):
        # This family sends the prompt only, whatever the registry claims it supports.
        raise ValidationError(
            f"Tier {target.tier!r} (family 'flash') takes no background, custom_size or "
            "image search"
        )
    return options


def _with_role(part: gx.Part, role: gx.ImageReferenceType) -> gx.Part:
    """``part`` marked as the image to edit or as its mask. Only sent together."""
    return part.model_copy(update={"image_metadata": gx.ImageMetadata(reference_type=role)})


def _tier_name(tier: ModelTier | str) -> str:
    return str(getattr(tier, "value", tier)).strip().lower()


@dataclass
class _Plan:
    """What one request sends, plus the metadata shared by its images."""

    contents: list[Any]
    config: dict[str, Any] | None
    aspect_ratio: str | None
    system_instruction: str | None
    grounding: bool
    base_meta: dict[str, Any]
    image_search: bool = False
    layers: str | None = None  # "svg" | "png": what ``layer()`` asked for


def enhance_prompt_for_pro(prompt: str, resolution: str | None, negative_prompt: str | None) -> str:
    """Narrative prompt for the NB2/Pro models (unchanged from 0.5)."""
    enhanced = prompt
    if len(prompt) < 50:
        enhanced = (
            f"Create a high-quality, detailed image: {prompt}. "
            "Pay attention to composition, lighting, and fine details."
        )
    if resolution in ["8k", "4k", "high", "2k"]:
        if "text" in prompt.lower() or "diagram" in prompt.lower():
            enhanced += " Ensure text is sharp and clearly readable at high resolution."
        if resolution in ("4k", "8k"):
            enhanced += f" Render at maximum {resolution.upper()} quality with exceptional detail."
    if negative_prompt:
        enhanced += f"\n\nAvoid: {negative_prompt}"
    return enhanced


class ImageEngine:
    """Generate and edit images with one Gemini client per model tier.

    With a ``registry`` (production), a tier's model ID comes from its candidate
    chain (design 7.3): candidates marked unavailable in the store are skipped, a
    "model not found" answer marks the ID unavailable and moves to the next
    candidate, and the result says so (``fallback_from``, ``warnings``). Clients
    are looked up by tier name, then by the tier's family.
    """

    def __init__(
        self,
        clients: Mapping[ModelTier | str, GeminiClient],
        *,
        output_dir: str,
        store: ImageStore | None = None,
        progress: ProgressTracker | None = None,
        max_concurrency: int = 4,
        registry: ModelRegistry | None = None,
    ) -> None:
        self.clients: dict[ModelTier | str, GeminiClient] = dict(clients)
        self.output_dir = output_dir
        self.store = store
        self.progress = progress
        self.registry = registry
        self.max_concurrency = max(1, max_concurrency)
        # One semaphore per event loop, shared by every call on that loop, so the
        # limit bounds all upstream requests in flight, not each call's own batch.
        self._semaphores: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, asyncio.Semaphore
        ] = weakref.WeakKeyDictionary()

    def _semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        semaphore = self._semaphores.get(loop)
        if semaphore is None:
            semaphore = asyncio.Semaphore(self.max_concurrency)
            self._semaphores[loop] = semaphore
        return semaphore

    def client_for(self, tier: ModelTier | str) -> GeminiClient:
        name = _tier_name(tier)
        client = self.clients.get(name)
        if client is None:
            raise ValidationError(f"No Gemini client configured for model tier {name!r}")
        return client

    def _target(self, tier: ModelTier | str) -> _Target:
        name = _tier_name(tier)
        if self.registry is None:
            client = self.client_for(name)
            return _Target(name, name, client, (client.model_name,), legacy=True)
        try:
            spec = self.registry.get(name)
        except (KeyError, ValueError) as e:
            raise ValidationError(str(e)) from None
        configured = self.clients.get(spec.name) or self.clients.get(spec.family)
        if configured is None:
            raise ValidationError(f"No Gemini client configured for model tier {spec.name!r}")
        return _Target(spec.name, spec.family, configured, spec.candidates, spec.pinned_by)

    # --- public API ----------------------------------------------------------------

    async def generate(
        self,
        *,
        tier: ModelTier | str,
        prompt: str,
        n: int = 1,
        negative_prompt: str | None = None,
        system_instruction: str | None = None,
        input_images: Sequence[InputImage] = (),
        aspect_ratio: str | None = None,
        resolution: str | None = "high",
        thinking_level: ThinkingLevel | str | None = None,
        enable_grounding: bool = False,
        image_search: bool = False,
        background: str | None = None,
        custom_size: str | None = None,
        output_path: str | None = None,
        handle_params: dict[str, Any] | None = None,
        parent_ids: Sequence[str] = (),
        progress: ProgressHook | None = None,
        charges: Sequence[Charge] | None = None,
    ) -> EngineResult:
        """Text (plus optional reference images) to ``n`` images, requested concurrently.

        ``enable_grounding`` attaches the Google Search tool (NB2/Pro only); it is
        off unless the caller asks for it. ``image_search`` adds Google Image Search.
        ``custom_size`` (``"1920x1080"``) replaces ``resolution`` and ``aspect_ratio``.
        Whether the tier supports these is the caller's check (``check_combination``).
        ``progress`` hears when each request starts and finishes; ``charges``, one per
        request, hold what Google may charge for, also when the call fails or is cancelled.
        """
        _check_count(n)
        target = self._target(tier)
        client = target.client
        cfg = client.gemini_config
        flash = target.family == "flash"
        parts = [img.to_part() for img in input_images]  # validates MIME before any call
        output = _output_options(target, background, custom_size, image_search=image_search)
        if custom_size:
            resolution = None

        if flash:
            text = prompt + (f"\n\nConstraints (avoid): {negative_prompt}" if negative_prompt else "")
            config = None
            grounding = False
        else:
            if aspect_ratio:
                validate_aspect_ratio_string(
                    aspect_ratio,
                    allow_extreme=bool(getattr(cfg, "supports_extreme_aspect_ratios", False)),
                )
            text = enhance_prompt_for_pro(prompt, resolution, negative_prompt)
            config = {"resolution": resolution, **output}
            level = self._thinking_value(cfg, thinking_level)
            if level:
                config["thinking_level"] = level
            grounding = bool(enable_grounding) and client.supports_grounding

        base_meta: dict[str, Any] = {
            "model": target.chain[0],
            "model_tier": target.tier,
            "prompt": prompt,
            "negative_prompt": negative_prompt,
            "system_instruction": system_instruction,
            "aspect_ratio": aspect_ratio,
            "synthid_watermark": True,
            "parent_ids": list(parent_ids),
        }
        if flash:
            base_meta.update({"type": "generation", "database_id": None, "files_api": None})
        else:
            base_meta.update(
                {
                    "resolution": resolution,
                    "thinking_level": self._thinking_value(cfg, thinking_level),
                    "media_resolution": self._media_resolution(cfg),
                    "grounding_enabled": grounding,
                    "enhanced_prompt": text,
                    **output,
                }
            )

        plan = _Plan(
            contents=[*parts, text],
            config=config,
            aspect_ratio=aspect_ratio,
            system_instruction=system_instruction,
            grounding=grounding,
            base_meta=base_meta,
            image_search=image_search,
        )
        prefix = "gen" if flash else target.tier
        return await self._run(
            "image_generation",
            target,
            n,
            plan,
            output_path=output_path,
            kind="generated",
            prompt=prompt,
            handle_params=handle_params,
            name_for=lambda i, j, digest, ts: f"{prefix}_{ts}_{i}_{j}_{digest}",
            progress=progress,
            charges=charges,
        )

    async def edit(
        self,
        *,
        tier: ModelTier | str,
        instruction: str,
        source: InputImage,
        n: int = 1,
        thinking_level: ThinkingLevel | str | None = None,
        output_path: str | None = None,
        handle_params: dict[str, Any] | None = None,
        references: Sequence[InputImage] = (),
        resolution: str | None = None,
        aspect_ratio: str | None = None,
        background: str | None = None,
        custom_size: str | None = None,
        mask: InputImage | None = None,
        parent_ids: Sequence[str] = (),
        progress: ProgressHook | None = None,
        charges: Sequence[Charge] | None = None,
    ) -> EngineResult:
        """Edit one source image (plus optional reference images); ``n`` requests run
        concurrently. ``resolution`` None lets the model follow the source image;
        ``custom_size`` and ``background`` are as in ``generate``. ``mask`` (a PNG the size
        of ``source``, white where it may change) is sent next to it; the caller has
        checked both (``nb3_inputs.check_mask_edit``)."""
        _check_count(n)
        target = self._target(tier)
        client = target.client
        cfg = client.gemini_config
        flash = target.family == "flash"
        part = source.to_part()  # validates MIME before any call
        ref_parts = [img.to_part() for img in references]
        source_parts = [part]
        if mask is not None:
            if flash:
                raise ValidationError(f"Tier {target.tier!r} (family 'flash') takes no mask")
            source_parts = [_with_role(part, gx.ImageReferenceType.BASE_IMAGE),
                            _with_role(mask.to_part(), gx.ImageReferenceType.MASK)]
        output = _output_options(target, background, custom_size)
        if custom_size:
            resolution = None
        if aspect_ratio and not flash:
            validate_aspect_ratio_string(
                aspect_ratio,
                allow_extreme=bool(getattr(cfg, "supports_extreme_aspect_ratios", False)),
            )

        text = instruction if flash else instruction + EDIT_QUALITY_SUFFIX
        level = None if flash else self._thinking_value(cfg, thinking_level)
        config: dict[str, Any] | None = {"thinking_level": level} if level else None
        if resolution and not flash:
            config = {**(config or {}), "resolution": resolution}
        if output:
            config = {**(config or {}), **output}
        base_meta: dict[str, Any] = {
            "model": target.chain[0],
            "model_tier": target.tier,
            "type": "edit",
            "instruction": instruction,
            "parent_file_id": source.file_id,
            "source_mime_type": source.mime_type,
            "synthid_watermark": True,
            "aspect_ratio": aspect_ratio,
            "parent_ids": list(parent_ids),
        }
        if not flash:
            base_meta["thinking_level"] = level
            base_meta["media_resolution"] = self._media_resolution(cfg)
            base_meta["resolution"] = resolution
            base_meta.update(output)

        plan = _Plan(
            contents=[*source_parts, *ref_parts, text],
            config=config,
            aspect_ratio=aspect_ratio,
            system_instruction=None,
            grounding=False,
            base_meta=base_meta,
        )
        prefix = "edit" if flash else f"edit_{target.tier}"
        return await self._run(
            "image_editing",
            target,
            n,
            plan,
            output_path=output_path,
            kind="edited",
            prompt=instruction,
            handle_params=handle_params,
            name_for=lambda i, j, digest, ts: f"{prefix}_{ts}_{i}_{j}_{digest}",
            progress=progress,
            charges=charges,
        )

    async def upscale(
        self,
        *,
        tier: ModelTier | str,
        source: InputImage,
        resolution: str,
        output_path: str | None = None,
        handle_params: dict[str, Any] | None = None,
        parent_ids: Sequence[str] = (),
        progress: ProgressHook | None = None,
        charges: Sequence[Charge] | None = None,
    ) -> EngineResult:
        """Enlarge one image towards ``resolution`` (``2k``, ``4k``, ``8k``); no prompt.

        The request holds the image alone (``GeminiClient.build_upscale_config``). The
        result may be smaller than the target; its metadata has the real size.
        """
        target = self._target(tier)
        if target.family != "nb3":
            raise ValidationError(f"Tier {target.tier!r} (family {target.family!r}) cannot upscale")
        plan = _Plan(
            contents=[source.to_part()],
            config={"upscale": resolution},
            aspect_ratio=None,
            system_instruction=None,
            grounding=False,
            base_meta={
                "model": target.chain[0],
                "model_tier": target.tier,
                "type": "edit",
                "operation": "upscale",
                "resolution": resolution,
                "source_mime_type": source.mime_type,
                "synthid_watermark": True,
                "parent_ids": list(parent_ids),
            },
        )
        return await self._run(
            "image_upscaling",
            target,
            1,
            plan,
            output_path=output_path,
            kind="edited",
            prompt=None,
            handle_params=handle_params,
            name_for=lambda i, j, digest, ts: f"upscale_{target.tier}_{ts}_{i}_{j}_{digest}",
            progress=progress,
            charges=charges,
        )

    async def layer(
        self,
        *,
        tier: ModelTier | str,
        fmt: str,
        resolution: str,
        prompt: str | None = None,
        source: InputImage | None = None,
        aspect_ratio: str | None = None,
        output_path: str | None = None,
        handle_params: dict[str, Any] | None = None,
        parent_ids: Sequence[str] = (),
        progress: ProgressHook | None = None,
        charges: Sequence[Charge] | None = None,
    ) -> EngineResult:
        """One picture as layers: ``fmt`` ``svg`` (one SVG and its PNG preview) or ``png``.

        ``svg`` starts from ``prompt``, ``source`` or both; ``png`` separates ``source``, and
        ``prompt`` names the subjects. Each image's ``result_fields`` say what it is
        (``layers.layer_fields``); the SVG comes first, PNG layers back to front. What is
        missing is in ``warnings``; only an answer without any image raises.
        """
        target = self._target(tier)
        if target.family != "nb3":
            raise ValidationError(
                f"Tier {target.tier!r} (family {target.family!r}) cannot make layers")
        config: dict[str, Any] = {"resolution": resolution}
        if fmt == "svg":
            config["svg_layers"] = True
            if aspect_ratio:
                validate_aspect_ratio_string(aspect_ratio, allow_extreme=True)
        else:
            config["thinking_level"] = "high"
            if source is None or aspect_ratio:
                raise ValidationError("PNG layers need a source image and take no aspect_ratio")
        text = layer_prompt(fmt, prompt, has_image=source is not None)
        plan = _Plan(
            contents=[*([source.to_part()] if source is not None else []), text],
            config=config,
            aspect_ratio=aspect_ratio,
            system_instruction=None,
            grounding=False,
            base_meta={
                "model": target.chain[0],
                "model_tier": target.tier,
                "type": "generation" if source is None else "edit",
                "operation": "layer",
                "resolution": resolution,
                "synthid_watermark": True,
                "parent_ids": list(parent_ids),
            },
            layers=fmt,
        )
        result = await self._run(
            "image_layering",
            target,
            1,
            plan,
            output_path=output_path,
            kind="generated" if source is None else "edited",
            prompt=prompt,
            handle_params=handle_params,
            name_for=lambda _i, j, digest, ts: f"{fmt}_layers_{target.tier}_{ts}_{j}_{digest}",
            progress=progress,
            charges=charges,
        )
        if result.errors:  # parts of the one response, not failed requests
            result.warnings.append(
                f"{len(result.errors)} of the images Gemini returned could not be read and "
                "were left out.")
            result.errors.clear()
        roles = [meta["result_fields"]["role"] for meta in result.metadata]
        if fmt == "svg":
            result.images.sort(key=lambda image: image.metadata["result_fields"]["role"] != "svg")
            if "svg" not in roles:
                result.warnings.append(
                    "Gemini returned no SVG, only the flattened PNG preview. There are no "
                    "layers in this result; Google may have charged for them.")
            elif "preview" not in roles:
                result.warnings.append(
                    "Gemini returned the SVG without its PNG preview, so there is no thumbnail "
                    "and the size is unknown.")
        else:
            if len(roles) == 1:
                result.warnings.append(
                    "Gemini returned a single image: the picture was not separated. Name the "
                    "subjects to separate in prompt.")
            empty = [str(meta["result_fields"]["layer"]) for meta in result.metadata
                     if meta["result_fields"]["alpha_box"] is None]
            if empty:
                result.warnings.append(f"Layer {', '.join(empty)} is fully transparent.")
        return result

    # --- shared pipeline -------------------------------------------------------------

    async def _run(
        self,
        operation: str,
        target: _Target,
        n: int,
        plan: _Plan,
        *,
        output_path: str | None,
        kind: str,
        prompt: str | None,
        handle_params: dict[str, Any] | None,
        name_for: Callable[[int, int, str, str], str],
        progress: ProgressHook | None = None,
        charges: Sequence[Charge] | None = None,
    ) -> EngineResult:
        charges = charges or [Charge() for _ in range(n)]
        op_id = self._progress_start(operation, n, prompt)
        try:
            outcomes, model_id, warnings = await self._request_with_fallback(
                target, n, plan, progress, charges)
            result = EngineResult(tier=target.tier, model_id=model_id, requested=n,
                                  warnings=warnings)
            base_meta = dict(plan.base_meta, model=model_id)
            if model_id != target.chain[0]:
                result.fallback_from = target.chain[0]
                base_meta["fallback_from"] = target.chain[0]
            if handle_params and "model_id" in handle_params:
                handle_params = {**handle_params, "model_id": model_id}
            successes: list[tuple[int, list[bytes]]] = []
            for i, outcome in enumerate(outcomes, start=1):
                if isinstance(outcome, Exception):
                    logger.error(f"{operation} request {i}/{n} failed: {outcome}")
                    result.errors.append(outcome)
                elif isinstance(outcome, BaseException):
                    # Cancellation, KeyboardInterrupt, SystemExit: not a partial failure.
                    raise outcome
                else:
                    successes.append((i, outcome))
                    search = getattr(outcome, "search", None)
                    if search is not None:
                        result.search[i] = search
                    usage = getattr(outcome, "usage", None)
                    if usage is not None:
                        result.usage[i] = usage
                    result.search_queries += getattr(outcome, "search_queries", 0)
            if not successes:
                raise result.errors[0]

            result.images, decode_errors = await asyncio.to_thread(
                self._persist_all,
                successes,
                base_meta,
                output_path,
                kind,
                prompt,
                handle_params,
                name_for,
                plan.layers,
            )
            result.errors.extend(decode_errors)
            returned = {image.metadata["response_index"] for image in result.images}
            for i, _ in successes:
                if i not in returned:  # unreadable, as good as no image: not booked
                    charges[i - 1].cleared()
            result.uncertain = sum(charge.possible for i, charge in enumerate(charges, start=1)
                                   if i not in returned)
            if not result.images:
                raise result.errors[0]
            if output_path:
                result.warnings.extend(filter(None, (
                    _extension_mismatch(image.metadata) for image in result.images)))
        except BaseException as e:
            self._progress_end(op_id, error=e)
            raise
        self._progress_end(op_id)
        return result

    async def _request_with_fallback(
        self, target: _Target, n: int, plan: _Plan, progress: ProgressHook | None,
        charges: Sequence[Charge],
    ) -> tuple[list[list[bytes] | BaseException], str, list[str]]:
        """Send the ``n`` requests to the first usable candidate (design 7.3).

        Returns the outcomes, the model ID that served them and warnings about any
        fallback. A candidate is abandoned only when every request was answered
        "model not found"; it is then marked unavailable for an hour. Any other
        outcome is returned as is, and other errors never change a model's status.
        An env-pinned ID is always tried and never falls back.
        """
        book = None if target.legacy else ModelStatusBook.for_store(self.store)
        limiter = self._semaphore()
        tried: list[str] = []
        skipped: list[str] = []
        for model_id in target.chain:
            if not target.pinned_by and book is not None and _is_unavailable(book, model_id):
                skipped.append(model_id)
                continue
            call = functools.partial(
                target.client.generate_images,
                plan.contents,
                plan.config,
                plan.aspect_ratio,
                system_instruction=plan.system_instruction,
                enable_grounding=plan.grounding,
                image_search=plan.image_search,
                min_timeout=LAYER_TIMEOUT_SECONDS if plan.layers else 0.0,
                model=None if target.legacy else model_id,
            )
            outcomes = await self._request_all(
                n, call, limiter=limiter, progress=progress, charges=charges)
            missing = [o for o in outcomes if isinstance(o, ModelNotFoundError)]
            if target.legacy or not missing or len(missing) < len(outcomes):
                if book is not None and any(not isinstance(o, BaseException) for o in outcomes):
                    _record(book, model_id, available=True)
                if progress is not None:  # no other candidate will retry these
                    for slot, outcome in enumerate(outcomes):
                        if isinstance(outcome, ModelNotFoundError):
                            await progress.finished(slot, ok=False)
                return outcomes, model_id, _fallback_warnings(target, model_id, tried, skipped)
            tried.append(model_id)
            logger.warning(f"Model {model_id} ({target.tier}) not found: {missing[0]}")
            if book is not None:
                _record(book, model_id, available=False, detail=str(missing[0])[:500])
            if target.pinned_by:
                break
        raise ModelUnavailableError(
            target.tier, tried, skipped=skipped, pinned_by=target.pinned_by
        )

    async def _request_all(
        self,
        n: int,
        call: Callable[..., Awaitable[list[bytes]]],
        *,
        limiter: Any,
        progress: ProgressHook | None,
        charges: Sequence[Charge],
    ) -> list[list[bytes] | BaseException]:
        """Run ``n`` calls concurrently; results in call order.

        The shared ``max_concurrency`` limit (``limiter``) is applied inside the
        client, around each request only (not its backoff waits). A failed call
        yields its exception in place. Cancelling the caller cancels every call
        still running and waits for them to finish; calls still waiting for a
        slot of the limit are dropped before they reach Gemini.
        """
        tasks = [asyncio.ensure_future(self._request_one(slot, call, limiter, progress, charges[slot]))
                 for slot in range(n)]
        try:
            return list(await asyncio.gather(*tasks, return_exceptions=True))
        except asyncio.CancelledError:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    @staticmethod
    async def _request_one(
        slot: int,
        call: Callable[..., Awaitable[list[bytes]]],
        limiter: Any,
        progress: ProgressHook | None,
        charge: Charge,
    ) -> list[bytes]:
        gate = _StartedSlot(limiter, slot, progress)
        try:
            images = await call(limiter=gate, charge=charge)
        except ModelNotFoundError:
            raise  # the next candidate model may serve this image: not finished yet
        except Exception:
            if progress is not None and gate.started:
                await progress.finished(slot, ok=False)
            raise
        if progress is not None:
            await progress.finished(slot, ok=True)
        return images

    def _persist_all(
        self,
        successes: list[tuple[int, list[bytes]]],
        base_meta: dict[str, Any],
        output_path: str | None,
        kind: str,
        prompt: str | None,
        handle_params: dict[str, Any] | None,
        name_for: Callable[[int, int, str, str], str],
        layers: str | None = None,
    ) -> tuple[list[EngineImage], list[Exception]]:
        """Write every image in request order; derived ``output_path`` names use that order.

        Every image is decoded before any is written: an unreadable one becomes an
        error of its own and is skipped, so a bad image never leaves the good ones
        of the same call half-stored or the whole call failed after a write.

        The MIME type, and the extension of a generated file name, come from the
        bytes: Gemini does not promise a format. A file name given in
        ``output_path`` is used as the caller wrote it; ``_run`` warns when its
        extension does not match the bytes.

        With ``layers`` each image also gets its ``result_fields``, which its handle keeps.
        An SVG comes after its PNG preview: it takes the preview's size and remembers its
        handle, from which its thumbnail is made.
        """
        decoded: list[tuple[int, int, bytes, tuple[int, int] | None, str]] = []
        errors: list[Exception] = []
        for response_index, blobs in successes:
            for image_index, data in enumerate(blobs, start=1):
                try:
                    if layers == "svg" and is_svg(data):
                        decoded.append((response_index, image_index, data, None, SVG_MIME))
                        continue
                    dims, mime = _probe_bytes(data)
                except ImageProcessingError as e:
                    logger.error(f"Response {response_index} image {image_index}: {e}")
                    errors.append(e)
                    continue
                decoded.append((response_index, image_index, data, dims, mime))

        images: list[EngineImage] = []
        preview: dict[str, Any] = {}
        for overall, (response_index, image_index, data, probed, mime) in enumerate(
                decoded, start=1):
            size = probed
            meta = dict(base_meta)
            meta.update({"response_index": response_index, "image_index": image_index})
            if meta.get("type") == "edit":
                meta["edit_index"] = overall
                meta["result_mime_type"] = mime
            else:
                meta["mime_type"] = mime
            params = handle_params
            if layers:
                svg = mime == SVG_MIME
                fields = layer_fields(layers, image_index - 1, data, svg=svg)
                meta["result_fields"] = fields
                params = {**(handle_params or {}),
                          **{k: v for k, v in fields.items() if v is not None}}
                if svg and preview:
                    size = (preview["width"], preview["height"])
                    if preview["image_id"]:
                        params["preview_id"] = preview["image_id"]
            ts = datetime.now(tz=UTC).strftime("%Y%m%d_%H%M%S")
            digest = hashlib.md5(data, usedforsecurity=False).hexdigest()[:8]
            # A random suffix: two calls in the same second returning the same bytes
            # must not write (and replace) the same file, nor share it between handles.
            unique = secrets.token_hex(4)
            stem = f"{name_for(response_index, image_index, digest, ts)}_{unique}"
            default_name = stem + extension_for_mime(mime)
            images.append(
                self._persist_one(
                    data,
                    meta,
                    mime=mime,
                    size=size,
                    output_path=output_path,
                    default_name=default_name,
                    index=overall,
                    kind=kind,
                    prompt=prompt,
                    handle_params=params,
                )
            )
            if layers == "svg" and mime != SVG_MIME:
                preview = images[-1].metadata
        return images, errors

    def _persist_one(
        self,
        data: bytes,
        meta: dict[str, Any],
        *,
        mime: str,
        size: tuple[int, int] | None,
        output_path: str | None,
        default_name: str,
        index: int,
        kind: str,
        prompt: str | None,
        handle_params: dict[str, Any] | None,
    ) -> EngineImage:
        width, height = size or (None, None)
        full_path = resolve_output_path(
            output_path=output_path,
            default_dir=self.output_dir,
            default_filename=default_name,
            image_index=index,
        )
        if output_path:
            # Design 6.5: never overwrite the caller's files; take the next free name.
            full_path = _write_new(full_path, data)
        else:
            _write_atomic(full_path, data)

        # The preview is made in memory: no ``_thumb.jpeg`` is written next to the
        # image (the caller's directory or the storage root). The tools' previews
        # come from the store's own thumbnails (``.nanobanana/thumbs/``).
        thumb_path: str | None = None
        preview: MCPImage | None = None
        try:
            if mime != SVG_MIME:
                preview = MCPImage(data=thumbnail_bytes(data, size=THUMBNAIL_SIZE), format="jpeg")
        except (ImageProcessingError, OSError) as e:
            logger.warning(f"Thumbnail creation failed, using full image: {e}")
            preview = MCPImage(data=data, format=mime.partition("/")[2])

        meta.update(
            {
                "full_path": full_path,
                "thumb_path": thumb_path,
                "size_bytes": len(data),
                "width": width,
                "height": height,
                "is_stored": True,
                "output_path_used": bool(output_path),
            }
        )
        meta["image_id"], meta["uri"] = self._assign_handle(
            full_path, data, user_owned=bool(output_path), kind=kind, prompt=prompt,
            params=handle_params, model_id=meta.get("model"),
            parent_ids=list(meta.get("parent_ids") or []),
            mime=mime, size=size,
        )
        logger.info(f"Saved image to {full_path} ({len(data)} bytes, {width}x{height})")
        return EngineImage(preview=preview, metadata=meta)

    def _assign_handle(
        self,
        full_path: str,
        data: bytes,
        *,
        user_owned: bool,
        kind: str,
        prompt: str | None,
        params: dict[str, Any] | None,
        model_id: str | None,
        parent_ids: list[str] | None = None,
        mime: str | None = None,
        size: tuple[int, int] | None = None,
    ) -> tuple[str | None, str | None]:
        """Handle for a written image (design 4.3/6.5; behaviour from 0.6 T3).

        A file written inside the storage root without ``output_path`` is
        registered in place. A file at the caller's ``output_path`` belongs to the
        caller (design 4.4): the store keeps its own copy, and the caller's file
        never gets a row, so it is never expired or deleted. Without a store, or
        if storing fails, the handle is None and the call still succeeds.
        ``mime`` and ``size`` matter for an SVG only: the store reads them off other images.
        """
        store = self.store
        if store is None:
            return None, None
        svg: dict[str, Any] = {}
        if mime == SVG_MIME:
            svg = {"mime_type": mime, "size": size}
        try:
            rec = None
            if not user_owned:
                try:
                    rec = store.register_file(
                        full_path, kind=kind, prompt=prompt, params=params, model_id=model_id,
                        parent_ids=parent_ids, **svg,
                    )
                except PathEscapeError:
                    rec = None  # written outside the root: keep a managed copy instead
            if rec is None:
                rec = store.store_bytes(
                    data, kind=kind, prompt=prompt, params=params, model_id=model_id,
                    parent_ids=parent_ids, **svg,
                )
        except Exception as e:
            logger.warning(f"Could not assign an image handle: {e}")
            return None, None
        if svg:  # now: the preview it is made from may be deleted later
            try:
                store.read_thumbnail(rec.image_id)
            except Exception as e:
                logger.warning(f"Could not make the thumbnail of {rec.image_id}: {e}")
        return rec.image_id, rec.uri

    # --- helpers -----------------------------------------------------------------------

    @staticmethod
    def _thinking_value(cfg: Any, thinking_level: ThinkingLevel | str | None) -> str | None:
        """Thinking level sent to (and reported for) models that support it."""
        if not getattr(cfg, "supports_thinking", False):
            return None
        default = (getattr(cfg, "default_thinking_level", None)
                   if getattr(cfg, "thinking_default", True) else None)
        level = thinking_level or default
        if level is None:
            return None
        return str(getattr(level, "value", level))

    @staticmethod
    def _media_resolution(cfg: Any) -> str | None:
        if not getattr(cfg, "supports_media_resolution", False):
            return None
        value = getattr(cfg, "default_media_resolution", None)
        return str(getattr(value, "value", value)) if value is not None else None

    def _progress_start(self, operation: str, n: int, prompt: str | None) -> str | None:
        if self.progress is None:
            return None
        return self.progress.start_operation(
            operation, f"Requesting {n} image(s)...", {"prompt": (prompt or "")[:100], "count": n}
        )

    def _progress_end(self, op_id: str | None, error: BaseException | None = None) -> None:
        if self.progress is None or op_id is None:
            return
        if error is None:
            self.progress.complete_operation(op_id)
        elif isinstance(error, asyncio.CancelledError):
            self.progress.cancel_operation(op_id)
        else:
            self.progress.fail_operation(op_id, str(error))


def _fallback_warnings(
    target: _Target, used: str, tried: list[str], skipped: list[str]
) -> list[str]:
    """Say why ``used`` served the call instead of the chain's first ID; nothing if it did not."""
    if used == target.chain[0]:
        return []
    reasons = []
    if skipped:
        reasons.append(f"{', '.join(skipped)} marked unavailable within the last hour")
    if tried:
        reasons.append(f"{', '.join(tried)} answered 'model not found'")
    return [
        f"Model fallback for tier {target.tier!r}: used {used} instead of "
        f"{target.chain[0]} ({'; '.join(reasons)})."
    ]


def _is_unavailable(book: ModelStatusBook, model_id: str) -> bool:
    """Status lookup; an unreadable store counts as "not marked", so the call goes ahead."""
    try:
        return book.is_unavailable(model_id)
    except Exception as e:
        logger.warning(f"Could not read the status of model {model_id}: {e}")
        return False


def _record(book: ModelStatusBook, model_id: str, **kwargs: Any) -> None:
    """Write a model status; a store failure never fails the generation call."""
    try:
        book.record_call(model_id, **kwargs)
    except Exception as e:
        logger.warning(f"Could not record the status of model {model_id}: {e}")


def _check_count(n: int) -> None:
    if isinstance(n, bool) or not isinstance(n, int) or n < 1:
        raise ValidationError(f"n must be a positive integer, got {n!r}")


def _extension_mismatch(meta: Mapping[str, Any]) -> str | None:
    """Warning for a written file whose extension does not match its bytes, else None.

    Only a file name the caller chose can mismatch: generated names follow the bytes.
    """
    path = str(meta["full_path"])
    mime = meta.get("mime_type") or meta.get("result_mime_type") or ""
    suffix = os.path.splitext(path)[1].lower()
    if (".jpg" if suffix == ".jpeg" else suffix) == extension_for_mime(mime):
        return None
    return (
        f"{path} ends in {suffix}, but the image Gemini returned is {mime}. The file was "
        "written under that name without conversion."
    )


def _probe_bytes(data: bytes) -> tuple[tuple[int, int], str]:
    """Size and MIME type of fully decoded image bytes.

    ``ImageProcessingError`` if they are unreadable.
    """
    try:
        with PILImage.open(BytesIO(data)) as im:
            im.load()
            return im.size, PILImage.MIME.get(im.format or "", "application/octet-stream")
    except Exception as e:
        raise ImageProcessingError(f"Gemini returned unreadable image data: {e}") from e


def _write_atomic(path: str, data: bytes) -> None:
    """Write via a fresh temporary sibling (``O_EXCL``) and ``os.replace``.

    The temporary name is random and created exclusively, so a planted symlink
    cannot redirect the write, and a failure never leaves a partial file.
    """
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".nanobanana-", suffix=TEMP_FILE_SUFFIX)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _write_new(path: str, data: bytes) -> str:
    """Write ``data`` to ``path`` or, if that name is taken, to ``stem-1.ext``, ``stem-2.ext``…

    The bytes go to a fresh temporary sibling first; ``os.link`` then publishes
    them under a name only if nothing (not even a dangling symlink) has it, so an
    existing file is never replaced. Filesystems without hard links fall back to
    an exclusive ``O_EXCL | O_NOFOLLOW`` create. Returns the path written.
    """
    directory, name = os.path.split(path)
    directory = directory or "."
    stem, ext = os.path.splitext(name)
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".nanobanana-", suffix=TEMP_FILE_SUFFIX)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        for k in range(1000):
            candidate = path if k == 0 else os.path.join(directory, f"{stem}-{k}{ext}")
            try:
                os.link(tmp, candidate, follow_symlinks=False)
                return candidate
            except FileExistsError:
                continue
            except OSError:
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                try:
                    out = os.open(candidate, flags, 0o644)
                except FileExistsError:
                    continue
                with os.fdopen(out, "wb") as f:
                    f.write(data)
                return candidate
        raise ImageProcessingError(f"No free file name next to {path}")
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
