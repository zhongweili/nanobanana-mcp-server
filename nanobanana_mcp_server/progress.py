"""Per-image progress of one ``generate_image`` / ``edit_image`` / ``upscale_image`` call (design 5.2).

The engine tells an ``ImageProgress`` when each of the ``n`` requests actually
goes out to Gemini (it holds a slot of the shared concurrency limit) and when it
comes back. Each event becomes one ``ctx.report_progress``:

- a synchronous call with a progress token: a ``notifications/progress`` on the
  request's own response stream (over HTTP that needs SSE responses);
- a background task: FastMCP stores it on the task, and ``tasks/get`` shows the
  message as the task's ``statusMessage``.

``total`` is ``n``. ``progress`` counts a finished image as 1 and a started one
as 1/2, so every notification carries a strictly larger value even though the
images run concurrently (MCP requires progress to increase with each
notification); once all images are back it equals ``n``. Reporting never fails
the call: a client that went away only loses its progress messages.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

logger = logging.getLogger(__name__)


class ImageProgress:
    """Reports the start and the end of each image of one call."""

    def __init__(self, ctx: Any, n: int, *, verb: str = "Generating") -> None:
        self._ctx = ctx
        self.n = n
        self.verb = verb
        self._started: set[int] = set()
        self._finished: set[int] = set()
        self._lock = asyncio.Lock()
        self.sent: list[tuple[float, float, str]] = []  # (progress, total, message)

    @property
    def value(self) -> float:
        return (len(self._started) + len(self._finished)) / 2

    async def started(self, slot: int) -> None:
        """Request ``slot`` (0-based) was sent to Gemini; retries of it are not new starts."""
        async with self._lock:
            if slot in self._started:
                return
            self._started.add(slot)
            await self._send(f"{self.verb} image {len(self._started)} of {self.n}")

    async def finished(self, slot: int, *, ok: bool) -> None:
        """Request ``slot`` came back with images (``ok``) or with an error."""
        async with self._lock:
            if slot in self._finished:
                return
            self._started.add(slot)
            self._finished.add(slot)
            done = len(self._finished)
            outcome = "done" if ok else "failed"
            await self._send(f"Image {done} of {self.n} {outcome}")

    async def _send(self, message: str) -> None:
        progress, total = self.value, float(self.n)
        self.sent.append((progress, total, message))
        report = getattr(self._ctx, "report_progress", None)
        if report is None:
            return
        try:
            await report(progress=progress, total=total, message=message)
        except Exception as e:  # never fail an image call over a progress message
            logger.debug(f"Progress report dropped: {type(e).__name__}: {e}")


__all__ = ["ImageProgress"]
