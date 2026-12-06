"""Check the main agent's final answer before the SDK saves or returns it.

Pass `output_guardrail` to `agent.run()`, `agent.stream()` or `agent.session()`.
The check receives a string and must return True to accept it. It can be
async. The same check applies after a handoff. Only accepted answers reach
`RunHooks.on_final_output`.

This example asks the agent for a shorter answer after a rejection.
Set `OPENAI_MODEL` to your model ID and run it in an async context.

```python
import os

from openai_agents.codex import Agent, RunError

def fits_label(text: str) -> bool:
    return len(text) <= 80

agent = Agent(model=os.environ["OPENAI_MODEL"])
try:
    result = await agent.run("Describe a maple tree.", output_guardrail=fits_label)
except RunError as error:
    if error.code != "output_rejected" or error.state is None:
        raise
    result = await agent.run(
        "Use at most 80 characters.", state=error.state, output_guardrail=fits_label
    )
print(result.final_output)
```

A False decision, missing answer or trailing commentary raises `RunError` with code
`output_rejected`. An exception or an invalid decision gives
`output_guardrail_failed`. The SDK closes the live session and omits the
turn's assistant messages from the saved history and the error. It keeps
the user input, completed tools and their results. Reopen by session ID or
pass `error.state` with a new prompt. Resume does not replay completed tools.
The model can still request a new call. Every resume requires a live check.

Guarded streams omit assistant message events and text deltas. Read the
accepted answer from `RunResult.final_output`. Tool and reasoning events
still stream. The guardrail checks only the last answer. Earlier messages,
tools, command hooks and child agents can see or produce unchecked content.

The engine holds the answer in memory while the check runs. Use a trusted,
side-effect-free check. Synchronous checks run in a worker thread. Interrupting
the check discards the answer even if the check later returns True. To set
a deadline, wrap `session.run()` in `asyncio.wait_for()`. After cancellation,
reopen the stored session or pass `session.snapshot()` to a new run.
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import TypeAlias

__all__ = ["FinalOutputGuardrail"]

FinalOutputGuardrail: TypeAlias = Callable[[str], bool | Awaitable[bool]]


async def _check_final_output(check: FinalOutputGuardrail, text: str) -> bool | None:
    from openai_agents.codex._tool_policy import _start_policy

    task = _start_policy(check, text)
    if task is None:
        return None
    try:
        ok, decision = await asyncio.shield(task)
        return decision if ok and type(decision) is bool else None
    finally:
        task.cancel()
