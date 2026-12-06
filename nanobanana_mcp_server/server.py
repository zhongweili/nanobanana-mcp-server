#!/usr/bin/env python3
"""
Nano Banana MCP Server - Main Entry Point

A production-ready FastMCP server for AI image generation and editing with
Gemini 3.1 Flash Image (Nano Banana 2), Gemini 3 Pro Image, and Gemini 2.5 Flash Image.
"""

import argparse
import logging
import os
import re
import sys
from typing import TYPE_CHECKING

from . import __version__
from .config.settings import (
    GeminiConfig,
    ModelSelectionConfig,
    ServerConfig,
    describe_default_model,
)
from .core.exceptions import ConfigurationError
from .core.server import NanoBananaMCP
from .services import build_services
from .utils.logging_utils import setup_logging

if TYPE_CHECKING:
    from fastmcp import FastMCP


def create_app() -> "FastMCP":
    """
    Application factory function for FastMCP CLI.

    This function is used by FastMCP CLI as the server entrypoint.
    It can be called via: fastmcp dev server.py:create_app
    """
    # Set up logging if not already configured
    if not logging.getLogger().hasHandlers():
        log_level = os.getenv("LOG_LEVEL", "INFO")
        log_format = os.getenv("LOG_FORMAT", "standard")
        setup_logging(level=log_level, format_type=log_format)

    logger = logging.getLogger(__name__)
    logger.info("Initializing Nano Banana MCP Server...")

    try:
        # Load configuration
        server_config = ServerConfig.from_env()
        gemini_config = GeminiConfig.from_env()

        logger.info(f"Server transport: {server_config.transport}")
        logger.info(
            f"Default model: {describe_default_model(ModelSelectionConfig.from_env().default_tier)}"
        )

        # Build the services once; the server lifespan opens the store and
        # injects them into every request.
        app = NanoBananaMCP(server_config, build_services(server_config, gemini_config))

        logger.info("Server initialized successfully")

        # Return the inner FastMCP server instance for FastMCP CLI
        return app.server

    except Exception as e:
        logger.error(f"Failed to initialize server: {e}")
        raise


def create_wrapper_app() -> NanoBananaMCP:
    """Create the complete application wrapper (for direct execution)."""
    # Set up logging if not already configured
    if not logging.getLogger().hasHandlers():
        log_level = os.getenv("LOG_LEVEL", "INFO")
        log_format = os.getenv("LOG_FORMAT", "standard")
        setup_logging(level=log_level, format_type=log_format)

    logger = logging.getLogger(__name__)
    logger.info("Initializing Nano Banana MCP Server...")

    try:
        # Load configuration
        server_config = ServerConfig.from_env()
        gemini_config = GeminiConfig.from_env()

        logger.info(f"Server transport: {server_config.transport}")
        logger.info(
            f"Default model: {describe_default_model(ModelSelectionConfig.from_env().default_tier)}"
        )

        # Build the services once; the server lifespan opens the store and
        # injects them into every request.
        app = NanoBananaMCP(server_config, build_services(server_config, gemini_config))

        logger.info("Server initialized successfully")
        return app

    except Exception as e:
        logger.error(f"Failed to initialize server: {e}")
        raise


_CLI_EPILOG = """\
MCP clients start this command with no arguments and talk JSON-RPC over
stdin/stdout. Configuration comes from environment variables (set them in the
client's "env" block):

  GEMINI_API_KEY             Gemini API key (or Vertex AI: NANOBANANA_AUTH_METHOD,
                             GCP_PROJECT_ID, GCP_REGION)
  IMAGE_OUTPUT_DIR           image store (default ~/nanobanana-images)
  NANOBANANA_MODEL           default tier for model_tier=auto (nb2)
  NANOBANANA_RETENTION_DAYS  delete stored images after N days (default: never)
  NANOBANANA_CONFIRM_ABOVE_USD, NANOBANANA_DAILY_BUDGET_USD,
  NANOBANANA_MONTHLY_BUDGET_USD
                             spend guard; local defaults $0.50 / $10 a day / off
                             (0 turns a limit off)
  NANOBANANA_TASKS           auto | off (MCP Tasks; needs the [tasks] extra)
  NANOBANANA_COMPAT          0.4 serves the 0.4 tool surface (removed in 1.0)

Full list: README.md. Upgrading from 0.4/0.5: docs/MIGRATION-0.6.md.
"""


def _parse_cli(argv: "list[str] | None") -> "tuple[argparse.Namespace, list[str]]":
    """``--help``, ``--version`` and ``--skill-path`` print and exit before any setup.

    They write to stdout and exit, so they never mix with a JSON-RPC session.
    Unknown arguments are left for the caller to warn about (stderr), not to fail on,
    so existing client configurations keep starting.
    """
    parser = argparse.ArgumentParser(
        prog="nanobanana-mcp-server",
        description=(
            "MCP server for Gemini image generation and editing (STDIO by default; "
            "FASTMCP_TRANSPORT=http for Streamable HTTP)."
        ),
        epilog=_CLI_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--skill-path",
        action="store_true",
        help="print the directory of the bundled nanobanana-images Skill and exit",
    )
    return parser.parse_known_args(argv)


_SECRET_FLAG = re.compile(r"key|token|secret|passw|credential|auth", re.IGNORECASE)


def _redact_unknown(unknown: "list[str]") -> str:
    """The unknown arguments for the warning, with values hidden.

    A client configured with ``GEMINI_API_KEY=...`` or ``--api-key ...`` on the
    command line (instead of the environment) must not get the key written into its
    log: ``name=value`` becomes ``name=***``, and so does the word after a bare flag
    whose name looks like a credential.
    """
    shown: list[str] = []
    hide_next = False
    for arg in unknown:
        if hide_next and not arg.startswith("-"):
            shown.append("***")
            hide_next = False
            continue
        name, equals, _value = arg.partition("=")
        hide_next = not equals and bool(_SECRET_FLAG.search(arg))
        shown.append(f"{name}=***" if equals else arg)
    return " ".join(shown)


def _print_skill_path() -> int:
    from .skill import skill_dir

    found = skill_dir()
    if found is None:
        sys.stderr.write("The nanobanana-images Skill is not bundled with this installation.\n")
        return 1
    sys.stdout.write(f"{found}\n")
    return 0


def main(argv: "list[str] | None" = None) -> None:
    """Main entry point for the server."""
    args, unknown = _parse_cli(argv)
    if args.skill_path:
        sys.exit(_print_skill_path())

    # Set up logging first
    log_level = os.getenv("LOG_LEVEL", "INFO")
    log_format = os.getenv("LOG_FORMAT", "standard")  # standard, json, detailed
    setup_logging(level=log_level, format_type=log_format)

    logger = logging.getLogger(__name__)
    if unknown:
        logger.warning("Ignoring unknown command-line arguments: %s", _redact_unknown(unknown))

    try:
        logger.info("Starting Nano Banana MCP Server...")
        logger.info(f"Python version: {sys.version}")
        logger.info(f"Working directory: {os.getcwd()}")

        # Create and run application wrapper
        app = create_wrapper_app()
        logger.info("Application initialized successfully")

        # Start the server
        logger.info("Starting FastMCP server...")
        app.run()

    except ConfigurationError as e:
        logger.error(f"Configuration error: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        logger.info("Server shutdown requested by user")
        sys.exit(0)
    except Exception as e:
        logger.error(f"Unexpected error: {e}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
