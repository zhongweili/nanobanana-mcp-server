"""``list_images`` (design 3.6): the caller's image handles, newest first, and storage use.

Read-only and offline. ``images`` are the design 3.7 image objects without inline
images; the local profile adds ``path``, the remote profile never shows a server
path. ``cursor`` is opaque: the ``next_cursor`` of the previous page.
"""

import asyncio
import base64
import binascii
import json
import logging
from typing import TYPE_CHECKING, Annotated, Any, Final, Literal

from fastmcp import Context, FastMCP
from fastmcp.tools.base import ToolResult
from mcp.types import ResourceLink, TextContent
from pydantic import Field

from ..core.exceptions import ToolCallError
from ..services import services_from
from ..sources import LOCAL
from ..store import (
    LOCAL_OWNER,
    SVG_MIME,
    PathEscapeError,
    format_ts,
    is_valid_image_id,
    parse_ts,
)
from .image_common import client_reads_resource_links, error_for

if TYPE_CHECKING:
    from ..store import ImageRecord, ImageStore

logger = logging.getLogger(__name__)

ANNOTATIONS: Final = {
    "title": "List stored images",
    "readOnlyHint": True,
    "idempotentHint": True,
    "openWorldHint": False,
}

Kind = Literal["all", "generated", "edited", "imported"]


def _nullable(kind: str) -> dict[str, Any]:
    return {"type": [kind, "null"]}


def image_item_schema(local: bool) -> dict[str, Any]:
    """The design 3.7 image object as listed (no ``output_file``: that is per call)."""
    props: dict[str, Any] = {
        "image_id": {"type": "string"},
        "uri": {"type": "string"},
        "mime_type": {"type": "string"},
        "width": _nullable("integer"),
        "height": _nullable("integer"),
        "size_bytes": _nullable("integer"),
        "kind": {"type": "string", "enum": ["generated", "edited", "imported"]},
        "parent_ids": {"type": "array", "items": {"type": "string"}},
        "created_at": {"type": "string"},
        "expires_at": _nullable("string"),
        "download_url": _nullable("string"),
    }
    if local:
        props["path"] = _nullable("string")
    return {"type": "object", "properties": props, "required": sorted(props)}


def output_schema(local: bool) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "images": {"type": "array", "items": image_item_schema(local)},
            "next_cursor": _nullable("string"),
            "total_count": {"type": "integer"},
            "total_bytes": {"type": "integer"},
            "warnings": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["images", "next_cursor", "total_count", "total_bytes", "warnings"],
    }


def describe(local: bool) -> str:
    where = " and its local file" if local else ""
    return (
        "List the image_id handles this server keeps, newest first, with the total count "
        f"and bytes stored. Each entry has its kind (generated, edited, imported){where}; "
        "pass a handle to edit_image or reference_images, or to delete_images. An entry whose "
        "mime_type is image/svg+xml (from layer_image) can be read or deleted but is not "
        "accepted as a source image. Use next_cursor to page."
    )


# --- cursor ------------------------------------------------------------------------------------


