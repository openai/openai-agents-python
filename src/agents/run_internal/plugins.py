"""Plugin composition scoped to one runner invocation."""

from __future__ import annotations

import asyncio
import weakref
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Literal, ParamSpec, TypeVar

from ..plugins import (
    PLUGIN_API_VERSION,
    ModelPatch,
    ModelRequest,
    Plugin,
    PluginChange,
    PluginContext,
    PluginError,
    PluginEvent,
)
from .run_cancellation import (
    _await_task_result,
    _cancel_and_drain_turn_tasks,
    _create_callback_task,
    _raise_if_stopped,
    _stop_task,
)

if TYPE_CHECKING:
    from ..agent import Agent
    from ..model_settings import ModelSettings
    from ..result import RunResultStreaming
    from ..run_config import ModelInputData, RunConfig
    from ..run_context import RunContextWrapper


_T = TypeVar("_T")
_P = ParamSpec("_P")


class PluginRun:
    def __init__(self, plugins: tuple[Plugin, ...]) -> None:
        self.plugins = plugins
        self.stream: weakref.ReferenceType[RunResultStreaming] | None = None
        self.turn = 0
        self._state: dict[str, dict[str, Any]] = {}
        for plugin in self.plugins:
            if not isinstance(plugin, Plugin):
                raise PluginError("RunConfig.plugins expects agents.plugins.Plugin instances")
            if not plugin.name.strip() or not plugin.version.strip():
                raise PluginError("Provide a non-empty plugin name and version")
            if plugin.api_version != PLUGIN_API_VERSION:
                raise PluginError(
                    f"{plugin.name}@{plugin.version} requires plugin API {plugin.api_version}. "
                    f"Install a version for API {PLUGIN_API_VERSION}."
                )
            if plugin.name in self._state:
                raise PluginError(f"Duplicate plugin '{plugin.name}'. Install only one version.")
            self._state[plugin.name] = {}

        self.assistant_filters = tuple(
            plugin for plugin in plugins if plugin.filter_assistant_text is not None
        )

    def check_active(self) -> None:
        from .guardrails import raise_if_input_guardrail_rejected

        _raise_if_stopped()
        stream = self.stream() if self.stream is not None else None
        if stream is not None:
            if stream._cancel_mode == "immediate":
                raise asyncio.CancelledError
            stream._raise_if_input_guardrail_tripwire_known()
        raise_if_input_guardrail_rejected()

    async def _call(
        self, callback: Callable[_P, Awaitable[_T]], /, *args: _P.args, **kwargs: _P.kwargs
    ) -> _T:
        from .guardrails import cancel_tools_on_input_guardrail_rejection

        # Keep the runner's cancellation independent of a hook that catches it and
        # returns a fallback. A parallel guardrail can also reject while we wait.
        async def invoke() -> _T:
            self.check_active()
            return await callback(*args, **kwargs)

        with cancel_tools_on_input_guardrail_rejection(lambda: _stop_task(task)):
            task = _create_callback_task(invoke())
            try:
                return await _await_task_result(task)
            except asyncio.CancelledError:
                await _cancel_and_drain_turn_tasks(task)
                raise
            finally:
                self.check_active()

    def context(
        self, plugin: Plugin, agent: Agent[Any], wrapper: RunContextWrapper[Any]
    ) -> PluginContext:
        return PluginContext(
            self.turn,
            agent.name,
            wrapper.context,
            self._state[plugin.name],
            wrapper.usage.total_tokens,
        )

    async def emit(
        self,
        agent: Agent[Any],
        wrapper: RunContextWrapper[Any],
        kind: Literal["agent_start", "model_end", "before_handoff", "approval_requested"],
        name: str | None = None,
    ) -> None:
        event = PluginEvent(kind, name)
        for plugin in self.plugins:
            if plugin.on_event is not None:
                await self._call(plugin.on_event, self.context(plugin, agent, wrapper), event)

    async def prepare_model(
        self,
        agent: Agent[Any],
        wrapper: RunContextWrapper[Any],
        config: RunConfig,
        filtered: ModelInputData,
        settings: ModelSettings,
    ) -> tuple[ModelInputData, ModelSettings]:
        request = ModelRequest(filtered.instructions, settings.temperature, settings.max_tokens)
        changes: dict[str, PluginChange] = {}
        for plugin in self.plugins:
            if plugin.before_model is None:
                continue
            patch = await self._call(
                plugin.before_model, self.context(plugin, agent, wrapper), request
            )
            if patch is None:
                continue
            if not isinstance(patch, ModelPatch):
                raise PluginError(f"{plugin.name}.before_model must return a ModelPatch or None")
            field: Literal["instructions", "temperature", "max_tokens"]
            for field in ("instructions", "temperature", "max_tokens"):
                value = getattr(patch, field)
                if value is None:
                    continue
                previous = changes.get(field)
                if previous:
                    raise PluginError(
                        f"Conflicting writes to {field} on turn {self.turn} by "
                        f"{previous.plugin}@{previous.version} and {plugin.name}@{plugin.version}. "
                        "Configure one plugin to leave this field unset."
                    )
                changes[field] = PluginChange(plugin.name, plugin.version, self.turn, field)
                request = replace(request, **{field: value})

        if config.on_plugin_change is not None:
            for change in changes.values():
                self.check_active()
                config.on_plugin_change(change)
        self.check_active()
        if "instructions" in changes:
            filtered = replace(filtered, instructions=request.instructions)
        if "temperature" in changes or "max_tokens" in changes:
            settings = replace(
                settings, temperature=request.temperature, max_tokens=request.max_tokens
            )
        return filtered, settings
