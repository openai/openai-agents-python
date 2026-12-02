"""Stable application callbacks shared by the original and relocated classic runtimes."""

from __future__ import annotations

from typing import Any

from openai_agents.classic import Agent, ModelSettings, RunContextWrapper, function_tool, handoff
from openai_agents.classic.testing import ScriptedModel, assistant_message


class DeterministicModel(ScriptedModel):
    """Application model with the same qualified name as in the v0 snapshot."""


def instructions(_context: Any, _agent: Any) -> str:
    return "Use the supplied tools and finish with a short answer."


@function_tool
def record_effect(context: RunContextWrapper[dict[str, Any]], label: str) -> str:
    """Record one observable application effect."""
    context.context["effects"].append(label)
    return f"recorded:{label}"


@function_tool(needs_approval=True)
def approved_effect(context: RunContextWrapper[dict[str, Any]], label: str) -> str:
    """Record an application effect after approval."""
    context.context["effects"].append(label)
    return f"approved:{label}"


def approval_graph() -> tuple[Agent[Any], Agent[Any], Agent[Any]]:
    """Rebuild same-name workers in reverse order to exercise saved identities."""
    low = Agent(
        name="worker",
        instructions=instructions,
        tools=[record_effect, approved_effect],
        model=DeterministicModel(),
        model_settings=ModelSettings(temperature=0.1),
    )
    high = Agent(
        name="worker",
        instructions=instructions,
        tools=[record_effect, approved_effect],
        model=DeterministicModel([[assistant_message("resumed")]]),
        model_settings=ModelSettings(temperature=0.9),
    )
    root = Agent(
        name="root",
        instructions=instructions,
        model=DeterministicModel(),
        handoffs=[
            handoff(high, tool_name_override="choose_high"),
            handoff(low, tool_name_override="choose_low"),
        ],
    )
    return root, low, high
