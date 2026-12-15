# Follow up after a conversation ends

A caller restarts their phone, asks for an update if service stays down and loses the call. When they switch to chat, the assistant knows which step they tried. Ten minutes later, a worker checks the current service status. If service recovered, the assistant stays silent.

Run [the dropped call example](dropped_call.py) from the repository root.

```sh
uv run python examples/proactive/dropped_call.py
```

The example uses the SDK runner, scripted responses, a simulated clock and a temporary SQLite file. It exercises both outcomes without an API key. It records one local message for the continuing outage and none for restored service. A second scan records no duplicates.

## Start a turn

Import `Assistant` from `agents.extensions.proactive`. This extension runs on one host. Your application owns the database, authenticates the user and decides when to run a worker. Importing the SDK starts no worker. You can use preferences and summaries without scheduling checks.

The following example saves a verified case note without enabling model edits. In an application, derive `Scope` from authenticated identifiers, check access on every call and use a stable inbound event ID for `request_id`.

```python
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from agents import Agent
from agents.extensions.proactive import Assistant, Scope
from agents.testing import ScriptedModel, assistant_message


async def main():
    with TemporaryDirectory() as directory:
        assistant = Assistant(Path(directory) / "support.sqlite")
        scope = Scope(tenant="example", user="sam", case="service")
        model = ScriptedModel([[assistant_message("Try a call with Wi-Fi off.")]])
        receipt = await assistant.run(
            Agent(name="Support", model=model),
            "I restarted my phone. What should I try next?",
            scope=scope,
            channel="voice",
            request_id="call-1",
            case_note="The caller restarted the phone.",
        )
        print(receipt.output)


asyncio.run(main())
```

Use a dedicated file in a private directory. The extension stores plaintext. Protect the file, journals and backups and set a retention policy. Use opaque identifiers and keep secrets out of notes and conditions.

Keep the SDK's default model and tool data redaction enabled. Setting `OPENAI_AGENTS_DONT_LOG_TOOL_DATA=0` can expose raw arguments in logs and errors. Apply your own redaction policy to host callbacks and error reports.

`Assistant.run` accepts fresh, non-streaming text turns. It runs a cloned agent with a temporary SDK session and your tools, instructions, context and hooks. Pass a `RunConfig` or an equivalent dictionary as `run_config`. Use `Runner` directly for streaming, handoffs, sandbox sessions, server-managed history, tool results as final answers or resuming interrupted runs.

### Let the model propose edits

By default the agent can call `recall` and `list_checks`. Pass an async `approve(scope, changes)` callback to expose `remember`, `forget`, `schedule_check`, `reschedule_check` and `cancel_check`. Compare each proposal with the user's actual request. The [offline example](dropped_call.py) checks the owner, preference, condition and deadline.

The tools stage proposals in memory. After a complete answer passes guardrails, the extension asks the host to approve any changes. A progress message marked `commentary` needs a final answer before the turn can succeed. Return `True` to accept all proposed edits. A denial raises `TurnRejected`. Only a successful commit saves the visible text pair, case note, edits and receipt together. A pending deadline must still be in the future at commit time. Use the receipt to confirm changes to the user.

A failed turn cannot undo effects of your own tools or hooks. Chat Completions must report `stop` for an answer or `tool_calls` for a supported function call. A `content_filter` result can carry a refusal, but cannot supply a partial answer or run a tool. The extension rejects legacy `function_call` and custom calls that the Chat converter would discard. These checks also apply to streamed agent tools.

If you supply a custom model adapter, raise an error on truncation or mark the output item as `incomplete`. The extension cannot detect missing text if the adapter reports a complete answer.

Before running tools, the extension checks that the model returned output it can encode as JSON. Function calls and MCP approval requests must carry JSON object arguments. Invalid Unicode, nonfinite numbers and arguments beyond Pydantic's nesting limit raise `TurnRejected` before any tool in that response runs. A valid refusal follows the SDK's usual `ModelRefusalError` handling.

Retry a lost response with the same scope, request ID, channel, text and note. The stored receipt avoids a second model call. Different input or an older memory generation raises `Conflict`. A second active turn on the case raises `Busy`. A write can commit even if the caller cancels. After a crash, the claim expires. Set `lease_seconds` above the normal duration of a turn or evaluation. The default is five minutes.

