"""Plugin checks before a transfer callback or final-output hook is dispatched."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from copy import deepcopy
from typing import TYPE_CHECKING, Any, Literal, ParamSpec, TypeVar

from ..exceptions import PluginError
from ..plugins import PluginContext, PluginHandoff
from .plugin_scope import plugin_failure
from .plugins import (
    InstalledPlugin,
    active_plugins,
    check_plugin_dispatch,
    current_plugin_run,
    invoke_hook,
    report_event,
    run_plugin_operation,
)

if TYPE_CHECKING:
    from ..agent import Agent
    from ..run_context import RunContextWrapper

_P = ParamSpec("_P")
_T = TypeVar("_T")


class PluginAction:
    """Report whether a native callback started after all applicable checks passed."""

    def __init__(self, hook: Literal["before_handoff", "before_output"], candidate: Any) -> None:
        self.hook = hook
        self.candidate = candidate
        self._passed: list[tuple[InstalledPlugin, PluginContext[Any]]] = []
        self._started = False

    async def run(
        self,
        agent: Agent[Any],
        wrapper: RunContextWrapper[Any],
        perform: Callable[[], Awaitable[_T]],
    ) -> _T:
        try:
            await self._check(agent, wrapper)
            result = await perform()
        except BaseException as error:
            if not self._passed:
                raise
            failure = error
        else:
            if self._passed and self.hook == "before_output" and (run := current_plugin_run()):
                run.checked_output = self
            self._report()
            return result

        # An observer can inspect the active exception. Report after leaving the handler.
        self._report()
        raise failure

    def _inspect(
        self, ctx: PluginContext[Any], callback: Callable[[PluginContext[Any], Any], object]
    ) -> object:
        if self.hook == "before_handoff":
            if not self._passed:
                self.candidate = PluginHandoff(handoff=self.candidate)
            return callback(ctx, self.candidate)
        if not self._passed:
            # The supplier may still be editing the report it returned from a tool.
            self.candidate = deepcopy(self.candidate)
        return callback(ctx, deepcopy(self.candidate))

    async def output_for_callback(self) -> Any:
        """Keep a hook or guardrail's edits from reaching the result or another consumer."""
        if not self._passed:
            return self.candidate

        async def prepare() -> Any:
            return deepcopy(self.candidate)

        def failure() -> PluginError:
            entry, ctx = self._passed[0]
            return plugin_failure(
                f"Runner could not copy the output checked by {entry.label} "
                f"in before_output on turn {ctx.turn}. Use an output that supports deepcopy."
            )

        return await run_plugin_operation(prepare, failure)

    async def _check(self, agent: Agent[Any], wrapper: RunContextWrapper[Any]) -> None:
        for entry, ctx in active_plugins(agent, wrapper, hook=self.hook):
            callback = getattr(entry.plugin, self.hook)
            if callback is None:
                continue
            await invoke_hook(entry, ctx, self.hook, self._inspect, callback)
            self._passed.append((entry, ctx))

    def invoke(
        self, callback: Callable[_P, Awaitable[_T]], /, *args: _P.args, **kwargs: _P.kwargs
    ) -> Awaitable[_T]:
        if not self._passed:
            return callback(*args, **kwargs)

        async def start() -> _T:
            # A queued end hook can be cancelled before it starts.
            check_plugin_dispatch()
            self._started = True
            return await callback(*args, **kwargs)

        return start()

    def _report(self) -> None:
        # Let Runner record a completed transfer before notifying app observers.
        for entry, ctx in self._passed:
            report_event(entry, ctx, self.hook, "started" if self._started else "not_run")
