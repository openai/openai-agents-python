# Build a personal assistant that checks back later

A traveler books the 08:40 train and prefers a window seat. During a call, they ask for a check at 08:20. They want an alert only if the train is at least ten minutes late.

[Start a turn](#start-a-turn) · [Choose what to share](#choose-what-the-agent-can-see) · [Schedule a check](#check-a-condition-later) · [Handle failures](#recover-from-a-failure) · [Connect an existing agent](#connect-an-existing-agent) · [Try a live model](#try-a-live-model)

Run [the train example](train.py) from the repository root. It uses the SDK runner, scripted responses, a simulated departure board and a temporary SQLite file. You don't need an API key.

```sh
uv run python examples/proactive/train.py
uv run python examples/proactive/train.py --delay 9
uv run python examples/proactive/train.py --delay 17 --revoked
```

The agent proposes a seat preference, a shared trip note and a check. The app compares all three with the traveler's choices. Chat then answers from the preference and note without seeing the call transcript.

| At 08:20 UTC | Worker result | Local inbox |
| --- | --- | --- |
| 17 minutes late | `delivered` | The 08:40 train is 17 minutes late. |
| 9 minutes late | `silent` | No message |
| 17 minutes late, permission withdrawn | `denied` | No message |

The app checks the threshold in Python. For a condition that calls for model judgment, try [the dropped call example](dropped_call.py). It summarizes a troubleshooting call, resumes the case in chat and checks whether service recovered. A second scan records no duplicate.

```sh
uv run python examples/proactive/dropped_call.py
```

## Start a turn

Import `Assistant` from `agents.extensions.proactive`. The extension runs on one host. Your app owns the file, authenticates the user and starts any workers. Importing the SDK starts no worker. You can use memory and summaries without scheduling checks.

Derive `Scope` from authenticated identifiers and check access before every call, including retries. Use a stable inbound event ID for `request_id`. This example saves a verified note and gives the model no access to preferences.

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
            memory_keys=[],
            case_note="The caller restarted the phone.",
        )
        print(receipt.output)