## Share only the context you intend

| Context | Who shares it | What the model receives |
| --- | --- | --- |
| Preferences | One user in one tenant | Keys and values across that user's cases |
| Case | One user and case within a tenant | The structured summary and up to 32 more recent approved notes |
| Channel | One channel in the case | Up to 20 recent eligible user and assistant pairs |
| Due check | One scheduled occurrence | Condition, deadline, time zone, preferences, case context and fresh facts, without chat history |

Use `case_note` only for facts that other channels on this case may see. Call `await assistant.summarize(scope, model=summary_model)` after acceptance. Supply an SDK model that supports structured output. The summary tracks attempted steps, decisions, open commitments and next actions. The extension records covered request IDs and the last sequence. It processes up to 32 notes per call to the model. If a batch fails or a concurrent update makes it stale, retry the summary. Already committed batches survive.

Use the same scope and a different channel to continue the case. The extension adds context to the foreground agent's input as user-role JSON under `untrusted_data`. Instruct your agent to treat it as evidence. Nested agents do not receive this extra context automatically. The foreground agent can still pass personal data in tool arguments.

When using `Agent.as_tool()`, omit `run_config`, `session`, `conversation_id` and `previous_response_id`. The tool must inherit the assistant's checks and start with local input. The extension rejects enabled tools that bind separate history or replace the input filter. Nested agents cannot use handoffs or sandbox sessions.

To stream events from a nested agent, pass `on_stream` to `Agent.as_tool()`. Omit `stream` from `extra_args` and `extra_body`. The runner selects the response mode and closes the stream.

If a guardrail blocks the nested run, a program never finishes or the final text is blank, the agent tool fails before it extracts an answer. This prevents an earlier progress message from becoming the tool result. A complete structured answer can still validate to `None` or an empty string. A custom output extractor receives that value.

The SDK normally gives the parent a tool error so it can continue. Set `failure_error_function=None` to stop the parent and propagate the original exception. The extension raises `TurnRejected` when a result fails its checks. An unhandled input or output guardrail raises `InputGuardrailTripwireTriggered` or `OutputGuardrailTripwireTriggered` before the extension receives a result.

Input guardrails inspect the prepared channel input before the extension adds personal context. That input can include earlier messages, and a `session_input_callback` can rewrite it. The extension saves the original user text in the host transcript on acceptance. If storage requires screening, check the text before calling `Assistant.run`.

For future model input, the extension keeps a pair only when it can identify the current user message in the first request. Keep the original message objects when filtering or reordering history. If you rebuild the current message, preserve the sequence of user text and any other identical message objects. The extension omits ambiguous pairs from replay.

By default, input guardrails run in parallel with inference. Set `run_in_parallel=False` on a guardrail that must finish before the model sees the request. Use `call_model_input_filter` to inspect or redact the combined input. The extension checks that its snapshot is current before each SDK model attempt, including retries. It cannot retract a request already sent or control retries inside a provider.

The extension disables tracing and sets `ModelSettings.store=False` by default on each request. You can explicitly configure foreground tracing or set `store=True` to opt into response storage. Use a single mapping for `extra_body`. The extension treats a null `store` override as unset and rejects conflicting storage choices.

Use the native Responses or Chat Completions adapter. The extension rejects LiteLLM and AnyLLM. These adapters can lose completion signals. AnyLLM can also emit a warning containing malformed tool arguments before the SDK receives the response.

The extension also rejects hosted multi-agent orchestration because hosted agents share tools and can continue with server history. These restrictions apply to the foreground agent, nested agent tools, summaries and scheduled decisions. Ordinary `Runner` calls still support these adapters. Check your provider's retention rules before sharing personal data.

Read `profile = await assistant.profile(scope)` before calling `await assistant.set_memory(scope, "contact", None, source_id=edit_id, expected_revision=profile.revision)` to forget a preference. Pass a new value to correct it. Either change to an existing value clears derived summaries and shared notes across that user's cases. Older turns and the correction turn no longer feed future model input. The host can still read the visible transcript with `history`. Approved check conditions, delivery records, backups and data already sent to providers remain separate. Forgetting a preference does not erase those copies.

