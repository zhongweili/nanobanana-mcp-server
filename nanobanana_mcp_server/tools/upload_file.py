import logging
from typing import TYPE_CHECKING, Annotated

from fastmcp import Context, FastMCP
from fastmcp.tools.base import ToolResult
from pydantic import Field

from ..core.deprecations import deprecation_notice
from ..core.exceptions import FileOperationError, ValidationError

if TYPE_CHECKING:
    from ..services.file_service import FileService


def register_upload_file_tool(server: FastMCP):
    """Register the upload_file tool with the FastMCP server."""

    @server.tool(
        annotations={
            "title": "Upload file to Gemini Files API",
            "readOnlyHint": False,
            "destructiveHint": False,
            "openWorldHint": True,
        }
    )
    def upload_file(
        path: Annotated[
            str,
            Field(
                description="Server-accessible file path to upload to Gemini Files API.",
                min_length=1,
                max_length=512,
            ),
        ],
        display_name: Annotated[
            str | None,
            Field(description="Optional display name for the uploaded file.", max_length=256),
        ] = None,
        ctx: Context = None,
    ) -> ToolResult:
        """
        Upload a local file through the Gemini Files API and return its URI & metadata.
        Useful when the image is larger than 20MB or reused across prompts.
        """
        logger = logging.getLogger(__name__)

        try:
            logger.info(f"Upload file request: path='{path}', display_name='{display_name}'")
            deprecations = [deprecation_notice("upload_file")]

            # Get service (would be injected in real implementation)
            file_service = _get_file_service(ctx)

            # Upload file
            metadata = file_service.upload_file(path, display_name)

            # Create response
            summary = f"Successfully uploaded file: {metadata['name']}"

            # Return as structured content (not image blocks)
            logger.info(f"Successfully uploaded file: {metadata['name']}")

            return ToolResult(
                content=[summary], structured_content={
                    "success": True,
                    "file": metadata,
                    "deprecations": deprecations,
                },
            )

        except ValidationError as e:
            logger.error(f"Validation error in upload_file: {e}")
            return ToolResult(
                content=[f"Validation error: {e}"],
                structured_content={
                    "error": "validation_error",
                    "message": str(e),
                    "deprecations": deprecations,
                },
            )
        except FileOperationError as e:
            logger.error(f"File operation error in upload_file: {e}")
            return ToolResult(
                content=[f"File upload failed: {e}"],
                structured_content={
                    "error": "file_operation_error",
                    "message": str(e),
                    "deprecations": deprecations,
                },
            )
        except Exception as e:
            logger.error(f"Unexpected error in upload_file: {e}")
            raise


def _get_file_service(ctx: Context | None = None) -> "FileService":
    """The Files API service of the running server (lifespan-injected)."""
    from ..services import services_from

    service = services_from(ctx).file_service
    if service is None:
        raise RuntimeError("File service is not configured")
    return service
