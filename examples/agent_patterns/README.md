# Common agentic patterns

This folder contains examples of different common patterns for agents.

## Hosted multi-agent (experimental)

The Responses API can coordinate server-hosted GPT-5.6 subagents while the normal SDK Runner executes developer-defined function tools locally. See [`hosted_multi_agent_beta.py`](./hosted_multi_agent_beta.py) for non-streaming and streaming examples using the experimental model module.

## Deterministic flows

A common tactic is to break down a task into a series of smaller steps. Each task can be performed by an agent, and the output of one agent is used as input to the next. For example, if your task was to generate a story, you could break it down into the following steps:

1. Generate an outline
2. Generate the story
3. Generate the ending

Each of these steps can be performed by an agent. The output of one agent is used as input to the next.

See the [`deterministic.py`](./deterministic.py) file for an example of this.

## Handoffs and routing

In [`routing.py`](./routing.py), the triage agent uses the user's first message to choose a language specialist. The handoff makes the specialist the active agent and passes along the conversation history by default. The specialist stays active until another handoff or the end of the run.

Control does not automatically return to the previous agent. The [customer service example](../customer_service/main.py) registers handoffs back to the triage agent. The model decides whether to request a return handoff before the specialist produces final output.

## Agents as tools

Use `Agent.as_tool()` when the original agent should stay in control and receive the specialist's result. For example, a manager can call several translation agents and combine their translations in one answer.

See the [`agents_as_tools.py`](./agents_as_tools.py) file for an example of this. See the [`agents_as_tools_streaming.py`](./agents_as_tools_streaming.py) file for a streaming variant that taps into nested agent events via `on_stream`. See the [`agents_as_tools_structured.py`](./agents_as_tools_structured.py) file for a structured-input variant using `Agent.as_tool()` parameters.

## Background subagents

Use [background_agents.py](./background_agents.py) when the supervisor needs to keep answering while another agent works. Run `uv run python examples/agent_patterns/background_agents.py` without an API key. The demo uses scripted models and a simulated player. Billing finishes during an upgrade reply. The assistant finishes that reply, then explains the charge without another user message.

```python
from agents.extensions import background

await background.run_chat(
    supervisor,
    subagents=[billing],
    session=session,
    incoming=incoming,
    send_text=channel.send_text,
    finish_reply=channel.finish_reply,
    max_tasks=4,
)
```

Open one chat per authenticated session. Keep `incoming` open between messages. The SDK calls `send_text` for fragments or a whole checked answer, then awaits `finish_reply()` before starting the next turn. For voice, the example's `SpokenReplies` assembles the text and removes literal task IDs. Its `speak` callback can play audio as it arrives. Wait for the listener's player to acknowledge the last audio before returning. Raise on delivery failure and cancel the chat on disconnect.

`max_tasks` limits total starts for this chat. The supervisor can start a task, check its status or cancel it. A status check never returns the finding. The SDK starts a separate turn with only the result reader and waits for output checks to pass. Use read-only tools, bind them to the signed-in account and set timeouts. Closing the chat cancels unfinished work. Tasks live in memory.

These limits apply whenever `run_chat()`, `prepare_reply()` or `get_or_prepare_reply()` runs a supervisor. Use `BackgroundAgents` directly for custom runs, approvals or queued updates.

- Use plain `Agent` instances without hooks, handoffs or MCP servers. Leave `RunConfig.sandbox` and `RunConfig.call_model_input_filter` unset.
- Use named model settings on every agent. The helpers reject explicit `extra_body` and `extra_args` overrides. They can replace an assignment or hide a result. Custom providers must honor the supplied input and tools. Set `model_settings=ModelSettings()` on an agent to bypass a provider's implicit defaults.
- Exclude hosted MCP approval exchanges from history. Replaying an approval can start remote work. The helpers block these approvals in model requests. Live input guardrails can see history before that check. Don't forward approvals to another agent.

### Keep working after disconnects and restarts

