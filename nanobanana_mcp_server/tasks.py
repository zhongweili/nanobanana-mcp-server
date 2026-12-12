"""MCP Tasks for long calls of the tools that make images (``TASK_TOOLS``; design 5.1, 5.4).

A call runs as a task (``io.modelcontextprotocol/tasks``, served by the optional
``fastmcp-tasks`` package: ``pip install 'nanobanana-mcp-server[tasks]'``) only
when all three hold:

1. the request is on the 2026-07-28 protocol and the client declared the tasks
   extension for it (FastMCP's ``TasksExtension`` enforces this: a task is never
   returned to a client that did not ask, nor on a handshake-era connection);
2. ``NANOBANANA_TASKS`` is ``auto`` (the default) and the extra is installed;
3. the call is predicted to be slow (``is_slow_call``): ``n > 1``, a 2K, 4K or 8K
   resolution (or a ``custom_size`` billed as 2K), the Pro tier (also when ``auto`` resolves to it), or
   ``thinking_level`` ``high``. ``upscale_image`` (2K or more) and ``layer_image`` (half a
   minute or more) always count as slow.

A task can only ask for the spend confirmation through ``input_required``,
which the client answers with an elicitation. A client that declared Tasks but
not elicitation therefore gets its slow calls inline, where a needed
confirmation is the immediate ``confirmation_required`` error (design 5.4)
instead of a task parked on a question nobody can answer.

Everything else runs inline exactly as without the extra; a client without Tasks
gets the call synchronously, kept alive by progress notifications. Inside a
task the spend gate is the same code as inline (``confirm.open_spend_gate``):
a confirmation is an ``InputRequiredResult`` that parks the task in
``input_required`` until ``tasks/update`` brings the answer, and ``tasks/cancel``
cancels the running call, so images still waiting for a slot never reach Gemini
and are refunded; those already sent stay booked at their estimate.

Handshake-era (``<=2025-11-25``) clients never get a task. FastMCP would still
list ``execution.taskSupport`` for them (the 2025-11-25 core-tasks hint, which
this server does not serve), so ``HideLegacyTaskSupport`` keeps their
``tools/list`` identical to a server without Tasks.

Importing ``fastmcp_tasks`` also turns on task support in every FastMCP
``Client`` of the process, so it is imported only when Tasks are switched on.
"""

from __future__ import annotations

from datetime import timedelta
import importlib.util
import logging
from typing import TYPE_CHECKING, Any, Final

from fastmcp.server.middleware import Middleware
from fastmcp.utilities.tasks import TaskConfig

from .confirm import client_can_elicit, is_modern
from .core.exceptions import ToolCallError
from .sizes import parse_custom_size

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from fastmcp.server.extensions import ServerExtension
    from fastmcp.server.middleware import CallNext, MiddlewareContext
    from fastmcp.tools.base import Tool

    from .models import ModelRegistry

logger = logging.getLogger(__name__)

TASK_TOOLS: Final = ("generate_image", "edit_image", "layer_image", "upscale_image")
ALWAYS_SLOW_TOOLS: Final = frozenset({"layer_image", "upscale_image"})
# Design 5.1: the framework's 5 s default is slow for generations of tens of seconds.
POLL_INTERVAL: Final = timedelta(seconds=2)
SLOW_RESOLUTIONS: Final = frozenset({"2k", "4k", "8k"})


def tasks_installed() -> bool:
    """The ``[tasks]`` extra (``fastmcp-tasks``) is importable."""
    return importlib.util.find_spec("fastmcp_tasks") is not None


def task_config() -> TaskConfig:
    """The ``task=`` of the tools in ``TASK_TOOLS``: tasks optional, 2 s polls."""
    return TaskConfig(mode="optional", poll_interval=POLL_INTERVAL)


def _int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def is_slow_call(arguments: Mapping[str, Any], registry: ModelRegistry | None = None) -> bool:
    """Design 5.1 rule 3: worth a task (long enough that polling beats holding a request)."""
    if _int(arguments.get("n", 1), 1) > 1:
        return True
    resolution = arguments.get("resolution")
    if isinstance(resolution, str) and resolution.strip().lower() in SLOW_RESOLUTIONS:
        return True
    custom_size = arguments.get("custom_size")
    if isinstance(custom_size, str):
        try:
            if parse_custom_size(custom_size).billed_as in SLOW_RESOLUTIONS:
                return True
        except ToolCallError:  # rejected inline, quickly
            return False
    level = arguments.get("thinking_level")
    if isinstance(level, str) and level.strip().lower() == "high":
        return True
    tier = arguments.get("model_tier", "auto")
    if not isinstance(tier, str):
        return False
    if registry is not None:
        try:
            spec = registry.get(registry.resolve_tier(tier))
        except Exception:  # an unknown tier fails validation inline, quickly
            return False
        return spec.name == "pro" or spec.family == "pro"
    return tier.strip().lower() == "pro"


def selective_tasks(is_slow: Callable[[Mapping[str, Any]], bool]) -> ServerExtension:
    """A ``TasksExtension`` that tasks only the slow image calls (design 5.1, appendix A.3).

    A call stays inline when it is fast, or when the client cannot answer the
    spend confirmation a task might need (no elicitation declared).
    """
    from fastmcp_tasks import TasksExtension

    class SelectiveTasks(TasksExtension):
        """Task only the calls predicted to be slow; fast calls stay inline."""

        async def intercept_tool_call(self, params: Any, context: Any, call_next: Any) -> Any:
            if params.name in TASK_TOOLS and (
                    not (params.name in ALWAYS_SLOW_TOOLS or is_slow(params.arguments or {}))
                    or not client_can_elicit(context)):
                return await call_next()
            return await super().intercept_tool_call(params, context, call_next)

    return SelectiveTasks()


_NO_TASKS: Final = TaskConfig(mode="forbidden")


class HideLegacyTaskSupport(Middleware):
    """Keep ``execution.taskSupport`` out of handshake-era ``tools/list`` results."""

    async def on_list_tools(
        self,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, Sequence[Tool]],
    ) -> Sequence[Tool]:
        tools = await call_next(context)
        if is_modern(context.fastmcp_context):  # the 2026-07-28 listing has no such field
            return tools
        return [tool.model_copy(update={"task_config": _NO_TASKS})
                if tool.task_config.supports_tasks() else tool for tool in tools]


__all__ = [
    "ALWAYS_SLOW_TOOLS",
    "POLL_INTERVAL",
    "TASK_TOOLS",
    "HideLegacyTaskSupport",
    "is_slow_call",
    "selective_tasks",
    "task_config",
    "tasks_installed",
]
