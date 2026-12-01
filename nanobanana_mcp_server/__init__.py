"""
Nano Banana MCP Server - image generation and editing with Google's Gemini image models.

A Model Context Protocol server built with FastMCP.
"""

__version__ = "0.6.0"
__author__ = "Nano Banana Team"
__email__ = "team@nanobanana.dev"
__description__ = (
    "MCP server for image generation and editing with Gemini 3.1 Flash Image (Nano Banana 2), "
    "Gemini 3 Pro Image and Gemini 2.5 Flash Image"
)

from .server import create_app, create_wrapper_app, main

__all__ = ["create_app", "create_wrapper_app", "main"]
