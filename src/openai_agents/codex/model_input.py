"""Edit the main agent's next model request without changing saved history.

Pass `model_input_filter` to `agent.run()`, `agent.stream()`, or
`agent.session()`. The function receives `ModelInput` directly and
returns it or a replacement. The function can be async. When you resume
a stored session, pass the filter to `Session.resume()` or `agent.session()`.

This filter asks for Celsius when the last input item is a tool result
ending in ` °F`. A direct call returns text. In Code Mode, the reading
can be in the last item of a list. A retry gets the same note.

Set `OPENAI_MODEL` to your model ID and run this in an async context.

```python
import os

from openai_agents.codex import Agent, ModelInput, function_tool

@function_tool
def read_temperature() -> str:
    return "77 °F"

def use_celsius(data: ModelInput) -> ModelInput:
    reading = data.input[-1].get("output") if data.input else None
    if isinstance(reading, list) and reading:
        reading = reading[-1].get("text")
    if isinstance(reading, str) and reading.endswith(" °F"):
        data.input.append({"role": "user", "content": "Report the temperature in Celsius."})
    return data

agent = Agent(model=os.environ["OPENAI_MODEL"], tools=[read_temperature])
result = await agent.run("Read the temperature.", model_input_filter=use_celsius)
```

`instructions` holds the base prompt. Set it to `None` to omit it.
`input` includes the other messages, tool calls, results and runtime context.
Keep related items together. The next request starts from the original history
and includes new model output, which can reflect an edit. The SDK saves neither
the edits nor the function.

Use trusted Python code. A filter can read and change what the model sees.
It cannot redact stored conversations or control tool access. It does not
run on requests from native children, Guardian or separate agent runs.

Input filters and Python model hooks use a private, authenticated HTTP listener on 127.0.0.1
and stream full Responses requests to the configured provider. They do not
use WebSocket continuations. If you use an HTTP proxy, include 127.0.0.1
in NO_PROXY. Managed network routing is unsupported.

The listener rejects requests larger than 16 MiB before calling the filter.
The limit applies to the full JSON body, including history and embedded
images. Omit the filter and model hooks to send a larger request. The engine
can retry a provider connection failure and call the filter again. An
exception in the filter stops the request.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, TypeAlias

__all__ = ["ModelInput", "ModelInputFilter"]


@dataclass(kw_only=True)
class ModelInput:
    """An editable copy of the input for one main-agent model request."""

    input: list[dict[str, Any]]
    """Responses input items, including tool calls, results and runtime context."""

    instructions: str | None
    """The base prompt. Set it to None to omit it from this request."""

    prompt_cache_options: dict[str, Any] | None = None
    """Responses cache options for this request, including mode and ttl.

    For explicit caching, set {"mode": "explicit", "ttl": "30m"} and add
    prompt_cache_breakpoint={"mode": "explicit"} to supported input content
    blocks. None preserves the native request's options. Filters run only on
    main-agent requests and must be supplied again when restoring a session.
    """


ModelInputFilter: TypeAlias = Callable[[ModelInput], ModelInput | Awaitable[ModelInput]]
