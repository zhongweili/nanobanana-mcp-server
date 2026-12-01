"""ImageEngine: the one generation core (design T4).

``generate()`` and ``edit()`` send ``n`` requests to Gemini concurrently, keep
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
import hashlib
from io import BytesIO
import logging
import mimetypes
import os
from pathlib import Path
import tempfile
from typing import TYPE_CHECKING, Any
import weakref

from fastmcp.utilities.types import Image as MCPImage
from google.genai import types as gx
from PIL import Image as PILImage

from .config.constants import TEMP_FILE_SUFFIX, THUMBNAIL_SIZE
from .config.settings import ModelTier, ThinkingLevel
from .core.exceptions import ImageProcessingError, ValidationError
from .store import PathEscapeError
from .utils.image_utils import create_thumbnail, validate_image_format
from .utils.validation_utils import resolve_output_path, validate_aspect_ratio_string

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence

    from .core.progress_tracker import ProgressTracker
    from .services.gemini_client import GeminiClient
    from .store import ImageStore

logger = logging.getLogger(__name__)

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
    """One result image: the preview block for the response and its metadata."""

    preview: MCPImage
    metadata: dict[str, Any]


@dataclass
class EngineResult:
    tier: ModelTier
    model_id: str
    requested: int
    images: list[EngineImage] = field(default_factory=list)
    errors: list[Exception] = field(default_factory=list)

    @property
    def previews(self) -> list[MCPImage]:
        return [img.preview for img in self.images]

    @property
    def metadata(self) -> list[dict[str, Any]]:
        return [img.metadata for img in self.images]


@dataclass
class _Plan:
    """What one request sends, plus the metadata shared by its images."""

    contents: list[Any]
    config: dict[str, Any] | None
    aspect_ratio: str | None
    system_instruction: str | None
    grounding: bool
    base_meta: dict[str, Any]


def enhance_prompt_for_pro(prompt: str, resolution: str | None, negative_prompt: str | None) -> str:
    """Narrative prompt for the NB2/Pro models (unchanged from 0.5)."""
    enhanced = prompt
    if len(prompt) < 50:
        enhanced = (
            f"Create a high-quality, detailed image: {prompt}. "
            "Pay attention to composition, lighting, and fine details."
        )
    if resolution in ["4k", "high", "2k"]:
        if "text" in prompt.lower() or "diagram" in prompt.lower():
            enhanced += " Ensure text is sharp and clearly readable at high resolution."
        if resolution == "4k":
            enhanced += " Render at maximum 4K quality with exceptional detail."
    if negative_prompt:
        enhanced += f"\n\nAvoid: {negative_prompt}"
    return enhanced


class ImageEngine:
    """Generate and edit images with one Gemini client per model tier."""

    def __init__(
        self,
        clients: Mapping[ModelTier, GeminiClient],
        *,
        output_dir: str,
        store: ImageStore | None = None,
        progress: ProgressTracker | None = None,
        max_concurrency: int = 4,
    ) -> None:
        self.clients = dict(clients)
        self.output_dir = output_dir
        self.store = store
        self.progress = progress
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

    def client_for(self, tier: ModelTier) -> GeminiClient:
        try:
            return self.clients[tier]
        except KeyError:
            raise ValidationError(
                f"No Gemini client configured for model tier {tier.value!r}"
            ) from None

    @staticmethod
    def _is_flash(tier: ModelTier) -> bool:
        return tier == ModelTier.FLASH

    # --- public API ----------------------------------------------------------------

    async def generate(
        self,
        *,
        tier: ModelTier,
        prompt: str,
        n: int = 1,
        negative_prompt: str | None = None,
        system_instruction: str | None = None,
        input_images: Sequence[InputImage] = (),
        aspect_ratio: str | None = None,
        resolution: str | None = "high",
        thinking_level: ThinkingLevel | str | None = None,
        enable_grounding: bool = False,
        output_path: str | None = None,
        handle_params: dict[str, Any] | None = None,
    ) -> EngineResult:
        """Text (plus optional reference images) to ``n`` images, requested concurrently.

        ``enable_grounding`` attaches the Google Search tool (NB2/Pro only); it is
        off unless the caller asks for it.
        """
        _check_count(n)
        client = self.client_for(tier)
        cfg = client.gemini_config
        flash = self._is_flash(tier)
        parts = [img.to_part() for img in input_images]  # validates MIME before any call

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
            config = {"resolution": resolution}
            level = self._thinking_value(cfg, thinking_level)
            if level:
                config["thinking_level"] = level
            grounding = bool(enable_grounding) and client.supports_grounding

        base_meta: dict[str, Any] = {
            "model": client.model_name,
            "model_tier": tier.value,
            "prompt": prompt,
            "negative_prompt": negative_prompt,
            "system_instruction": system_instruction,
            "aspect_ratio": aspect_ratio,
            "mime_type": f"image/{cfg.default_image_format}",
            "synthid_watermark": True,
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
                }
            )

        plan = _Plan(
            contents=[*parts, text],
            config=config,
            aspect_ratio=aspect_ratio,
            system_instruction=system_instruction,
            grounding=grounding,
            base_meta=base_meta,
        )
        prefix = "gen" if flash else tier.value
        return await self._run(
            "image_generation",
            client,
            tier,
            n,
            plan,
            output_path=output_path,
            kind="generated",
            prompt=prompt,
            handle_params=handle_params,
            name_for=lambda i, j, digest, ts: f"{prefix}_{ts}_{i}_{j}_{digest}",
        )

    async def edit(
        self,
        *,
        tier: ModelTier,
        instruction: str,
        source: InputImage,
        n: int = 1,
        thinking_level: ThinkingLevel | str | None = None,
        output_path: str | None = None,
        handle_params: dict[str, Any] | None = None,
    ) -> EngineResult:
        """Edit one source image; ``n`` requests run concurrently."""
        _check_count(n)
        client = self.client_for(tier)
        cfg = client.gemini_config
        flash = self._is_flash(tier)
        part = source.to_part()  # validates MIME before any call

        text = instruction if flash else instruction + EDIT_QUALITY_SUFFIX
        level = None if flash else self._thinking_value(cfg, thinking_level)
        config = {"thinking_level": level} if level else None
        base_meta: dict[str, Any] = {
            "model": client.model_name,
            "model_tier": tier.value,
            "type": "edit",
            "instruction": instruction,
            "parent_file_id": source.file_id,
            "source_mime_type": source.mime_type,
            "result_mime_type": f"image/{cfg.default_image_format}",
            "synthid_watermark": True,
        }
        if not flash:
            base_meta["thinking_level"] = level
            base_meta["media_resolution"] = self._media_resolution(cfg)

        plan = _Plan(
            contents=[part, text],
            config=config,
            aspect_ratio=None,
            system_instruction=None,
            grounding=False,
            base_meta=base_meta,
        )
        prefix = "edit" if flash else f"edit_{tier.value}"
        return await self._run(
            "image_editing",
            client,
            tier,
            n,
            plan,
            output_path=output_path,
            kind="edited",
            prompt=instruction,
            handle_params=handle_params,
            name_for=lambda i, j, digest, ts: f"{prefix}_{ts}_{i}_{j}_{digest}",
        )

    # --- shared pipeline -------------------------------------------------------------

    async def _run(
        self,
        operation: str,
        client: GeminiClient,
        tier: ModelTier,
        n: int,
        plan: _Plan,
        *,
        output_path: str | None,
        kind: str,
        prompt: str,
        handle_params: dict[str, Any] | None,
        name_for: Callable[[int, int, str, str], str],
    ) -> EngineResult:
        op_id = self._progress_start(operation, n, prompt)
        try:
            outcomes = await self._request_all(
                n,
                lambda: client.generate_images(
                    plan.contents,
                    plan.config,
                    plan.aspect_ratio,
                    system_instruction=plan.system_instruction,
                    enable_grounding=plan.grounding,
                ),
            )
            result = EngineResult(tier=tier, model_id=client.model_name, requested=n)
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
            if not successes:
                raise result.errors[0]

            fmt = str(getattr(client.gemini_config, "default_image_format", "png"))
            result.images, decode_errors = await asyncio.to_thread(
                self._persist_all,
                successes,
                plan.base_meta,
                fmt,
                output_path,
                kind,
                prompt,
                handle_params,
                name_for,
            )
            result.errors.extend(decode_errors)
            if not result.images:
                raise result.errors[0]
        except BaseException as e:
            self._progress_end(op_id, error=e)
            raise
        self._progress_end(op_id)
        return result

    async def _request_all(
        self, n: int, call: Callable[[], Awaitable[list[bytes]]]
    ) -> list[list[bytes] | BaseException]:
        """Run ``n`` calls with at most ``max_concurrency`` in flight; results in call order.

        A failed call yields its exception in place. Cancelling the caller cancels
        every call still running and waits for them to finish.
        """
        semaphore = self._semaphore()

        async def one() -> list[bytes]:
            async with semaphore:
                return await call()

        tasks = [asyncio.ensure_future(one()) for _ in range(n)]
        try:
            return list(await asyncio.gather(*tasks, return_exceptions=True))
        except asyncio.CancelledError:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    def _persist_all(
        self,
        successes: list[tuple[int, list[bytes]]],
        base_meta: dict[str, Any],
        fmt: str,
        output_path: str | None,
        kind: str,
        prompt: str,
        handle_params: dict[str, Any] | None,
        name_for: Callable[[int, int, str, str], str],
    ) -> tuple[list[EngineImage], list[Exception]]:
        """Write every image in request order; derived ``output_path`` names use that order.

        Every image is decoded before any is written: an unreadable one becomes an
        error of its own and is skipped, so a bad image never leaves the good ones
        of the same call half-stored or the whole call failed after a write.
        """
        decoded: list[tuple[int, int, bytes, tuple[int, int]]] = []
        errors: list[Exception] = []
        for response_index, blobs in successes:
            for image_index, data in enumerate(blobs, start=1):
                try:
                    size = _image_size(data)
                except ImageProcessingError as e:
                    logger.error(f"Response {response_index} image {image_index}: {e}")
                    errors.append(e)
                    continue
                decoded.append((response_index, image_index, data, size))

        images: list[EngineImage] = []
        for overall, (response_index, image_index, data, size) in enumerate(decoded, start=1):
            meta = dict(base_meta)
            meta.update({"response_index": response_index, "image_index": image_index})
            if meta.get("type") == "edit":
                meta["edit_index"] = overall
            ts = datetime.now(tz=UTC).strftime("%Y%m%d_%H%M%S")
            digest = hashlib.md5(data, usedforsecurity=False).hexdigest()[:8]
            default_name = f"{name_for(response_index, image_index, digest, ts)}.{fmt}"
            images.append(
                self._persist_one(
                    data,
                    meta,
                    fmt,
                    size=size,
                    output_path=output_path,
                    default_name=default_name,
                    index=overall,
                    kind=kind,
                    prompt=prompt,
                    handle_params=handle_params,
                )
            )
        return images, errors

    def _persist_one(
        self,
        data: bytes,
        meta: dict[str, Any],
        fmt: str,
        *,
        size: tuple[int, int],
        output_path: str | None,
        default_name: str,
        index: int,
        kind: str,
        prompt: str,
        handle_params: dict[str, Any] | None,
    ) -> EngineImage:
        width, height = size
        full_path = resolve_output_path(
            output_path=output_path,
            default_dir=self.output_dir,
            default_filename=default_name,
            image_index=index,
        )
        _write_atomic(full_path, data)

        thumb_path: str | None = f"{os.path.splitext(full_path)[0]}_thumb.jpeg"
        try:
            create_thumbnail(full_path, str(thumb_path), size=THUMBNAIL_SIZE)
            preview = MCPImage(data=Path(str(thumb_path)).read_bytes(), format="jpeg")
        except (ImageProcessingError, OSError) as e:
            logger.warning(f"Thumbnail creation failed, using full image: {e}")
            thumb_path = None
            preview = MCPImage(data=data, format=fmt)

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
        prompt: str,
        params: dict[str, Any] | None,
        model_id: str | None,
    ) -> tuple[str | None, str | None]:
        """Handle for a written image (design 4.3/6.5; behaviour from 0.6 T3).

        A file written inside the storage root without ``output_path`` is
        registered in place. A file at the caller's ``output_path`` belongs to the
        caller (design 4.4): the store keeps its own copy, and the caller's file
        never gets a row, so it is never expired or deleted. Without a store, or
        if storing fails, the handle is None and the call still succeeds.
        """
        store = self.store
        if store is None:
            return None, None
        try:
            rec = None
            if not user_owned:
                try:
                    rec = store.register_file(
                        full_path, kind=kind, prompt=prompt, params=params, model_id=model_id
                    )
                except PathEscapeError:
                    rec = None  # written outside the root: keep a managed copy instead
            if rec is None:
                rec = store.store_bytes(
                    data, kind=kind, prompt=prompt, params=params, model_id=model_id
                )
        except Exception as e:
            logger.warning(f"Could not assign an image handle: {e}")
            return None, None
        return rec.image_id, rec.uri

    # --- helpers -----------------------------------------------------------------------

    @staticmethod
    def _thinking_value(cfg: Any, thinking_level: ThinkingLevel | str | None) -> str | None:
        """Thinking level sent to (and reported for) models that support it."""
        if not getattr(cfg, "supports_thinking", False):
            return None
        level = thinking_level or getattr(cfg, "default_thinking_level", None)
        if level is None:
            return None
        return str(getattr(level, "value", level))

    @staticmethod
    def _media_resolution(cfg: Any) -> str | None:
        if not getattr(cfg, "supports_media_resolution", False):
            return None
        value = getattr(cfg, "default_media_resolution", None)
        return str(getattr(value, "value", value)) if value is not None else None

    def _progress_start(self, operation: str, n: int, prompt: str) -> str | None:
        if self.progress is None:
            return None
        return self.progress.start_operation(
            operation, f"Requesting {n} image(s)...", {"prompt": prompt[:100], "count": n}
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


def _check_count(n: int) -> None:
    if isinstance(n, bool) or not isinstance(n, int) or n < 1:
        raise ValidationError(f"n must be a positive integer, got {n!r}")


def _image_size(data: bytes) -> tuple[int, int]:
    """Size of fully decoded image bytes; ``ImageProcessingError`` if they are unreadable."""
    try:
        with PILImage.open(BytesIO(data)) as im:
            im.load()
            return im.size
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
