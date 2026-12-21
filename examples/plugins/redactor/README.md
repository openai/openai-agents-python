# Redact a value in assistant replies

Use `redact("TICKET-42")` to replace a literal value even when it spans several chunks. The plugin protects ordinary replies and refusals in streamed and non-streamed runs. The SDK asks model adapters to omit inputs and outputs from traces. It filters the completed assistant text before the app, client or session receives it.

## Build and test the package

Run these commands from the SDK repository root with Python 3.10 or later and `uv`. The redactor requires the private SDK wheel built below. Its version pin keeps installers from selecting the published SDK without plugin support.

```sh
uv run --no-project python examples/plugins/build_preview.py --out-dir dist/sdk
uv build examples/plugins/redactor --out-dir dist/redactor
uv run --no-project --with ./dist/sdk/openai_agents-0.28.1.dev1-py3-none-any.whl \
    --with ./dist/redactor/agents_example_redactor-1.0.1-py3-none-any.whl \
    python -m unittest discover -s examples/plugins/redactor/tests
```

The tests use synthetic text and a scripted model. They need no API key. The package advertises the `example.redactor` factory in the `openai_agents.plugins.v1` entry point group. It targets plugin API version 1. Update the SDK version range in `pyproject.toml` after you test a released SDK with that API.

## Add it to an existing agent

In your async request handler, keep other plugins in their current order and add the redactor last.

```python
from contextlib import aclosing

from agents import Runner
from example_redactor import redact


async def reply(agent, question, send):
    private = agent.clone(plugins=[*agent.plugins, redact("TICKET-42")])
    result = Runner.run_streamed(private, question)
    async with aclosing(result.stream_text()) as chunks:
        async for chunk in chunks:
            await send(chunk)
```

On a streamed turn, the SDK waits for the model iterator to finish and close. If it fails, the SDK discards the buffered events. It replaces the provider events with one delta per filtered part and a new completion. For example, `"See TIC"` and `"KET-42."` in one text part become `"See [redacted]."`. The app's final output and session contain the same filtered text. An unhandled refusal raises `ModelRefusalError` with the filtered reason. Use `stream_events()` if the UI needs refusal events. The text iterator above yields only ordinary text.

## Choose the scope

Use `RunConfig(plugins=[redact("TICKET-42")])` for a rule that follows handoffs. Supply the policy again on resume. Use client-managed history. The plugin checks three ways to read a single model response. It checks all parts in order, ordinary text alone and refusals alone. It can match across messages in that response. When text and refusals mix, each affected part gets a marker. This can produce adjacent markers and prevents a client that hides one kind from joining the remaining fragments into a private value.

For example, if a text part ends with `TIC` and a refusal begins with `KET-42`, both parts receive a marker. Each reader keeps the surrounding words. The filter does not cover other ways of selecting or reordering parts, or values assembled across separate model responses. A replacement must leave structured output valid if you use a schema.

The SDK keeps numeric token counts, including values a provider library has converted to integers. Keep sensitive data out of numeric metadata, provider IDs and request headers. The SDK suppresses raw usage, extended usage fields and Responses failure details that can repeat the original. It disables model trace payloads. Protect tool arguments and results, reasoning, prompts, previous history, transport errors, app fallbacks and logs separately. Trusted model wrappers and providers see original content. Custom models must honor the SDK trace setting. Keep private values out of plugin names and error messages.

For incremental display with original history, choose `redact("TICKET-42", client_only=True)`. Send only `stream_text()` output to the client. The plugin holds back just the suffix that could start a match. A stream error discards it and propagates to the app. This option leaves all other paths, including raw events and traces, unchanged.

Matching is case-sensitive. Choose a nonempty replacement that excludes the value. Its first and last characters must also be absent from the value, so adjoining text cannot recreate a match.
