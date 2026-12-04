# Codex examples

Try a sandbox workflow with the [alpha.3 wheel](../../docs/v1/quickstart.md), or [trace a run offline](#application-workflows) with a development build.

## Get the examples

The scripts in `examples/codex/` come from the `v1-alpha` branch. The release tag and wheel don't include this directory.

Keep the quickstart's virtual environment active. Clone `v1-alpha` and enter the repository root.

```sh
git clone --depth 1 --branch v1-alpha https://github.com/openai/openai-agents-python.git
cd openai-agents-python
```

Run all example commands from this directory using the active environment's `python`.

To check the import, run [`check_install.py`](check_install.py). It prints the location of the Python module.

```sh
python examples/codex/check_install.py
```

To also check the native runtime, run `python -I -m openai_agents.codex`. Expect `0.172.0` with alpha.3. Neither check needs an API key.

## Run a sandbox example

These four scripts work with the alpha.3 wheel. Set `OPENAI_API_KEY` and `OPENAI_MODEL` as in the [quickstart](../../docs/v1/quickstart.md#4-set-your-api-key-and-model). Each script makes billable model requests and checks its result.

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

The two offline scripts below use APIs added after alpha.3. [Build `v1-alpha` from source](../../native/codex/README.md#build-from-source) in a fresh environment. If you already have the checkout, start at the installation step.

Run each script in a separate process without an API key. Both use `mock_responses`, which changes process-wide settings and serves scripted model responses locally. Don't run it alongside live sessions.

For a shorter exercise, [check a streamed JSON answer offline](../../docs/v1/results.md#try-json-validation-offline).

For per-call replay on Temporal 1.28.0, see [Use Codex with existing Temporal activities](temporal.md).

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
