# How the Codex runtime works

Codex runs the agent loop inside your Python process. It sends requests to OpenAI's Responses API by default. Your Python worker runs application tools, and the model usually runs remotely.

<a id="follow-an-order-lookup-through-one-turn"></a>

## One turn of the agent loop

In the [meeting example](index.md#find-a-meeting-time), one turn can include more than one tool call.

1. Codex sends the prompt and the tool's name, description, and input schema to the model. The function body stays in your app.
2. The model can ask for `open_slots(person="Ana")` and `open_slots(person="Ben")`. The SDK runs the Python function for each person.
3. Codex sends the available times back to the model. The model can use them to find the shared slot at 11:00 UTC.

Use `await agent.run(prompt)` for a completed turn or [stream events](streaming.md) during the turn. [`RunResult`](https://openai.github.io/openai-agents-python/beta/v1/ref/codex/result/#openai_agents.codex.result.RunResult) includes the last assistant message's text, if available. It also includes items from the turn, token usage, and a conversation checkpoint.

[Unrolling the Codex agent loop](https://openai.com/index/unrolling-the-codex-agent-loop/) explains how the [Codex core](https://github.com/openai/codex) manages a turn. [Unlocking the Codex harness](https://openai.com/index/unlocking-the-codex-harness/) describes access to that core through the App Server. The Python SDK calls the core in process.

## Set the model call limit

Codex defaults to 10 model calls per run only in alpha.5. [Builds from the `v1-alpha` branch](https://github.com/openai/openai-agents-python/blob/v1-alpha/native/codex/README.md#limit-model-calls) restore the alpha.4 behavior. With `max_turns=None` as the default, Codex can make as many model calls as the task needs. The Classic runner still defaults to 10.

The meeting example above uses two model calls, even though the first asks for two tools. Handoffs share the limit. Each new `run()` or `stream()` starts with a fresh count.

Set `max_turns` on the agent or session method. For example, `await session.run(prompt, max_turns=10)` stops before the 11th model call. On alpha.5, pass `max_turns=None` to remove the limit.

If your app accepts untrusted prompts, set a finite limit. A tool or handoff loop can keep incurring charges.

If the next model call would exceed the limit, the SDK raises `openai_agents.codex.MaxTurnsExceeded` with error code `max_turns_exceeded`. Completed tools may already have changed files or external systems. Check what they did before repeating the task.

## Set agent instructions

Set `instructions` on `Agent` for guidance across turns. Pass each task to `agent.run()`.

In alpha.5, custom instructions replace the Codex base prompt by default. For example, `instructions="Use metric units."` makes that sentence the base prompt. Omit `instructions` or pass `None` to keep the default prompt. Set `instructions=""` to clear the base prompt.

To append instructions to the default prompt, set `instructions_mode="codex"`. In this mode, an empty string keeps the default prompt.

The SDK adapts the [bundled Codex prompts](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/models-manager/models.json) to start with "You are an AI agent." Codex sends permission and skill instructions separately, even if you replace or clear the base prompt.

## Where code runs

The release wheel embeds the Rust Codex core in your Python worker. Choose where the agent can run commands and work with files.

- **No executor.** By default, a new session has no built-in shell or file tools. Python tools still work.
- **Local workspace.** Use `LocalEnvironment` to run commands on your worker. Set `workspace_directory` to the project directory.
- **Connected executor.** Use `Sandbox` to run commands on a [Codex execution server](https://github.com/openai/openai-agents-python/blob/v1-alpha/native/codex/README.md#choose-where-to-run-commands).

Import `LocalEnvironment`, `Sandbox`, and `local_sandbox` from `openai_agents.codex`.

The [shipping example](https://github.com/openai/openai-agents-python/blob/v1-alpha/examples/codex/README.md#fix-a-shipping-calculation) uses `async with local_sandbox(directory) as box` to start a local execution server. Pass the resulting `Sandbox` to `agent.run()` as `environment=box`. The server stops when the block ends.

### Local shell and file permissions

Both `LocalEnvironment` and `local_sandbox()` can run commands that read files outside the workspace. To restrict which files an agent can read, run commands on an isolated host with only the files it needs.

With `LocalEnvironment`, commands normally write only to the workspace and allowed temporary paths. They inherit a limited set of environment variables.

Python tools, approval handlers, and application-started stdio MCP servers run on your worker with its permissions, even when native commands run remotely. Enforce application authorization inside [Python tools](tools.md#approve-or-deny-a-call).

### Investigate a failing test

Prepare a disposable repository copy at `./repo-copy` with its test dependencies installed. The agent can modify that copy and run commands. Keep secrets and valuable files out of it. [Set up the SDK and credentials](quickstart.md), then save this as `investigate.py` outside the copy. Running it makes billable model requests.

```python
import asyncio
import os

from openai_agents import Agent
from openai_agents.codex import LocalEnvironment


async def main():
    agent = Agent(model=os.environ["OPENAI_MODEL"])
    result = await agent.run(
        "Investigate the failing test, fix its cause, and rerun it.",
        environment=LocalEnvironment(workspace_directory="repo-copy"),
    )
    print(result.output_text)


asyncio.run(main())
```

Run `python investigate.py`. Inspect the changes and test output before using the fix. A linked Git worktree can require writes to metadata outside the workspace, so use a disposable repository copy for this example.

For commands and patches, `approval_policy` defaults to `on-request` with an `approval_handler` or `guardian=True`. Otherwise, it defaults to `never`. With `never`, Codex skips approval requests and can still run commands allowed by the execution environment. [Python tools](tools.md#approve-or-deny-a-call) marked `needs_approval=True` require a separate handler decision.

<a id="configure-concurrent-sessions"></a>

### Configure workers and sessions

Sessions in a worker share a Tokio async runtime. Each session has its own history, callbacks and temporary directory for runtime files. To read personal guidance or configuration from `CODEX_HOME` (default `~/.codex`), set `load_user_instructions=True` or `load_config=True` on the agent. With `load_config=True`, Codex also reads settings from trusted local projects.

To select a different personal directory for one session, pass `codex_home=path` to `agent.session()`. Use an existing directory you trust. The same load options apply. Supply the directory again when you resume the session. Saved history can include instructions and skill paths.

Set `OPENAI_API_KEY` and any `OPENAI_BASE_URL` override before opening sessions. Keep the process environment unchanged while sessions run. To set a default endpoint and key for one session, import `ResponsesProvider` from `openai_agents.codex` and pass `provider=ResponsesProvider(base_url=url, api_key=key)` to `agent.session()`. An agent can override that default with its own `provider`. Supply these providers again when reopening the session.

Start forked workers before opening Codex sessions, or use Python's `spawn` multiprocessing context.

## What survives the turn

Use a [session](sessions.md) for follow-up turns. History stays in memory by default. Save `result.state` for a checkpoint, or use session storage to resume by ID.

A checkpoint includes the conversation and the histories of open child agents. It doesn't copy workspace files. Keep checkpoints private. Supply the current agent's tools, approval policy, and environment when resuming by ID.

During a turn, `session.snapshot()` returns the previous checkpoint. To stop an active turn, call `await session.interrupt()`, then await the running task. An interrupted turn raises `RunError` with code `turn_aborted`.

With `storage=`, reopen the session by ID and call `session.snapshot()` before sending another prompt. After a worker crash, the snapshot may be missing the latest actions. Check whether a tool has already changed an external system before retrying it.

Try [reopening a session with SQLite](sessions.md#reopen-a-session-with-sqlite) and see [how each storage option handles interruptions](sessions.md#choose-how-to-continue-later).

## When a turn fails

For the quickstart, check that the script can read `OPENAI_MODEL` and `OPENAI_API_KEY` and that your project can use the model. If you set `OPENAI_BASE_URL`, check the endpoint. The offline installation check doesn't test any of these settings.

`ToolError` is a kind of `RunError`, and both are `EngineError` subclasses. Catch the most specific error first. In the [order lookup example](tools.md#add-an-order-lookup), replace the final two lines of `orders.py` with this block.

```python
from openai_agents.codex import EngineError, RunError, ToolError

try:
    result = asyncio.run(agent.run("When will order A12 arrive?"))
except ToolError:
    raise SystemExit("Tool failed. Check if the action completed.")
except RunError:
    raise SystemExit("Turn failed. Check setup and prior actions.")
except EngineError:
    raise SystemExit("Check the runtime and session setup.")

if result.output_text is None:
    print("The turn ended without a final answer.")
else:
    print(result.output_text)
```

A tool can finish its work and then fail to return a result. Check your application's records before repeating a call. Keep exception messages and tracebacks out of user-facing output because they can include private tool data.

For sessions and streams, put the `async with` block inside `try`. Errors can occur when opening the session, reading events, or waiting for the final result.

## Zero Data Retention

By default, the SDK sends prompts and tool results to OpenAI's Responses API. To use Zero Data Retention (ZDR), obtain OpenAI's approval, enable ZDR for your organization or project, and use [eligible endpoints and features](https://developers.openai.com/api/docs/guides/your-data).

If you host your own Responses-compatible endpoint, set `OPENAI_BASE_URL` and `OPENAI_API_KEY` for that endpoint before opening sessions. Configure retention on your server.

Review application retention separately, including tool data, checkpoints, logs, and traces. For Classic, set `OPENAI_AGENTS_DISABLE_TRACING=1` before startup and keep [Python tracing](https://openai.github.io/openai-agents-python/beta/tracing/) disabled in code. Configure Codex telemetry and application OpenTelemetry exporters separately.
