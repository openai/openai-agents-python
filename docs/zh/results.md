---
search:
  exclude: true
---
# 运行结果

调用 `Runner.run` 的方法时，会收到以下两种结果类型之一：

- [`RunResult`][agents.result.RunResult]：由 `Runner.run(...)` 或 `Runner.run_sync(...)` 返回
- [`RunResultStreaming`][agents.result.RunResultStreaming]：由 `Runner.run_streamed(...)` 返回

两者均继承自 [`RunResultBase`][agents.result.RunResultBase]，后者提供 `final_output`、`new_items`、`last_agent`、`raw_responses` 和 `to_state()` 等共有的结果接口。

`RunResultStreaming` 还提供流式传输专用的控制接口，例如 [`stream_events()`][agents.result.RunResultStreaming.stream_events]、[`current_agent`][agents.result.RunResultStreaming.current_agent]、[`is_complete`][agents.result.RunResultStreaming.is_complete] 和 [`cancel(...)`][agents.result.RunResultStreaming.cancel]。

## 结果接口的选择 {#choose-the-right-result-surface}

大多数应用只需要少数几个结果属性或辅助方法：

| 如果需要… | 请使用 |
| --- | --- |
| 单次运行的最终输出 | `final_output` |
| 可重放的下一轮输入列表，包含完整的本地对话记录 | `to_input_list()` |
| 包含智能体、工具、任务转移和审批元数据的详细运行条目 | `new_items` |
| 通常应处理下一轮用户输入的智能体 | `last_agent` |
| 使用 `previous_response_id` 串联OpenAI Responses API 调用 | `last_response_id` |
| 模型暂停的原因及恢复运行的方法 | [`checkpoint_reason`][agents.result.RunResultBase.checkpoint_reason] 和 `to_state()` |
| 待处理的审批以及可用于恢复的快照 | `interruptions` 和 `to_state()` |
| 当前嵌套 `Agent.as_tool()` 调用的元数据 | `agent_tool_invocation` |
| 原始模型调用或安全防护措施的诊断信息 | `raw_responses` 和安全防护措施结果数组 |

## 最终输出 {#final-output}

[`final_output`][agents.result.RunResultBase.final_output] 属性包含最后一个运行的智能体的最终输出。其值可以是：

- `str`：最后一个智能体未定义 `output_type` 时
- `last_agent.output_type` 类型的对象：模型生成了最终答案，且最后一个智能体定义了输出类型时
- `None`：运行在生成最终输出之前停止时，例如到达检查点或等待工具审批

