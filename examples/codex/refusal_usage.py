"""Inspect partial usage after a refusal using an offline, scripted model.

Run from the repository root: .venv/bin/python -I examples/codex/refusal_usage.py
No API key or live model is needed. All token counts are synthetic.
"""

import asyncio
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from openai_agents.codex import Agent, RunError, function_tool
from openai_agents.codex.testing import mock_responses


def report_usage(error: RunError) -> None:
    usage = error.usage
    known = [response.tokens for response in usage.responses if response.tokens is not None]
    print("Completed responses:")
    for response in usage.responses:
        print(response.response_id, asdict(response.tokens) if response.tokens else None)
    # A known subtotal is not the exact turn total or a billing estimate.
    print("Known completed-response total:", sum(c.total_tokens for c in known) if known else None)
    print(
        "Completed responses without counts:",
        [r.response_id for r in usage.responses if r.tokens is None],
    )
    print("Exact completed-response total:", usage.turn.total_tokens if usage.turn else None)
    # Thread counts already include the current turn and any earlier turns.
    print("Reported conversation total:", usage.thread.total_tokens if usage.thread else None)
    print("Failed response (counts unavailable):", error.details.get("response_id"))


@function_tool
def record() -> str:
    return "Recorded"


async def main(root: Path) -> None:
    with mock_responses(root) as model:
        model.reply("Earlier turn")
        model.call("record", {})
        response = {"id": "resp_without_usage"}
        model.events(
            {"type": "response.created", "response": response},
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "id": "item_without_usage",
                    "type": "function_call",
                    "call_id": "call_without_usage",
                    "name": "record",
                    "arguments": "{}",
                },
            },
            {"type": "response.completed", "response": response},
        )
        model.events(
            {"type": "response.created", "response": {"id": "resp_refused"}},
            {
                "type": "response.failed",
                "response": {
                    "id": "resp_refused",
                    "error": {"code": "cyber_policy", "message": "Synthetic policy refusal"},
                },
            },
        )
        async with Agent(model="offline-test", tools=[record]).session() as session:
            await session.run("Start")
            try:
                await session.run("Record twice")
            except RunError as error:
                if error.code != "cyber_policy":
                    raise
                report_usage(error)


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        asyncio.run(main(Path(directory)))