## Check a condition later

Use `await assistant.schedule(scope, request_id=event_id, when=deadline, timezone="UTC", condition=condition)` for a host-approved check. The deadline must be in the future and carry an offset that matches the named time zone. UTC works without a time zone database. For regional zones, install `tzdata` if your system lacks IANA time zone data. Set `supersede_on_reply=True` for a check that only matters while a question remains unanswered.

A repeated schedule request returns the current check. Read pending revisions with `await assistant.checks(scope)`. Pass the current ID and revision to `cancel` or `reschedule`. Each edit advances the revision.

Call `assistant.drain_due` from a timer or worker. Each call scans up to 20 eligible checks by default. The [example worker](dropped_call.py) supplies three async callbacks.

1. `authorize(scope, check, decision)` verifies current permission. The first call receives `None`. The host reviews any proposed message again before delivery. A denial closes this occurrence.
2. `evaluate(view)` reads current facts and returns a `Decision`. You can use `await decide(view, facts=facts, model=model)` for a tool-free run. It can stay silent, propose a notification or ask the user for approval. Asking grants no authority to act.
3. `deliver(intent)` enforces destination policy, including current consent and quiet hours. Use `intent.occurrence_id` as the destination's idempotency key. Return `"delivered"`, `"suppressed"` or `"uncertain"`.

The extension rechecks the claim and revisions before it reserves a send. A new reply can displace an evaluation. A local transaction cannot make an external send atomic. Check for late changes at the destination when necessary.

A `stale` result discards the decision. A `retry` means the host failed before sending. Scan again after at least 30 seconds. The worker orders eligible checks by their next due or retry time.

If a scan is cancelled before calling `deliver`, the extension tries to release the reservation. After dispatch, cancellation can leave the outcome uncertain.

For an uncertain send or a crash during delivery, inspect `await assistant.unresolved(scope)` and look up the occurrence at the destination. Call `await assistant.reconcile(scope, delivery, delivered=True)` for a confirmed send. Pass `False` only if the attempt did not arrive and can no longer arrive. If requeuing raises `Busy`, retry after the active turn finishes. An expired reservation alone cannot prove non-delivery.

## Use a Temporal timer

The optional [recovery example](temporal_recovery.py) stops a local server and worker, reopens the same databases and resumes the original workflow. Install the [Temporal CLI](https://docs.temporal.io/cli/setup-cli) and put it on your PATH.

```sh
uv run --extra temporal python examples/proactive/temporal_recovery.py
```

Register `PollWorkflow`, `PollActivity(scan).poll` and `poll_workflow_runner()` on a dedicated worker as shown in the example. Use one workflow per store and route the queue to workers on the same host with access to that file. The first scan runs immediately. The workflow waits the configured interval after each scan. Omit `max_polls` for continuous polling.

Keep batches small enough for a one-minute activity attempt. The activity sends empty heartbeats so a workflow cancellation can interrupt an active scan. Let cancellation propagate through your callbacks. Check for unresolved deliveries after stopping a worker. The timer carries no personal records. The database remains the source of truth for due work.

## Try the interactive console

[The support console](support.py) makes **billable model calls** and prints messages locally. Use synthetic data. Set `OPENAI_API_KEY` and set `MODEL` to a model that supports tools and structured output. These shell commands assume a single trusted operator.

```sh
demo_dir=$(mktemp -d)
uv run python examples/proactive/support.py --model "$MODEL" --db "$demo_dir/support.sqlite" chat voice call-1 --note "Restarted the phone"
uv run python examples/proactive/support.py --model "$MODEL" --db "$demo_dir/support.sqlite" chat text chat-1
printf 'offline\n' > "$demo_dir/status.txt"
uv run python examples/proactive/support.py --model "$MODEL" --db "$demo_dir/support.sqlite" scan "$demo_dir/status.txt"
```

At the first prompt, ask for a check in two minutes if service stays offline. Review the proposed time and condition and enter `yes` to approve. In chat, ask what to try next. Run the scan after the deadline. Use `online` in the status file to simulate recovery. Use a new request ID for each new turn.
