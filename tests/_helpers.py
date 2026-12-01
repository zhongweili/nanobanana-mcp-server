"""Shared helpers for tests that inspect registered tools through FastMCP's public API."""

import asyncio

from fastmcp import FastMCP
from fastmcp.tools.base import Tool


def registered_tools(server: FastMCP) -> list[Tool]:
    """Return the server's tools in tools/list order via the public ``list_tools``."""
    return list(asyncio.run(server.list_tools()))
