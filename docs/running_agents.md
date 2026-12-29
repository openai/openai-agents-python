# Running agents

You can run agents via the [`Runner`][agents.run.Runner] class. You have 3 options:

1. [`Runner.run()`][agents.run.Runner.run], which runs async and returns a [`RunResult`][agents.result.RunResult].
2. [`Runner.run_sync()`][agents.run.Runner.run_sync], which is a sync method and just runs `.run()` under the hood.
3. [`Runner.run_streamed()`][agents.run.Runner.run_streamed], which runs async and returns a [`RunResultStreaming`][agents.result.RunResultStreaming]. It calls the LLM in streaming mode, and streams those events to you as they are received.

```python
from agents import Agent, Runner


async def main():
    agent = Agent(name="Assistant", instructions="You are a helpful assistant")

    result = await Runner.run(agent, "Write a haiku about recursion in programming.")
    print(result.final_output)
    # Code within the code,
    # Functions calling themselves,
    # Infinite loop's dance
```

Read more in the [results guide](results.md).

## Runner lifecycle and configuration

### The agent loop

When you call any of the three `Runner` methods above, you pass in a starting agent and input. The input can be:

-   a string (treated as a user message),
-   a list of input items in the OpenAI Responses API format, or
-   a [`RunState`][agents.run_state.RunState] when resuming a paused run or a run stopped with `cancel(mode="after_turn")`. The state can also carry [input staged for the next resumed model call](results.md#add-input-before-resuming).

By default, the runner calls the current agent's model and uses its response to decide what to do next.

| Model response | What the runner does |
| --- | --- |
| Final answer | Checks the output guardrails and returns the [result](results.md#final-output). |
| Handoff | Switches to the receiving agent and calls its model. |
| Tool calls | Calls the tools or pauses for [approval](human_in_the_loop.md). By default, the runner sends the tool results back to the model. |
| Progress update with `end_turn=False` | Calls the model again. With [persistent reasoning](#persistent-reasoning), the model can keep working even after it sends a message with no tool calls. |
| Checkpoint | Pauses and returns a result you can [save and resume](#resume-in-another-process), for example when the model reaches a reasoning deadline. |

If another turn would exceed `max_turns`, the runner raises [`MaxTurnsExceeded`][agents.exceptions.MaxTurnsExceeded] by default. You can [inspect completed work](#inspect-completed-work-after-a-turn-limit) or pass `max_turns=None` to disable this limit.

### Streaming

Streaming allows you to additionally receive streaming events as the LLM runs. Once the stream is done, the [`RunResultStreaming`][agents.result.RunResultStreaming] will contain the complete information about the run, including all the new outputs produced. You can call `.stream_events()` for the streaming events. Read more in the [streaming guide](streaming.md).

#### Responses WebSocket transport (optional helper)

If you enable the OpenAI Responses websocket transport, you can keep using the normal `Runner` APIs. The websocket session helper is recommended for connection reuse, but it is not required.

This is the Responses API over websocket transport, not the [Realtime API](realtime/guide.md).

For transport-selection rules and caveats around concrete model objects or custom providers, see [Models](models/index.md#responses-websocket-transport).

##### Pattern 1: No session helper (works)

Use this when you just want websocket transport and do not need the SDK to manage a shared provider/session for you.

```python
import asyncio

from agents import Agent, Runner, set_default_openai_responses_transport


async def main():
    set_default_openai_responses_transport("websocket")

    agent = Agent(name="Assistant", instructions="Be concise.")
    result = Runner.run_streamed(agent, "Summarize recursion in one sentence.")

    async for event in result.stream_events():
        if event.type == "raw_response_event":
            continue
        print(event.type)


asyncio.run(main())
```

This pattern is fine for single runs. If you call `Runner.run()` / `Runner.run_streamed()` repeatedly, each run may reconnect unless you manually reuse the same `RunConfig` / provider instance.

The Runner owns the model provider only when `run_config` is omitted or when a `dict`-based config omits `model_provider`. The Runner closes that implicitly created provider after a non-streaming run returns or after a streamed run settles, including error and cancellation paths. If you pass a `RunConfig` instance or a `dict` that contains `model_provider`, your application owns that provider; the Runner leaves it open so you can reuse it, and your application must eventually call its `aclose()` method.

##### Pattern 2: Use `responses_websocket_session()` (recommended for multi-turn reuse)

Use [`responses_websocket_session()`][agents.responses_websocket_session] when you want a shared websocket-capable provider and `RunConfig` across multiple runs (including nested agent-as-tool calls that inherit the same `run_config`).

```python
import asyncio

from agents import Agent, responses_websocket_session


async def main():
    agent = Agent(name="Assistant", instructions="Be concise.")

    async with responses_websocket_session(
        responses_websocket_options={"ping_interval": 20.0, "ping_timeout": 60.0},
    ) as ws:
        first = ws.run_streamed(agent, "Say hello in one short sentence.")
        async for _event in first.stream_events():
            pass

        second = ws.run_streamed(
            agent,
            "Now say goodbye.",
            previous_response_id=first.last_response_id,
        )
        async for _event in second.stream_events():
            pass


asyncio.run(main())
```

Finish consuming streamed results before the context exits. Exiting the context while a websocket request is still in flight may force-close the shared connection.

The service processes one response at a time on each websocket connection and limits a connection to 60 minutes. The helper reuses the connection but does not remove those constraints. After a reconnect, `store=False` and ZDR flows cannot recover an uncached `previous_response_id`; start a new chain with full input context or rebuild it from locally managed session state. See the [Responses WebSocket transport notes](models/index.md#responses-websocket-transport) for the full recovery behavior.

If long reasoning turns hit websocket keepalive timeouts, increase `ping_timeout` or set `ping_timeout=None` to disable heartbeat timeouts. Use HTTP/SSE transport for runs where reliability matters more than websocket latency.

### Run config

The `run_config` parameter lets you configure some global settings for the agent run:

#### Common run config categories

Use `RunConfig` to override behavior for a single run without changing each agent definition.

##### Model, provider, and session defaults

-   [`model`][agents.run.RunConfig.model]: Allows setting a global LLM model to use, irrespective of what `model` each Agent has.
-   [`model_provider`][agents.run.RunConfig.model_provider]: A model provider for looking up model names, which defaults to OpenAI.
-   [`model_settings`][agents.run.RunConfig.model_settings]: Overrides agent-specific settings. For example, you can set a global `temperature` or `top_p`.
-   [`session_settings`][agents.run.RunConfig.session_settings]: Overrides session-level defaults (for example, `SessionSettings(limit=...)`) when retrieving history during a run.
-   [`session_input_callback`][agents.run.RunConfig.session_input_callback]: Customize how new user input is merged with session history before each `Runner` run when using Sessions. The callback can be sync or async.

##### Guardrails, handoffs, and model input shaping

-   [`input_queue`][agents.run.RunConfig.input_queue] lets a user [add a follow-up or correct an active run](#send-input-to-an-active-run).
-   [`input_guardrails`][agents.run.RunConfig.input_guardrails], [`output_guardrails`][agents.run.RunConfig.output_guardrails]: A list of input or output guardrails to include on all runs.
-   [`run_handoff_input_guardrails`][agents.run.RunConfig.run_handoff_input_guardrails] (default `False`): Wait for the destination agent's input guardrails before its first model call after each handoff. See [Input guardrails after a handoff](guardrails.md#input-guardrails-after-a-handoff) for history and resume requirements.
-   [`handoff_input_filter`][agents.run.RunConfig.handoff_input_filter]: A global input filter to apply to all handoffs, if the handoff doesn't already have one. The input filter allows you to edit the inputs that are sent to the new agent. See the documentation in [`Handoff.input_filter`][agents.handoffs.Handoff.input_filter] for more details.
-   [`nest_handoff_history`][agents.run.RunConfig.nest_handoff_history]: Opt-in beta that compacts summarizable history into ordered assistant summary segments while preserving lossless message items in their original positions before invoking the next agent. This is disabled by default while we stabilize nested handoffs; set to `True` to enable or leave `False` to pass through the raw transcript. Sessions, `RunState`, and `RunResult.to_input_list()` avoid appending an exact message occurrence twice when the SDK-default nested history already owns it, while preserving separate identical messages. All [Runner methods][agents.run.Runner] automatically create a `RunConfig` when you do not pass one, so the quickstarts and examples keep the default off, and any explicit [`Handoff.input_filter`][agents.handoffs.Handoff.input_filter] callbacks continue to override it. Individual handoffs can override this setting via [`Handoff.nest_handoff_history`][agents.handoffs.Handoff.nest_handoff_history].
-   [`handoff_history_mapper`][agents.run.RunConfig.handoff_history_mapper]: Optional callable that receives the normalized transcript (history + handoff items) whenever you opt in to `nest_handoff_history`. It must return the exact list of input items to forward to the next agent, replacing the built-in ordered summary segments without writing a full handoff filter.
-   [`call_model_input_filter`][agents.run.RunConfig.call_model_input_filter]: Hook to edit the fully prepared model input (instructions and input items) immediately before the model call, e.g., to trim history or inject a system prompt.
-   [`reasoning_item_id_policy`][agents.run.RunConfig.reasoning_item_id_policy]: Control whether reasoning item IDs are preserved or omitted when the runner converts prior outputs into next-turn model input.

##### Tracing and observability

-   [`tracing_disabled`][agents.run.RunConfig.tracing_disabled]: Allows you to disable [tracing](tracing.md) for the entire run.
-   [`tracing`][agents.run.RunConfig.tracing]: Pass a [`TracingConfig`][agents.tracing.TracingConfig] to override trace export settings such as the per-run tracing API key.
-   [`trace_include_sensitive_data`][agents.run.RunConfig.trace_include_sensitive_data]: Configures whether traces will include potentially sensitive data, such as LLM and tool call inputs/outputs.
-   [`workflow_name`][agents.run.RunConfig.workflow_name], [`trace_id`][agents.run.RunConfig.trace_id], [`group_id`][agents.run.RunConfig.group_id]: Sets the tracing workflow name, trace ID and trace group ID for the run. We recommend at least setting `workflow_name`. The group ID is an optional field that lets you link traces across multiple runs.
-   [`trace_metadata`][agents.run.RunConfig.trace_metadata]: Metadata to include on all traces.

##### Tool execution, approval, and tool error behavior

-   [`tool_execution`][agents.run.RunConfig.tool_execution]: Configure SDK-side execution behavior for local tool calls, such as limiting how many local function tool calls run at once.
-   [`tool_not_found_behavior`][agents.run.RunConfig.tool_not_found_behavior]: Configure how the runner handles model-emitted function tool calls whose tool name does not match any function tool available to the current agent. The default raises `ModelBehaviorError`; opt in to return a model-visible error output instead.
-   [`tool_name_collision_policy`][agents.run.RunConfig.tool_name_collision_policy]: Configure how the runner handles unnamespaced function-tool and handoff names that collide. The default, `"warn"`, logs an actionable warning and exposes only the current dispatch winner; `"error"` raises `UserError` before the model is called. Strict validation for namespaced and deferred-loading tools is unchanged.
-   [`tool_error_formatter`][agents.run.RunConfig.tool_error_formatter]: Customize model-visible tool error messages, such as approval rejections and opt-in tool-not-found outputs.

Nested handoffs are available as an opt-in beta. Enable ordered transcript compaction by passing `RunConfig(nest_handoff_history=True)` or set `handoff(..., nest_handoff_history=True)` to turn it on for a specific handoff. The built-in mapper places generated assistant summary segments around lossless message items instead of collapsing the whole transcript into one message. If you prefer to keep the raw transcript (the default), leave the flag unset or provide a `handoff_input_filter` (or `handoff_history_mapper`) that forwards the conversation exactly as you need. To change the wrapper text used in generated summary segments without writing a custom mapper, call [`set_conversation_history_wrappers`][agents.handoffs.set_conversation_history_wrappers] (and [`reset_conversation_history_wrappers`][agents.handoffs.reset_conversation_history_wrappers] to restore the defaults).

#### Run config details

##### `tool_execution`

Use `tool_execution` when you want to configure SDK-side behavior for local function tools, such as limiting local function-tool concurrency for a run.

```python
from agents import Agent, RunConfig, Runner, ToolExecutionConfig

agent = Agent(name="Assistant", tools=[...])

result = await Runner.run(
    agent,
    "Run the required tool calls.",
    run_config=RunConfig(
        tool_execution=ToolExecutionConfig(
            max_function_tool_concurrency=2,
            pre_approval_tool_input_guardrails=True,
        ),
    ),
)
```

`max_function_tool_concurrency=None` preserves the default behavior: when a model emits multiple function tool calls in a turn, the SDK starts all emitted local function tool calls. Set an integer value to cap how many of those local function tool calls run at once.

This is separate from provider-side [`ModelSettings.parallel_tool_calls`][agents.model_settings.ModelSettings.parallel_tool_calls]. `parallel_tool_calls` controls whether the model is allowed to emit multiple tool calls in a single response. `tool_execution.max_function_tool_concurrency` controls how the SDK executes local function tool calls after the model has emitted them.

`pre_approval_tool_input_guardrails=False` preserves the default approval flow: if a function tool needs approval, the run pauses first and the tool input guardrails run only after approval, immediately before execution. Set it to `True` when you want function-tool input guardrails to run before the pending approval interruption is emitted. Calls that pass this pre-approval check still run the same input guardrails again after approval, so time-sensitive checks are revalidated before execution.

##### `tool_not_found_behavior`

By default, if the model emits a function tool call that does not match any function tool available to the current agent, the runner raises `ModelBehaviorError`.

Set `tool_not_found_behavior="return_error_to_model"` when you want the run to remain recoverable. In that mode, the SDK appends a `function_call_output` for the unresolved tool call and runs the model again, so the model can choose an available tool or answer without using that tool.

```python
from agents import Agent, RunConfig, Runner

agent = Agent(name="Assistant", tools=[...])

result = await Runner.run(
    agent,
    "Handle this request with the available tools.",
    run_config=RunConfig(tool_not_found_behavior="return_error_to_model"),
)
```

This option currently applies only to function tool calls that fail tool-name lookup. Other invalid tool payloads continue to use their existing error behavior.

##### `tool_error_formatter`

Use `tool_error_formatter` to customize the message that is returned to the model when the SDK creates a model-visible tool error output.

The formatter receives [`ToolErrorFormatterArgs`][agents.run_config.ToolErrorFormatterArgs] with:

-   `kind`: The error category, such as `"approval_rejected"` or `"tool_not_found"`.
-   `tool_type`: The tool runtime (`"function"`, `"computer"`, `"shell"`, `"apply_patch"`, or `"custom"`).
-   `tool_name`: The tool name.
-   `call_id`: The tool call ID.
-   `default_message`: The SDK's default model-visible message.
-   `run_context`: The active run context wrapper.

Return a string to replace the message, or `None` to use the SDK default.

```python
from agents import Agent, RunConfig, Runner, ToolErrorFormatterArgs


def format_rejection(args: ToolErrorFormatterArgs[None]) -> str | None:
    if args.kind == "approval_rejected":
        return (
            f"Tool call '{args.tool_name}' was rejected by a human reviewer. "
            "Ask for confirmation or propose a safer alternative."
        )
    if args.kind == "tool_not_found":
        return f"Tool '{args.tool_name}' is not available. Choose one of the listed tools."
    return None


agent = Agent(name="Assistant")
result = Runner.run_sync(
    agent,
    "Please delete the production database.",
    run_config=RunConfig(tool_error_formatter=format_rejection),
)
```

##### `reasoning_item_id_policy`

`reasoning_item_id_policy` controls how reasoning items are converted into next-turn model input when the runner carries history forward (for example, when using `RunResult.to_input_list()` or session-backed runs).

-   `None` or `"preserve"` (default): Keep reasoning item IDs.
-   `"omit"`: Strip reasoning item IDs from the generated next-turn input.

Use `"omit"` primarily as an opt-in mitigation for a class of Responses API 400 errors where a reasoning item is sent with an `id` but without the required following item (for example, `Item 'rs_...' of type 'reasoning' was provided without its required following item.`).

This can happen in multi-turn agent runs when the SDK constructs follow-up input from prior outputs (including session persistence, server-managed conversation deltas, streamed/non-streamed follow-up turns, and resume paths) and a reasoning item ID is preserved but the provider requires that ID to remain paired with its corresponding following item.

Setting `reasoning_item_id_policy="omit"` keeps the reasoning content but strips the reasoning item `id`, which avoids triggering that API invariant in SDK-generated follow-up inputs.

Scope notes:

-   This only changes reasoning items generated/forwarded by the SDK when it builds follow-up input.
-   It does not rewrite user-supplied initial input items.
-   `call_model_input_filter` can still intentionally reintroduce reasoning IDs after this policy is applied.

## Persistent reasoning

Use [persistent reasoning](https://developers.openai.com/api/docs/guides/persistent-reasoning) for tasks that can take many attempts. The [agent loop](#the-agent-loop) already lets the model call tools repeatedly. With persistent reasoning, the model can manage its time across those calls. Give the agent a way to check each change and tell it when to stop.

| Task | How the agent checks its work |
| --- | --- |
| Migrate an API client | Update one package at a time. Run its tests, then run the full suite to find callers that still use the old API. |
| Fix a checkout bug | Reproduce the failure on a test site. After each fix, retry checkout in a desktop and a mobile browser. |
| Reconcile two reports | Match records by ID, investigate differences, and list any entries that still don't match. |

If time runs out, the runner can return a **checkpoint**. You can save the unfinished run and give the agent more time without starting over. If you only need a reminder at a specific time, [schedule a wait](human_in_the_loop.md#resume-a-run-on-a-timer).

Persistent reasoning is in beta on the Responses API. Before you run the example, [set your API key](quickstart.md#set-an-openai-api-key) and set [`OPENAI_DEFAULT_MODEL`](models/index.md#default-model) to a supported model such as `gpt-6.3-astra`. Use `openai` 3.67.0 or another version of the Python client that includes `ResponseReasoningDeadline`.

Set `reasoning.experimental.persistent.deadline` to `"24h"`, the only supported value. Leave `reasoning.effort` unset. The SDK adds the hosted `clock` tool and requests encrypted reasoning for later calls. See [which settings you can combine](models/index.md#reasoning-deadlines).

### Migrate an API client

An export job calls `fetch()` to get a list of users. After an API change, `fetch()` returns a dictionary with two keys, `items` and `next_cursor`. The old code now loops over the keys, so `user["id"]` raises a `TypeError`.

The script runs two regression tests and sends the failures to the agent. The agent can call the `run_tests` [function tool](tools.md#function-tools) after each edit. In this example, the second test catches a fix that silently drops users.

| What `export_ids` does | One page | Two pages |
| --- | --- | --- |
| Loops over `fetch()` | `TypeError` | `TypeError` |
| Reads `fetch()["items"]` | Passes | Returns `[101]` instead of `[101, 102]`. |
| Passes `next_cursor` to `fetch()` until the cursor is `None` | Passes | Passes |

The agent might fix both failures on its first try. If the runner returns a checkpoint after the second test fails, the saved run includes the proposed code and the test report. The agent can use both to decide what to change next.

Start Docker and install the SDK with [Docker support](sandbox/clients.md#local-clients). The tool tests each version in a fresh container with networking disabled. It uses sample data and leaves your project files alone.

```bash
pip install "openai-agents[docker]"
docker pull python:3.14-slim
```

Save the following helper as `export_tests.py`. It prints each version of the function and sends the test report to the agent. If the code keeps fetching the same page, the tool can report a timeout after 10 seconds. The agent can try another edit within the same reasoning deadline.

The 10-second timeout does not limit how much output a test can produce. Inside the container, the helper runs the tests as the unprivileged `nobody` user and discards standard output. It sends the host the exit code and the last 16 KiB of standard error, where `unittest` writes its summary. If the helper omits earlier text, it adds a note. Check the summary to confirm that both tests ran.

??? example "Test helper and regression tests (export_tests.py)"

    ```python
    from contextlib import closing

    from docker import from_env  # type: ignore[import-untyped]

    from agents.sandbox import ExecTimeoutError, Manifest
    from agents.sandbox.entries import File
    from agents.sandbox.sandboxes.docker import DockerSandboxClient, DockerSandboxClientOptions

    original = """def export_ids(fetch):
        return [user["id"] for user in fetch()]
    """

    tests = """import unittest
    from export import export_ids


    class ExportTests(unittest.TestCase):
        def test_one_page(self):
            def fetch(cursor=None):
                return {"items": [{"id": 101}], "next_cursor": None}

            self.assertEqual(export_ids(fetch), [101])

        def test_two_pages(self):
            pages = {
                None: {"items": [{"id": 101}], "next_cursor": "abc"},
                "abc": {"items": [{"id": 102}], "next_cursor": None},
            }
            self.assertEqual(export_ids(lambda cursor=None: pages[cursor]), [101, 102])
    """

    test_runner = """import array
    import fcntl
    import select
    import signal
    import subprocess
    import sys
    import termios

    limit = 16 * 1024
    report = b""
    omitted = False
    with subprocess.Popen(
        [sys.executable, "-m", "unittest", "-v"],
        user="nobody",
        group="nogroup",
        extra_groups=[],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        bufsize=0,
    ) as tests:
        remaining = None
        while remaining != 0:
            if remaining is None:
                if tests.poll() is not None:
                    # Drain only the queued bytes. A background process may keep writing.
                    queued = array.array("i", [0])
                    fcntl.ioctl(tests.stderr, termios.FIONREAD, queued)
                    remaining = queued[0]
                elif not select.select([tests.stderr], [], [], 0.1)[0]:
                    continue
            chunk = tests.stderr.read(limit if remaining is None else min(limit, remaining))
            if not chunk:
                break
            if remaining is not None:
                remaining -= len(chunk)
            report += chunk
            if len(report) > limit:
                omitted = True
                report = report[-limit:]

    if omitted:
        print("[Earlier test output omitted]", file=sys.stderr)
    sys.stderr.buffer.write(report)
    status = tests.returncode
    if status < 0:
        print(signal.strsignal(-status), file=sys.stderr)
        sys.exit(128 - status)
    sys.exit(status)
    """


    async def run_tests(source: str) -> str:
        """Run both tests against the complete source of export.py."""
        manifest = Manifest(
            entries={
                "export.py": File(content=source.encode()),
                "test_export.py": File(content=tests.encode()),
            }
        )
        with closing(from_env()) as docker:
            client = DockerSandboxClient(docker)
            session = await client.create(
                manifest=manifest,
                options=DockerSandboxClientOptions(image="python:3.14-slim", network_mode="none"),
            )
            try:
                async with session:
                    try:
                        result = await session.exec("python", "-I", "-c", test_runner, timeout=10)
                    except ExecTimeoutError:
                        report = "Tests timed out after 10 seconds. Check that the cursor advances."
                    else:
                        output = result.stderr.decode(errors="replace")
                        report = f"Exit code {result.exit_code}\n{output}"
            finally:
                await client.delete(session)
        print(source, report, sep="\n")
        return report
    ```

### Start a run and renew the deadline once

This example can finish in a few turns. A migration across many packages may need more time. The 24-hour deadline includes time spent waiting for tools. A step in progress can finish after the deadline. Your client, proxy, or [model-call timeout](models/index.md#model-call-timeouts) can end a request sooner.

Each turn counts toward `max_turns` (10 by default), even if the model only reports progress. Renewing the deadline keeps the original turn count and limit. A longer run can cost more.

Save this script as `migration.py` next to `export_tests.py`. The script allows 12 model turns in total and at most one renewal. It keeps the checkpoint in memory.

```python
import asyncio

from export_tests import original, run_tests

from agents import Agent, ModelSettings, OpenAIResponsesModel, Runner, RunState
from agents.decorators import tool


async def migration_task() -> str:
    failures = await run_tests(original)
    return f"""Migrate export_ids(fetch) to the new API. fetch(cursor=None) returns
a page with items and next_cursor. Keep every user ID in the original order.
Call run_tests with the full source after each edit. Use the failures to guide
your next change. When both tests pass, summarize the fix. If you get stuck,
report the remaining failure.

Original export.py:
{original}
Test results:
{failures}"""


def make_agent() -> Agent:
    return Agent(
        name="Migration assistant",
        tools=[tool(run_tests)],
        model_settings=ModelSettings(
            reasoning={"experimental": {"persistent": {"deadline": "24h"}}},
        ),
    )


async def migrate():
    task = await migration_task()
    result = await Runner.run(make_agent(), task, max_turns=12)
    if result.checkpoint_reason == "reasoning_deadline_exceeded":
        saved = result.to_state().to_string()

        # Another process can start here with the same agent definition.
        agent = make_agent()
        state = await RunState.from_string(agent, saved)
        if state.has_remaining_turns:
            state.add_input([OpenAIResponsesModel.persistent_reasoning_update()])
            result = await Runner.run(agent, state)
    return result


if __name__ == "__main__":
    result = asyncio.run(migrate())
    if result.checkpoint_reason or result.interruptions:
        saved_state = result.to_state().to_string()
        print("The run paused for review.")
    else:
        print(result.final_output)
```

Run `python migration.py`. The first report shows two errors. Look for `Ran 2 tests` and `OK` below the version that passes. Review that code before you use it. If the run pauses again or has no turns left at the deadline, the script prints a pause message.

To try a renewal without Docker, an API key, or a 24-hour wait, run the [reasoning deadlines example](https://github.com/openai/openai-agents-python/blob/main/examples/agent_patterns/reasoning_deadlines.py) from the repository root.

```bash
uv run python examples/agent_patterns/reasoning_deadlines.py
```

The example simulates a deadline and resumes a report review. It prints a shortfall of 30 units. Pass `max_renewals=0` to the example's `main()` to see the pause instead. Your app decides how many renewals to allow.

### Resume in another process

When `result.checkpoint_reason` is `"reasoning_deadline_exceeded"`, the model has paused. `result.final_output` is `None` and `result.interruptions` is empty. For a [streamed run](streaming.md#streaming-and-reasoning-deadlines), finish reading the stream first.

1. Save `result.to_state().to_string()` in [trusted server storage](human_in_the_loop.md#keep-approval-state-on-the-server). A session or `previous_response_id` alone can't restore the turn count.
2. Let one process claim the checkpoint. Make sure it uses a [compatible SDK version](human_in_the_loop.md#versioning-pending-tasks). Restore the state with `RunState.from_string()` and the same agent definition, including instructions, tools, and deadline.
3. Check `state.has_remaining_turns`. If the deadline expired on the last turn, keep the checkpoint for review. If turns remain, record the renewal attempt and previous deadline before sending the request.
4. Stage a [configuration update][agents.models.openai_responses.OpenAIResponsesModel.persistent_reasoning_update] with `state.add_input()`. Setting `"24h"` on the agent keeps the same deadline. The update requests another 24 hours.
5. Pass the state to `Runner.run()` or `Runner.run_streamed()` with the original guardrails, hooks, and [session](sessions/index.md#resuming-interrupted-runs-with-the-same-session). The runner checks the update with the [input guardrails](guardrails.md#input-guardrails) before sending it. Check the [new result](results.md#final-output) before showing an answer.

The OpenAI Responses model requires a fresh renewal for each expired deadline. An update from an earlier turn or a user message alone won't resume the run. If you use [`call_model_input_filter`](#call-model-input-filter), preserve the new `configuration_update` in the outgoing input. If the filter removes it, the runner raises `UserError` before dispatch. Check `state.pending_input` and correct the filter before retrying.

If the model asks to keep working with `end_turn=False` on the last turn, the runner raises [`MaxTurnsExceeded`][agents.exceptions.MaxTurnsExceeded] by default.

### Check whether a renewal succeeded

Before a second renewal, check that the service extended the deadline. The [reasoning deadlines example](https://github.com/openai/openai-agents-python/blob/main/examples/agent_patterns/reasoning_deadlines.py) looks in `result.raw_responses` for a `reasoning_deadline` item with `reason="updated"` and a different `deadline`. After [compaction](models/index.md#advanced-openai-responses-settings), the API can send `reason="activated"` with the same deadline. That doesn't grant more time.

If a request times out, you may have no result to inspect. Keep the attempt on record. Don't send another renewal until you know what happened to the previous request.

!!! warning "A tool finishes after the deadline"

    You can only use the renewal code above if the runner returns a checkpoint. If you send a tool result alone after the deadline, the API can return HTTP 400 before you get a checkpoint. To continue that turn through the Responses API, send the tool result followed by a `configuration_update` in the same request. See [Handle an expired deadline](https://developers.openai.com/api/docs/guides/persistent-reasoning#handle-an-expired-deadline).

## State and conversation management

### Choose a memory strategy

There are four common ways to carry state into the next turn:

| Strategy | Where state lives | Best for | What you pass on the next turn |
| --- | --- | --- | --- |
| `result.to_input_list()` | Your app memory | Small chat loops where you choose which history to send, with any provider | The list from `result.to_input_list()` plus the next user message |
| `session` | Your storage plus the SDK | Persistent chat state, resumable runs, custom stores | The same `session` instance or another instance pointed at the same store |
| `conversation_id` | OpenAI Conversations API | A named server-side conversation you want to share across workers or services | The same `conversation_id` plus only the new user turn |
| `previous_response_id` | OpenAI Responses API | Lightweight server-managed continuation without creating a conversation resource | `result.last_response_id` plus only the new user turn |

`result.to_input_list()` and `session` are client-managed. `conversation_id` and `previous_response_id` are OpenAI-managed and only apply when you are using the OpenAI Responses API. In most applications, pick one persistence strategy per conversation. Mixing client-managed history with OpenAI-managed state can duplicate context unless you are deliberately reconciling both layers.

!!! note

    Session persistence cannot be combined with server-managed conversation settings
    (`conversation_id`, `previous_response_id`, or `auto_previous_response_id`) in the
    same run. Choose one approach per call.

### Send input to an active run

Suppose a user asks for a meeting announcement, then changes the time while the agent is writing. Pass a [`RunInputQueue`](ref/run_input_queue/in_memory.md) to the runner so the user can correct the time without starting a second run. You can use the queue with `Runner.run()` or `Runner.run_streamed()` without enabling persistent reasoning.

| What the user wants | What to call | What happens |
| --- | --- | --- |
| Add a detail | `updates.add_input("Include Room 2.")` | The current request can finish. The runner can send the follow-up on the next model call, even after an answer. |
| Correct a mistake | `updates.steer("Start at 7 PM instead.")` | The runner interrupts an open request if it can safely repeat it. Otherwise, it queues the correction. |
| Stop after the current turn | [`result.cancel(mode="after_turn")`](streaming.md#cancel-streaming-after-the-current-turn) | The streamed run stops after the turn. Check the queue for messages the runner didn't take. |

Use `RunInputQueue` (also called `InMemoryRunInputQueue`) for a single event loop. For a web server and a separate agent worker, [use a remote queue](#send-input-from-another-process). With the default `RunConfig.input_queue=None`, the runner doesn't check a queue.

Create a queue for one active run. An input handler on the same event loop can call either queue method as soon as `Runner.run_streamed()` returns. Both methods take a string and return immediately. This example uses your [OpenAI API key](quickstart.md#set-an-openai-api-key).

```python
import asyncio

from agents import Agent, RunInputQueue, Runner


async def main():
    updates = RunInputQueue()
    result = Runner.run_streamed(
        Agent(name="Editor"),
        "Announce that book club starts at 6 PM.",
        run_config={"input_queue": updates},
    )

    # Simulate a correction from the user.
    updates.steer("Start at 7 PM instead.")
    async for _event in result.stream_events():
        pass

    if result.checkpoint_reason or result.interruptions:
        print("The run paused for review.")
    else:
        print(result.final_output)


if __name__ == "__main__":
    asyncio.run(main())
```

In this example, you call `updates.steer()` after `Runner.run_streamed()` returns and before the runner sends the first model request. The run is already active, so the runner includes both messages in that request. The runner can also include a correction received during `on_llm_start` in the same turn. Calling `updates.steer()` before starting the run only queues the correction. The agent can call a tool before the model sees the correction.

If the model needs the correction on the first request, include it in the initial input. If all queued messages belong in the initial input, call `updates.take_pending_input()` before starting the run and append each returned string as a user message. Copying `updates.pending_input` leaves the messages in the queue, so the model can receive them twice.

Once the runner sends a request, it counts toward `max_turns` even if steering interrupts it. Retries share that turn. A provider can charge for an interrupted request without reporting token usage.

Steering never stops a tool that has started. With hosted tools or a mutable conversation, the runner can queue the correction to avoid repeating work.

After a [handoff](handoffs.md), the receiving agent can see the follow-up. Its [input guardrails](guardrails.md#input-guardrails-for-live-messages) check the new messages. Nested [agents used as tools](agents.md#manager-agents-as-tools) don't inherit the queue.

Check who can send messages and limit each sender's rate. The queue holds up to 64 pending messages and 64 KiB of UTF-8 text in total. Messages awaiting a model response still count. If a message would exceed either limit, both methods raise `UserError` before adding it or interrupting the request.

To try `add_input()` without an API key, run the [live input example](https://github.com/openai/openai-agents-python/blob/main/examples/agent_patterns/live_input.py) from the repository root.

```bash
uv run python examples/agent_patterns/live_input.py
```

The example adds a room as the first answer arrives. The end hook runs twice. The app prints only the last answer, which includes Room 2.

#### Keep messages when a run stops

The in-memory queue lives in your process. `RunState` doesn't save messages still in the queue. If a process can restart, save user messages in your app before queuing them. Track which messages the agent has already received so you can avoid sending them twice.

Check `updates.pending_input` after the run stops, even if you got a final answer. It returns a copy of the messages the runner hasn't taken. For example, the agent can answer on its last turn and leave a follow-up in the queue. Save that message for the next user turn.

If the run paused, you can pass the same queue when you resume. To transfer messages to another worker, call `updates.take_pending_input()` after the run stops. It removes and returns the messages in order. Calling it during an active run raises `UserError`.

For a reasoning deadline, call `state = result.to_state()` and check `state.has_remaining_turns`. If turns remain and you want to renew, call `state.add_input([OpenAIResponsesModel.persistent_reasoning_update()])` first. Then [call `state.add_input(text)`](results.md#add-input-before-resuming) for each message. Preserve any input already in `state.pending_input`. Keep the messages until you save the updated state.

For an approval, check whether the tool result can end the run. If it can, `state.add_input()` can raise `UserError` even with turns left. Keep the message separately for the next user turn. Adding input never approves a tool.

### Send input from another process

Use a remote queue when the process receiving a user's correction differs from the one running the agent. The runner and sender each open the same store with the same application-generated `run_id`. Authorize access to the tenant and run before sharing the key. Give each new run a unique ID and keep that ID across pauses.

| Where the processes run | Queue | How the runner notices a correction |
| --- | --- | --- |
| On one machine | [`SQLiteRunInputQueue`](ref/run_input_queue/sqlite.md) with a shared local file | Polls every 0.1 seconds by default. Keep the database off network filesystems. |
| Across machines | [`RedisRunInputQueue`](ref/run_input_queue/redis.md) with an async Redis client | Uses Pub/Sub with a five-second fallback check. Set `notification_mode="polling"` to poll every 0.1 seconds instead. |

Both backends accept `poll_interval` in seconds. Follow-ups wait for an eligible turn boundary. A correction can interrupt a request only if the runner notices it in time and can safely repeat the request.

#### Stream with a single consumer

Pass the receiver to `RunConfig(input_queue=...)`. `Runner.run()` and `Runner.run_sync()` acquire and release the queue automatically. For streaming, enter `consumer()` **before** starting the run and drain the stream inside that scope. Wait for cleanup to finish before publishing an answer.

```python
from agents import RunConfig, Runner
from agents.run_input_queue.sqlite import SQLiteRunInputQueue


async def announce(agent, run_id, db_path):
    queue = SQLiteRunInputQueue(run_id, db_path=db_path)
    async with queue.consumer():
        stream = Runner.run_streamed(
            agent,
            "Announce that book club starts at 6 PM.",
            run_config=RunConfig(input_queue=queue),
        )
        async for event in stream.stream_events():
            print(event.type)
    return stream
```

In the sending process, await `add_input()` or `steer()`. Only the runner acquires the consumer. Generate and save a message ID before the first attempt if you might retry.

```python
from agents.run_input_queue.sqlite import SQLiteRunInputQueue


async def correct_time(run_id, db_path, message_id):
    sender = SQLiteRunInputQueue(run_id, db_path=db_path)
    return await sender.steer("Start at 7 PM instead.", message_id=message_id)
```

The returned ID confirms that the queue accepted the message. The run may still finish before reading it. Retry the same operation with the same text and ID (1 to 128 UTF-8 bytes). The queue checks outstanding messages and the last 256 settled IDs for duplicates. Use a new ID for a separate submission, even if the text is identical. Both methods share the limit of 64 outstanding messages and 64 KiB of text.

For Redis, install `openai-agents[redis]`. Create a binary `redis.asyncio.Redis` client with `decode_responses=False`, a bounded socket timeout and `retry=Retry(NoBackoff(), 0)`. Pass the client to `RedisRunInputQueue(run_id, redis_client=client)`. Automatic retries can hide a successful write if the reply is lost. Keep the client open through cleanup and reserve an extra connection for each subscription. Protect queue data like conversation history and prevent eviction or expiry while workers can still use the key.

Run `uv run python -m examples.run_input_queue.sqlite_queue` from the repository root to try both runner modes with a separate sender and no API key. The [queue examples](https://github.com/openai/openai-agents-python/tree/main/examples/run_input_queue) also show Redis client setup and how to implement a custom [`RemoteRunInputQueue`](ref/run_input_queue/remote.md) with consistent reads and conditional writes.

#### Resume or recover a remote queue

Save the queue key alongside the paused `RunState` and reopen the same queue on resume. Unread messages stay outside the checkpoint. Inspect `await queue.get_pending_input()` for ordered `RunInputMessage` objects. Check session history and staged input before retrying because the session can already contain a message when model dispatch fails.

To transfer unread messages to a checkpoint, exclude competing consumers. Check [whether the state accepts input](results.md#add-input-before-resuming), stage each message's `text` in order, then durably save the state and the ordered message IDs together. Only then call `await queue.confirm_transfer(ids)`. A crash after a destructive `await queue.take_pending_input()` can lose messages.

A crashed worker's ownership doesn't expire automatically. Stop the old worker before recovery. Have an authorized operator inspect `snapshot = await queue.inspect_recovery()` and reconcile every message in `snapshot.applying` against saved state, session history and records of tool effects. Call `await queue.recover(generation=snapshot.generation, revision=snapshot.revision, dispositions=decisions)` only when every ID has a known outcome. Map untouched IDs to `"retry"` and transferred IDs to `"settle"`. Leave uncertain outcomes blocked.

If a drain or result transfer is interrupted, check `queue.interrupted_transfer` on the same instance before discarding it. Reconcile those IDs against storage to avoid duplicates. The [queue recovery guide](https://github.com/openai/openai-agents-python/tree/main/examples/run_input_queue#resume-and-recover) describes which records survive a process restart.

### Conversations/chat threads

By default, a run represents one turn in a chat conversation. Several agents and model calls can contribute to that turn. For example:

1. User turn: user enters text
2. Runner run: first agent calls LLM, runs tools, does a handoff to a second agent, second agent runs more tools, and then produces an output.

At the end of the agent run, you can choose what to show to the user. For example, you might show the user every new item generated by the agents, or just the final output. Either way, the user might then ask a followup question, in which case you can call the run method again.

#### Manual conversation management

You can manually manage conversation history using the [`RunResultBase.to_input_list()`][agents.result.RunResultBase.to_input_list] method to get the inputs for the next turn:

```python
from agents import Agent, Runner, trace


async def main():
    agent = Agent(name="Assistant", instructions="Reply very concisely.")

    thread_id = "thread_123"  # Example thread ID
    with trace(workflow_name="Conversation", group_id=thread_id):
        # First turn
        result = await Runner.run(agent, "What city is the Golden Gate Bridge in?")
        print(result.final_output)
        # San Francisco

        # Second turn
        new_input = result.to_input_list() + [{"role": "user", "content": "What state is it in?"}]
        result = await Runner.run(agent, new_input)
        print(result.final_output)
        # California
```

Treat earlier tool calls as a record of what the agent requested. `to_input_list()` can preserve a function call's `id`. If the Responses API has stored that item, it can use the ID to retrieve the original call. Editing `arguments` in your local copy does not update the stored call.

For example, suppose a tool displayed an order form with a quantity of one. The user changed the quantity to three and submitted the form. [Append the new information](https://developers.openai.com/api/docs/guides/keep-prefix-unchanged) as a user message. This example uses the `agent` and `result` from the run that displayed the form.

```python
from agents import Runner

history = result.to_input_list()
history.append({"role": "user", "content": "I changed the quantity to 3."})
result = await Runner.run(agent, history)
```

With a [session](sessions/index.md), pass just the new message and the same session to the runner.

#### Automatic conversation management with sessions

For a simpler approach, you can use [Sessions](sessions/index.md) to automatically handle conversation history without manually calling `.to_input_list()`:

```python
from agents import Agent, Runner, SQLiteSession, trace


async def main():
    agent = Agent(name="Assistant", instructions="Reply very concisely.")

    # Create session instance
    session = SQLiteSession("conversation_123")

    thread_id = "thread_123"  # Example thread ID
    with trace(workflow_name="Conversation", group_id=thread_id):
        # First turn
        result = await Runner.run(agent, "What city is the Golden Gate Bridge in?", session=session)
        print(result.final_output)
        # San Francisco

        # Second turn - agent automatically remembers previous context
        result = await Runner.run(agent, "What state is it in?", session=session)
        print(result.final_output)
        # California
```

Sessions automatically:

-   Retrieves conversation history before each run
-   Stores new messages after each run
-   Maintains separate conversations for different session IDs

See the [Sessions documentation](sessions/index.md) for more details.


#### Server-managed conversations

You can also let the OpenAI conversation state feature manage conversation state on the server side, instead of handling it locally with `to_input_list()` or `Sessions`. This allows you to preserve conversation history without manually resending all past messages. With either server-managed approach below, pass only the new turn's input on each request and reuse the saved ID. See the [OpenAI Conversation state guide](https://platform.openai.com/docs/guides/conversation-state?api-mode=responses) for more details.

OpenAI provides two ways to track state across turns:

##### 1. Using `conversation_id`

You first create a conversation using the OpenAI Conversations API and then reuse its ID for every subsequent call:

```python
from agents import Agent, Runner
from openai import AsyncOpenAI

client = AsyncOpenAI()


async def main():
    agent = Agent(name="Assistant", instructions="Reply very concisely.")

    # Create a server-managed conversation
    conversation = await client.conversations.create()
    conv_id = conversation.id

    while True:
        user_input = input("You: ")
        result = await Runner.run(agent, user_input, conversation_id=conv_id)
        print(f"Assistant: {result.final_output}")
```

##### 2. Using `previous_response_id`

Another option is **response chaining**, where each turn links explicitly to the response ID from the previous turn.

```python
from agents import Agent, Runner


async def main():
    agent = Agent(name="Assistant", instructions="Reply very concisely.")

    previous_response_id = None

    while True:
        user_input = input("You: ")

        # Setting auto_previous_response_id=True enables response chaining automatically
        # for the first turn, even when there's no actual previous response ID yet.
        result = await Runner.run(
            agent,
            user_input,
            previous_response_id=previous_response_id,
            auto_previous_response_id=True,
        )
        previous_response_id = result.last_response_id
        print(f"Assistant: {result.final_output}")
```

If a run pauses for approval and you resume from a [`RunState`][agents.run_state.RunState], the SDK keeps the saved `conversation_id` / `previous_response_id` / `auto_previous_response_id` settings so the resumed turn continues in the same server-managed conversation.

`conversation_id` and `previous_response_id` are mutually exclusive. Use `conversation_id` when you want a named conversation resource that can be shared across systems. Use `previous_response_id` when you want the lightest Responses API continuation primitive from one turn to the next.

!!! note

    The SDK automatically retries `conversation_locked` errors with backoff. In server-managed
    conversation runs, it rewinds the internal conversation-tracker input before retrying so the
    same prepared items can be resent cleanly.

    In local session-based runs (which cannot be combined with `conversation_id`,
    `previous_response_id`, or `auto_previous_response_id`), the SDK also performs a best-effort
    rollback of recently persisted input items to reduce duplicate history entries after a retry.

    This compatibility retry happens even if you do not configure `ModelSettings.retry`. For
    broader opt-in retry behavior on model requests, see [Runner-managed retries](models/index.md#runner-managed-retries).

## Hooks and customization

### Call model input filter

Use `call_model_input_filter` to edit the model input right before the model call. The hook receives the current agent, context, and the combined input items (including session history when present) and returns a new `ModelInputData`.

The return value must be a [`ModelInputData`][agents.run.ModelInputData] object. Its `input` field is required and must be a list of input items. Returning any other shape raises a `UserError`.

```python
from agents import Agent, Runner, RunConfig
from agents.run import CallModelData, ModelInputData


def drop_old_messages(data: CallModelData[None]) -> ModelInputData:
    # Trim only histories made of user and assistant messages.
    items = data.model_data.input
    if all(
        item.get("type") in (None, "message") and item.get("role") in ("user", "assistant")
        for item in items
    ):
        items = items[-5:]
    return ModelInputData(input=items, instructions=data.model_data.instructions)


agent = Agent(name="Assistant", instructions="Answer concisely.")
result = Runner.run_sync(
    agent,
    "Explain quines",
    run_config=RunConfig(call_model_input_filter=drop_old_messages),
)
```

The example leaves histories with other item types unchanged. Slicing a history that contains tool calls and outputs can keep an output while dropping its call. When filtering those histories, keep each call with its output and preserve any [required reasoning items](https://developers.openai.com/api/docs/guides/reasoning#keeping-reasoning-items-in-context).

The runner passes a copy of the prepared input list to the hook, so you can trim, replace, or reorder it without mutating the caller's original list in place.

If you are using a session, `call_model_input_filter` runs after session history has already been loaded and merged with the current turn. Use [`session_input_callback`][agents.run.RunConfig.session_input_callback] when you want to customize that earlier merge step itself.

If you are using OpenAI server-managed conversation state with `conversation_id`, `previous_response_id`, or `auto_previous_response_id`, the hook runs on the prepared payload for the next Responses API call. That payload may already represent only the new-turn delta rather than a full replay of earlier history. Only the items you return are marked as sent for that server-managed continuation.

Set the hook per run via `run_config` to redact sensitive data, trim long histories, or inject additional system guidance.

## Errors and recovery

### Event loop errors in repeated runs

If a run fails with `Event loop is closed` or `bound to a different event loop`, the HTTP client may have reused a connection from another loop. The server may already have processed the request. Check the outcome before you retry.

When possible, call `asyncio.run()` once and use `await Runner.run(...)` for each prompt on that loop.

If workers need separate loops, create and close an OpenAI client on each loop. This example uses HTTP and reads `OPENAI_API_KEY` from the environment.

```python
import asyncio

from openai import AsyncOpenAI

from agents import Agent, RunConfig, Runner
from agents.models.openai_provider import OpenAIProvider


async def run_batch(prompts):
    async with AsyncOpenAI() as client:
        config = RunConfig(
            model_provider=OpenAIProvider(openai_client=client, use_responses_websocket=False)
        )
        agent = Agent(name="Assistant")
        outputs = []
        for prompt in prompts:
            result = await Runner.run(agent, prompt, run_config=config)
            outputs.append(result.final_output)
        return outputs


if __name__ == "__main__":
    print(asyncio.run(run_batch(["Hello", "Goodbye"])))
```

Call the helper from a synchronous worker.

```python
def run_worker(prompt):
    return asyncio.run(run_batch([prompt]))
```

In an async worker, use `await run_batch(prompts)`. For streaming, finish reading the stream before the client closes.

`RunConfig.model_provider` resolves model names. If you pass an `OpenAIResponsesModel` instance, create it inside the `async with` block and pass it the same client. The provider cannot replace the client on an existing model.

### Inspect completed work after a turn limit

A single model turn can request several tools. The tools can finish even if the agent runs out of turns before it can answer. Check which actions already took place before you retry. For example, a tool might have sent an email even though the agent never confirmed it.

Catch `MaxTurnsExceeded` and inspect the [run details][agents.exceptions.RunErrorDetails] on `exc.run_data`. The `input` field holds the run input. The `new_items` list contains the items the runner collected, including tool calls and their results. This example uses your configured `agent` and collects the outputs in that list.

```python
from agents import MaxTurnsExceeded, Runner, ToolCallOutputItem

try:
    result = await Runner.run(agent, "Look up the order status.", max_turns=1)
except MaxTurnsExceeded as exc:
    if exc.run_data is None:
        raise
    tool_outputs = [
        item.output for item in exc.run_data.new_items if isinstance(item, ToolCallOutputItem)
    ]
```

For a [streaming run](streaming.md), catch the exception around the `async for` loop over `result.stream_events()`. You can also inspect `result.new_items` after the exception. If you use a [session](sessions/index.md), call `await session.get_items()` to read the history it saved. Avoid adding the same items to the session again.

To return a fallback answer when the agent runs out of turns, use a [`"max_turns"` error handler](#error-handlers).

### Error handlers

All `Runner` entry points accept `error_handlers`, a dict keyed by error kind. The supported keys are `"max_turns"`, `"model_refusal"`, and `"invalid_final_output"`. Use them when you want to return a controlled final output instead of ending the run with the corresponding error.

```python
from agents import (
    Agent,
    RunErrorHandlerInput,
    RunErrorHandlerResult,
    Runner,
)

agent = Agent(name="Assistant", instructions="Be concise.")


def on_max_turns(_data: RunErrorHandlerInput[None]) -> RunErrorHandlerResult:
    return RunErrorHandlerResult(
        final_output="I couldn't finish within the turn limit. Please narrow the request.",
        include_in_history=False,
    )


result = Runner.run_sync(
    agent,
    "Analyze this long transcript",
    max_turns=3,
    error_handlers={"max_turns": on_max_turns},
)
print(result.final_output)
```

Use `"invalid_final_output"` when a model message does not validate against the agent's structured `output_type`, or when the model returns no structured final message. The handler can return an application-specific fallback, which the SDK validates against the same `output_type`. It does not retry the model call or replay any tool side effects. Returning `None` declines recovery. Without a fallback, non-empty validation failures continue to raise `ModelBehaviorError`, and empty structured responses retain the existing next-turn behavior.

```python
from pydantic import BaseModel

from agents import Agent, ModelBehaviorError, RunErrorHandlerInput, Runner


class Recipe(BaseModel):
    ingredients: list[str]
    recovered_from_invalid_output: bool = False


def on_invalid_final_output(data: RunErrorHandlerInput[None]) -> Recipe:
    assert isinstance(data.error, ModelBehaviorError)
    return Recipe(ingredients=[], recovered_from_invalid_output=True)


agent = Agent(
    name="Recipe assistant",
    instructions="Return a structured recipe.",
    output_type=Recipe,
)

result = Runner.run_sync(
    agent,
    "Plan tonight's dinner.",
    error_handlers={"invalid_final_output": on_invalid_final_output},
)
print(result.final_output)
```

`RunErrorHandlerResult.include_in_history` defaults to `True`. For a max-turns handler, this appends the synthesized fallback output to conversation history and persists it to the configured session. Set `include_in_history=False` when you want the fallback returned to the caller without adding it to result history or session storage.

Use `"model_refusal"` when a model refusal should produce an application-specific fallback instead of ending the run with `ModelRefusalError`.

```python
from pydantic import BaseModel

from agents import Agent, ModelRefusalError, RunErrorHandlerInput, Runner


class Recipe(BaseModel):
    ingredients: list[str]
    refusal_reason: str | None = None


def on_model_refusal(data: RunErrorHandlerInput[None]) -> Recipe:
    assert isinstance(data.error, ModelRefusalError)
    return Recipe(ingredients=[], refusal_reason=data.error.refusal)


agent = Agent(
    name="Recipe assistant",
    instructions="Return a structured recipe.",
    output_type=Recipe,
)

result = Runner.run_sync(
    agent,
    "Make me something unsafe.",
    error_handlers={"model_refusal": on_model_refusal},
)
print(result.final_output)
```

## Durable execution integrations and human-in-the-loop

For tool approval pause/resume patterns, start with the dedicated [Human-in-the-loop guide](human_in_the_loop.md). The integrations below are for durable orchestration when runs may span long waits, retries, or process restarts.

### Apache Airflow

You can use the Agents SDK [Apache Airflow](https://airflow.apache.org/) integration to run agents as Airflow tasks. Your agents can query warehouses and read files from storage buckets through Airflow connections. On retry, the task can reuse results from completed model and function tool calls. You can review tool calls that need approval in the Airflow UI. See the [Airflow integration guide](https://airflow.apache.org/docs/apache-airflow-providers-common-ai/stable/frameworks/openai_agents.html) for setup and supported versions.

### Dapr

You can use the Agents SDK [Dapr](https://dapr.io) Diagrid integration to run durable, long-running agents that automatically recover from failures and support human-in-the-loop workflows. Dapr is a vendor-neutral, [CNCF](https://cncf.io) workflow orchestrator. Get started with Dapr and OpenAI agents [here](https://docs.diagrid.io/getting-started/quickstarts/ai-agents/?agentframework=openai).

### Temporal

You can use the Agents SDK [Temporal](https://temporal.io/) integration to run durable, long-running workflows, including human-in-the-loop tasks. View a demo of Temporal and the Agents SDK working in action to complete long-running tasks [in this video](https://www.youtube.com/watch?v=fFBZqzT4DD8), and [view docs here](https://github.com/temporalio/sdk-python/tree/main/temporalio/contrib/openai_agents). 

### Restate

You can use the Agents SDK [Restate](https://restate.dev/) integration for lightweight, durable agents, including human approval, handoffs, and session management. The integration requires Restate's single-binary runtime as a dependency, and supports running agents as processes/containers or serverless functions. Read the [overview](https://www.restate.dev/blog/durable-orchestration-for-ai-agents-with-restate-and-openai-sdk) or view the [docs](https://docs.restate.dev/ai) for more details.

### DBOS

You can use the Agents SDK [DBOS](https://dbos.dev/) integration to run reliable agents that preserve progress across failures and restarts. It supports long-running agents, human-in-the-loop workflows, and handoffs. It supports both sync and async methods. The integration requires only a SQLite or Postgres database. View the integration [repo](https://github.com/dbos-inc/dbos-openai-agents) and the [docs](https://docs.dbos.dev/integrations/openai-agents) for more details.

## Exceptions

The SDK raises exceptions in certain cases. The full list is in [`agents.exceptions`][]. As an overview:

-   [`AgentsException`][agents.exceptions.AgentsException]: This is the base class for all exceptions that the SDK raises. It serves as a generic type from which all other specific exceptions are derived.
-   [`MaxTurnsExceeded`][agents.exceptions.MaxTurnsExceeded]: This exception is raised when the agent's run exceeds the `max_turns` limit passed to the `Runner.run`, `Runner.run_sync`, or `Runner.run_streamed` methods. It indicates that the agent could not complete its task within the specified number of agent-loop turns (LLM calls). Set `max_turns=None` to disable the limit.
-   [`ModelTimeoutError`][agents.exceptions.ModelTimeoutError]: This exception is raised when a model-call attempt exceeds [`ModelSettings.timeout`][agents.model_settings.ModelSettings.timeout]. See [Model-call timeouts](models/index.md#model-call-timeouts) for scope and retry behavior.
-   [`ModelBehaviorError`][agents.exceptions.ModelBehaviorError]: This exception occurs when the underlying model (LLM) produces unexpected or invalid outputs. This can include:
    -   Malformed JSON: When the model provides a malformed JSON structure for tool calls or in its direct output, especially if a specific `output_type` is defined.
    -   Unexpected tool-related failures: When the model fails to use tools in an expected manner
    -   `OpenAIResponsesModel` and the Responses path in `AnyLLMModel` raise this exception for failed or incomplete non-streaming responses. The exception includes the status and available details. With [persistent reasoning](#persistent-reasoning), `OpenAIResponsesModel` can return a checkpoint for `reasoning_deadline_exceeded` if the SDK can safely replay the output. A partial tool call or a different cutoff, such as `max_output_tokens`, still raises an error.
-   [`ToolTimeoutError`][agents.exceptions.ToolTimeoutError]: This exception is raised when a function tool call exceeds its configured timeout and the tool uses `timeout_behavior="raise_exception"`.
-   [`UserError`][agents.exceptions.UserError]: This exception is raised when you (the person writing code using the SDK) make an error while using the SDK. This typically results from incorrect code implementation, invalid configuration, or misuse of the SDK's API.
-   [`InputGuardrailTripwireTriggered`][agents.exceptions.InputGuardrailTripwireTriggered], [`OutputGuardrailTripwireTriggered`][agents.exceptions.OutputGuardrailTripwireTriggered]: `InputGuardrailTripwireTriggered` is raised when an input guardrail's conditions are met, and `OutputGuardrailTripwireTriggered` is raised when an output guardrail's conditions are met. Input guardrails check incoming messages before processing, while output guardrails check the agent's final response before delivery.
