# Codex examples

Follow **Install alpha.6** in the [OpenAI Agents SDK release notes](https://github.com/openai/openai-agents-python/releases/tag/v1.0.0-alpha.6). Then try a sandbox workflow or [trace a run offline](#application-workflows).

## Get the examples

The SDK wheel omits the `examples/codex/` directory. Keep your [virtual environment](../../docs/v1/quickstart.md#1-choose-a-python-environment) active, clone the release tag, and enter the repository root.

```sh
git clone --depth 1 --branch v1.0.0-alpha.6 https://github.com/openai/openai-agents-python.git
cd openai-agents-python
```

Run all example commands from this directory using the active environment's `python`.

To check the import, run [`check_install.py`](check_install.py). It prints the location of the Python module.

```sh
python examples/codex/check_install.py
```

Before you run the examples, [check the SDK and Codex versions](../../docs/v1/quickstart.md#3-check-the-installation). Expect SDK `1.0.0a6` and Codex `0.173.0`. These checks work offline.

## Run a sandbox example

Set `OPENAI_API_KEY` and `OPENAI_MODEL` as in the [quickstart](../../docs/v1/quickstart.md#4-set-your-api-key-and-model). Each script makes billable model requests and checks its result.

The local, direct, and resume examples use the Codex CLI that pip installs with the wheel. On Linux they also need user namespaces. The shipping examples need `python3` inside the sandbox.

### Fix a shipping calculation

The [local example](local_single_turn.py) copies a small Python project to a temporary directory. An agent fixes the bug, then the script checks fees below, at, and above $50 in a fresh sandbox.

```sh
python examples/codex/local_single_turn.py
```

To run [the same check on Modal](modal_single_turn.py), [install the `codex-modal` extra](../../native/codex/README.md#install-optional-dependencies) and set `MODAL_TOKEN_ID` and `MODAL_TOKEN_SECRET`. The temporary VM can incur Modal charges.

```sh
python examples/codex/modal_single_turn.py
```

### Stream a second turn

The [two-turn example](direct_multi_turn.py) connects to a local executor over an authenticated loopback connection. The agent finds duplicate orders in a CSV, then removes them and streams its reply. The script checks that three distinct orders remain in their original order.

```sh
python examples/codex/direct_multi_turn.py
```

### Resume after shutdown

The [restart example](resume_after_shutdown.py) saves a JSON checkpoint. A second Python process restores the conversation and applies the same reporting rule to a new CSV in a fresh workspace. Only restore checkpoints you trust.

```sh
python examples/codex/resume_after_shutdown.py
```

## Application workflows

The tracing and live-session scripts work with the release wheel and the matching example checkout.

Run each script in a separate process without an API key. Both use `mock_responses`, which changes process-wide settings and serves scripted model responses locally. Don't run it alongside live sessions.

For a shorter exercise, [check a streamed JSON answer offline](../../docs/v1/results.md#try-json-validation-offline).

For per-call replay on Temporal 1.28.0, see [Use Codex with existing Temporal activities](temporal.md).

### Diagnose a turn that stops producing events

The alpha.6 checkout predates this example. Save [the diagnostics script](https://github.com/openai/openai-agents-python/blob/17a767669be25f935a68bb0481607e5b63e68e18/examples/codex/diagnose_turn.py) as `examples/codex/diagnose_turn.py` in that checkout.

Run the example offline first. It calls a read-only fixture tool, checks a structured answer, and prints progress as JSON lines.

```sh
python examples/codex/diagnose_turn.py
```

To test with your existing local Codex ChatGPT login, use the same Codex home that you used to sign in. Choose a model your account can access. This command makes live requests using your plan's access and usage limits.

```sh
python -I -m openai_agents.codex login
python examples/codex/diagnose_turn.py --chatgpt --model YOUR_MODEL --timeout 120 --heartbeat 10
```

The example uses `ChatGPTProvider` without model request or response hooks, which that provider does not support. It prints elapsed time, the last observed event category, time since that event, and an event count. The `deadline_exceeded` field shows whether the local deadline has passed, including during cleanup. The output omits prompts, answers, tool names and arguments, IDs, and exception messages. These rules cover the example's JSON output; other logs and exception tracebacks need separate review before sharing.

The 120-second deadline is an example application policy. Choose your deadline from the latency your application accepts and the time your tools need. `max_turns` limits model calls; it does not limit elapsed time. The example cancels the turn at the deadline and waits for cleanup, which can take longer. It makes no automatic retry. An interrupted tool may already have performed work, so check its outcome before repeating a real request.

The heartbeat shows that Python can still run while it waits. A quiet stream alone does not identify a network, model, approval, or tool failure. Blocking synchronous work can also prevent the heartbeat from running. Give each asynchronous tool client its own timeout and keep blocking work off the event loop. A local deadline cannot force a non-cooperative tool or remote service to stop.

When reporting a stall, include the SDK, Python, OS, and linked Codex versions, the provider, whether the run used tools or structured output, and the reviewed JSON progress output. State whether interruption finished and whether the issue repeats with the fixture example. Exclude credentials and raw conversation state. For span timing, use [the tracing example below](#trace-a-reviewed-result-offline); public events show what Python observed, not every stage inside the model service.

### Trace a reviewed result offline

In the [tracing example](trace_workflow.py), a manager calls a specialist as a tool, checks its evidence, and writes one accepted answer to a local file. The application limits how long it waits, but that timeout doesn't limit the work the engine can perform.

```sh
python -m pip install opentelemetry-sdk
python examples/codex/trace_workflow.py
```

The script checks the trace in memory without sending it to a collector. It wraps `trace_stream` in a parent span and adds spans for routing, review, and delivery.

- Span timing reflects when Python receives events, including delays from a slow consumer. It can't reconstruct missing native events or child-agent activity.
- The script checks that the trace omits sample inputs and answers. Logs, exceptions, and other telemetry can still contain them.
- In production, configure and shut down the tracer provider and exporter in your application. Check export errors, dropped spans, queue pressure, and backend receipt. A successful flush alone doesn't prove delivery.

### Keep a session with one owner offline

In the [live session example](live_session.py), one process owns the session. One client disconnects during a tool call. A second client reconnects over a trusted local channel and reads the result.

```sh
python examples/codex/live_session.py
```

Expect `Two clients, one tool call.` The owner keeps working when a client disconnects. Reconnecting doesn't transfer the active turn or automatically grant control of it.

In your application, authenticate clients and check their access. If the owner crashes, confirm which actions completed before retrying. To restart Python from a saved checkpoint, try [resume after shutdown](#resume-after-shutdown).

For A2A, MCP, project instructions, and gateway errors, see [Control tool access and handle failures](tool_access.md).
