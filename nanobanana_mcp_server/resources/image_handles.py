"""``nanobanana://images/{image_id}`` resources: original, thumbnail, metadata.

Reads of these resources are per-caller data: they are marked ``private``
(design 3.9), never ``public``, so no shared cache may reuse them. An unknown,
malformed or expired handle is a JSON-RPC ``-32602`` error (design 3.8).

The error is raised as FastMCP's ``ValidationError``, which FastMCP maps to
``-32602`` and logs at the level given here (DEBUG): an unknown handle is the
caller's mistake, not a server fault worth a traceback. A plain
``NotFoundError`` raised from a template body would instead be wrapped as
``-32603``.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Final

from fastmcp.exceptions import ValidationError
from fastmcp.resources import ResourceContent, ResourceResult

if TYPE_CHECKING:
    from fastmcp import FastMCP

    from ..store import ImageStore

IMAGE_CACHE_SCOPE: Final = "private"
IMAGE_CACHE_TTL_MS: Final = 24 * 60 * 60 * 1000  # image bytes under a handle never change


def _not_found(uri: str) -> ValidationError:
    return ValidationError(f"Resource not found: {uri!r}", log_level=logging.DEBUG)


def _store(uri: str) -> ImageStore:
    from ..services import services_from

    try:
        store = services_from().store
    except RuntimeError as e:
        raise _not_found(uri) from e
    if store is None:
        raise _not_found(uri)
    return store


def _result(content: ResourceContent) -> ResourceResult:
    return ResourceResult([content], ttl_ms=IMAGE_CACHE_TTL_MS, cache_scope=IMAGE_CACHE_SCOPE)


def register_image_resources(server: FastMCP) -> None:
    @server.resource(
        "nanobanana://images/{image_id}",
        name="image",
        description="Original image bytes for an image handle (img_…).",
    )
    def read_image(image_id: str) -> ResourceResult:
        uri = f"nanobanana://images/{image_id}"
        found = _store(uri).read_image(image_id)
        if found is None:
            raise _not_found(uri)
        data, mime_type = found
        return _result(ResourceContent(data, mime_type=mime_type))

    @server.resource(
        "nanobanana://images/{image_id}/thumbnail",
        name="image_thumbnail",
        description="512px JPEG thumbnail for an image handle.",
        mime_type="image/jpeg",
    )
    def read_thumbnail(image_id: str) -> ResourceResult:
        uri = f"nanobanana://images/{image_id}/thumbnail"
        thumb = _store(uri).read_thumbnail(image_id)
        if thumb is None:
            raise _not_found(uri)
        return _result(ResourceContent(thumb, mime_type="image/jpeg"))

    @server.resource(
        "nanobanana://images/{image_id}/meta",
        name="image_meta",
        description="Image metadata JSON: size, kind, timestamps, prompt and parameters.",
        mime_type="application/json",
    )
    def read_meta(image_id: str) -> ResourceResult:
        uri = f"nanobanana://images/{image_id}/meta"
        meta = _store(uri).meta(image_id)
        if meta is None:
            raise _not_found(uri)
        return _result(ResourceContent(meta, mime_type="application/json"))
