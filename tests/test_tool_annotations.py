"""Tool annotations must describe what each tool actually does."""

from fastmcp import FastMCP
import pytest

from nanobanana_mcp_server.tools.generate_image import register_generate_image_tool
from nanobanana_mcp_server.tools.maintenance import register_maintenance_tool
from nanobanana_mcp_server.tools.output_stats import register_output_stats_tool
from nanobanana_mcp_server.tools.upload_file import register_upload_file_tool
from tests._helpers import registered_tools

pytestmark = pytest.mark.unit


def _annotations(register) -> dict:
    server = FastMCP("test")
    register(server)
    tools = registered_tools(server)
    assert len(tools) == 1
    return tools[0].annotations.model_dump(by_alias=True, exclude_none=True)


def test_generate_image_is_not_read_only() -> None:
    # Writes image files, uploads to Gemini, writes the database.
    annotations = _annotations(register_generate_image_tool)
    assert annotations["readOnlyHint"] is False


def test_maintenance_is_destructive() -> None:
    # Deletes files and database rows.
    annotations = _annotations(register_maintenance_tool)
    assert annotations["readOnlyHint"] is False
    assert annotations["destructiveHint"] is True


def test_upload_file_is_not_destructive() -> None:
    annotations = _annotations(register_upload_file_tool)
    assert annotations["readOnlyHint"] is False
    assert annotations["destructiveHint"] is False


def test_output_stats_stays_read_only() -> None:
    annotations = _annotations(register_output_stats_tool)
    assert annotations["readOnlyHint"] is True
