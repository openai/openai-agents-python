"""Attach the shop's chosen plugins to its approved checkout agent."""

from collections.abc import Sequence
from dataclasses import replace

from finance_review import finance_review

from agents import Agent, FunctionTool, RunConfig, Runner, RunResult, RunState
from agents.plugins import Plugin, RequiredChecks


async def checkout(
    approved_agent: Agent,
    exempt_tools: Sequence[FunctionTool],
    settings: RunConfig,
    question_or_state: str | RunState,
    *receipt_plugins: Plugin,
) -> RunResult:
    finance = finance_review(*exempt_tools)
    config = replace(
        settings,
        plugins=[
            *settings.plugins,
            *receipt_plugins,
            RequiredChecks(finance, policy_id="shop.refunds.v1"),
        ],
    )
    return await Runner.run(approved_agent, question_or_state, run_config=config)