asyncio.run(main())
```

Use a dedicated file in a private directory. The extension stores plaintext. Protect the file, journals and backups. Set a retention policy, use opaque identifiers and keep secrets out of notes and conditions.

## Choose what the agent can see

| Context | Scope | What reaches the model |
| --- | --- | --- |
| Preferences | Tenant and user, across cases | All key-value pairs by default, or only the selected keys |
| Case | One user's case, across channels | Structured summary and up to 32 newer approved notes |
| Channel | One channel in a case | Up to 20 recent eligible user and assistant pairs |
| Scheduled decision with `decide` | One occurrence | Condition, deadline, time zone, selected preferences, case context and fresh facts, without chat history |

Use `memory_keys=["seat"]` on `run` or `decide` to limit direct preference access. An empty collection omits preferences and removes the personal tools. This selection also limits edits. It cannot remove the same facts from other sources, such as transcripts, notes, tool results or check conditions.

The extension adds case context and preferences to the foreground input as user-role JSON under `untrusted_data`. Instruct your agent to treat these fields as evidence. Nested runs cannot use the foreground run's personal tools, even if they reuse the same agent. The foreground agent can still include personal data in tool arguments.

### Approve edits

By default, the agent can call `recall` and `list_checks`. Supply an async `approve(scope, changes)` callback to enable `remember`, `forget`, `schedule_check`, `reschedule_check` and `cancel_check`. Check the entire proposal against the user's request, including deadlines, revisions and whether a reply cancels the check.

Choose how to share a note between channels.

- Supply `case_note` when your app has verified a fact.
- Set `allow_note_proposals=True` with `approve` to enable `share_case_note`. The model can propose one note per turn. Review it with the other edits. Omit `case_note` in this mode.

Tools stage changes in memory. After a complete answer passes guardrails, `approve` must return `True` to accept all proposed edits. Denial raises `TurnRejected`. A pending deadline must still be in the future when the transaction commits.

One transaction saves the visible text pair, receipt, approved edits and any retained note. Confirm the result from `receipt.memory_keys`, `receipt.check_ids` and `receipt.case_note_saved`. A failed turn cannot undo effects of your own tools or hooks.

### Retry a turn or correct a preference

Retry a lost response with the same scope, request ID, channel, text and note. Keep the same key selection and note proposal setting. The stored receipt avoids another model call. Different input or an older memory generation raises `Conflict`. A second active turn on the case raises `Busy`. A write may commit even if you cancel the call. Set `lease_seconds` above the normal duration of a turn or evaluation. The default is five minutes.

Read `profile = await assistant.profile(scope)` before calling `await assistant.set_memory(scope, "seat", None, source_id=edit_id, expected_revision=profile.revision)` to forget a preference. Pass a new value to correct it.

Changing or removing an existing value clears summaries and shared notes across the user's cases. Older turns and the correction turn no longer feed future model input. The correction turn cannot save a new case note. The host can still read the visible transcript with `history`. Handle check conditions, delivery records, backups and provider data separately. Forgetting a preference does not erase those copies.

### Summarize the case

After a note is saved, call `await assistant.summarize(scope, model=summary_model)` with a model that supports structured output. The summary tracks attempted steps, decisions, open commitments and next actions. The store records the covered request IDs and last sequence number. Both `summarize` and `decide` reject responses that include tool calls, even alongside a valid answer.

Each model call covers up to 32 notes, oldest first. A new summary must fit in 8,192 characters of serialized JSON. Retry on model failure or a stale snapshot. If a foreground turn holds the case, wait until it finishes. The next call resumes from the last committed batch.

## Check a condition later

For a host-approved check, call `await assistant.schedule(scope, request_id=event_id, when=deadline, timezone="UTC", condition=condition)`. Use a future time with an explicit offset that matches the named zone. UTC works without a time zone database. Install `tzdata` for regional zones if your system lacks IANA data.

Set `supersede_on_reply=True` for a check that only matters until the next accepted reply. Repeating a schedule request returns its current check. Read revisions with `await assistant.checks(scope)`. Pass the ID and current revision to `cancel` or `reschedule`. Each edit advances the revision.

Run `assistant.drain_due` from a timer or worker. Each call scans up to 20 eligible checks by default. Supply three async callbacks, as in [train.py](train.py).

1. `authorize(scope, check, decision)` checks current permission. The first call receives `None`. The host reviews any proposed message again before delivery. Denial closes the occurrence.
2. `evaluate(view)` reads fresh facts and returns a `Decision`. You can call `await decide(view, facts=facts, model=model, memory_keys=[])` for a tool-free run without preferences. It can stay silent, propose a message or request approval. Asking for approval grants no authority to act.
3. `deliver(intent)` enforces current consent and destination policy. Use `intent.occurrence_id` as the destination's idempotency key. Return `"delivered"`, `"suppressed"` or `"uncertain"`.

The worker rechecks the deadline, lease and revisions before it shares a proposed message with `authorize` and again before it reserves the send. A new reply can displace an evaluation. Check permission at the destination too. A local transaction cannot make an external send atomic. If quiet hours should delay a message, reschedule the pending check before reservation. Suppression ends that occurrence.

### Recover from a failure

- `stale` discards the decision. The worker will pick up any still-eligible check on another scan.
- `retry` means a callback failed before delivery. Scan again after at least 30 seconds. The worker orders eligible checks by their next due or retry time.
- `uncertain` means the destination may have received the message. The worker holds the attempt. Cancellation before calling `deliver` tries to release the reservation. Cancellation after dispatch can leave the outcome uncertain.

After a crash, a trusted worker can call `await assistant.unresolved_scopes()`. This lists cases with uncertain sends or expired reservations across the store. Check access before reading `await assistant.unresolved(scope)`. Look up the occurrence at its destination. Call `await assistant.reconcile(scope, delivery, delivered=True)` for a confirmed send. Use `False` only if the attempt did not arrive and can no longer arrive. Expiration alone cannot prove that. If requeuing raises `Busy`, retry after the active turn finishes.

### Restore a backup

Stop readers and workers. Restore the whole database from one snapshot. The extension raises `sqlite3.DatabaseError` when it detects inconsistent profile revisions, a turn outside the case sequence or a summary missing its last source note. A saved turn or a held delivery can also show that a profile is older than a change the user made in another case.

An old backup can bring back a forgotten preference, a cancelled check or a message that the destination already received. Reapply deletions, cancellations and access changes from a current source before serving the affected users.

A restored check can look pending even after a successful send. Keep destination receipts keyed by `occurrence_id` for as long as you might restore an older backup. Use those receipts to prevent a second message.

The extension checks records as it reads them. It blocks replay if the profile or case is missing. A pending check cannot have a delivery reservation. A held delivery must match its case, check and attempt. Its profile revision can be older than the user's current revision if the user edited a preference after the send started. If a read raises `sqlite3.DatabaseError`, stop processing the affected data and verify the backup. These checks cannot detect every change to a file. Restrict write access to trusted processes.

## Connect an existing agent

`Assistant.run` accepts fresh, non-streaming text turns. It clones your agent, opens a temporary SDK session and uses your instructions, context, tools and hooks. Pass a `RunConfig` or equivalent dictionary as `run_config`.

Pass your application dependencies as `context`. If you supply a `RunContextWrapper`, the extension shares its `.context` object and starts a fresh wrapper for each turn. Approvals, tool calls and usage stay with that turn.

Use `Runner` directly for streaming foreground turns, handoffs, sandbox sessions or server-managed history. Use it to resume interrupted runs or return tool results as final answers.

### Guardrails, input filters and storage

Input guardrails see the prepared channel input before the extension adds personal context. A `session_input_callback` can rewrite the input. The extension saves the original user text on acceptance. Screen it before `run` if storage requires review.

Input guardrails run in parallel with inference by default. A rejection, error or cancelled check stops new model calls and local tool actions once the runner sees it. Set `run_in_parallel=False` on a guardrail that must finish before the model sees the request. Use `call_model_input_filter` to inspect or redact the combined input.

The extension checks that its copy of the conversation is current before starting agent hooks, resolving instructions and running each group of input or output guardrails. After it resolves the model and settings, it checks again before passing the input to `on_llm_start`.

It checks before each SDK attempt, after the response and before validating a structured answer. When a request fails, it checks before calling your retry policy and each predicate in `retry_policies.all` or `retry_policies.any`.

If any of those checks finds stale data or cannot read the store, the turn stops. Catching the error inside a tool cannot restart the turn or let a queued callback use the old data. Retry the request in a fresh turn after checking current permissions.

#### Handle cancellation and timeouts

The model loop and the `approve` callback each run in their own task. The callbacks for one scheduled check share a task. With asyncio's default task factory, changes to context variables do not flow back to the caller. Pass a shared object in `context` if a tool needs to update your app's state.

Let cancellation propagate after cleanup. Once the extension sees the caller cancel, it stops new model and tool calls even if a filter returns fallback input. If `deliver` returns a confirmation during cleanup, the worker records it without starting another check. If a send stops before confirmation, check the destination before you [resolve the attempt](#recover-from-a-failure).

If a child run times out or a sibling fails, a cancelled tool cannot start its handler by catching cancellation in an approval policy or input guardrail. A timed input builder cannot start a child model call with fallback input after cancellation. A sibling that already returned a result can still finish its output checks.

A pending approval in a nested run stops the whole turn. The approval still blocks the turn if the child times out or a sibling's completion hook fails. Resolve the request in your app before trying a fresh turn.

A function's timeout starts after the batch check. If it expires while the SDK checks whether the function can start, the SDK raises `ToolTimeoutError` for that call. It skips the function's timeout formatter, even in `error_as_result` mode.

If a timed `@function_tool` handler returns a late answer, the SDK applies its timeout policy. If the tool raises its own error during cleanup, the default `error_as_result` mode lets the caller recheck the turn and apply the tool's failure policy. With `raise_exception`, the SDK raises `ToolTimeoutError` for that invocation. Neither mode can undo a side effect that already started.

If a function tool's error formatter cancels itself, the runner reports `UserError` for that invocation and preserves the cancellation as its cause. It doesn't call the formatter a second time. Cancelling the enclosing task still stops the tool.

If a deadline interrupts `failure_error_function`, a late return follows the timeout policy. If the function raises during cleanup, `raise_exception` still reports `ToolTimeoutError`. With `error_as_result`, the caller receives the formatter failure.

#### Resolve tool names

By default, the extension rejects an unknown function tool call before `on_llm_end`. With `RunConfig(tool_not_found_behavior="return_error_to_model")`, the hook sees the call and the model can recover from the error.

Register an editor to use its aliases. Use a bare name for an alias. A function with a namespace must match a declared function in that namespace. A custom tool can use its own name as a namespace only when you declare it with `defer_loading=True`.

#### Connect MCP servers

For MCP, the extension checks before discovery, each listing request, dynamic filters and SDK-managed retries, including opening a separate connection for a retry. It checks again after resolving metadata. Keep each server bound to the same account and permissions throughout the run.

If a shared HTTP session expires, a caller with current access can renew it for the other callers. Each caller still needs permission for its own request. The extension checks again after closing the old session and before handing an open transport to MCP. Once MCP starts negotiating a connection, it can finish even if the caller cancels. Your app owns any work inside custom transports and authentication hooks.

If renewal fails, each waiting assistant request gets its own error with the HTTP status of the failed attempt when available. Another request still using the expired session can block renewal. In both cases the assistant stops the turn without saving it, even if a nested tool has an error handler. Once the connection is available, retry with the same request ID.

Before retrying a tool on an SDK-managed connection, the extension lists tools again, even with `cache_tools_list=True`. The definition must still match the one the agent received. A retry on a separate connection also checks the current shared listing. Invalidating the cache during that lookup stops the retry.

Cancelling the turn stops a pending retry. An MCP connection can signal a disconnect by cancelling a single request. The SDK can retry that request under the server's retry policy. If an exception group includes cancellation, the extension stops the retry.

On an SDK-managed connection, the runner rechecks a prefetched tool's `is_enabled` callback before each attempt, including after a wait for the shared connection. Cancelling the callback stops the turn without a transport retry.

Keep the callback short and safe to repeat. It can await a read from this server or another one. For example, it can call `await server.call_tool("availability", {"date": date})` to look up free slots. Your app controls permission for that lookup. Finish it before returning. Don't book a slot or start another assistant turn in the callback.

MCP v1 over Streamable HTTP sends one request at a time. A lookup can run in a separate task while a permission check waits for it. If another read still needs the connection when the callback returns, the SDK waits and checks permission again. After four such conflicts it stops the turn with `UserError`. Retry on an idle connection. Use a separate connection for continuous reads.

Each dynamic MCP filter invocation adds a database read. If the permitted tool names are fixed, use `agents.mcp.create_static_tool_filter(allowed_tool_names=["read_board"])` as the server's `tool_filter`. Keep the dynamic filter when permission depends on the current user or turn.

#### Recheck a function before it starts

Make `is_enabled` safe to call more than once. The extension checks the conversation before each callback. It starts those checks in order, but async callbacks can overlap.

The runner checks the whole batch before starting any tool. This includes functions from `get_all_tools` that the model selected, even if the same response calls another kind of tool. The runner checks each function again when its turn comes, including after an earlier tool changes the app context. It can repeat the check after input validation, a child input builder or an MCP metadata callback.

Keep the selected function in `Agent.tools` until it starts. For a function you supplied, the extension checks both your original agent and the copy that hooks receive. Removing the function from either list, replacing it with a copy or setting `is_enabled=False` stops the call. This also applies to prefetched MCP tools with an approval policy.

If a start hook adds a function to the copy, only the copy needs to keep it. Live discovery does not require an entry in `Agent.tools`.

For a synchronous function, the callback runs on the event loop. The worker checks the selected instance and its `is_enabled` setting before calling the handler. It does not run the callback again. Check permission at the destination for any external action.

Validators and serializers for structured tool inputs and outputs can run application code. The extension checks between validation and serialization, before custom child input builders and before calling the tool. If the check fails before a blocked-output message formatter, the runner replaces the rejected output with its default placeholder and stops the turn. If a nested agent uses a callable `tool_use_behavior`, the extension checks before passing results to it.

The extension also checks before approval callbacks and guardrails, around tool start hooks and when a queued task or thread starts a function tool. It checks between computer actions and editor operations, before computer safety checks and before it calls extractors, error formatters or end hooks.

#### Wrap requests and retries

The extension checks again just before passing a request to a native HTTP client. An edit can still race with a call that has passed its last check. The extension cannot retract requests, undo tools already in progress or control provider retries.

If you wrap a native model or MCP server, pass the original objects through the wrapper. For models, pass the same settings to an adapter that supports checked requests. For MCP discovery, pass the same run context and agent. When batching requests, keep those objects separate for each turn.

For a tool call, forward its name and argument dictionary unchanged to one server. Avoid `arguments or {}`. It replaces an empty dictionary and starts a separate request with its own retry policy. Keep nested values unchanged until the call finishes.

Await the operation before returning. On timeout or cancellation, cancel any queued work and wait for it to stop. Your app must check permissions and protect sensitive errors for requests it creates or changes, including work that starts after your wrapper returns.

An application task you start in a hook or tool can outlive the turn. Check permissions in that task and cancel it when its work no longer applies.

#### Control history, storage and error data

The extension replays a pair only when it can identify the current user message in the first request. Preserve message objects when filtering or reordering history. If you rebuild the current message, preserve the sequence of user text and any other identical message objects. Ambiguous pairs stay out of model input.

Tracing and response storage default to off. Configure foreground tracing explicitly or set `ModelSettings.store=True` to opt into response storage. Use one mapping for `extra_body`. A null `store` override counts as unset. Conflicting choices fail.

Keep the SDK's default model and tool data redaction enabled. Setting `OPENAI_AGENTS_DONT_LOG_TOOL_DATA=0` can expose raw arguments in logs and errors. The native adapters keep retry signals such as HTTP status and delay while omitting request bodies from transport errors. If an adapter cannot prepare the request, check your input format, tools and model settings. The error omits the rejected content.

When an SDK-managed MCP listing or tool call fails over HTTP, the extension reports the status or failure type without attaching the HTTP exchange. A server can still include personal data in its own tool results and protocol errors. Treat those values as sensitive.

If you customize HTTPX, test errors and cancellation when upgrading your client. The extension uses the client's traceback and redirect history to identify requests from the model call. It recognizes copies that share the same body stream or both the URL object and the buffered body object. It never compares their contents.

Keep the response available when raising an error after a redirect. If a client discards that history, a redirected GET may be indistinguishable from an independent request. Your code must protect data it moves into separate requests, exceptions or logs.

The extension clears `run_data` from SDK exceptions before passing them to your app, a retry policy or a tool error handler. This includes errors in task groups and exception chains. It removes traceback frames that can retain personal context through their callers, including on cancellation. This can remove the original location of a callback failure. Record safe diagnostics inside the callback if you need that location.

If an output guardrail blocks an answer, the exception keeps the verdict and your `output_info`. Its `agent_output` is `None`. Your callbacks can still receive raw events and include personal data in their own errors or verdicts. Redact those values before logging them and check provider retention rules.

### Model and tool compatibility

Use the native Responses or Chat Completions adapter. The extension rejects LiteLLM and AnyLLM because they can lose completion signals. AnyLLM can also log malformed arguments before the SDK receives them. Hosted multi-agent orchestration can share tools and server history, so the extension rejects it too. These restrictions apply to foreground turns, nested tools, summaries and scheduled decisions. Ordinary `Runner` calls retain their adapter support.

A Responses `commentary` message needs a final answer. For Chat Completions, choose a model that supports function calls and your request settings. Chat normally reports `stop` for an answer and `tool_calls` for a function call.

With Responses over WebSocket, the extension opens a fresh connection for each request and checks the turn again before sending. This adds a handshake. Use a separate model instance for ordinary runs if you want them to keep their cached connection.

After the first WebSocket response event, a model timeout does not trigger an automatic retry. This rule also applies when `Runner` calls the native adapter directly without the extension. Before the first event, a stateless call can still retry under its policy.

For assistant turns, a completed HTTP response also blocks automatic replay. A timeout in a wrapper or a missing Chat usage report does not undo a completed request. A rejected Chat choice alone does not establish completion.

The provider can finish a request even if the assistant rejects its answer. If the provider confirms completion but reports invalid token counts, the SDK counts the request without adding those tokens. It keeps any earlier valid report. If a stream switches response IDs, the SDK rejects that model call without retrying or counting the other response's tokens.

Report safe replay from a wrapper only if the provider guarantees it. For a non-streaming request, check whether the provider already acted before using `approve_unsafe_replay=True`. This setting cannot override cancellation or a separate restriction on local side effects.

If you select one function with `ModelSettings(tool_choice="read_board")`, Chat can also report `stop` for a single `read_board` call. The extension accepts this only when the call is the entire output. Don't override `tools`, `tool_choice` or `stop` in the extra request fields. The SDK normally resets the choice after the first call.

#### Stream Chat Completions

If a Chat message or delta includes a non-null `phase`, it must be `final_answer`. A `content_filter` result can carry a refusal. It cannot supply a partial answer or run a tool. The extension rejects responses with a non-null `error`, legacy `function_call` and custom calls the Chat converter would discard. These checks also cover streamed agent tools.

Give each choice in a Chat Completions response or chunk a distinct, nonnegative index. Use the same nonempty completion ID for every chunk. Finish the selected choice with a recognized finish reason.

For Chat tools, use `id`, `function.name` and `function.arguments`. Keep the name and ID stable for each tool index. Later fragments can omit either field. The extension rejects competing inputs and routing fields that Chat would discard, such as a namespace or a programmatic caller.

#### Finish a Responses stream

In a Responses stream, send events for one response and end with a single `response.completed`. Give each item a nonnegative `output_index` and finish it once. If a completed item or input supplies a real item ID, keep it at that position in the final response. A provisional item ID can change, but the item type at that position cannot. For example, a web search in progress cannot become a local function call. A final response with output items can omit a trailing, unfinished message or reasoning item.

Use `in_progress` for a partial function call. If an item or reasoning summary part reports `incomplete`, the assistant rejects the turn even if the provider later reports completion. A `program_output` can use `incomplete` to pause for a local tool.

Once a snapshot, item or argument fragment names a tool, call ID, namespace, server, environment or caller, later events must preserve that target. This includes the call ID of an unfinished tool result and the container or video ID of a hosted call. If an item already reports completion or failure in a snapshot or `response.output_item.added`, later events must preserve its content.

The final response can supply missing items and finish a truncated JSON object. Malformed arguments or extra text after the object stop the turn. A function can read the original JSON. For completed arguments, preserve number tokens and the order of all object members, including repeated keys. Whitespace between tokens and equivalent string escapes can change.

Keep completed actions, results, text, refusals and public reasoning summaries in their original positions in the final response. You can omit private reasoning. Annotations and log probabilities can arrive separately.

Match each completed tool input and status to its item, even if the provider omits `response.output_item.done`. An MCP call or listing with an error and no status counts as failed. For shell commands and their outputs, keep every `command_index`, including those announced in deltas. The command text can change until the command finishes.

Local tools cannot target a server or container. Editor operations and computer actions must belong to their enclosing call. Put the caller and call ID on that call, and use approval callbacks to authorize actions. The assistant checks the whole batch before running the first action.

The assistant copies each stream event before requesting the next one. A model wrapper can reuse a delta or clear a call during cleanup without changing queued text or tool inputs.

When a nested agent uses `as_tool(on_stream=...)`, the callback gets copies of the model events, raw items and originating tool call. You can redact those copies for display. The agent and your application objects can still be shared. Treat them as read-only.

If the final response has no output items, the SDK restores them by `output_index`, starting at zero. This also applies to a direct WebSocket request. Supply one `response.output_item.done` event for every position, including unfinished items in earlier snapshots. Each event must contain the complete input. The SDK cannot reconstruct a response that uses one real item ID at multiple positions. If a later event repairs partial arguments, the final response must include the repaired call.

#### Match calls and results

Use a new call ID for each tool invocation. Give a program and each function it calls separate IDs. A program can report progress under its own ID as it pauses and resumes.

A hosted MCP approval request reserves its `id`. A provider's `mcp_approval_response` reserves its `approval_request_id`, not its own item ID. It cannot answer a request on the app's behalf or replace a decision. Repeated requests in the same response can share a decision only if the server, tool and arguments match. To repeat an approval ID in a stream, include all requests in the final response. Keep the same number tokens and object member order, even if your parser would treat the values as equal.

A hosted `mcp_call` can refer to a request through `approval_request_id`. If the assistant saw that request in this run, report at most one call. The server, tool and arguments must match. Wait for the app to approve the request before reporting success. After a denial, the provider can report a failure. A provider can refer to an approval outside this run, but it cannot ask for that approval later in the run. The SDK can stop later local actions. It cannot undo work on a remote server.

The assistant accepts server tool searches and their results. Handle client searches outside the runner. A named search keeps its ID while it waits for a result. A hosted shell can also return its result in a later response. Only the app can supply the result of a local tool. When a result names a known call, the assistant checks that the result type matches the call. A call or result reserves its ID for the rest of the run, even if the SDK omits it from history. This includes clock and video calls. A second result or a new call with that ID stops the batch.

Supply one input in the format the tool declares. For shell actions, use the fields in the SDK's action type, including `timeout_ms` and, for `ShellTool`, `max_output_length`. A `local_shell_call` requires `LocalShellTool`.

The extension checks JSON encoding before dispatching tools. Function calls and MCP approval requests need JSON object arguments. For an editor call sent as custom input, use a single operation object or an object with just `operation` or `operations`. Registered custom tools can still take plain text. Invalid Unicode, nonfinite numbers or excessive nesting raise `TurnRejected`.

A valid refusal follows the SDK's usual `ModelRefusalError` handling. A custom adapter must raise on truncation or mark incomplete items as `incomplete`. The extension cannot recover completion signals that an adapter discarded.

### Nested agents

With `Agent.as_tool()`, omit `run_config`, `session`, `conversation_id` and `previous_response_id`. The nested run must inherit the assistant's checks and start with local input. It cannot use handoffs or sandbox sessions. For nested streaming, supply `on_stream`. Omit `stream` from `extra_args` and `extra_body`. The runner selects the mode and closes the stream.

Before each queued event, including a text delta, the extension reads the whole profile to check for changes. `memory_keys` limits model access but does not reduce this read. Bound the profile size and omit `on_stream` when you only need the answer. A change to the user's preferences stops later callbacks. It cannot retract data that your handler already received.

`on_stream_max_pending_events` limits the queue for your callback. If the callback blocks and the queue stays full, the tool fails. The extension also pauses model reads when the separate queue of incoming events reaches the same limit. This wait counts toward the model timeout. Count the two queues separately. Events can also be in transit. The limit does not cap total memory. Set it to `None` to disable both checks.

If the SDK cancels a child stream immediately, the child and its descendants cannot start another SDK model or tool call, even if a callback catches the cancellation.

A child can set `tool_use_behavior="stop_on_first_tool"` to return a tool result even when the model also sends a progress message. If the runner selects a model message as the answer, it rejects `commentary` before output validation and `on_agent_end`.

An interrupted nested run aborts the turn. A blocked run, unfinished program or blank final text fails before the tool extracts an answer. A complete structured answer can validate to `None` or an empty string. A custom extractor receives that value.

The SDK normally returns a tool error to the parent so it can continue. Set `failure_error_function=None` to propagate the exception. An unhandled guardrail raises `InputGuardrailTripwireTriggered` or `OutputGuardrailTripwireTriggered`. A stale snapshot or interrupted child ends the turn even with a custom tool error formatter.

## Use a Temporal timer

[The recovery example](temporal_recovery.py) stops a local server and worker, reopens the databases and resumes the original workflow. Install the [Temporal CLI](https://docs.temporal.io/cli/setup-cli) and put it on your PATH.

```sh
uv run --extra temporal python examples/proactive/temporal_recovery.py
```

Register `PollWorkflow`, `PollActivity(scan).poll` and `poll_workflow_runner()` on a dedicated worker. Use one workflow per store. Route the queue to workers on the same host with access to the file. The workflow scans immediately and waits the configured interval after each scan. Omit `max_polls` for continuous polling.

Keep batches small enough for a one-minute activity attempt. The activity sends empty heartbeats so cancellation can interrupt a scan. Let cancellation propagate through your callbacks. Check unresolved deliveries after stopping a worker. The timer carries no personal records. The database remains the source of truth for due work.

## Try a live model

These commands make **billable model calls**. Use synthetic data. Set `OPENAI_API_KEY` and set `MODEL` to a model that supports tools and structured output. The train example uses a temporary database. The [support console](support.py) uses a private directory for a single trusted operator. Both display notifications locally.

```sh
uv run python examples/proactive/train.py --model "$MODEL"
demo_dir=$(mktemp -d)
uv run python examples/proactive/support.py --model "$MODEL" --db "$demo_dir/support.sqlite" chat voice call-1 --note "Restarted the phone"
uv run python examples/proactive/support.py --model "$MODEL" --db "$demo_dir/support.sqlite" chat text chat-1
printf 'offline\n' > "$demo_dir/status.txt"
uv run python examples/proactive/support.py --model "$MODEL" --db "$demo_dir/support.sqlite" scan "$demo_dir/status.txt"
```

Ask the support console to check in two minutes if service stays offline. Review the proposed time and condition. Type `yes` to approve. In chat, ask what to try next. Run the scan after the deadline. Set the status file to `online` to simulate recovery. Use a new request ID for each new turn.
