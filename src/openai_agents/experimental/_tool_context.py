"""Call identity for the experimental SQLiteModelSteps recovery adapter."""

from contextvars import ContextVar
from dataclasses import dataclass


@dataclass(frozen=True)
class ToolContext:
    """Identity of a direct Python function journaled by SQLiteModelSteps.

    Import from openai_agents.experimental.durable.

    Agent.run(..., durable=...) uses this adapter. Ordinary Agent runs, native sessions
    and unscoped model steps do not provide this context.

    The provider chooses the call ID. The SDK generates the action ID before
    dispatch. Pass the action ID to a destination that supports idempotent
    writes. Neither identifier grants permission to run a tool.
    """

    thread_id: str
    turn_id: str
    call_id: str
    tool_name: str
    operation_id: str | None = None
    action_id: str | None = None


_tool_context: ContextVar[ToolContext | None] = ContextVar("agents_tool_context", default=None)


def current_tool_call() -> ToolContext:
    """Return the SQLiteModelSteps call being reviewed or executed.

    Import from openai_agents.experimental.durable.

    This accessor is limited to that adapter, including Agent.run(..., durable=...).
    Ordinary Agent and program-tool calls do not provide it.

    Neither the identity nor its presence grants permission to dispatch.
    """
    call = _tool_context.get()
    if call is None:
        raise RuntimeError("No active durable function tool call")
    return call
