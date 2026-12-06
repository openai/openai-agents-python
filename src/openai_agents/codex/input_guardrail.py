"""Check the user's prompt before submitting a turn.

Pass `input_guardrail` to `agent.run()`, `agent.stream()` or `agent.session()`.
The check receives the original input string once per turn, before agent
activation or any model request or tool call. It can be async. Return True
to accept the prompt.

This example offers walking tours of two cities. Set `OPENAI_MODEL` to
your model ID and run it in an async context.

```python
import os

from openai_agents.codex import Agent, RunError

def supported_city(prompt: str) -> bool:
    return prompt in {"Paris", "Rome"}

agent = Agent(
    model=os.environ["OPENAI_MODEL"],
    instructions="Plan a walking tour of the city the user names.",
)
async with agent.session(input_guardrail=supported_city) as session:
    try:
        result = await session.run("Lisbon")
    except RunError as error:
        if error.code != "input_rejected":
            raise
        result = await session.run("Paris")
    print(result.final_output)
```

False raises `RunError` with code `input_rejected`. An exception or a
non-boolean result gives `input_guardrail_failed`. Neither case starts
a turn, emits stream events or adds the prompt to history. You can try
another prompt in the same session. `error.state` holds the last snapshot
if one exists. Supply the check again when reopening the session.

Handoffs, tool calls and retries within the turn do not repeat the check.
Use `model_input_filter` to edit individual model requests. Use
`output_guardrail` to check the final answer. These checks cover separate
stages and can run together.

Use trusted, side-effect-free checks. Synchronous checks run in a worker
thread. If you interrupt a pending check, a late decision cannot start the turn.
"""

from collections.abc import Awaitable, Callable
from typing import TypeAlias

__all__ = ["UserInputGuardrail"]

UserInputGuardrail: TypeAlias = Callable[[str], bool | Awaitable[bool]]
