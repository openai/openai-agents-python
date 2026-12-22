"""The buyer decides what may reach the pickup desk."""

from collections.abc import Callable
from dataclasses import replace
from typing import Any

from agents import (
    Agent,
    ModelRefusalError,
    RunConfig,
    RunErrorHandlerInput,
    RunErrorHandlerResult,
    RunErrorHandlers,
    Runner,
    RunResultStreaming,
    Session,
)
from agents.plugins import (
    Plugin,
    PluginContext,
    PluginDecision,
    RequiredChecks,
    ResponsePart,
    VetoDecision,
)

from . import mask_code


def keep_code_private(code: str) -> Plugin[object]:
    def check(_ctx: PluginContext[object], parts: tuple[ResponsePart, ...]) -> VetoDecision:
        for kind in (None, "output_text", "refusal"):
            displayed = "".join(p.text for p in parts if kind is None or p.kind == kind)
            if code in displayed:
                return PluginDecision.DENY
        for part in parts:
            for citation in part.annotations:
                if any(code in value for value in citation.values() if isinstance(value, str)):
                    return PluginDecision.DENY
        return None

    return Plugin(name="shop.keep_code_private", version="1.0.0", check_response=check)


async def show_pickup_reply(
    approved_agent: Agent[Any],
    settings: RunConfig,
    question: str,
    code: str,
    orders: Session,
    send: Callable[[str], None],
) -> RunResultStreaming:
    config = replace(
        settings,
        plugins=[
            *settings.plugins,
            mask_code(code),
            RequiredChecks(keep_code_private(code), policy_id="shop.private_pickup.v1"),
        ],
    )

    def show_refusal(data: RunErrorHandlerInput[Any]) -> RunErrorHandlerResult:
        assert isinstance(data.error, ModelRefusalError)
        # The order already contains the edited refusal.
        return RunErrorHandlerResult(data.error.refusal, include_in_history=False)

    result = Runner.run_streamed(
        approved_agent,
        question,
        session=orders,
        run_config=config,
        error_handlers=RunErrorHandlers(model_refusal=show_refusal),
    )
    async for event in result.stream_events():
        if event.type == "raw_response_event":
            if event.data.type in ("response.output_text.delta", "response.refusal.delta"):
                send(event.data.delta)
    return result
