"""Tool annotations must describe what each tool actually does (design 3.2, 10.5)."""

import asyncio

from fastmcp import FastMCP
import pytest

from nanobanana_mcp_server.config.settings import ServerConfig
from nanobanana_mcp_server.core.server import NanoBananaMCP
from nanobanana_mcp_server.tools.compat import (
    register_compat_generate_tool,
    register_compat_stats_tool,
    register_compat_upload_tool,
)
from nanobanana_mcp_server.tools.delete_images import register_delete_images_tool
from nanobanana_mcp_server.tools.generate_image import register_generate_image_tool
from nanobanana_mcp_server.tools.list_images import register_list_images_tool
from tests._helpers import registered_tools

pytestmark = pytest.mark.unit


def _annotations(register) -> dict:
    server = FastMCP("test")
    register(server)
    tools = registered_tools(server)
    assert len(tools) == 1
    return tools[0].annotations.model_dump(by_alias=True, exclude_none=True)


def test_generate_image_is_not_read_only() -> None:
    # Writes image files and the handle store.
    annotations = _annotations(register_generate_image_tool)
    assert annotations["readOnlyHint"] is False


# 0.5's maintenance (destructive) is replaced by delete_images, which says so.
@pytest.mark.parametrize("profile", ["local", "remote"])
def test_delete_images_is_destructive_and_idempotent(profile: str) -> None:
    annotations = _annotations(lambda s: register_delete_images_tool(s, profile=profile))
    assert annotations["readOnlyHint"] is False
    assert annotations["destructiveHint"] is True
    assert annotations["idempotentHint"] is True
    assert annotations["openWorldHint"] is False


# 0.5's show_output_stats (read-only) is replaced by list_images, still read-only.
@pytest.mark.parametrize("profile", ["local", "remote"])
def test_list_images_is_read_only(profile: str) -> None:
    annotations = _annotations(lambda s: register_list_images_tool(s, profile=profile))
    assert annotations["readOnlyHint"] is True
    assert annotations["idempotentHint"] is True
    assert annotations["openWorldHint"] is False


# --- the NANOBANANA_COMPAT=0.4 surface keeps the T1 annotations --------------------------------


def test_compat_generate_image_is_not_read_only() -> None:
    annotations = _annotations(register_compat_generate_tool)
    assert annotations["readOnlyHint"] is False
    assert annotations["destructiveHint"] is False


def test_compat_upload_file_is_not_destructive() -> None:
    annotations = _annotations(register_compat_upload_tool)
    assert annotations["readOnlyHint"] is False
    assert annotations["destructiveHint"] is False
    # 0.6 imports into the local store; nothing goes to the Gemini Files API any more.
    assert annotations["openWorldHint"] is False


def test_compat_output_stats_stays_read_only() -> None:
    annotations = _annotations(register_compat_stats_tool)
    assert annotations["readOnlyHint"] is True


def test_maintenance_is_gone_from_both_surfaces() -> None:
    # Design 10.5: maintenance is not part of the compat surface either.
    for compat in (None, "0.4"):
        app = NanoBananaMCP(ServerConfig(compat=compat))
        names = [t.name for t in asyncio.run(app.server.list_tools())]
        assert "maintenance" not in names, compat
