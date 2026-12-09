"""Observe a turn without printing its inputs, outputs, or exception messages.

Run offline: python examples/codex/diagnose_turn.py
Use an existing local login: add --chatgpt --model YOUR_MODEL
"""

import argparse
import asyncio
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from pydantic import BaseModel

from openai_agents.codex import (
    Agent,
    ChatGPTProvider,
    ItemCompleted,
    ItemStarted,
    RunResult,
    ToolCallItem,
    ToolCallOutputItem,
    function_tool,
)
from openai_agents.codex.stream import TurnStream
from openai_agents.codex.testing import mock_responses


class Answer(BaseModel):
    status: str


@function_tool
async def read_status() -> str:
    """Read the status from a fixed local fixture without changing anything."""
    return "ready"


async def diagnose(stream: TurnStream, *, timeout: float = 120, heartbeat: float = 10) -> RunResult:
    """Apply a local deadline and print only selected progress metadata.

    Cancellation waits for SDK cleanup, which can exceed the deadline. Blocking
    tools can also block the heartbeat; use asynchronous clients with their own
    timeouts. This function does not retry or detach work. Exceptions still reach
    the caller; keep their messages and tracebacks out of shared diagnostics.
    """
    if not all(math.isfinite(value) and value > 0 for value in (timeout, heartbeat)):
        raise ValueError("timeout and heartbeat must be finite positive seconds")
    started = last_event_at = monotonic()
    last_event = "waiting"
    event_count = 0

    def report(status: str) -> None:
        now = monotonic()
        print(
            json.dumps(
                {
                    "status": status,
                    "elapsed_seconds": round(now - started, 3),
                    "last_event": last_event,
                    "seconds_since_event": round(now - last_event_at, 3),
                    "event_count": event_count,
                    "deadline_exceeded": now - started >= timeout,
                }
            ),
            flush=True,
        )

    async def observe() -> RunResult:
        nonlocal last_event, last_event_at, event_count
        async with stream:
            async for event in stream:
                # Never serialize an event, item, error, ID, or tool name. Even
                # warning/retry messages and tool arguments can contain secrets.
                label = "other"
                if event.type in {
                    "turn_started",
                    "response_completed",
                    "text_delta",
                    "reasoning_summary_delta",
                    "retrying",
                    "warning",
                    "result",
                }:
                    label = event.type
                elif isinstance(event, ItemStarted):
                    label = (
                        "tool_call_started"
                        if isinstance(event.item, ToolCallItem)
                        else "item_started"
                    )
                elif isinstance(event, ItemCompleted):
                    if isinstance(event.item, ToolCallItem):
                        label = "tool_call"
                    elif isinstance(event.item, ToolCallOutputItem):
                        label = "tool_result"
                    else:
                        label = "item_completed"
                changed = label != last_event
                last_event, last_event_at = label, monotonic()
                event_count += 1
                if changed:
                    report("progress")
            return await stream.get_final_result()

    async def watch() -> None:
        while True:
            await asyncio.sleep(heartbeat)
            report("waiting")

    report("started")
    watcher = asyncio.create_task(watch())
    turn = asyncio.create_task(observe())
    try:
        result = await asyncio.wait_for(turn, timeout=timeout)
        report("completed")
        return result
    except asyncio.TimeoutError:
        # A TimeoutError raised by the stream itself is a run failure. The
        # wait_for deadline cancels our task before raising its TimeoutError.
        report("timed_out" if turn.cancelled() else "failed")
        raise
    except asyncio.CancelledError:
        report("cancelled")
        raise
    except Exception:
        report("failed")
        raise
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


async def run(model: str, *, chatgpt: bool, timeout: float, heartbeat: float) -> None:
    agent = Agent(
        model=model,
        instructions="Call read_status once, then return its status as JSON.",
        tools=[read_status],
        tool_mode="direct",
        subagents=False,
        output_type=Answer,
    )
    result = await diagnose(
        agent.stream(
            "Read the fixture status.",
            environment=None,
            max_turns=3,
            provider=ChatGPTProvider() if chatgpt else None,
        ),
        timeout=timeout,
        heartbeat=heartbeat,
    )
    assert isinstance(result.final_output, Answer)
    assert result.final_output.status == "ready"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chatgpt", action="store_true", help="Use the local Codex ChatGPT login")
    parser.add_argument(
        "--model", help="Model available to your ChatGPT account; required with --chatgpt"
    )
    parser.add_argument("--timeout", type=float, default=120, help="Local deadline in seconds")
    parser.add_argument("--heartbeat", type=float, default=10, help="Progress interval in seconds")
    args = parser.parse_args()
    if args.chatgpt and not args.model:
        parser.error("--chatgpt requires --model")
    if not all(math.isfinite(value) and value > 0 for value in (args.timeout, args.heartbeat)):
        parser.error("--timeout and --heartbeat must be finite positive seconds")

    try:
        if args.chatgpt:
            asyncio.run(
                run(args.model, chatgpt=True, timeout=args.timeout, heartbeat=args.heartbeat)
            )
        else:
            # mock_responses replaces process-wide settings. Run this offline
            # example in its own process, separate from live sessions.
            with TemporaryDirectory() as folder, mock_responses(Path(folder)) as model:
                model.call("read_status", {})
                model.reply('{"status":"ready"}')
                asyncio.run(
                    run("fixture", chatgpt=False, timeout=args.timeout, heartbeat=args.heartbeat)
                )
    except KeyboardInterrupt:
        return 130
    except Exception:
        # Setup or the final fixture check can also fail outside diagnose.
        # Keep all CLI failures free of raw exception details.
        print(json.dumps({"status": "example_failed"}), flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
