"""Keep a delegated approval attached to the tool call that Runner issued."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from weakref import ref

from ..agent_tool_state import _AgentToolInvocation, get_agent_tool_state_scope

if TYPE_CHECKING:
    from openai.types.responses.response_function_tool_call import ResponseFunctionToolCall

    from ..tool_context import ToolContext


class DispatchOrigin:
    """Let a copied context find the pending approval without keeping the run alive."""

    def __init__(
        self, context: ToolContext[Any], call: ResponseFunctionToolCall, scope_id: str | None
    ) -> None:
        self._context = ref(context)
        self._call = ref(call)
        self.scope_id = scope_id

    def attach(self, context: object) -> None:
        setattr(context, _ORIGIN, self)

    def __deepcopy__(self, memo: dict[int, Any]) -> DispatchOrigin:
        return self

    def __reduce__(self) -> tuple[type[None], tuple[()]]:
        # The issuer belongs to this process. A worker restores approvals from RunState.
        return type(None), ()


_ORIGIN = "_sdk_dispatch_origin"


def dispatch_origin(context: object) -> DispatchOrigin | None:
    origin = getattr(context, _ORIGIN, None)
    return origin if isinstance(origin, DispatchOrigin) else None


def agent_tool_invocation(
    view: ToolContext[Any],
) -> tuple[ToolContext[Any], _AgentToolInvocation]:
    """Use the issuing call's approval state while leaving app data on the supplier's view."""
    origin = dispatch_origin(view)
    if origin is not None:
        parent = origin._context()
        owner = parent if parent is not None else view
        return owner, _AgentToolInvocation(origin._call(), origin.scope_id)

    from ..tool_context import ToolContext

    return view, _AgentToolInvocation(
        view.tool_call if isinstance(view, ToolContext) else None, get_agent_tool_state_scope(view)
    )
