# How the Codex runtime works

The **Codex harness** runs the agent loop inside your Python process. In v1, `openai_agents.Runner` calls the Rust Codex core to send a request to the model. If the model requests a tool, the harness runs the tool and sends the result back to the model. This repeats until the turn ends.

## Follow an order lookup through one turn

Suppose a customer asks when their order will arrive. Only your application knows how to look up an order. You can give Codex a Python function that does just that. After the [installation check](quickstart.md#3-check-the-installation), set `OPENAI_API_KEY` and `OPENAI_MODEL` as in the [quickstart](quickstart.md#4-run-the-tutor). Save the example as `orders.py` and run `python orders.py`. It uses sample order data and makes billable model requests.

```python
import asyncio
import os

from openai_agents import Agent, Runner
from openai_agents.codex import function_tool


@function_tool
def delivery_date(order_id: str) -> str:
    """Look up the expected delivery date for an order."""
    return {"A12": "Friday"}.get(order_id, "Unknown order")


async def main():
    agent = Agent(
        model=os.environ["OPENAI_MODEL"],
        instructions="Use delivery_date to check the order before you answer.",
        tools=[delivery_date],
    )
    result = await Runner.run(agent, "When will order A12 arrive?")
    print(result.output_text)


if __name__ == "__main__":
    asyncio.run(main())
```

When the model requests the lookup, the turn goes through four steps.

1. **Python starts the turn.** `Runner.run(agent, prompt)` passes the prompt, instructions, and tool definition through a Python binding (PyO3) to the Rust Codex engine in the same process. `agent.run(prompt)` takes the same path.
2. **Codex calls the model.** The model sees the description and argument schema for `delivery_date`. It can request a call with `order_id="A12"`. The function body stays in your application.
3. **Python runs the tool.** The SDK dispatches the call to `delivery_date` on your worker. Codex adds the returned value, `Friday`, to the conversation and sends the next request. A turn can include several tool calls.
4. **Python receives the result.** When the model finishes, the [result](ref/codex/result.md) includes the reply, the items produced during the turn, usage, and a checkpoint. For a live UI, use `agent.stream(prompt)` to receive [events](ref/codex/events.md) as the turn progresses.

In a real application, check that the current user can access the order inside the tool. For a tool that changes an address, you can use `@function_tool(needs_approval=True)` and provide an `approval_handler` on the agent. The [approval handler](ref/codex/approvals.md) decides whether to allow that invocation. Return `False` to deny one call before the tool runs and let the agent continue. See the [tool approval example on the development branch](https://github.com/openai/openai-agents-python/blob/v1-alpha/native/codex/README.md#transform-and-approve-python-tool-calls) for argument normalization and single-call denial.

For the design behind the loop, see [Unrolling the Codex agent loop](https://openai.com/index/unrolling-the-codex-agent-loop/) and [Unlocking the Codex harness](https://openai.com/index/unlocking-the-codex-harness/). The latter describes the App Server, another way to embed the same core. The Python SDK calls the core in process.

## Where code runs

The wheel embeds Codex in your Python worker, so you don't have to start a Codex service or manage a CLI process for each conversation. Sessions in a worker share a Rust async runtime (Tokio). Each session has its own history and callbacks. The model still runs remotely. Commands can use helper processes.

A new session starts without built-in shell or file tools. Pass an [environment](ref/codex/environment.md) to `agent.run()` or `agent.session()` when the task needs them.

| Environment | Where shell commands and file operations run |
| --- | --- |
| Omitted on a new session, or `None` | No built-in shell or file executor. The order lookup above works in this mode. |
| `LocalEnvironment(workspace_directory="./repo")` | On the worker, in the workspace you select. |
| `Sandbox(...)` | On the Codex execution server you connect to. |

Import `LocalEnvironment` and `Sandbox` from `openai_agents.codex`. In all three cases, Python function tools run on your worker with your application's permissions. Your approval handler also runs on the worker. If your application starts a stdio MCP server, choosing a command sandbox does not move that server into the sandbox.

With `LocalEnvironment`, Codex uses a workspace-write permission profile that limits ordinary writes to the selected workspace and permitted temporary paths. Commands can generally read paths outside the workspace. Commands inherit a limited set of core environment variables rather than the worker's full environment.

A linked Git worktree can need writes to Git metadata outside the workspace. Use a disposable repository copy or an executor configured for the required paths. Your application must enforce permissions inside Python functions and choose any additional host isolation it needs. The workspace setting alone does not guarantee containment of the worker.

### Configure concurrent sessions

The SDK creates a separate temporary Codex home for each open session. You do not need to change `CODEX_HOME` for each session. The embedded runtime ignores the inherited Codex home and project configuration files. Configure agents through SDK arguments, and use [session storage](#what-survives-the-turn) to retain conversation history after a session closes.

`OPENAI_API_KEY` and `OPENAI_BASE_URL` are process-wide environment variables. Set them before opening sessions, and leave them unchanged while sessions are running. For simultaneous sessions that need different credentials or endpoints, use separate worker processes.

### Investigate a failing test

Make a disposable copy of your repository at `./repo-copy`. Prepare the test dependencies in that copy. Set `OPENAI_API_KEY` and `OPENAI_MODEL` as in the [quickstart](quickstart.md#4-run-the-tutor), then save this script as `investigate.py` outside the copy. The agent can change files in `./repo-copy` and make billable model requests.

```python
import asyncio
import os

from openai_agents import Agent
from openai_agents.codex import LocalEnvironment


async def main():
    agent = Agent(model=os.environ["OPENAI_MODEL"])
    result = await agent.run(
        "Investigate the failing test, fix the cause, and rerun the test.",
        environment=LocalEnvironment(workspace_directory="./repo-copy"),
    )
    print(result.output_text)


if __name__ == "__main__":
    asyncio.run(main())
```

Run `python investigate.py` from the directory containing `repo-copy`. Codex can give the test output to the model, apply a requested edit, and rerun the test. Inspect the resulting diff and test output before using the changes.

Set `approval_handler` if your application needs to review commands or patches that Codex asks to approve. If you omit `approval_policy`, Codex uses `on-request` when you provide an `approval_handler` or set `guardian=True`. Otherwise, it uses `never`. For native commands and patches, `never` means Codex does not request approval. The `never` policy does not by itself determine whether a command is allowed or blocked.

## What survives the turn

By default, the SDK keeps Codex session history in memory and doesn't retain it after your Python process exits.

Use `agent.run()` for one completed turn or `agent.stream()` for live events. For follow-up turns, keep `async with agent.session() as session` open and use `session.run()` or `session.stream()`. Codex manages the context across turns.

To continue after closing the session or moving to another worker, use a [session store](ref/codex/store.md) such as `SQLiteSessionStorage`, or save `result.state` and reopen with `agent.session(state=..., environment=...)`. During a running turn, `session.snapshot()` returns the previous checkpoint. Call `await session.interrupt()` to stop the turn and wait for its checkpoint before resuming.

A checkpoint includes conversation history, including the histories of open child agents. It doesn't copy workspace files. Keep checkpoints private. When resuming by ID with `agent.session(storage=..., session_id=..., environment=...)`, supply the current agent's tools, approval policy, and execution environment. See the [two-turn SQLite example](https://github.com/openai/openai-agents-python/blob/v1-alpha/native/codex/README.md#run-and-resume-a-conversation).

If your server forks workers, start them before opening Codex sessions or use Python's `spawn` multiprocessing context. The native runtime shares the worker's lifetime.

## Zero Data Retention

If your application requires **Zero Data Retention (ZDR)**, you can use the Agents SDK in two ways.

- **Run the Agents SDK on your own infrastructure.** For the Codex runtime, set `OPENAI_BASE_URL` to the base URL of a Responses-compatible endpoint you host. Set `OPENAI_API_KEY` to a key for that endpoint. Configure the endpoint to discard prompts and outputs after processing.
- **Use the Agents SDK with a [ZDR-eligible OpenAI endpoint](https://developers.openai.com/api/docs/guides/your-data), such as the Responses API.** With OpenAI's approval, enable ZDR for your organization or project and use eligible features.

By default, the SDK sends prompts and tool results to OpenAI's Responses API, even when you host the agent loop yourself. The same ZDR requirements apply to those requests.

In either case, check what your tools and application save, including checkpoints, logs, and traces.

For Classic runs, set `OPENAI_AGENTS_DISABLE_TRACING=1` before application startup and keep [Python tracing](https://openai.github.io/openai-agents-python/tracing/) disabled in your code. Configure Codex telemetry separately, including any OpenTelemetry exporters in your application.
