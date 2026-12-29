# Results

When you call the `Runner.run` methods, you receive one of two result types:

-   [`RunResult`][agents.result.RunResult] from `Runner.run(...)` or `Runner.run_sync(...)`
-   [`RunResultStreaming`][agents.result.RunResultStreaming] from `Runner.run_streamed(...)`

Both inherit from [`RunResultBase`][agents.result.RunResultBase], which exposes the shared result surfaces such as `final_output`, `new_items`, `last_agent`, `raw_responses`, and `to_state()`.

`RunResultStreaming` adds streaming-specific controls such as [`stream_events()`][agents.result.RunResultStreaming.stream_events], [`current_agent`][agents.result.RunResultStreaming.current_agent], [`is_complete`][agents.result.RunResultStreaming.is_complete], and [`cancel(...)`][agents.result.RunResultStreaming.cancel].

## Choose the right result surface

Most applications only need a few result properties or helpers:

| If you need... | Use |
| --- | --- |
| The final output of one run | `final_output` |
| A replay-ready next-turn input list with the full local transcript | `to_input_list()` |
| Rich run items with agent, tool, handoff, and approval metadata | `new_items` |
| The agent that should usually handle the next user turn | `last_agent` |
| OpenAI Responses API chaining with `previous_response_id` | `last_response_id` |
| Why the model paused and how to resume the run | [`checkpoint_reason`][agents.result.RunResultBase.checkpoint_reason] and `to_state()` |
| Pending approvals and a resumable snapshot | `interruptions` and `to_state()` |
| Metadata about the current nested `Agent.as_tool()` invocation | `agent_tool_invocation` |
| Raw model calls or guardrail diagnostics | `raw_responses` and the guardrail result arrays |

## Final output

The [`final_output`][agents.result.RunResultBase.final_output] property contains the final output of the last agent that ran. Its value can be:

-   a `str`, if the last agent did not have an `output_type` defined
-   an object of type `last_agent.output_type`, if the model produced the final answer and the last agent had an output type defined
-   `None`, if the run stopped before producing a final output, for example at a checkpoint or a tool approval

