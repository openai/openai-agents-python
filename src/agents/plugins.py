"""Pass trusted plugins to Agent(plugins=[...]) when you define your Agent.

If someone else supplies the Agent, pass RunConfig(plugins=[...]) to the Runner.
The supplier can keep using the same Agent. Installing a wheel alone has no effect.

Plugins and their event observer require the SDK's original Runner.run and
Runner.run_streamed methods. If middleware replaces either method, runs without
plugins can keep using it. Trying to install plugins in that process raises
PluginError when Runner first uses the installation, before the affected Agent
calls its model. Test your startup configuration with a ScriptedModel and no tools.

Keep existing access controls enabled. A guardrail on the shop can miss a
specialist run. Test the middleware vendor's update on the actual delegated
call, including when access is revoked after an approval pause.
Finish active and queued work before replacing or restoring Runner methods.
A replacement that handles PluginError itself or detaches work owns reporting
the refusal and preventing its queue from retrying an unprotected order.

Plugins run with your app's Python privileges. Install only packages you trust.
Add any tools a package exports to the ordinary Agent.tools inventory before you audit it.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Generic

from typing_extensions import TypeVar

from . import items, run_config
from .exceptions import (
    PluginConflictError as PluginConflictError,
    PluginError as PluginError,
)
from .util._types import MaybeAwaitable

__all__ = [
    "PLUGIN_API_VERSION",
    "ModelPatch",
    "Plugin",
    "PluginConflictError",
    "PluginContext",
    "PluginError",
    "PluginEvent",
]

# The context exposes the app's value. A plugin accepts that value through its callbacks.
_TContext_co = TypeVar("_TContext_co", covariant=True, default=Any)
TContext = TypeVar("TContext", contravariant=True, default=Any)

PLUGIN_API_VERSION = 1
"""Plugin API major supported by this SDK. Publishers version their packages independently."""


@dataclass(frozen=True)
class PluginContext(Generic[_TContext_co]):
    """Context for a hook on the active public agent.

    The app supplies context. Turns start at one. A provider retry or resumed approval
    keeps its turn. A turn-limit handler that runs before the first model call sees zero.

    If you restore a run after a failure, Runner counts from the turn in the checkpoint.
    A failed stream's `to_state()` can include the attempted turn.
    """

    context: _TContext_co = field(repr=False)
    agent_name: str
    turn: int


@dataclass(frozen=True, kw_only=True)
class ModelPatch:
    """Change this model request. None leaves a field unchanged.

    Only one plugin may replace instructions. Only one may replace input.
    After replacements, the Runner appends instructions on separate lines in installation order.
    Patches leave the Agent and saved history untouched.

    When a handoff guardrail needs the provider's conversation history, you can edit
    instructions. The Runner refuses input replacement so the check can still see the history.
    """

    instructions: str | None = field(default=None, repr=False)
    input: list[items.TResponseInputItem] | None = field(default=None, repr=False)
    append_instructions: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        for name, expected in (
            ("instructions", str),
            ("input", list),
            ("append_instructions", str),
        ):
            value = getattr(self, name)
            if value is not None and not isinstance(value, expected):
                raise PluginError(f"ModelPatch.{name} must be {expected.__name__} or None.")


@dataclass(frozen=True)
class PluginEvent:
    """Metadata for the app. A "failed" action identifies a broken plugin callback.

    A "patched" action means the edit passed conflict checks. A no-op emits no such event.
    The app's input filter can still change the request. Lifecycle hooks observe the final input.
    Events contain no copies of callback inputs or results.
    """

    plugin_name: str
    plugin_version: str
    turn: int
    hook: str
    action: str


@dataclass(frozen=True, kw_only=True)
class Plugin(Generic[TContext]):
    """A publisher's callbacks. Use a distinct name such as "receipt_style.amount_first".

    RunConfig.plugins precedes the active Agent's plugins. Install each name once across both lists.

    Your callback can accept `PluginContext[Sale]`, where `Sale` is a Protocol
    describing the context fields it uses. An app whose context implements `Sale`
    can pass your plugin directly to its Agent.

    Each hook task inherits the caller's `ContextVar` bindings. For example,
    setting a tracing label there won't label the model request. These context
    copies are shallow. Use `ctx.context` for app state you intend to share.

    If a callback abandons its work while the run is still active (for example,
    it awaits a cancelled lookup), Runner reports the publisher and hook in
    a `PluginError`. The app can still cancel the run while a hook is waiting.
    """

    name: str
    version: str
    api_version: int = 1
    """The plugin API major your package targets. Omitting this argument declares v1."""

    before_model: (
        Callable[
            [PluginContext[TContext], run_config.ModelInputData], MaybeAwaitable[ModelPatch | None]
        ]
        | None
    ) = field(default=None, repr=False)
    """Return a patch or None. Each callback sees its own copy of the prepared request.

    Runner applies the active RunConfig's input filter after the edits. An Agent tool
    can supply its own RunConfig, so check its filter too. The publisher may see data
    that filter will redact, including earlier tool replies. A provider retry uses
    the same edits.
    """

    def __post_init__(self) -> None:
        if not self.name.strip() or not self.version.strip():
            raise PluginError("Give the plugin a non-empty name and version.")
        if self.api_version != PLUGIN_API_VERSION:
            raise PluginError(
                f"{self.name} {self.version} requires plugin API {self.api_version}. "
                f"Install a version compatible with this SDK's plugin API {PLUGIN_API_VERSION}."
            )