如果[工具使用行为](agents.md#tool-use-behavior)让运行以工具结果结束，例如使用 `stop_on_first_tool` 时，SDK 会跳过使用 `output_type` 解析答案的模型步骤。对于自定义 `output_type`，请先自行验证工具结果，再将 `final_output` 作为该类型使用。

输出安全防护措施会在运行结束前执行。如果某项输出安全防护措施要求 Pydantic 模型，请让工具返回已验证的模型实例。在安全防护措施中读取模型字段前，请先检查输出类型，因为工具出错时可能返回字符串。`final_output_as()` 不会解析或转换该值。

!!! note

    `final_output` 的类型为 `Any`。任务转移可能改变最终完成运行的智能体，因此 SDK 无法静态确定所有可能的输出类型。

对于流式运行，请先完整消费 [`stream_events()`](streaming.md#choose-what-to-show-users)。显示答案前，请检查运行停止的原因。

| 观察到的情况 | 处理方式 |
| --- | --- |
| `result.checkpoint_reason == "reasoning_deadline_exceeded"` | 保存 `result.to_state()`。模型已暂停，且 `interruptions` 为空。如果希望智能体继续且仍有剩余轮次，请[续期截止时间](running_agents.md#resume-in-another-process)。 |
| `result.interruptions` 包含工具调用 | [审核这些调用](#interruptions-and-run-state)，并在保存的状态上逐一批准或拒绝。 |
| 智能体已生成答案并结束运行 | 使用 `result.final_output`。此前的消息可能只是说明工作进度。 |

自定义模型可以提供其他检查点原因。请按照模型的说明恢复运行。取消后，请先[检查运行停在何处](streaming.md#cancel-streaming-after-the-current-turn)，再开始新一轮。

## 聊天中显示的消息选择 {#choose-which-messages-to-show-in-chat}

一个用户问题可以触发多次运行。例如，路由智能体可能返回 `math` 来选择一个辅导智能体，再由该智能体在第二次运行中回答问题。每次运行都有自己的 `final_output`。无论是 `assistant` 角色，还是消息的 `phase`，都无法告诉你哪个输出应显示在聊天中。

请在应用中维护用户可见的聊天记录。在此示例中，两次运行共用一个[由服务器管理的会话](running_agents.md#server-managed-conversations)。辅导智能体的历史记录中已有问题和路由决策，因此第二次运行只需发送一条新指令。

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

将问题和 `visible_chat` 中的辅导智能体答案保存在应用中。用户重新打开聊天时，加载这些消息。下一轮复用会话 ID，只发送新问题。发送 `to_input_list()` 会重复提交服务器已有的条目。

## 输入、下一轮历史记录与新增条目 {#input-next-turn-history-and-new-items}

这些接口各有不同用途：

| 属性或辅助方法 | 包含的内容 | 最适合用于 |
| --- | --- | --- |
| [`input`][agents.result.RunResultBase.input] | 本段运行的基础输入。如果任务转移输入过滤器改写了历史记录，此属性反映的是运行继续时实际使用的过滤后输入。 | 审计本次运行实际使用的输入 |
| [`to_input_list()`][agents.result.RunResultBase.to_input_list] | 以输入条目形式呈现运行内容。默认的 `mode="preserve_all"` 保留从 `new_items` 转换得到的历史记录，但不会再次追加已经移入 SDK 默认嵌套任务转移历史记录的同一次会话条目；当任务转移过滤改写模型历史记录时，`mode="normalized"` 优先使用规范的续接输入。 | 手动聊天循环、客户端管理的会话状态，以及查看不带包装的条目历史记录 |
| [`new_items`][agents.result.RunResultBase.new_items] | 带有智能体、工具、任务转移和审批元数据的 [`RunItem`][agents.items.RunItem] 包装对象。 | 日志、界面、审计和调试 |
| [`raw_responses`][agents.result.RunResultBase.raw_responses] | 运行中每次模型调用返回的原始 [`ModelResponse`][agents.items.ModelResponse] 对象。 | 提供方层面的诊断或原始响应检查 |

实际使用时：

- 如果需要以普通输入条目的形式查看运行内容，请使用 `to_input_list()`。
- 如果经过任务转移过滤或嵌套任务转移历史记录改写后，需要为下一次 `Runner.run(..., input=...)` 调用获取规范的本地输入，请使用 `to_input_list(mode="normalized")`。
- 如果希望 SDK 为你加载和保存历史记录，请使用 [`session=...`](sessions/index.md)。
- 如果通过 `conversation_id` 或 `previous_response_id` 使用由OpenAI服务器管理的状态，通常只需传入新的用户输入并复用已保存的 ID，而不是重新发送 `to_input_list()`。
- 如果需要为日志、界面或审计保留完整的转换后历史记录，请使用默认的 `to_input_list()` 模式或 `new_items`。

当 SDK 默认的嵌套任务转移历史记录原样保留某个消息条目时，Sessions、`RunState` 和 `to_input_list()` 会按具体条目及其归属跟踪，而不是按内容去重。内容相同但分别出现的消息仍作为不同条目保留；只有已被纳入历史记录的那一次出现不会被重复追加。

将模型输出转换为可重放的输入时，`to_input_list()`、[`ModelResponse.to_input_items()`][agents.items.ModelResponse.to_input_items] 以及每次 [`RunItemBase.to_input_item()`][agents.items.RunItemBase.to_input_item] 调用都会移除提供方仅用于输出的 `created_by` 元数据，包括嵌套 `shell_call_output` 数据块上的 `created_by`。转换过程会重建受影响的映射，不会修改原始条目。

与 JavaScript SDK 不同，Python 不提供单独的 `output` 属性来存放本次运行中新生成的模型格式条目。需要 SDK 元数据时，请使用 `new_items`；需要原始模型载荷时，请检查 `raw_responses`。

将计算机工具条目作为会话输入重新提交时，使用的是原始 Responses 载荷结构。预览模型的 `computer_call` 条目会保留单个 `action`，而 `gpt-5.5` 计算机调用可以保留批量的 `actions[]`。[`to_input_list()`][agents.result.RunResultBase.to_input_list] 和 [`RunState`][agents.run_state.RunState] 会保留模型实际生成的结构，因此，无论是预览版还是正式发布版的计算机工具调用，手动将这些条目作为会话输入重新提交、暂停和恢复流程以及已保存的对话记录都能继续正常使用。本地执行结果仍在 `new_items` 中以 `computer_call_output` 条目的形式呈现。

### 新增条目 {#new-items}

[`new_items`][agents.result.RunResultBase.new_items] 提供最详尽的运行记录。常见条目类型包括：

- [`InputItem`][agents.items.InputItem]：运行器在模型调用前从[实时队列](running_agents.md#send-input-to-an-active-run)或 `RunState.pending_input` 接收的输入
- [`MessageOutputItem`][agents.items.MessageOutputItem]：助手消息
- [`ProviderItem`][agents.items.ProviderItem]：SDK 为重放而保留的提供方输出，例如推理截止时间和托管时钟调用
- [`ReasoningItem`][agents.items.ReasoningItem]：推理条目
- [`ToolSearchCallItem`][agents.items.ToolSearchCallItem] 和 [`ToolSearchOutputItem`][agents.items.ToolSearchOutputItem]：Responses 工具搜索请求和已加载的工具搜索结果
- [`ToolCallItem`][agents.items.ToolCallItem] 和 [`ToolCallOutputItem`][agents.items.ToolCallOutputItem]：工具调用及其结果
- [`ToolApprovalItem`][agents.items.ToolApprovalItem]：因等待审批而暂停的工具调用
- [`MCPApprovalRequestItem`][agents.items.MCPApprovalRequestItem]、[`MCPApprovalResponseItem`][agents.items.MCPApprovalResponseItem] 和 [`MCPListToolsItem`][agents.items.MCPListToolsItem]：托管 MCP 的审批和工具目录
- [`HandoffCallItem`][agents.items.HandoffCallItem] 和 [`HandoffOutputItem`][agents.items.HandoffOutputItem]：任务转移请求和已完成的任务转移

需要了解条目关联的智能体、工具输出、任务转移边界或审批边界时，请使用 `new_items`，而不是 `to_input_list()`。

使用托管工具搜索时，检查 `ToolSearchCallItem.raw_item` 可查看模型发出的搜索请求，检查 `ToolSearchOutputItem.raw_item` 可查看该轮加载了哪些命名空间、函数或托管 MCP 服务器。

使用程序化工具调用（Programmatic Tool Calling）时，生成的 `program` 是 `ToolCallItem`，该程序所属的普通子工具调用也是 `ToolCallItem` 条目，对应的 `program_output` 则是 `ToolCallOutputItem`。程序所属的托管 MCP 条目 `mcp_approval_request` 和 `mcp_list_tools` 是例外：它们分别成为 `MCPApprovalRequestItem` 和 `MCPListToolsItem` 条目。

原始条目可以是带类型的 Responses 对象，也可以是映射。其中，程序所属的 shell 和 apply-patch 调用使用映射。请使用兼容映射的检查方式：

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

对于程序所属的子调用，`caller` 的 `type` 字段为 `program`，而 `caller_id` 标识父级程序调用。

## 会话的继续与恢复 {#continue-or-resume-the-conversation}

### 下一轮智能体 {#next-turn-agent}

[`last_agent`][agents.result.RunResultBase.last_agent] 包含最后一个运行的智能体。发生任务转移后，通常最适合复用此智能体来处理下一轮用户输入。

在流式传输模式下，[`RunResultStreaming.current_agent`][agents.result.RunResultStreaming.current_agent] 会随运行进度更新，因此可以在流结束前观察到任务转移。

### 中断与运行状态 {#interruptions-and-run-state}

如果某个工具需要审批，待处理的审批会通过 [`RunResult.interruptions`][agents.result.RunResult.interruptions] 或 [`RunResultStreaming.interruptions`][agents.result.RunResultStreaming.interruptions] 提供。这些审批可来自直接调用的工具、任务转移后调用的工具，也可来自嵌套的 [`Agent.as_tool()`][agents.agent.Agent.as_tool] 运行。

调用 [`to_state()`][agents.result.RunResult.to_state] 获取可用于恢复的 [`RunState`][agents.run_state.RunState]，批准或拒绝待处理条目，然后使用 `Runner.run(...)` 或 `Runner.run_streamed(...)` 恢复运行。

当 [`ToolCallOutputItem`][agents.items.ToolCallOutputItem] 的输出为 Pydantic 模型或数据类时，`RunState` 会将该输出序列化为结构化数据。`RunState` 也会遍历字典、列表和元组，转换这些容器中的 Pydantic 模型或数据类；元组经过 JSON 往返转换后会恢复为列表。其他与 JSON 不兼容的值可能退回到其字符串表示形式，因此，如果必须在序列化后保留确切的自定义类型，请返回明确与 JSON 兼容的数据。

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

#### 恢复运行后 Session 写入失败的恢复 {#recover-a-failed-resumed-session-write}

恢复运行后，已获批准的工具工作可能已经完成，但仍需再次调用模型，例如同一模型响应还请求了一次任务转移。此时，将已完成的工具调用及其输出写入由客户端管理的 [`Session`][agents.memory.session.Session] 可能失败。请保留同一个 [`RunState`][agents.run_state.RunState]，或将其序列化后再恢复，然后使用原 Session 后端和 `session_id` 重试 `Runner.run(...)` 或 `Runner.run_streamed(...)`。在后续任何模型调用之前，SDK 都会将待写入的批次与 Session 历史记录进行核对。如果 Session 已提交完整批次，但确认操作失败，SDK 会识别出完全匹配的历史记录末尾，不会再次追加该批次。如果写入未提交，SDK 会重试追加操作。SDK 不会重复执行已完成的工具、工具安全防护措施、钩子或任务转移。恢复后的运行将使用已完成任务转移所选定的智能体继续执行。

如果 Session 历史记录不完全匹配，SDK 会停止恢复。请使用原 Session 后端和 `session_id`，并让恢复的运行独占访问该历史记录。如果其他写入方更改了历史记录末尾、待写入的批次只有一部分已存在，或历史记录存在其他歧义，SDK 会在再次调用模型之前引发 [`UserError`][agents.exceptions.UserError]。请先修复原 Session 历史记录，再恢复运行；不要重做已完成的工作。待写入的批次、选定的智能体以及累计的工具安全防护措施结果，在 `RunState` 的 JSON 和字符串往返转换后仍会保留，即使恢复完成前再次因审批而中断也是如此。[`stream_events()`][agents.result.RunResultStreaming.stream_events] 抛出 Session 写入错误后，[`RunResultStreaming.to_state()`][agents.result.RunResultStreaming.to_state] 也会返回一份独立的状态，其中保留了相同的恢复数据。

如果运行已接受最终输出，执行完输出安全防护措施和结束阶段的钩子，却未能持久化最后一轮，则不能使用上述恢复机制。重放该状态可能会重复触发运行结束时的生命周期副作用，因此 SDK 会将 `RunState` 标记为不可恢复。此后，使用该状态尝试 `Runner.run(...)` 或 `Runner.run_streamed(...)`，均会在执行 Session 核对、沙盒准备、模型调用、工具、安全防护措施或钩子之前引发 [`UserError`][agents.exceptions.UserError]。该标记在 `RunState` 序列化后仍会保留。请开始一次新的运行，不要重试该状态。这一限制同样适用于使运行结束的函数工具输出，以及已被接受写入历史记录的 `max_turns` 处理程序输出。

#### 恢复前添加输入 {#add-input-before-resuming}

如果运行仍处于活动状态，请使用 [`RunInputQueue`](running_agents.md#send-input-to-an-active-run)。如果[安全防护措施阻止了后续输入](guardrails.md#input-guardrails-for-live-messages)，请等待运行停止。重试前，请检查 `updates.pending_input`、`state.pending_input`（如果已保存状态）以及任何会话历史记录。

要替换仍在队列中的消息，请调用 `updates.take_pending_input()`。将替换消息及其他要保留的消息重新加入队列。`state.clear_pending_input()` 仅清除状态中的输入。

如果要调整使用 `previous_response_id` 的运行，`state.pending_input` 可能包含原始任务。替换更正消息时，请保留该任务。如果请求超时，请先确认提供方是否已收到该任务，再重新发送。如果 SDK 无法恢复托管工具的审批，请重新审核操作后再批准。

如果运行已暂停，或在完成一轮后停止，但尚未结束的运行还未发起下一次模型调用，此时收到新的用户输入，请使用 [`RunState.add_input()`][agents.run_state.RunState.add_input]。字符串会转换为用户消息，多次调用时会保留插入顺序。暂存输入是序列化 `RunState` 的一部分，因此经过 `to_json()` / `from_json()` 和 `to_string()` / `from_string()` 往返转换后仍会保留。

如果工具调用需要审批，请先审核调用参数再批准。暂存消息不会更改这些参数。例如，你可以要求提供更简短的摘要，而不改变工具生成报告的方式。

```python
state = result.to_state()
state.add_input("Summarize the report in two sentences.")

for interruption in state.get_interruptions():
    state.approve(interruption)

result = await Runner.run(agent, state)
```

运行器会将消息准备好，交给工具调用和任何[任务转移](handoffs.md)之后处于活动状态的智能体。如果任务转移成功，接收方智能体将接手。如果任务转移的 `failure_error_function` 处理了调用错误，则发起任务转移的智能体仍处于活动状态。请仅暂存可以与任一智能体共享的输入。

在将消息加入当前智能体的输入之前，运行器会使用该智能体的输入安全防护措施及 [`RunConfig`][agents.run.RunConfig] 中配置的输入安全防护措施检查暂存输入。[模型输入过滤器](running_agents.md#call-model-input-filter)仍可更改或移除该消息。可选的[任务转移后的输入安全防护措施](guardrails.md#input-guardrails-after-a-handoff)也可以阻止模型调用。

如果同一个模型响应既请求调用函数工具，又请求任务转移，运行器会先尝试任务转移，再应用 [`stop_on_first_tool`](agents.md#tool-use-behavior)。在 v0.29.0 中，即使任务转移后来成功，`add_input()` 仍可能在工具等待审批期间引发 `UserError`。

如果配置了由客户端管理的 [`Session`][agents.memory.session.Session]，运行器会将已接受的暂存输入转换为持久的 [`InputItem`][agents.items.InputItem]，并等待会话写入完成后才发起模型请求。如果既没有由客户端管理的会话，也没有由服务器管理的会话，运行器会在发起模型请求前将已接受的暂存输入转换为 `InputItem`。对于由服务器管理的会话，输入会保持待处理状态，直到服务器接受该请求。在序列化、恢复和可安全重放的重试过程中，SDK 保证只持久保留一次 `InputItem` 条目。这一保证只适用于 SDK 中的条目，不保证提供方只收到一次：如果请求可能已到达提供方，而重试策略返回 `RetryDecision(approve_unsafe_replay=True)`，运行器可能会重新发送暂存输入，导致提供方重复执行工作。成功接纳的输入会以 `InputItem` 的形式出现在 `new_items` 中。读取 [`RunState.pending_input`][agents.run_state.RunState.pending_input] 可获取独立副本，也可以调用 [`RunState.clear_pending_input()`][agents.run_state.RunState.clear_pending_input] 在恢复前丢弃所有暂存输入。

`RunState.add_input()` 不接受以下状态：已终止的状态、没有剩余模型轮次的状态、已接受模型响应但仍等待本地处理的状态，以及待处理工具结果可能在下一次模型调用前结束运行的中断状态。在这些情况下，请先完成当前运行，再开始新一轮用户交互。

对于流式运行，请先完整消费 [`stream_events()`][agents.result.RunResultStreaming.stream_events]。从 `result.to_state()` 恢复之前，请检查[运行停止的原因](#final-output)。有关完整的审批流程，请参阅[人工介入](human_in_the_loop.md)。

### 服务器管理的会话续接 {#server-managed-continuation}

[`last_response_id`][agents.result.RunResultBase.last_response_id] 是本次运行中最新的模型响应 ID。如果希望延续OpenAI Responses API 的响应链，请在下一轮将其作为 `previous_response_id` 传回。

如果已经通过 `to_input_list()`、`session` 或 `conversation_id` 延续会话，通常不需要 `last_response_id`。如果需要多步骤运行中的每个模型响应，请检查 `raw_responses`。

## 智能体作为工具的元数据 {#agent-as-tool-metadata}

当结果来自嵌套的 [`Agent.as_tool()`][agents.agent.Agent.as_tool] 运行时，[`agent_tool_invocation`][agents.result.RunResultBase.agent_tool_invocation] 提供外层 `Agent.as_tool()` 调用的不可变元数据：

- `tool_name`
- `tool_call_id`
- `tool_arguments`

对于普通的顶层运行，`agent_tool_invocation` 为 `None`。

这在 `custom_output_extractor` 中尤其有用：后处理嵌套结果时，可能需要外层 `Agent.as_tool()` 调用的工具名称、调用 ID 或原始参数。有关相关的 `Agent.as_tool()` 用法，请参阅[工具](tools.md)。

如果还需要该嵌套运行中已解析的结构化输入，请读取 `context_wrapper.tool_input`。[`RunState`][agents.run_state.RunState] 使用通用机制序列化该字段以保存嵌套工具输入，而 `agent_tool_invocation` 则在结果上直接提供当前嵌套调用的元数据。

## 流式传输的生命周期与诊断 {#streaming-lifecycle-and-diagnostics}

[`RunResultStreaming`][agents.result.RunResultStreaming] 继承了上述结果接口，并提供流式传输专用的控制接口：

- [`stream_events()`][agents.result.RunResultStreaming.stream_events]：消费语义级流式事件
- [`current_agent`][agents.result.RunResultStreaming.current_agent]：跟踪运行期间当前处于活动状态的智能体
- [`is_complete`][agents.result.RunResultStreaming.is_complete]：判断流是否已结束，包括在检查点或审批处停止的情况
- [`cancel(...)`][agents.result.RunResultStreaming.cancel]：立即停止运行，或在当前轮结束后停止运行

请持续消费 `stream_events()`，直到异步迭代器结束。流式运行只有在该迭代器结束后才算完成。最后一个可见 token 到达后，`final_output`、`interruptions` 和 `raw_responses` 等汇总属性仍可能在更新，会话持久化等副作用也可能尚未完成。

如果调用了 `cancel()`，请继续消费 `stream_events()`，以便取消和清理操作正常完成。

Python 没有单独用于流式传输的 `completed` Promise 或 `error` 属性。`stream_events()` 会抛出导致运行终止的错误。

### 原始响应 {#raw-responses}

[`raw_responses`][agents.result.RunResultBase.raw_responses] 包含运行期间收集的原始模型响应。多步骤运行可能产生多个响应，例如发生任务转移，或多次经历模型调用、工具调用、再次调用模型的循环时。

[`last_response_id`][agents.result.RunResultBase.last_response_id] 只是 `raw_responses` 中最后一个条目的 ID。

每个 [`ModelResponse`][agents.items.ModelResponse] 还提供两项针对该次模型调用的诊断信息：

- 当模型适配器和传输层传递了请求 ID 时，[`request_id`][agents.items.ModelResponse.request_id] 即为传输层请求 ID。内置的 `OpenAIResponsesModel` 和 `OpenAIChatCompletionsModel` 会通过各自的 HTTP 和 SSE 传输路径传递服务器生成的 `x-request-id`（如果可用）。如果配置的端点是OpenAI API，请在生产环境中记录非 `None` 的值，以便在联系OpenAI支持团队时定位故障；如果使用的是兼容OpenAI的提供方或代理，请改用该服务的支持渠道。`OpenAIResponsesWSModel` 目前将 `request_id` 保留为 `None`。第三方适配器不保证传递请求 ID。AnyLLM Chat Completions 适配器和 `LitellmModel` 目前将 `request_id` 保留为 `None`。当Agents SDK的 AnyLLM Responses 适配器对提供方响应进行规范化且未保留传输层请求 ID 时，也可能将 `request_id` 保留为 `None`。
- [`raw_usage`][agents.items.ModelResponse.raw_usage] 是提供方用量载荷的 JSON 兼容快照，需主动启用，并在Agents SDK规范化该载荷之前生成。使用 `ModelSettings(preserve_raw_usage=True)` 启用 `raw_usage`；请参阅[保留提供方的用量载荷](usage.md#preserving-provider-usage-payloads)。

`ModelResponse.request_id` 和 `ModelResponse.raw_usage` 均可能为 `None`，因此请将这些值视为可选诊断信息，而非会话状态。

### 安全防护措施的结果 {#guardrail-results}

智能体级安全防护措施的结果通过 [`input_guardrail_results`][agents.result.RunResultBase.input_guardrail_results] 和 [`output_guardrail_results`][agents.result.RunResultBase.output_guardrail_results] 提供。

工具安全防护措施的结果则分别通过 [`tool_input_guardrail_results`][agents.result.RunResultBase.tool_input_guardrail_results] 和 [`tool_output_guardrail_results`][agents.result.RunResultBase.tool_output_guardrail_results] 提供。

这些数组会在整个运行过程中累积结果，因此可用于记录判定、保存额外的安全防护措施元数据，或排查运行被阻止的原因。

如果智能体级输出安全防护措施拦截了由终止运行的函数工具直接生成的最终输出，则适用一条脱敏规则。对于当前被拦截的响应，`output_guardrail_results` 会替换被拒绝的智能体输出，并清除含有载荷的输出元数据，而 `tool_output_guardrail_results` 会替换含有载荷的工具元数据。此前已接受的结果保持不变。经过脱敏的输出安全防护措施结果会作为 [`OutputGuardrailTripwireTriggered`][agents.exceptions.OutputGuardrailTripwireTriggered] 上的 `guardrail_result` 提供。经过脱敏的输出安全防护措施结果和工具输出安全防护措施结果也可通过流式结果状态和 `RunState` 获取；请参阅[输出安全防护措施](guardrails.md#output-guardrails)。

### 上下文与用量 {#context-and-usage}

[`context_wrapper`][agents.result.RunResultBase.context_wrapper] 提供应用上下文和由 SDK 管理的运行时元数据，例如审批、用量和嵌套 `tool_input`。

用量记录在 `context_wrapper.usage` 上。对于流式运行，用量总计的更新可能有所滞后，直到流的最后几个数据块处理完毕。有关包装对象的完整结构和持久化注意事项，请参阅[上下文管理](context.md)。