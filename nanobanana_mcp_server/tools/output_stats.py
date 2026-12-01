"""
Tool for getting output directory statistics.
"""

import logging
from pathlib import Path
from typing import Any

from fastmcp import Context, FastMCP
from fastmcp.tools.base import ToolResult
from mcp.types import TextContent

from ..services import services_from


def register_output_stats_tool(server: FastMCP):
    """Register output statistics tool with the FastMCP server."""

    @server.tool(
        annotations={
            "title": "Show output directory stats",
            "description": "Show statistics about the IMAGE_OUTPUT_DIR and recently generated images",
            "readOnlyHint": True,
        }
    )
    def show_output_stats(
        ctx: Context = None,
    ) -> ToolResult:
        """
        Show statistics about the output directory and recently generated images.
        """
        logger = logging.getLogger(__name__)

        try:
            logger.info("Getting output directory stats")

            output_dir = services_from(ctx).server_config.image_output_dir
            stats = get_output_stats(Path(output_dir))

            if "error" in stats:
                return ToolResult(
                    content=[
                        TextContent(
                            type="text", text=f"❌ Error getting output stats: {stats['error']}"
                        )
                    ],
                    structured_content=stats,
                )

            if stats["total_images"] == 0:
                summary = (
                    f"📁 **Output Directory:** `{stats['output_directory']}`\n\n"
                    f"📊 **Stats:** No images found in output directory."
                )
            else:
                summary = (
                    f"📁 **Output Directory:** `{stats['output_directory']}`\n\n"
                    f"📊 **Stats:**\n"
                    f"- Total images: {stats['total_images']}\n"
                    f"- Total size: {stats['total_size_mb']} MB\n\n"
                    f"🕒 **Recent Images:**\n"
                )

                for filename in stats.get("recent_images", []):
                    summary += f"- `{filename}`\n"

            return ToolResult(
                content=[TextContent(type="text", text=summary)], structured_content=stats
            )

        except Exception as e:
            logger.error(f"Failed to get output stats: {e}")
            raise


def get_output_stats(output_dir: Path) -> dict[str, Any]:
    """Count the images directly in the output directory (unchanged from 0.5)."""
    logger = logging.getLogger(__name__)
    try:
        image_files = (
            list(output_dir.glob("*.png"))
            + list(output_dir.glob("*.jpg"))
            + list(output_dir.glob("*.jpeg"))
        )
        total_size = sum(f.stat().st_size for f in image_files)
        return {
            "output_directory": str(output_dir),
            "total_images": len(image_files),
            "total_size_bytes": total_size,
            "total_size_mb": round(total_size / (1024 * 1024), 2),
            "recent_images": [
                str(f.name)
                for f in sorted(image_files, key=lambda x: x.stat().st_mtime, reverse=True)[:5]
            ],
        }
    except Exception as e:
        logger.error(f"Failed to get output stats: {e}")
        return {"output_directory": str(output_dir), "error": str(e)}
