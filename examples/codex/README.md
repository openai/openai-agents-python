# Codex examples

[Install v1](../../native/codex/README.md#install-v1) in a virtual environment, then run these scripts from the repository root. Set `OPENAI_API_KEY` and `OPENAI_MODEL` for the agent examples. They make billable model requests.

| Script | What it checks |
| --- | --- |
| `python examples/codex/check_install.py` | The installed Codex runtime imports. |
| `python examples/codex/local_single_turn.py` | An agent fixes a shipping calculation in a temporary local sandbox. The original check runs again in a fresh command sandbox. |
| `python examples/codex/modal_single_turn.py` | The same fix and check run on a temporary Modal VM. Install the `codex-modal` extra and set `MODAL_TOKEN_ID` and `MODAL_TOKEN_SECRET` first. |
| `python examples/codex/direct_multi_turn.py` | Two turns inspect and clean a CSV through an authenticated loopback exec server. The second turn streams its reply. |
| `python examples/codex/resume_after_shutdown.py` | A second Python process restores a trusted JSON checkpoint and uses the first turn's reporting rule in a new workspace. |

On Linux, the local, direct, and resume examples require user namespaces. They also require the Codex CLI supplied with the wheel. The Modal example creates a VM and can incur Modal charges. Each example uses temporary files or a temporary VM and checks the result before reporting success.

## Application workflows

The examples above exercise released sandbox workflows. The offline examples and integration recipes below use APIs on `v1-alpha`. Use a checkout matching your installed package. Check the imports before running them. If your installation does not provide them, follow [Build from source](../../native/codex/README.md#build-from-source) for that checkout.

```sh
python -c "from openai_agents.codex.testing import mock_responses; from openai_agents.codex.extensions.tracing import trace_stream"
```

For per-call replay on Temporal 1.28.0, see [Use Codex with existing Temporal activities](temporal.md).

### Trace a reviewed result offline

Install `opentelemetry-sdk`, then run the example from the repository root.

```sh
python -m pip install opentelemetry-sdk
python examples/codex/trace_workflow.py
```

A manager calls a specialist as a returning tool, checks the evidence, accepts one final answer, and delivers it locally. The application checks one deliverable and bounds its wait. That limit is not an engine execution budget.

The example wraps `trace_stream` in an application parent span and adds route, review, and delivery spans. It uses an in-memory exporter to verify the metadata and trace structure.

The spans measure when Python observes public stream events, including time spent waiting for the consumer. They do not reveal missing native events or reconstruct child-agent execution. Metadata-only export does not guarantee privacy across the application, exceptions, or other telemetry.

In production, the application owns the tracer provider, exporter configuration, and shutdown lifecycle. Monitor export errors, dropped spans, queue pressure, and backend receipt. A successful flush alone does not prove delivery.

### Keep a session with one owner offline

```sh
python examples/codex/live_session.py
```

One long-lived process owns the live session. Two child clients connect through a trusted local process channel. The first disconnects while a tool is running, and the second obtains the result. The example checks that the tool executes once. The session and active work stay with the owner. Reconnecting a client does not transfer in-flight work or automatically give that client control of the active turn.

Use [resume_after_shutdown.py](resume_after_shutdown.py) when you need to restore a checkpoint in a new process instead. The application must authenticate and authorize clients and reconcile uncertain outcomes after an owner crash.

Both offline scripts use scripted Responses through `mock_responses`. Run each in an isolated process without an API key. They make no live model requests, and the tracing example uses no remote collector. `mock_responses` patches process-wide settings, so do not run it alongside real sessions.

For application integrations with remote agents, MCP tools, project instructions, and gateway failures, see [Control tool access and handle failures](tool_access.md).