Use `DurableBackgroundAgents` when a worker must finish a task after the chat closes. If your application already runs the work, use [the saved reply helpers](#reply-to-a-saved-result-after-reconnecting).

Run these scripted examples from the repository root without an API key.

| Example | What to check | Command |
| --- | --- | --- |
| [Billing](./durable_background.py) | The supervisor answers an upgrade question during a lookup. A phone reconnects and gets the billing reply. | `uv run python examples/agent_patterns/durable_background.py` |
| [Restock](./durable_restock.py) | Two replays of the same event produce one task. Two devices read the same alert. | `uv run python examples/agent_patterns/durable_restock.py` |

The worker accepts any `BackgroundStore`. The optional `SQLAlchemyBackgroundStore` uses an async engine. Use a SQLite file with `aiosqlite` on one host or PostgreSQL with `asyncpg` across hosts. The `sqlalchemy` extra includes `asyncpg`. Install `aiosqlite` separately for SQLite. Call `await store.create_tables()` before use. Keep the same agent definitions and access policies across workers in a store namespace.

1. Start `await service.run_worker()` in your worker process. Use at least two slots to reserve one each for chat and background work.
2. Bind `service.chat(account_id=..., session_id=...)` to a signed-in customer. Supply an async `authorize` function that rechecks access. Check permissions for each action in the tool itself.
3. Call `await chat.send(text, request_id=...)` for a customer message or `await chat.start(agent, task, request_id=...)` for an external event. Reuse the same ID and inputs on retries.
4. Read `chat.stream(after=cursor)` and save each device's cursor after handling the event. Use `text_delta` for a temporary preview. Replace the preview on `reply_started` and discard it on `reply_failed`. Only `reply` commits a message. For voice, await playback of `event.speech_text()` before playing the next reply.

The supervisor can start, check, list, update and cancel tasks. Specialists get only the assignment unless you grant access to chat history through `fork_agents`. Add the `request_user_input` tool to specialists that need to ask questions. For a waiting task, call `await chat.get(task_id)`. Show `questions` and `approvals` to the authorized user. Use `chat.answer()` for a question and `chat.approve()` or `chat.reject()` for an action. The supervisor cannot make those decisions. By default, `chat.update()` queues a follow-up. To replace unfinished work and discard its pending requests, set `strategy="interrupt"`.

To check a specialist's tool arguments before asking for approval, pass `run_config=RunConfig(tool_execution={"pre_approval_tool_input_guardrails": True})` to `DurableBackgroundAgents`. A guardrail that rejects the call returns its message to the specialist without prompting the user. After approval, the worker checks the arguments again before running the tool.

Protect the database and backups. They hold private conversations, approvals, tool results and event history. A replacement worker resumes from the last saved step. Use the service's `max_attempts` for model retries so each attempt checks access again. Disable retries in custom providers. A crash before that save can repeat a call. For external effects, have the receiver recognize retries by `ctx.context.run_id` and `ctx.tool_call_id`.

For push alerts, configure `deliver` on the service. Recheck channel consent and have the receiver accept `event.run_id` once. Return to acknowledge or raise `PermissionError` to decline. Other errors retry with up to 60 seconds between attempts. A pending alert delays later alerts for that chat. Cancel the task to stop retries. A `delivery_failed` event means the worker stopped without a receipt. An alert already in flight may still arrive. Two devices can each replay the same committed reply.

Call `start_remote_task()` inside a specialist's function tool. The SDK saves the remote ID before the tool polls for results. If the first response is lost, look up the operation at the destination. Without a lookup, a failed task keeps its `unconfirmed` IDs for investigation. Cancelling a local task cannot undo a remote action. Use the peer's cancellation API when needed.

### Reply to a saved result after reconnecting

A customer asks for a phone restock alert, then closes the chat. Your app saves the watch and checks inventory when stock changes. The supervisor can explain the result without another user message.

If one worker handles the watch, verify that the customer still owns it and wants the alert. Reuse any reply you already saved. Otherwise, call `prepare_reply()` before you start `run_chat()`. If two workers could handle the same watch, use [the shared reply helper](#share-one-reply-across-devices).

Here `session` is a `SQLiteSession` with complete turns. A history limit can separate a tool output from its call. Load both together or omit the incomplete turn. If saved reasoning IDs have expired, set `reasoning_item_id_policy="omit"` in your run config.

Don't pass raw `OpenAIConversationsSession` items. They can contain server-assigned message IDs that the API rejects on replay. For a text-only watch, you can build the history from the user and assistant messages shown in the chat.

```python
text = await background.prepare_reply(
    supervisor,
    history=await session.get_items(),
    agent_name="Inventory",
    output="The blue phone is available for pickup at Pine Street.",
)
```

Supply only a completed result your app has approved for this customer. The supervisor must read it through `read_background_result` and pass the output guardrails. The helper returns text. It never writes to the session, sends a message or resumes a worker.

Save the text under the customer's watch ID. Recheck access, consent and stock before sending. If delivery fails, retry the same text with the same ID. The inbox must accept only one message per customer and watch. Include that message once in the history you restore.

### Share one reply across devices

#### Use the SQLite inbox

If your workers share a SQLite file on one host, the optional `SQLiteReplyInbox` can prepare the reply and save one message per customer and watch. Run [the two-device example](./background_reconnect.py) without an API key using `uv run python examples/agent_patterns/background_reconnect.py`.

```python
from agents.extensions.sqlite_reply_inbox import SQLiteReplyInbox

inbox = SQLiteReplyInbox(db_path, account_id=customer, session_id=chat)
message = await inbox.publish(supervisor, result_id=watch_id, load=load_watch)
```

Take `customer` from the signed-in session. In `load_watch(cursor)`, check ownership, consent, current inventory and whether the chat is idle. Return `None` if a check fails. Otherwise, return `ReplyInput(agent_name="Inventory", output=stock_notice, history=history)`. Import `ReplyInput` from the same module. The SDK calls your loader on a worker thread before preparation, before saving and before accepting the message. Keep the loader short. Read through the supplied SQLite cursor without ending the transaction.

Use the same watch ID on every device. The inbox binds it to one chat and `ReplyInput.revision`. Change the revision when the supervisor, context or approval policy changes. If saved inputs or the revision no longer match, `publish()` returns `None`. Use a new ID only for a newly approved alert.

Render `message.text` once under `message.id`. Only the first successful acceptance sets `message.is_new`. A worker can die before returning that flag. To restore an accepted message even after stock changes, use `await inbox.get(watch_id, can_read=can_read_chat)`. In `can_read_chat(cursor)`, return `True` only if the customer can still read this chat.

The inbox stores reply text and keys in `agent_reply_inbox`. Keep that row as long as a worker might retry. This adapter does not schedule jobs, write to the SDK session or send push notifications. An external receiver must deduplicate by account and message ID.

#### Use another store

```python
text = await background.get_or_prepare_reply(supervisor, transaction=transaction)
```

Provide a zero-argument async context manager for one customer, chat and approved result. The SDK opens it to claim work, then again to save the reply. It waits and runs the model outside the transaction.

1. Make each read and update atomic across workers. A lock in one Python process cannot protect a second process.
2. Check identity, consent, stock and whether the chat is idle on every read. Yield `None` if a check fails. Mark the chat busy as soon as a new turn starts.
3. Otherwise, yield a fresh `background.ReplyState` with the approved agent name, output, JSON-compatible history and current store time in seconds. Load the saved `reply`, `input_hash`, `claim` and `claim_until`, or use their defaults for a new record.
4. Commit changes to those four fields together on normal exit. Roll back on error and propagate failures. Let only the SDK populate these fields. A saved reply skips the model and guardrails. Use a new record if the inputs, supervisor, context or approval policy change.

The helper returns saved text, or `None` if the result is unavailable, the inputs changed or the worker lost its claim. Send only saved text. Recheck eligibility when the inbox accepts the message and use the same delivery key on retries.

#### Recover after a worker stops

With either store, if a worker dies before saving, another can take over when the claim expires. Set `lease_seconds` (default 120) longer than a normal preparation. A crash or slow run can cost a second preparation. An expired worker cannot save its answer. If the worker dies **after** saving, a retry reuses the saved reply.

## Forcing tool use

In [`forcing_tool_use.py`](./forcing_tool_use.py), the agent must call `get_weather` on the first turn. By default, the SDK resets tool choice after the lookup so the model can answer without another call. Use `-t first_tool` to return the weather data directly or `-t custom` to format it in Python.

## LLM-as-a-judge

In [`llm_as_a_judge.py`](./llm_as_a_judge.py), one agent writes a story outline and a second agent grades it. If the judge asks for changes, the writer uses the feedback in the next draft.

Each round includes one draft and one evaluation. The example stops when the judge approves the outline or after five rounds (three in automated mode). If no outline passes, the example marks the last draft as unapproved.

## Parallelization

Running multiple agents in parallel is a common pattern. This can be useful for both latency (e.g. if you have multiple steps that don't depend on each other) and also for other reasons e.g. generating multiple responses and picking the best one.

See the [`parallelization.py`](./parallelization.py) file for an example of this. It runs a translation agent multiple times in parallel, and then picks the best translation.

## Guardrails

Related to parallelization, you often want to run input guardrails to make sure the inputs to your agents are valid. For example, if you have a customer support agent, you might want to make sure that the user isn't trying to ask for help with a math problem.

You can definitely do this without any special Agents SDK features by using parallelization, but we support a special guardrail primitive. Guardrails can have a "tripwire" - if the tripwire is triggered, the agent execution will immediately stop and an `InputGuardrailTripwireTriggered` or `OutputGuardrailTripwireTriggered` exception will be raised.

This is really useful for latency: for example, you might have a very fast model that runs the guardrail and a slow model that runs the actual agent. You wouldn't want to wait for the slow model to finish, so guardrails let you quickly reject invalid inputs.

See the [`input_guardrails.py`](./input_guardrails.py) and [`output_guardrails.py`](./output_guardrails.py) files for examples.

## Human in the loop

You can pause runs for manual approval before executing sensitive tools. This is useful for operations like sending money, deleting data, or running destructive commands.

See [`human_in_the_loop.py`](./human_in_the_loop.py) for the base approval flow and [`human_in_the_loop_custom_rejection.py`](./human_in_the_loop_custom_rejection.py) for run-level tool error formatting when approvals are rejected.

See [`human_in_the_loop_server.py`](./human_in_the_loop_server.py) for a server-owned snapshot with owner-checked, single-use approval submissions. Its CLI simulates an authenticated client; HTTP authentication and shared production storage are application responsibilities. Never deserialize an unverified client-supplied `RunState` to collect approvals.
