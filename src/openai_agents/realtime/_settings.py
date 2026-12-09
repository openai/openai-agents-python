from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from ..classic.handoffs import Handoff
from ..classic.run_context import RunContextWrapper
from ..classic.util._asyncio_tasks import gather_with_cancel
from ._tool_filtering import filter_enabled_tools
from .agent import RealtimeAgent
from .config import RealtimeRunConfig, RealtimeSessionModelSettings
from .handoffs import collect_enabled_handoffs, filter_enabled_handoffs


async def _build_model_settings_from_agent(
    *,
    agent: RealtimeAgent[Any],
    context_wrapper: RunContextWrapper[Any],
    base_settings: RealtimeSessionModelSettings,
    starting_settings: RealtimeSessionModelSettings | None,
    run_config: RealtimeRunConfig | None,
    get_handoffs: Callable[
        [RealtimeAgent[Any], RunContextWrapper[Any]],
        Awaitable[list[Handoff[Any, RealtimeAgent[Any]]]],
    ] = collect_enabled_handoffs,
) -> RealtimeSessionModelSettings:
    updated_settings = base_settings.copy()

    if agent.prompt is not None:
        updated_settings["prompt"] = agent.prompt

    instructions, tools, handoffs = await gather_with_cancel(
        agent.get_system_prompt(context_wrapper),
        agent.get_all_tools(context_wrapper),
        get_handoffs(agent, context_wrapper),
    )
    updated_settings["instructions"] = instructions or ""
    updated_settings["tools"] = tools or []
    updated_settings["handoffs"] = handoffs or []

    if starting_settings:
        updated_settings.update(starting_settings)
        if "tools" in starting_settings:
            updated_settings["tools"] = await filter_enabled_tools(
                updated_settings.get("tools") or [],
                context_wrapper,
                agent,
            )
        if "handoffs" in starting_settings:
            updated_settings["handoffs"] = await filter_enabled_handoffs(
                updated_settings.get("handoffs") or [],
                context_wrapper,
                agent,
            )

    if run_config and run_config.get("tracing_disabled", False):
        updated_settings["tracing"] = None

    return updated_settings
