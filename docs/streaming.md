# Streaming

Streaming lets you subscribe to updates of the agent run as it proceeds. This can be useful for showing the end-user progress updates and partial responses.

To stream, you can call [`Runner.run_streamed()`][agents.run.Runner.run_streamed], which will give you a [`RunResultStreaming`][agents.result.RunResultStreaming]. Calling `result.stream_events()` gives you an async stream of [`StreamEvent`][agents.stream_events.StreamEvent] objects, which are described below.

Keep consuming `result.stream_events()` until the async iterator finishes. A streaming run is not complete until the iterator ends, and post-processing such as session persistence, approval bookkeeping, or history compaction can finish after the last visible token arrives. When the loop exits, `result.is_complete` reflects the final run state.

## Choose what to show users

A `message_output_created` event means the agent finished one message. The agent can still call a tool and write another message. For example, it might draft a report, save it with a tool, then confirm the save. Both messages appear in the stream. In this example, only the confirmation is the [final output](results.md#final-output).

In a single run with a handoff, you can receive text from the first agent and then from the specialist. If your app runs a router and a specialist separately, each run can have its own final output. [Choose which messages to show in chat](results.md#choose-which-messages-to-show-in-chat) before you send them to the client.

If your UI needs only the final answer, wait for `result.stream_events()` to finish successfully. Check [`result.checkpoint_reason`](results.md#final-output) and [`result.interruptions`](#streaming-and-approvals) before reading `result.final_output`. A stream can end with `is_complete=True` while the agent is paused.

For structured output, select the fields you want to display from the validated object. Text deltas can split a JSON field across events or contain parts of several fields.

Keep SDK events on the server. Raw events can contain fragments of tool arguments, and run items can contain the full arguments or tool results. [Trace settings](tracing.md#sensitive-data) such as `trace_include_sensitive_data=False` leave the event stream unchanged. Even a text delta can repeat private data. Send only content your application has checked for the current user.

For progress updates, build a separate message for the client. If the user can see that a tool ran, report its progress without sending its name, arguments, or output. The following example uses your configured `agent` and your application's async `send_to_client` function.

```python
from agents import Runner

result = Runner.run_streamed(agent, input="Check the order status.")
async for event in result.stream_events():
    if event.type == "run_item_stream_event" and event.name == "tool_output":
        await send_to_client({"status": "Tool result received"})
```

If the client disconnects, [stop the run and wait for cleanup](#stop-when-your-event-consumer-exits-early).

To report progress *while* a function tool runs, pass a callback or queue in [local context](context.md#local-context). Have the tool publish updates there and return a single result to the agent. The runner does not turn changes to local context or values yielded by a generator into stream events.

## Raw response events

[`RawResponsesStreamEvent`][agents.stream_events.RawResponsesStreamEvent] objects wrap raw events from the model. Each object's `data` field contains an OpenAI Responses API event with a type such as `response.created` or `response.output_text.delta`. A text delta is a fragment of a message. It can arrive before the agent calls a tool or hands off to another agent.

Computer-tool raw events keep the same preview-vs-GA distinction as stored results. Preview flows stream `computer_call` items with one `action`, while `gpt-5.5` can stream `computer_call` items with batched `actions[]`. The higher-level [`RunItemStreamEvent`][agents.stream_events.RunItemStreamEvent] surface does not add a special computer-only event name for this: both shapes still surface as `tool_called`, and the screenshot result comes back as `tool_output` wrapping a `computer_call_output` item.

This example prints every text delta to a local terminal, including any intermediate messages.

```python
import asyncio
from openai.types.responses import ResponseTextDeltaEvent
from agents import Agent, Runner


async def main():
    agent = Agent(
        name="Joker",
        instructions="You are a helpful assistant.",
    )

    result = Runner.run_streamed(agent, input="Please tell me 5 jokes.")
    async for event in result.stream_events():
        if event.type == "raw_response_event" and isinstance(event.data, ResponseTextDeltaEvent):
            print(event.data.delta, end="", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
```

## Streaming and reasoning deadlines

With [persistent reasoning](running_agents.md#persistent-reasoning), a raw `response.incomplete` event can signal a deadline. Let the runner check whether it can resume the run. If the stream raises an error, handle the error before using the result.

To stream the [API client migration](running_agents.md#migrate-an-api-client), save this script as `stream_migration.py` next to `export_tests.py` and `migration.py`. Start Docker and run `python stream_migration.py`. The test helper prints each revision and its test report. The script prints the UTC deadline when it arrives, then the final answer or a pause message when the stream ends.

```python
import asyncio

from migration import make_agent, migration_task

from agents import ProviderItem, Runner


async def main():
    task = await migration_task()
    result = Runner.run_streamed(make_agent(), task, max_turns=12)
    async for event in result.stream_events():
        if event.type == "run_item_stream_event" and isinstance(event.item, ProviderItem):
            item = event.item.raw_item
            if item["type"] == "reasoning_deadline":
                print("Deadline (UTC)", item["deadline"])
    return result


if __name__ == "__main__":
    result = asyncio.run(main())
    if result.checkpoint_reason or result.interruptions:
        saved = result.to_state().to_string()
        print("The run paused for review.")
    else:
        print(result.final_output)
```

If `result.checkpoint_reason == "reasoning_deadline_exceeded"`, [restore `saved` and stage a renewal](running_agents.md#resume-in-another-process). If a tool needs approval, [review its arguments](#streaming-and-approvals). You can switch between `Runner.run()` and `Runner.run_streamed()` when you resume.

## Streaming and approvals

Streaming is compatible with runs that pause for tool approval. If a tool requires approval, `result.stream_events()` finishes and pending approvals are exposed in [`RunResultStreaming.interruptions`][agents.result.RunResultStreaming.interruptions]. Convert the result to a [`RunState`][agents.run_state.RunState] with `result.to_state()`, approve or reject the interruption, and then resume with `Runner.run_streamed(...)`.

```python
result = Runner.run_streamed(agent, "Delete temporary files if they are no longer needed.")
async for _event in result.stream_events():
    pass

if result.interruptions:
    state = result.to_state()
    for interruption in result.interruptions:
        state.approve(interruption)
    result = Runner.run_streamed(agent, state)
    async for _event in result.stream_events():
        pass
```

For a full pause/resume walkthrough, see the [human-in-the-loop guide](human_in_the_loop.md).

## Cancel streaming after the current turn

To correct a request while the agent keeps working, [steer the run](running_agents.md#send-input-to-an-active-run). If steering interrupts the request, the runner drops unread events from that request. Your UI may already show earlier text. Treat it as a draft until the stream ends.

If you need to stop a streaming run in the middle, call [`result.cancel()`][agents.result.RunResultStreaming.cancel]. By default this stops the run immediately. To let the current turn finish cleanly before stopping, call `result.cancel(mode="after_turn")` instead.

With a [remote input queue](running_agents.md#stream-with-a-single-consumer), start and finish streaming inside `async with queue.consumer():`. Keep the store available until the context exits.

If you cancel while the runner prepares a follow-up, it skips input guardrails that haven't started for that follow-up. A local session write that has already started can delay cancellation. Set a timeout on your session client. After the stream ends, [check for pending messages](running_agents.md#keep-messages-when-a-run-stops).

With [server-managed continuation](results.md#server-managed-continuation), immediate cancellation can leave the server with function calls whose outputs the SDK hasn't saved. In that case the SDK marks the checkpoint unrecoverable and rejects resume with `UserError`. Check which tools ran and reconcile their effects before starting a new run.

A streamed run is not complete until `result.stream_events()` finishes. The SDK may still be persisting session items, finalizing approval state, or compacting history after the last visible token.

If you are manually continuing from [`result.to_input_list(mode="normalized")`][agents.result.RunResultBase.to_input_list], and `cancel(mode="after_turn")` stops after a tool turn, rerun `result.last_agent` with that normalized input to continue the unfinished existing user turn instead of appending a fresh user turn right away.

-   If new user input arrives before that unfinished run resumes, convert the drained result with `result.to_state()`, call [`state.add_input(...)`][agents.run_state.RunState.add_input], and resume from the state. The runner admits the staged input immediately before the next model call; see [Add input before resuming](results.md#add-input-before-resuming).
-   If a streamed run stopped for tool approval, do not treat that as a new turn. Finish draining the stream, inspect `result.interruptions`, and resume from `result.to_state()` instead.
-   Use [`RunConfig.session_input_callback`][agents.run.RunConfig.session_input_callback] to customize how retrieved session history and the new user input are merged before the next model call. See [Control how history and new input merge](sessions/index.md#control-how-history-and-new-input-merge) for an example that saves repeated messages after rewriting them.

### Stop when your event consumer exits early

The background run and the event consumer have separate lifetimes. If your application breaks out of the `async for` loop over events, raises an exception while handling an event, or cancels the consumer while it is handling an event, the run can continue making model and tool calls. Closing the event iterator with `aclose()` alone waits for the run to finish; it does not request cancellation. Cancellation while the consumer is awaiting the next event does request cancellation of the run, so do not rely on where cancellation happens to stop unwanted work.

When one consumer owns the run, explicitly cancel on early exit and wait for cleanup. In this example, `agent` is your agent and `handle_event(event)` processes each event on the server.

```python
from agents import Runner

result = Runner.run_streamed(agent, input="Please tell me 5 jokes.")
events = result.stream_events()
exhausted = False
try:
    async for event in events:
        await handle_event(event)
    else:
        exhausted = True
finally:
    if not exhausted:
        result.cancel()
        await events.aclose()
        # Use a fresh iterator in case cancellation already closed the original.
        async for _event in result.stream_events():
            pass
```

Normal exhaustion leaves the result unchanged. An early `break`, a handler exception, or consumer cancellation enters the cleanup block. `cancel()` requests cancellation; consuming the cleanup stream runs the SDK's stream cleanup path. Neither `result.is_complete` nor finishing the cleanup stream guarantees that every asynchronous finalizer inside a tool has finished. Applications that depend on those finalizers must track and await tool cleanup separately.

This example assumes one consumer and cooperative asynchronous tools. A further cancellation during cleanup can interrupt the cleanup block, and a cleanup failure can replace the original exception. Applications that must handle those cases need a supervised cleanup task and an explicit error-handling policy. Cancellation cannot undo tool effects that have already happened.

## Run item events and agent events

[`RunItemStreamEvent`][agents.stream_events.RunItemStreamEvent]s are higher level events. They inform you when an item has been fully generated. This allows you to push progress updates at the level of "message generated", "tool ran", etc, instead of each token. Similarly, [`AgentUpdatedStreamEvent`][agents.stream_events.AgentUpdatedStreamEvent] gives you updates when the current agent changes (e.g. as the result of a handoff).

### Run item event names

`RunItemStreamEvent.name` uses a fixed set of semantic event names:

-   `message_output_created`
-   `handoff_requested`
-   `handoff_occured`
-   `tool_called`
-   `tool_search_called`
-   `tool_search_output_created`
-   `tool_output`
-   `provider_item_created`
-   `reasoning_item_created`
-   `mcp_approval_requested`
-   `mcp_approval_response`
-   `mcp_list_tools`

`handoff_occured` is intentionally misspelled for backward compatibility.

`provider_item_created` carries a [`ProviderItem`][agents.items.ProviderItem]. For example, `event.item.raw_item["type"]` can be `reasoning_deadline`, `current_time_reminder`, `clock_call`, or `clock_call_output`. The Responses API runs the clock. You don't need to send a tool result.

A handoff call is emitted only as `handoff_requested`; it is not also emitted as `tool_called`. Ordinary function tool calls in the same turn still emit `tool_called`.

When you use hosted tool search, `tool_search_called` is emitted when the model issues a tool-search request and `tool_search_output_created` is emitted when the Responses API returns the loaded subset.

With Programmatic Tool Calling, `tool_called` is emitted for the generated `program` and for ordinary program-owned child tool calls. `tool_output` is emitted for child tool outputs and for the `program_output` that matches the generated `program`. Program-owned hosted MCP `mcp_approval_request` and `mcp_list_tools` items are exceptions: they are emitted as `mcp_approval_requested` and `mcp_list_tools`, wrapping [`MCPApprovalRequestItem`][agents.items.MCPApprovalRequestItem] and [`MCPListToolsItem`][agents.items.MCPListToolsItem], respectively. Inspect the raw item's `type` to distinguish the remaining items; program-owned child calls also carry a `caller` whose type is `program` and whose caller ID identifies the parent program.

This example prints run items and agent changes to the local console for debugging. It skips raw events but still prints tool results and intermediate messages.

```python
import asyncio
import random
from agents import Agent, ItemHelpers, Runner
from agents.decorators import tool


@tool
def how_many_jokes() -> int:
    return random.randint(1, 10)


async def main():
    agent = Agent(
        name="Joker",
        instructions="First call the `how_many_jokes` tool, then tell that many jokes.",
        tools=[how_many_jokes],
    )

    result = Runner.run_streamed(
        agent,
        input="Hello",
    )
    print("=== Run starting ===")

    async for event in result.stream_events():
        # We'll ignore the raw responses event deltas
        if event.type == "raw_response_event":
            continue
        # When the agent updates, print that
        elif event.type == "agent_updated_stream_event":
            print(f"Agent updated: {event.new_agent.name}")
            continue
        # When items are generated, print them
        elif event.type == "run_item_stream_event":
            if event.item.type == "tool_call_item":
                print("-- Tool was called")
            elif event.item.type == "tool_call_output_item":
                print(f"-- Tool output: {event.item.output}")
            elif event.item.type == "message_output_item":
                print(f"-- Message output:\n {ItemHelpers.text_message_output(event.item)}")
            else:
                pass  # Ignore other event types

    print("=== Run complete ===")


if __name__ == "__main__":
    asyncio.run(main())
```