def encode_cursor(rec: "ImageRecord") -> str:
    raw = json.dumps([rec.created_at, rec.image_id], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[str, str]:
    """(created_at, image_id) of the last row of the previous page; ``invalid_argument`` else."""
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        value = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
        if not isinstance(value, list) or len(value) != 2:
            raise ValueError("not a two-item list")
        created_at, image_id = value
        if not isinstance(created_at, str) or not isinstance(image_id, str):
            raise TypeError("not strings")
        if format_ts(parse_ts(created_at)) != created_at:  # canonical, zero-padded form only
            raise ValueError("non-canonical timestamp")
        if not is_valid_image_id(image_id):
            raise ValueError("bad image_id")
    except (ValueError, TypeError, UnicodeError, binascii.Error):
        raise ToolCallError(
            "invalid_argument",
            "cursor is not a next_cursor from list_images; omit it to start from the newest.",
        ) from None
    return str(created_at), str(image_id)


# --- result ------------------------------------------------------------------------------------


def _object(store: "ImageStore", rec: "ImageRecord", local: bool) -> dict[str, Any]:
    try:
        obj = store.image_object(rec)
    except PathEscapeError:
        # A row whose key leaves the root: list it, but never show where it points.
        obj = {
            "image_id": rec.image_id, "uri": rec.uri, "mime_type": rec.mime_type,
            "width": rec.width, "height": rec.height, "size_bytes": rec.size_bytes,
            "kind": rec.kind, "parent_ids": rec.parent_ids, "created_at": rec.created_at,
            "expires_at": rec.expires_at, "path": None, "download_url": None,
        }
    if not local:
        obj.pop("path", None)
    return obj


async def run_list(ctx: Any, *, local: bool, limit: int, cursor: str | None,
                   kind: str) -> ToolResult:
    services = services_from(ctx)
    try:
        after = decode_cursor(cursor) if cursor else None
        store = services.store
        if store is None:
            structured: dict[str, Any] = {
                "images": [], "next_cursor": None, "total_count": 0, "total_bytes": 0,
                "warnings": ["The image store is unavailable; no handles can be listed."],
            }
            return ToolResult(content=[TextContent(type="text", text=structured["warnings"][0])],
                              structured_content=structured)
        kind_filter = None if kind == "all" else kind

        def query() -> tuple[list["ImageRecord"], bool, int, int]:
            rows, more = store.list_page(owner=LOCAL_OWNER, kind=kind_filter, after=after,
                                         limit=limit)
            count, size = store.usage(owner=LOCAL_OWNER, kind=kind_filter)
            return rows, more, count, size

        rows, more, total_count, total_bytes = await asyncio.to_thread(query)
        images = [_object(store, rec, local) for rec in rows]
        next_cursor = encode_cursor(rows[-1]) if more and rows else None
        return ToolResult(
            content=_content(images, total_count, total_bytes, next_cursor, kind, local,
                             resource_links=client_reads_resource_links(ctx)),
            structured_content={
                "images": images, "next_cursor": next_cursor, "total_count": total_count,
                "total_bytes": total_bytes, "warnings": [],
            },
        )
    except Exception as e:
        err = error_for(e)
        if err is None:
            raise
        logger.info("list_images failed: %s", getattr(e, "code", type(e).__name__))
        return err


def _content(images: list[dict[str, Any]], total_count: int, total_bytes: int,
             next_cursor: str | None, kind: str, local: bool, *,
             resource_links: bool = True) -> list[Any]:
    # Without ``resource_links`` (a pre-2025-06-18 client) the URI goes on the text line.
    scope = "" if kind == "all" else f" {kind}"
    lines = [f"{total_count}{scope} image(s) stored, {total_bytes} bytes. "
             f"Showing {len(images)}, newest first."]
    for obj in images:
        line = (f"{obj['image_id']} {obj['kind']} {obj.get('width')}x{obj.get('height')} "
                f"{obj['created_at']}{' SVG' if obj['mime_type'] == SVG_MIME else ''}")
        if not resource_links:
            line += f" {obj['uri']}"
        if local and obj.get("path"):
            line += f" {obj['path']}"
        lines.append(line)
    if next_cursor:
        lines.append(f"More: call again with cursor={next_cursor}")
    content: list[Any] = [TextContent(type="text", text="\n".join(lines))]
    if not resource_links:
        return content
    for obj in images:
        content.append(ResourceLink(type="resource_link", uri=obj["uri"], name=obj["image_id"],
                                    mime_type=obj["mime_type"], size=obj.get("size_bytes")))
    return content


def register_list_images_tool(server: FastMCP, *, profile: str = LOCAL) -> None:
    local = profile == LOCAL
    decorator = server.tool(name="list_images", description=describe(local),
                            annotations=ANNOTATIONS, output_schema=output_schema(local))

    @decorator
    async def list_images(
        limit: Annotated[int, Field(description="Images per page.", ge=1, le=100)] = 20,
        cursor: Annotated[
            str | None,
            Field(description="next_cursor from the previous page; omit for the newest.",
                  max_length=512),
        ] = None,
        kind: Annotated[Kind, Field(description="Only images of this kind.")] = "all",
        _ctx: Context | None = None,
    ) -> ToolResult:
        return await run_list(_ctx, local=local, limit=limit, cursor=cursor, kind=kind)
