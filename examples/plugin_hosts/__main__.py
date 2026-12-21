"""Send filtered text from two SDK hosts to the same in-memory UI."""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import aclosing

from demo_redact import redact

from agents import RunConfig, Runner
from agents.plugins import PLUGIN_API_VERSION, Plugin
from agents.realtime import (
    RealtimeAgent,
    RealtimeModelOtherEvent,
    RealtimeModelOutputTextDeltaEvent,
    RealtimeModelSendUserInput,
    RealtimeModelTurnEndedEvent,
    RealtimeModelTurnStartedEvent,
    RealtimeRunner,
    RealtimeSession,
)
from agents.realtime.testing import RealtimeStep, ScriptedRealtimeModel
from agents.sandbox import ExecResult, SandboxAgent
from agents.sandbox.capabilities import Shell
from agents.testing import ScriptedModel, assistant_message, function_call, scripted_sandbox_session
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider


async def render_ui(text: AsyncIterator[str]) -> str:
    """Send only text frames. The in-memory client decodes and joins them in order."""
    rendered: list[str] = []
    async for chunk in text:
        frame = json.dumps({"text": chunk})
        # A real UI would receive this frame over its own transport.
        rendered.append(json.loads(frame)["text"])
    return "".join(rendered)


async def sandbox_ui(mask: Plugin) -> str:
    model = ScriptedModel(
        [
            [function_call("exec_command", {"cmd": "pwd"}, call_id="pwd-1")],
            [assistant_message("For ticket-42, use /workspace.")],
        ]
    )
    agent = SandboxAgent(name="Workspace", model=model, capabilities=[Shell()])
    async with scripted_sandbox_session(
        [
            {
                "method": "exec",
                "match": lambda call: call.args == ("pwd",),
                "result": ExecResult(stdout=b"/workspace\n", stderr=b"", exit_code=0),
            }
        ]
    ) as session:
        result = Runner.run_streamed(
            agent,
            "Where should I work?",
            run_config=RunConfig(
                plugins=[mask], sandbox={"session": session}, tracing_disabled=True
            ),
        )
        async with aclosing(result.stream_text()) as text:
            rendered = await render_ui(text)
        assert result.final_output == "For ticket-42, use /workspace."
        assert await session.running()
        session.assert_complete()
        model.assert_complete()
    assert not await session.running()
    return rendered


async def response_text(session: RealtimeSession) -> AsyncIterator[str]:
    """Select one scripted text response. Never forward whole events or error details."""
    response_id: str | None = None
    async for event in session:
        if event.type in ("error", "guardrail_tripped", "tool_approval_required"):
            raise RuntimeError("Realtime delivery stopped")
        if event.type != "raw_model_event":
            continue
        data = event.data
        if data.type == "turn_started":
            if response_id is not None or not data.response_id:
                raise RuntimeError("Expected one identified response")
            response_id = data.response_id
        elif data.type in ("output_text_delta", "turn_ended"):
            if response_id is None or data.response_id != response_id:
                raise RuntimeError("Unexpected response ID")
            if data.type == "turn_ended":
                return
            yield data.delta
    raise RuntimeError("Missing end of response")


async def realtime_ui(mask: Plugin) -> str:
    # RealtimeRunner does not install Runner plugins. The app selects the text hook explicitly.
    if mask.api_version != PLUGIN_API_VERSION or mask.transform_text is None:
        raise ValueError("Expected a compatible text filter")
    model = ScriptedRealtimeModel(
        [
            RealtimeStep(
                expect=RealtimeModelSendUserInput(user_input="Where should I work?"),
                emit=[
                    RealtimeModelTurnStartedEvent(response_id="r1"),
                    RealtimeModelOutputTextDeltaEvent(
                        response_id="r1", item_id="answer", delta="For ticket-"
                    ),
                    RealtimeModelOtherEvent(data={"internal": "ticket-42"}),
                    RealtimeModelOutputTextDeltaEvent(
                        response_id="r1", item_id="answer", delta="42, use /workspace."
                    ),
                    RealtimeModelTurnEndedEvent(response_id="r1"),
                ],
            )
        ]
    )
    runner = RealtimeRunner(
        RealtimeAgent(name="Support"),
        model=model,
        config={"model_settings": {"output_modalities": ["text"]}, "tracing_disabled": True},
    )
    async with await runner.run() as session:
        await session.send_message("Where should I work?")
        rendered = await render_ui(mask.transform_text(response_text(session)))
    model.assert_complete()
    assert model.closed and not model.listeners
    return rendered


async def main() -> None:
    mask = redact("ticket-42")
    for label, host in [("Sandbox", sandbox_ui), ("Realtime", realtime_ui)]:
        rendered = await host(mask)
        assert rendered == "For [redacted], use /workspace."
        print(label, rendered)


# Keep this standalone demo offline, including trace initialization.
set_trace_provider(DefaultTraceProvider())
asyncio.run(main())
