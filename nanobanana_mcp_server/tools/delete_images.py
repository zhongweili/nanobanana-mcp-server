"""``delete_images`` (design 3.6): delete handles by ID, by age, or both; dry run by default.

Destructive (``destructiveHint: true``) and idempotent: deleting an ID twice
reports it as ``not_found`` the second time and changes nothing. What may be
deleted is decided by ``ImageStore.delete_images``: only rows of the caller,
only files this service wrote inside the storage root, through the no-follow
walk; never a file written to ``output_path``, never the store database. The
result names image IDs only, never a server path, in both profiles.
"""

import asyncio
import logging
from typing import Annotated, Any, Final

from fastmcp import Context, FastMCP
from fastmcp.tools.base import ToolResult
from mcp.types import TextContent
from pydantic import Field

from ..core.exceptions import ToolCallError
from ..services import services_from
from ..sources import LOCAL
from ..store import LOCAL_OWNER, DeleteReport
from .image_common import error_for

logger = logging.getLogger(__name__)

ANNOTATIONS: Final = {
    "title": "Delete stored images",
    "readOnlyHint": False,
    "destructiveHint": True,
    "idempotentHint": True,
    "openWorldHint": False,
}
IMAGE_ID_PATTERN: Final = r"^img_[0-9A-HJKMNP-TV-Z]{26}$"
MAX_IDS: Final = 100

_ID_LIST: Final = {"type": "array", "items": {"type": "string"}}
OUTPUT_SCHEMA: Final = {
    "type": "object",
    "properties": {
        "deleted": _ID_LIST,
        "freed_bytes": {"type": "integer"},
        "dry_run": {"type": "boolean"},
        "not_found": _ID_LIST,
        "skipped": _ID_LIST,
        "files_kept": _ID_LIST,
        "warnings": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["deleted", "freed_bytes", "dry_run", "not_found", "skipped", "files_kept",
                 "warnings"],
}


def describe(local: bool) -> str:
    kept = (
        " Copies saved with output_path and 0.4.x files are never deleted; only their "
        "handles are removed."
        if local else ""
    )
    return (
        "Delete image_id handles and the images this server stored for them: the IDs in "
        "image_ids, the images older than older_than_days, or, with both, the listed IDs "
        "that are that old. dry_run is true by default and only reports what would be "
        f"deleted; call again with dry_run=false to delete.{kept} Unknown IDs are reported "
        "in not_found."
    )


def _summary(report: DeleteReport) -> str:
    n = len(report.deleted)
    if report.dry_run:
        lines = [f"Dry run: would delete {n} image(s), freeing {report.freed_bytes} bytes. "
                 "Nothing was deleted; call again with dry_run=false to delete."]
    else:
        lines = [f"Deleted {n} image(s), freed {report.freed_bytes} bytes."]
    if report.deleted:
        lines.append("IDs: " + ", ".join(report.deleted))
    if report.not_found:
        lines.append("Not found: " + ", ".join(report.not_found))
    if report.skipped:
        lines.append("Not old enough (kept): " + ", ".join(report.skipped))
    if report.files_kept:
        verb = "would stay" if report.dry_run else "stayed"
        lines.append("Handle removed but the file " + verb + " in place: "
                     + ", ".join(report.files_kept))
    return "\n".join(lines)


async def run_delete(ctx: Any, *, image_ids: list[str], older_than_days: int | None,
                     dry_run: bool) -> ToolResult:
    services = services_from(ctx)
    try:
        if not image_ids and older_than_days is None:
            raise ToolCallError("invalid_argument",
                                "Give image_ids, older_than_days, or both.")
        store = services.store
        warnings: list[str] = []
        if store is None:
            report = DeleteReport(dry_run=dry_run, not_found=list(dict.fromkeys(image_ids)))
            warnings.append("The image store is unavailable; nothing was deleted.")
        else:
            report = await asyncio.to_thread(
                store.delete_images, image_ids, older_than_days=older_than_days,
                dry_run=dry_run, owner=LOCAL_OWNER,
            )
        structured = {
            "deleted": report.deleted, "freed_bytes": report.freed_bytes,
            "dry_run": report.dry_run, "not_found": report.not_found,
            "skipped": report.skipped, "files_kept": report.files_kept, "warnings": warnings,
        }
        text = "\n".join([_summary(report), *(f"Warning: {w}" for w in warnings)])
        return ToolResult(content=[TextContent(type="text", text=text)],
                          structured_content=structured)
    except Exception as e:
        err = error_for(e)
        if err is None:
            raise
        logger.info("delete_images failed: %s", getattr(e, "code", type(e).__name__))
        return err


def register_delete_images_tool(server: FastMCP, *, profile: str = LOCAL) -> None:
    decorator = server.tool(name="delete_images", description=describe(profile == LOCAL),
                            annotations=ANNOTATIONS, output_schema=OUTPUT_SCHEMA)

    @decorator
    async def delete_images(
        image_ids: Annotated[
            list[Annotated[str, Field(pattern=IMAGE_ID_PATTERN)]],
            Field(description="image_id handles (img_…) to delete, 0-100.",
                  max_length=MAX_IDS),
        ] = [],  # noqa: B006
        older_than_days: Annotated[
            int | None,
            Field(description="Delete images created more than this many days ago.",
                  ge=1, le=36500),
        ] = None,
        dry_run: Annotated[
            bool, Field(description="Only report what would be deleted (default true).")
        ] = True,
        _ctx: Context | None = None,
    ) -> ToolResult:
        return await run_delete(_ctx, image_ids=list(image_ids),
                                older_than_days=older_than_days, dry_run=dry_run)