If [tool use behavior](agents.md#tool-use-behavior) ends the run with a tool result, for example with `stop_on_first_tool`, the SDK skips the model step that parses the answer using `output_type`. For a custom `output_type`, validate the tool result yourself before treating `final_output` as that type.

Output guardrails run before the run finishes. If an output guardrail expects a Pydantic model, have the tool return a validated model instance. Check the output type in the guardrail before reading model fields, because tool errors can produce a string instead. `final_output_as()` does not parse or convert the value.

!!! note

    `final_output` is typed as `Any`. Handoffs can change which agent finishes the run, so the SDK cannot statically know the full set of possible output types.

For a streamed run, finish consuming [`stream_events()`](streaming.md#choose-what-to-show-users) first. Check why the run stopped before you display an answer.

| What you see | What to do |
| --- | --- |
| `result.checkpoint_reason == "reasoning_deadline_exceeded"` | Save `result.to_state()`. The model paused, and `interruptions` is empty. [Renew the deadline](running_agents.md#resume-in-another-process) if you want the agent to continue and it has turns left. |
| `result.interruptions` contains tool calls | [Review the calls](#interruptions-and-run-state) and approve or reject each one on the saved state. |
| The agent finished with an answer | Use `result.final_output`. Earlier messages can describe work in progress. |

Custom models can supply other checkpoint reasons. Follow the model's instructions for resuming. After cancellation, [check where the run stopped](streaming.md#cancel-streaming-after-the-current-turn) before starting another turn.

## Choose which messages to show in chat

One user question can start several runs. A router might return `math` to select a tutor. The tutor answers the question in a second run. Each run has its own `final_output`. Neither the `assistant` role nor a message's `phase` tells you which output belongs in chat.

Keep the visible chat in your app. In this example, the two runs share a [server-managed conversation](running_agents.md#server-managed-conversations). The tutor already has the question and the routing decision in its history, so the second run sends only a new instruction.

```python
import asyncio

from openai import AsyncOpenAI

from agents import Agent, Runner

router = Agent(
    name="Router",
    instructions="Choose a tutor for the latest question. Reply with only 'math' or 'writing'.",
)
tutors = {
    "math": Agent(name="Math tutor", instructions="Explain the calculation."),
    "writing": Agent(name="Writing tutor", instructions="Help the user improve their prose."),
}


async def main():
    async with AsyncOpenAI() as client:
        conversation = await client.conversations.create()

    question = "How many minutes are in two hours?"
    route = await Runner.run(router, question, conversation_id=conversation.id)
    tutor = tutors.get(route.final_output)
    if tutor is None:
        raise ValueError("Expected a tutor name")

    answer = await Runner.run(
        tutor,
        [{"role": "developer", "content": "Answer the latest user question."}],
        conversation_id=conversation.id,
    )
    if not isinstance(answer.final_output, str):
        raise ValueError("Expected a text answer")

    visible_chat = [
        {"role": "user", "content": question},
        {"role": "assistant", "content": answer.final_output},
    ]
    print(visible_chat)


if __name__ == "__main__":
    asyncio.run(main())
```

Save the question and the tutor's answer from `visible_chat` in your app. Load those messages when the user reopens the chat. For the next turn, reuse the conversation ID and send only the new question. Sending `to_input_list()` would repeat items the server already has.

## Input, next-turn history, and new items

These surfaces answer different questions:

| Property or helper | What it contains | Best for |
| --- | --- | --- |
| [`input`][agents.result.RunResultBase.input] | The base input for this run segment. If a handoff input filter rewrote the history, this reflects the filtered input the run continued with. | Auditing what this run actually used as input |
| [`to_input_list()`][agents.result.RunResultBase.to_input_list] | An input-item view of the run. The default `mode="preserve_all"` keeps the converted history from `new_items`, except it does not append an exact session item occurrence already moved into SDK-default nested handoff history a second time; `mode="normalized"` prefers canonical continuation input when handoff filtering rewrites model history. | Manual chat loops, client-managed conversation state, and plain-item history inspection |
| [`new_items`][agents.result.RunResultBase.new_items] | Rich [`RunItem`][agents.items.RunItem] wrappers with agent, tool, handoff, and approval metadata. | Logs, UIs, audits, and debugging |
| [`raw_responses`][agents.result.RunResultBase.raw_responses] | Raw [`ModelResponse`][agents.items.ModelResponse] objects from each model call in the run. | Provider-level diagnostics or raw response inspection |

In practice:

-   Use `to_input_list()` when you want a plain input-item view of the run.
-   Use `to_input_list(mode="normalized")` when you want the canonical local input for the next `Runner.run(..., input=...)` call after handoff filtering or nested handoff history rewrites.
-   Use [`session=...`](sessions/index.md) when you want the SDK to load and save history for you.
-   If you are using OpenAI server-managed state with `conversation_id` or `previous_response_id`, usually pass only the new user input and reuse the stored ID instead of resending `to_input_list()`.
-   Use the default `to_input_list()` mode or `new_items` when you need the full converted history for logs, UIs, or audits.

When SDK-default nested handoff history preserves a message item verbatim, Sessions, `RunState`, and `to_input_list()` track the exact owned occurrence rather than deduplicating by content. Identical messages that occurred separately remain separate; only the already-owned occurrence is kept from being appended a second time.

When model output is converted into replayable input, `to_input_list()`, [`ModelResponse.to_input_items()`][agents.items.ModelResponse.to_input_items], and each [`RunItemBase.to_input_item()`][agents.items.RunItemBase.to_input_item] call remove provider output-only `created_by` metadata. This includes `created_by` on nested `shell_call_output` chunks. The conversion rebuilds the affected mappings and does not mutate the original raw item.

Unlike the JavaScript SDK, Python does not expose a separate `output` property containing only the model-format items newly generated during the run. Use `new_items` when you need SDK metadata, or inspect `raw_responses` when you need the raw model payloads.

Resubmitting computer-tool items as conversation input uses the raw Responses payload shape. Preview-model `computer_call` items preserve a single `action`, while `gpt-5.5` computer calls can preserve batched `actions[]`. [`to_input_list()`][agents.result.RunResultBase.to_input_list] and [`RunState`][agents.run_state.RunState] keep whichever shape the model produced, so manually resubmitting those items as conversation input, pause/resume flows, and stored transcripts continue to work across both preview and GA computer-tool calls. Local execution results still appear as `computer_call_output` items in `new_items`.

### New items

[`new_items`][agents.result.RunResultBase.new_items] gives you the richest view of what happened during the run. Common item types are:

-   [`InputItem`][agents.items.InputItem] for input the runner accepts from [a live queue](running_agents.md#send-input-to-an-active-run) or from `RunState.pending_input` before a model call
-   [`MessageOutputItem`][agents.items.MessageOutputItem] for assistant messages
-   [`ProviderItem`][agents.items.ProviderItem] for provider output the SDK keeps for replay, such as the reasoning deadline and hosted clock calls
-   [`ReasoningItem`][agents.items.ReasoningItem] for reasoning items
-   [`ToolSearchCallItem`][agents.items.ToolSearchCallItem] and [`ToolSearchOutputItem`][agents.items.ToolSearchOutputItem] for Responses tool search requests and loaded tool-search results
-   [`ToolCallItem`][agents.items.ToolCallItem] and [`ToolCallOutputItem`][agents.items.ToolCallOutputItem] for tool calls and their results
-   [`ToolApprovalItem`][agents.items.ToolApprovalItem] for tool calls that paused for approval
-   [`MCPApprovalRequestItem`][agents.items.MCPApprovalRequestItem], [`MCPApprovalResponseItem`][agents.items.MCPApprovalResponseItem], and [`MCPListToolsItem`][agents.items.MCPListToolsItem] for hosted MCP approvals and tool catalogs
-   [`HandoffCallItem`][agents.items.HandoffCallItem] and [`HandoffOutputItem`][agents.items.HandoffOutputItem] for handoff requests and completed transfers

If a tool returns text containing an unpaired Unicode surrogate, for example from an undecodable filename, the SDK escapes it as literal text such as `\udcff` for session storage and model input. This also applies to structured function output text and filenames and to shell output streams. The original tool result in `new_items` remains unchanged.

Choose `new_items` over `to_input_list()` whenever you need agent associations, tool outputs, handoff boundaries, or approval boundaries.

When you use hosted tool search, inspect `ToolSearchCallItem.raw_item` to see the search request the model emitted, and `ToolSearchOutputItem.raw_item` to see which namespaces, functions, or hosted MCP servers were loaded for that turn.

With Programmatic Tool Calling, the generated `program` is a `ToolCallItem`, ordinary child tool calls owned by that program are also `ToolCallItem` entries, and the matching `program_output` is a `ToolCallOutputItem`. Program-owned hosted MCP `mcp_approval_request` and `mcp_list_tools` items are exceptions: they become `MCPApprovalRequestItem` and `MCPListToolsItem` entries.

Raw items can be typed Responses objects or mappings. In particular, program-owned shell and apply-patch calls use mappings. Use a mapping-safe inspection pattern:

```python
from collections.abc import Mapping


def raw_field(item, name):
    raw_item = item.raw_item
    if isinstance(raw_item, Mapping):
        return raw_item.get(name)
    return getattr(raw_item, name, None)


raw_type = raw_field(item, "type")
caller = raw_field(item, "caller")
caller_id = (
    caller.get("caller_id") if isinstance(caller, Mapping) else getattr(caller, "caller_id", None)
)
```

For a program-owned child call, the `type` field of `caller` is `program`, and `caller_id` identifies the parent program call.

## Continue or resume the conversation

### Next-turn agent

[`last_agent`][agents.result.RunResultBase.last_agent] contains the last agent that ran. This is often the best agent to reuse for the next user turn after handoffs.

In streaming mode, [`RunResultStreaming.current_agent`][agents.result.RunResultStreaming.current_agent] updates as the run progresses, so you can observe handoffs before the stream finishes.

### Interruptions and run state

If a tool needs approval, pending approvals are exposed in [`RunResult.interruptions`][agents.result.RunResult.interruptions] or [`RunResultStreaming.interruptions`][agents.result.RunResultStreaming.interruptions]. This can include approvals raised by direct tools, by tools reached after a handoff, or by nested [`Agent.as_tool()`][agents.agent.Agent.as_tool] runs.

Call [`to_state()`][agents.result.RunResult.to_state] to capture a resumable [`RunState`][agents.run_state.RunState], approve or reject the pending items, and then resume with `Runner.run(...)` or `Runner.run_streamed(...)`.

When a [`ToolCallOutputItem`][agents.items.ToolCallOutputItem] output is a Pydantic model or dataclass, `RunState` serializes that output as structured data. `RunState` also traverses dictionaries, lists, and tuples and converts Pydantic models or dataclasses that it encounters in those containers; tuples are restored as lists after a JSON round trip. Other non-JSON-compatible values can fall back to their string representation, so return explicitly JSON-compatible data when an exact custom type must survive serialization.

```python
from agents import Agent, Runner

agent = Agent(name="Assistant", instructions="Use tools when needed.")
result = await Runner.run(agent, "Delete temp files that are no longer needed.")

if result.interruptions:
    state = result.to_state()
    for interruption in result.interruptions:
        state.approve(interruption)
    result = await Runner.run(agent, state)
```

#### Recover a failed resumed Session write

A resumed run can complete approved tool work that still leads to another model call, including a handoff in the same model response, and then fail while writing the completed tool calls and outputs to a client-managed [`Session`][agents.memory.session.Session]. Keep the same [`RunState`][agents.run_state.RunState], or serialize and restore it, and retry `Runner.run(...)` or `Runner.run_streamed(...)` with the original Session backend and `session_id`. Before any later model call, the SDK reconciles the pending batch with the Session history. If the Session committed the complete batch but its acknowledgment failed, the SDK recognizes the exact history tail and does not append the batch again. If the write did not commit, the SDK retries the append. The SDK does not execute completed tools, tool guardrails, hooks, or handoffs again. The resumed run continues with the agent selected by the completed handoff.

Recovery fails closed when the Session history is not an exact match. Use the original Session backend and `session_id`, and give the resumed run exclusive access to that history. If another writer changes the history tail, only part of the pending batch is present, or the history is otherwise ambiguous, the SDK raises [`UserError`][agents.exceptions.UserError] before another model call. Repair the original Session history before resuming; do not rerun the completed work. The pending batch, selected agent, and accumulated tool guardrail results survive `RunState` JSON and string round trips, including a later approval interruption before recovery finishes. After [`stream_events()`][agents.result.RunResultStreaming.stream_events] raises the Session write error, [`RunResultStreaming.to_state()`][agents.result.RunResultStreaming.to_state] also returns a detached state that retains the same recovery data.

This recovery does not apply after the run has accepted a final output, completed its output guardrails and terminal hooks, and then failed to persist that final turn. Replaying that state could repeat terminal lifecycle effects, so the SDK marks the `RunState` as unrecoverable. Every later `Runner.run(...)` or `Runner.run_streamed(...)` attempt with that state raises [`UserError`][agents.exceptions.UserError] before Session reconciliation, sandbox preparation, model calls, tools, guardrails, or hooks. The marker survives `RunState` serialization. Check which tool actions took effect before starting a new run. This boundary also applies to a terminal function-tool output and to a `max_turns` handler output that was accepted for history.

#### Add input before resuming

If the run is still active, use [`RunInputQueue`](running_agents.md#send-input-to-an-active-run). For a remote queue, follow the [remote recovery steps](running_agents.md#resume-or-recover-a-remote-queue). The following steps apply to the in-memory queue. If a [guardrail blocks a follow-up](guardrails.md#input-guardrails-for-live-messages), wait for the run to stop. Check `updates.pending_input`, `state.pending_input` if you have a saved state, and any session history before retrying.

To replace a message still in the queue, call `updates.take_pending_input()`. Queue the replacement and any other messages you want to keep. `state.clear_pending_input()` only clears input on the state.

If you steer a run that uses `previous_response_id`, `state.pending_input` can contain the original task. Keep that task when you replace the correction. If a request times out, check whether the provider received the task before sending it again. If the SDK can't restore a hosted tool approval, review the action again before you approve it.

Use [`RunState.add_input()`][agents.run_state.RunState.add_input] when new user input arrives after a run pauses or stops after a completed turn, but before the unfinished run reaches its next model call. A string becomes a user message, and multiple calls preserve insertion order. The staged input is part of serialized `RunState`, so it survives `to_json()` / `from_json()` and `to_string()` / `from_string()` round trips.

If a tool call needs approval, review its arguments before you approve it. Staging a message does not change those arguments. For example, you can ask for a shorter summary without changing how the tool generates the report.

```python
state = result.to_state()
state.add_input("Summarize the report in two sentences.")

for interruption in state.get_interruptions():
    state.approve(interruption)

result = await Runner.run(agent, state)
```

The runner prepares the message for the agent active after the tool call and any [handoff](handoffs.md). If the handoff succeeds, the receiving agent takes over. If the handoff's `failure_error_function` handles an invocation error, the agent that requested the handoff stays active. Only stage input that you can share with either agent.

Before adding the message to the active agent's input, the runner checks the staged input against that agent's input guardrails and those from [`RunConfig`][agents.run.RunConfig]. A [model input filter](running_agents.md#call-model-input-filter) can still change or remove the message. Optional [input guardrails after a handoff](guardrails.md#input-guardrails-after-a-handoff) can also block the model call.

If the same model response requests both a function tool and a handoff, the runner attempts the handoff before applying [`stop_on_first_tool`](agents.md#tool-use-behavior). In v0.29.0, `add_input()` can still raise `UserError` while the tool awaits approval, even when the handoff later succeeds.

When a client-managed [`Session`][agents.memory.session.Session] is configured, the runner converts the accepted staged input into a durable [`InputItem`][agents.items.InputItem] and awaits the session write before issuing the model request. Without a client-managed session or server-managed conversation, the runner converts the accepted staged input into an `InputItem` before issuing the model request. For a server-managed conversation, the input remains pending until the server request accepts it. Across serialization, resume, and replay-safe retries, the SDK preserves one durable `InputItem` occurrence. This SDK occurrence guarantee is not a provider-delivery guarantee: if a retry policy returns `RetryDecision(approve_unsafe_replay=True)` after a request may have reached the provider, the runner can resend the staged input and provider-side work can repeat. Successfully admitted input appears in `new_items` as an `InputItem`. Read [`RunState.pending_input`][agents.run_state.RunState.pending_input] for a detached copy, or call [`RunState.clear_pending_input()`][agents.run_state.RunState.clear_pending_input] to discard all staged input before resuming.

`RunState.add_input()` rejects a terminal state, a state with no remaining model turns, a state in which an accepted model response is awaiting local processing, and an interrupted state whose pending tool result may end the run before another model call. In those cases, finish the current run and start a new user turn instead.

For streaming runs, finish consuming [`stream_events()`][agents.result.RunResultStreaming.stream_events] first. Check [why the run stopped](#final-output) before resuming from `result.to_state()`. For the full approval flow, see [Human-in-the-loop](human_in_the_loop.md).

### Server-managed continuation

[`last_response_id`][agents.result.RunResultBase.last_response_id] is the latest model response ID from the run. Pass it back as `previous_response_id` on the next turn when you want to continue an OpenAI Responses API chain.

If you already continue the conversation with `to_input_list()`, `session`, or `conversation_id`, you usually do not need `last_response_id`. If you need every model response from a multi-step run, inspect `raw_responses` instead.

## Agent-as-tool metadata

When a result comes from a nested [`Agent.as_tool()`][agents.agent.Agent.as_tool] run, [`agent_tool_invocation`][agents.result.RunResultBase.agent_tool_invocation] exposes immutable metadata about the enclosing `Agent.as_tool()` call:

-   `tool_name`
-   `tool_call_id`
-   `tool_arguments`

For ordinary top-level runs, `agent_tool_invocation` is `None`.

This is especially useful inside `custom_output_extractor`, where you may need the enclosing `Agent.as_tool()` call's tool name, call ID, or raw arguments while post-processing the nested result. See [Tools](tools.md) for the surrounding `Agent.as_tool()` patterns.

If you also need the parsed structured input for that nested run, read `context_wrapper.tool_input`. That is the field [`RunState`][agents.run_state.RunState] serializes generically for nested tool input, while `agent_tool_invocation` exposes metadata for the current nested invocation directly on the result.

## Streaming lifecycle and diagnostics

[`RunResultStreaming`][agents.result.RunResultStreaming] inherits the same result surfaces above, but adds streaming-specific controls:

-   [`stream_events()`][agents.result.RunResultStreaming.stream_events] to consume semantic stream events
-   [`current_agent`][agents.result.RunResultStreaming.current_agent] to track the active agent mid-run
-   [`is_complete`][agents.result.RunResultStreaming.is_complete] to see whether the stream has ended, including at a checkpoint or approval
-   [`cancel(...)`][agents.result.RunResultStreaming.cancel] to stop the run immediately or after the current turn

Keep consuming `stream_events()` until the async iterator finishes. A streaming run is not complete until that iterator ends, and summary properties such as `final_output`, `interruptions`, `raw_responses`, and session-persistence side effects may still be settling after the last visible token arrives.

If you call `cancel()`, continue consuming `stream_events()` so cancellation and cleanup can finish correctly.

Python does not expose a separate streamed `completed` promise or `error` property. `stream_events()` raises errors that terminate the run.

### Raw responses

[`raw_responses`][agents.result.RunResultBase.raw_responses] contains the raw model responses collected during the run. Multi-step runs can produce more than one response, for example across handoffs or repeated model/tool/model cycles.

[`last_response_id`][agents.result.RunResultBase.last_response_id] is just the ID from the last entry in `raw_responses`.

Each [`ModelResponse`][agents.items.ModelResponse] also exposes two diagnostics that apply to that individual model call:

-   [`request_id`][agents.items.ModelResponse.request_id] is the transport request ID when the model adapter and transport propagate one. The built-in `OpenAIResponsesModel` and `OpenAIChatCompletionsModel` propagate an available server-generated `x-request-id` on their HTTP and SSE transport paths. When the configured endpoint is the OpenAI API, log a non-`None` value in production so you can correlate failures with OpenAI support; for an OpenAI-compatible provider or proxy, use that service's support channel instead. `OpenAIResponsesWSModel` currently leaves `request_id` as `None`. Third-party adapters do not guarantee request ID propagation. The AnyLLM Chat Completions adapter and `LitellmModel` currently leave `request_id` as `None`. The Agents SDK AnyLLM Responses adapter may also leave `request_id` as `None` when it normalizes a provider response without preserving the transport request ID.
-   [`raw_usage`][agents.items.ModelResponse.raw_usage] is an opt-in, JSON-compatible snapshot of the provider's usage payload before the Agents SDK normalizes the payload. Enable `raw_usage` with `ModelSettings(preserve_raw_usage=True)`; see [Preserving provider usage payloads](usage.md#preserving-provider-usage-payloads).

`ModelResponse.request_id` and `ModelResponse.raw_usage` can each be `None`, so handle these values as optional diagnostics rather than conversation state.

### Guardrail results

Agent-level guardrails are exposed as [`input_guardrail_results`][agents.result.RunResultBase.input_guardrail_results] and [`output_guardrail_results`][agents.result.RunResultBase.output_guardrail_results].

Tool guardrails are exposed separately as [`tool_input_guardrail_results`][agents.result.RunResultBase.tool_input_guardrail_results] and [`tool_output_guardrail_results`][agents.result.RunResultBase.tool_output_guardrail_results].

These arrays accumulate across the run, so they are useful for logging decisions, storing extra guardrail metadata, or debugging why a run was blocked.

One redaction rule applies when an agent-level output guardrail blocks final output produced directly by a terminal function tool. For the blocked current response, `output_guardrail_results` replaces the rejected agent output and clears payload-bearing output metadata, while `tool_output_guardrail_results` replaces payload-bearing tool metadata. Earlier accepted results remain unchanged. The sanitized output-guardrail result is exposed as `guardrail_result` on [`OutputGuardrailTripwireTriggered`][agents.exceptions.OutputGuardrailTripwireTriggered]. Sanitized output-guardrail and tool-output-guardrail results are also exposed through streamed result state and `RunState`; see [Output guardrails](guardrails.md#output-guardrails).

### Context and usage

[`context_wrapper`][agents.result.RunResultBase.context_wrapper] exposes your app context together with SDK-managed runtime metadata such as approvals, usage, and nested `tool_input`.

Usage is tracked on `context_wrapper.usage`. For streamed runs, the usage totals can lag until the stream's final chunks have been processed. See [Context management](context.md) for the full wrapper shape and persistence caveats.
