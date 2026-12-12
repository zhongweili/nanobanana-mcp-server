import contextlib
import logging
from typing import TYPE_CHECKING, Any, Final, cast

from fastmcp import FastMCP
from mcp.server.caching import CacheHint, validate_cache_hints

from .. import __version__
from ..config.settings import ServerConfig

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from ..models import ModelRegistry
    from ..services import AppServices
    from ..tools.image_common import Preview

# SEP-2549 cache hints, for list/discovery results only. Those depend only on
# deployment config, so every caller may share them for five minutes.
# `resources/read` is deliberately absent: per-user resources must never be
# marked shareable (the model list sets its own hint per read). Handshake-era (legacy)
# responses carry no cache fields at all.
LIST_CACHE_TTL_SECONDS: Final = 300
LIST_CACHE_SCOPE: Final = "public"
LIST_CACHE_METHODS: Final = (
    "tools/list",
    "prompts/list",
    "resources/list",
    "resources/templates/list",
    "server/discover",
)


class NanoBananaMCP:
    """Main FastMCP server class."""

    def __init__(self, config: ServerConfig, services: "AppServices | None" = None):
        self.config = config
        self.logger = logging.getLogger(__name__)
        # Built once by the app factory; the lifespan opens and closes what needs it.
        # May be assigned later (tests), as long as it is before a session starts.
        self.services = services
        # The model registry fixes generate_image's model_tier enum for this
        # deployment (design 7.2); loading it reads files and env, no network.
        self.registry = self._load_registry(services)

        # Initialize FastMCP server
        self.server = FastMCP(
            name=config.server_name,
            version=__version__,
            instructions=self._get_server_instructions(),
            mask_error_details=config.mask_error_details,
            lifespan=self._lifespan,
        )
        # FastMCP 4.2's public `cache_ttl`/`cache_scope` applies one hint to every
        # cacheable method, `resources/read` included, and offers only per-read
        # overrides (ResourceResult) to opt out. To keep reads unhinted by default,
        # set the low-level server's per-method map directly (no public setter).
        self.server._mcp_server.cache_hints = validate_cache_hints(
            dict.fromkeys(
                LIST_CACHE_METHODS,
                CacheHint(ttl_ms=LIST_CACHE_TTL_SECONDS * 1000, scope=LIST_CACHE_SCOPE),
            )
        )

        # Rate limit on generation calls per caller (design 6.4). The limit is read
        # from the running services, so a server without a spend guard has none.
        from ..budget import GenerationRateLimit

        self.server.add_middleware(GenerationRateLimit(self._rate_per_minute))

        # MCP Tasks for long image calls (design 5.1): NANOBANANA_TASKS=auto
        # and the [tasks] extra installed. The 0.4 surface never runs as tasks.
        self.tasks_enabled = self._tasks_wanted()

        # Register components. No MCP prompts: their content moves to the companion
        # Skill (design 3.10).
        self._register_tools()
        self._register_resources()
        if self.tasks_enabled:
            self._install_tasks()

    @staticmethod
    def _rate_per_minute(ctx: Any) -> int:
        from ..services import services_from

        try:
            budget = services_from(ctx).budget
        except RuntimeError:
            return 0
        return budget.rate_per_minute if budget is not None else 0

    def _tasks_wanted(self) -> bool:
        from ..tasks import tasks_installed

        if self.config.tasks != "auto":
            return False
        if not tasks_installed():
            self.logger.info(
                "MCP Tasks are off: install nanobanana-mcp-server[tasks] to run long "
                "image calls as tasks"
            )
            return False
        if self.compat_active:
            self.logger.info("MCP Tasks are off for the 0.4 tool surface (NANOBANANA_COMPAT=0.4)")
            return False
        return True

    def _install_tasks(self) -> None:
        from ..tasks import HideLegacyTaskSupport, is_slow_call, selective_tasks

        registry = self.registry
        self.server.add_extension(selective_tasks(lambda args: is_slow_call(args, registry)))
        self.server.add_middleware(HideLegacyTaskSupport())
        self.logger.info("MCP Tasks on: slow image calls can run as tasks")

    @staticmethod
    def _load_registry(services: "AppServices | None") -> "ModelRegistry":
        from ..models import load_registry

        if services is not None:
            return services.model_registry()
        return load_registry()

    @contextlib.asynccontextmanager
    async def _lifespan(self, _server: FastMCP) -> "AsyncIterator[dict[str, Any]]":
        """Inject the services into every request (``ctx.lifespan_context``).

        FastMCP runs this once while any session is open (it is ref-counted) and
        again for the next session after all have closed.
        """
        from ..services import LIFESPAN_KEY

        services = self.services
        if services is None:
            yield {}
            return
        async with services.running():
            yield {LIFESPAN_KEY: services}

    def _get_server_instructions(self) -> str:
        """Get server description and instructions."""
        if self.compat_active:
            return (
                "Image generation and editing with Google's Gemini image models, serving the "
                "0.4-compatible tools (NANOBANANA_COMPAT=0.4): generate_image, upload_file "
                "and show_output_stats. Results carry image_id handles."
            )
        return (
            "Image generation and editing with Google's Gemini image models (nano banana "
            "2 by default, Pro, and Flash). generate_image creates images, edit_image changes "
            "one, upscale_image enlarges one to 2K, 4K or 8K, layer_image makes a layered SVG or "
            "splits a picture into PNG layers; all return image_id handles that "
            "later calls accept (except an SVG's). list_images lists the "
            "stored handles, delete_images removes them (dry run by default), list_models "
            "shows the tiers, their capabilities and prices."
        )

    @property
    def compat_active(self) -> bool:
        """``NANOBANANA_COMPAT=0.4`` takes effect in the local profile only (design 10.5)."""
        return self.config.compat == "0.4" and self.config.profile == "local"

    def _register_tools(self) -> None:
        """Register all tools, in tool-name order.

        FastMCP lists tools in registration order, and MCP 2026-07-28 asks for a
        deterministic tools/list, so the order is fixed here by name. With
        ``NANOBANANA_COMPAT=0.4`` (local profile) the whole surface is the 0.4 one
        instead (design 10.5): no new tool is mixed in.
        """
        from ..tools.compat import compat_registrations
        from ..tools.delete_images import register_delete_images_tool
        from ..tools.edit_image import register_edit_image_tool
        from ..tools.generate_image import register_generate_image_tool
        from ..tools.layer_image import register_layer_image_tool
        from ..tools.list_images import register_list_images_tool
        from ..tools.list_models import register_list_models_tool
        from ..tools.upscale_image import register_upscale_image_tool

        tiers = self.registry.tier_names()
        limits = self.registry.reference_limits()
        task = None
        if self.tasks_enabled:
            from ..tasks import task_config

            task = task_config()
        # The profile fixes the schema (design 3.5/6.6): output_path and file paths
        # exist only in the local profile; the preview default follows NANOBANANA_PREVIEW.
        profile = self.config.profile
        preview_default = cast("Preview", self.config.preview_default)
        if self.config.compat and not self.compat_active:
            self.logger.warning(
                "NANOBANANA_COMPAT=%s is ignored in the %s profile; serving the 0.6 tools",
                self.config.compat, profile,
            )
        registrations: dict[str, Callable[[FastMCP], None]]
        if self.compat_active:
            self.logger.warning(
                "NANOBANANA_COMPAT=0.4: serving the 0.4 tool surface (removed in 1.0.0)"
            )
            registrations = compat_registrations(tiers)
        else:
            registrations = {
                "delete_images": lambda server: register_delete_images_tool(
                    server, profile=profile
                ),
                "edit_image": lambda server: register_edit_image_tool(
                    server, tiers, profile=profile, preview_default=preview_default,
                    task=task, reference_limits=limits,
                ),
                "generate_image": lambda server: register_generate_image_tool(
                    server, tiers, profile=profile, preview_default=preview_default,
                    task=task, reference_limits=limits,
                ),
                "layer_image": lambda server: register_layer_image_tool(
                    server, profile=profile, preview_default=preview_default, task=task,
                ),
                "list_images": lambda server: register_list_images_tool(
                    server, profile=profile
                ),
                "list_models": register_list_models_tool,
                "upscale_image": lambda server: register_upscale_image_tool(
                    server, profile=profile, preview_default=preview_default, task=task,
                ),
            }
        for name in sorted(registrations):
            registrations[name](self.server)

    def _register_resources(self) -> None:
        """Image handles and the model list (design 3.9); the 0.4 resources are gone."""
        from ..resources.image_handles import register_image_resources
        from ..resources.models import register_models_resource

        register_image_resources(self.server)
        register_models_resource(self.server)

    def run(self) -> None:
        """Start the server."""
        if self.config.transport == "http":
            self.server.run(transport="http", host=self.config.host, port=self.config.port)
        else:
            self.server.run()
