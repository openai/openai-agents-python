"""An ordinary function tool. The app supplies the backend and policies."""

from collections.abc import Awaitable, Callable
from typing import Any

from agents import FunctionTool, RunContextWrapper, ToolInputGuardrail, ToolOutputGuardrail
from agents.decorators import tool


def lookup_tool(
    read: Callable[[Any, str], Awaitable[str]],
    *,
    authorize: ToolInputGuardrail[Any],
    check_output: ToolOutputGuardrail[Any],
    needs_approval: bool | Callable[[RunContextWrapper[Any], dict[str, Any], str], Awaitable[bool]],
) -> FunctionTool:
    @tool(
        tool_input_guardrails=[authorize],
        tool_output_guardrails=[check_output],
        needs_approval=needs_approval,
        failure_error_function=None,
    )
    async def lookup(ctx: RunContextWrapper[Any], key: str) -> str:
        """Look up one record by key."""
        return await read(ctx.context, key)

    return lookup
