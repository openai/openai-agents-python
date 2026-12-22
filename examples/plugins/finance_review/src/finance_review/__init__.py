"""Request review for each local function outside the shop's audited exemptions."""

from typing import Any

from agents import FunctionTool
from agents.plugins import Plugin, PluginContext, PluginDecision, PluginToolCall

__all__ = ["finance_review"]
__version__ = "1.0.1"


def finance_review(*exempt_tools: FunctionTool) -> Plugin[Any]:
    """Pass the exact FunctionTool objects the app approved, including any wrappers."""

    def check(ctx: PluginContext[Any], call: PluginToolCall) -> PluginDecision | None:
        if any(call.matches(tool) for tool in exempt_tools):
            return None
        return PluginDecision.REVIEW

    return Plugin(name="finance_review.refunds", version=__version__, check_tool=check)
