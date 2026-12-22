---
search:
  exclude: true
---
# 运行结果

调用 `Runner.run` 的方法时，会收到以下两种结果类型之一：

- [`RunResult`][agents.result.RunResult]，由 `Runner.run(...)` 或 `Runner.run_sync(...)` 返回
- [`RunResultStreaming`][agents.result.RunResultStreaming]，由 `Runner.run_streamed(...)` 返回

两者都继承自 [`RunResultBase`][agents.result.RunResultBase]，该基类提供共用的结果接口，例如 `final_output`、`new_items`、`last_agent`、`raw_responses` 和 `to_state()`。

`RunResultStreaming` 还提供流式传输专用的控制接口，例如 [`stream_events()`][agents.result.RunResultStreaming.stream_events]、[`current_agent`][agents.result.RunResultStreaming.current_agent]、[`is_complete`][agents.result.RunResultStreaming.is_complete] 和 [`cancel(...)`][agents.result.RunResultStreaming.cancel]。

## 结果接口的选择 {#choose-the-right-result-surface}

大多数应用只需要少数几个结果属性或辅助方法：

| 所需内容 | 使用 |
| --- | --- |
| 单次运行的最终输出 | `final_output` |
| 包含完整本地对话记录、可直接用于下一轮回放的输入列表 | `to_input_list()` |
| 包含智能体、工具、任务转移和审批元数据的运行条目 | `new_items` |
| 通常应处理用户下一轮输入的智能体 | `last_agent` |
| 使用 `previous_response_id` 串联OpenAI Responses API 请求 | `last_response_id` |
| 待处理的审批和可用于恢复运行的快照 | `interruptions` 和 `to_state()` |
| 当前嵌套 `Agent.as_tool()` 调用的元数据 | `agent_tool_invocation` |
| 原始模型调用或安全防护措施的诊断信息 | `raw_responses` 和安全防护措施结果数组 |

## 最终输出 {#final-output}

[`final_output`][agents.result.RunResultBase.final_output] 属性包含最后一个运行的智能体的最终输出。其值可以是：

- `str`：最后一个智能体未定义 `output_type`
- `last_agent.output_type` 类型的对象：模型生成了最终答案，且最后一个智能体定义了输出类型
- `None`：运行在生成最终输出之前停止，例如因等待审批而暂停

如果[工具使用行为](agents.md#tool-use-behavior)使运行以工具结果结束，例如使用 `stop_on_first_tool` 时，SDK 会跳过使用 `output_type` 解析答案的模型步骤。对于自定义的 `output_type`，在将 `final_output` 视为该类型之前，请自行验证工具结果。

输出安全防护措施会在运行结束前执行。如果某项输出安全防护措施要求接收 Pydantic 模型，请让工具返回经过验证的模型实例。在安全防护措施中，读取模型字段前请先检查输出类型，因为工具出错时可能返回字符串。`final_output_as()` 不会解析或转换该值。

!!! note

    `final_output` 的类型标注为 `Any`。任务转移可能改变完成运行的智能体，因此 SDK 无法静态确定所有可能的输出类型。

对于流式运行，请先完整消费 `stream_events()`，并检查是否有待处理的审批，再读取 `final_output`。请参阅[面向用户的展示内容选择](streaming.md#choose-what-to-show-users)。

## 聊天消息的展示选择 {#choose-which-messages-to-show-in-chat}

用户的一个问题可以触发多次运行。例如，路由智能体可能返回 `math` 来选择辅导智能体，再由辅导智能体在第二次运行中回答问题。每次运行都有自己的 `final_output`。无论是 `assistant` 角色，还是消息的 `phase`，都无法说明哪项输出应该显示在聊天中。

请在应用中自行维护用户可见的聊天记录。在此示例中，两次运行共享一个[服务端管理的会话](running_agents.md#server-managed-conversations)。辅导智能体的历史记录中已有用户问题和路由决定，因此第二次运行只发送一条新指令。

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

在应用中保存用户的问题，以及从 `visible_chat` 获取的辅导智能体答案。用户重新打开聊天时，加载这些消息。下一轮请复用会话 ID，只发送新问题。发送 `to_input_list()` 会重复提交服务端已有的条目。

## 输入、下一轮历史记录与新增条目 {#input-next-turn-history-and-new-items}

这些接口分别回答不同的问题：

| 属性或辅助方法 | 包含的内容 | 最适合的用途 |
| --- | --- | --- |
| [`input`][agents.result.RunResultBase.input] | 当前运行片段的基础输入。如果任务转移的输入过滤器改写了历史记录，此属性反映改写后用于继续运行的输入。 | 审计本次运行实际使用的输入 |
| [`to_input_list()`][agents.result.RunResultBase.to_input_list] | 以输入条目形式呈现运行记录。默认的 `mode="preserve_all"` 保留从 `new_items` 转换而来的历史记录，但不会重复附加已移入 SDK 默认嵌套任务转移历史的同一次会话条目；如果任务转移过滤改写了模型历史记录，`mode="normalized"` 会优先使用用于继续运行的规范输入。 | 手动管理聊天循环、管理客户端会话状态，以及检查普通条目形式的历史记录 |
| [`new_items`][agents.result.RunResultBase.new_items] | 包含智能体、工具、任务转移和审批元数据的 [`RunItem`][agents.items.RunItem] 包装对象。 | 日志、界面、审计和调试 |
| [`raw_responses`][agents.result.RunResultBase.raw_responses] | 运行中每次模型调用返回的原始 [`ModelResponse`][agents.items.ModelResponse] 对象。 | 诊断提供方层面的问题或检查原始响应 |

实际使用时：

- 需要以普通输入条目的形式查看运行记录时，使用 `to_input_list()`。
- 如果任务转移过滤或嵌套任务转移历史改写了历史记录，且你需要为下一次 `Runner.run(..., input=...)` 调用获取规范的本地输入，请使用 `to_input_list(mode="normalized")`。
- 如果希望 SDK 自动加载和保存历史记录，请使用 [`session=...`](sessions/index.md)。
- 如果通过 `conversation_id` 或 `previous_response_id` 使用OpenAI服务端管理的状态，通常只需传入用户的新输入并复用已保存的 ID，无需重新发送 `to_input_list()`。
- 需要完整转换后的历史记录用于日志、界面或审计时，请使用默认的 `to_input_list()` 模式或 `new_items`。

当 SDK 默认的嵌套任务转移历史原样保留某条消息时，会话、`RunState` 和 `to_input_list()` 会跟踪已归入该历史的具体条目实例，而不是按内容去重。内容相同但分别出现的消息仍各自保留；只有已归入该历史的那一次不会被再次附加。

将模型输出转换为可回放的输入时，`to_input_list()`、[`ModelResponse.to_input_items()`][agents.items.ModelResponse.to_input_items] 和每次 [`RunItemBase.to_input_item()`][agents.items.RunItemBase.to_input_item] 调用都会移除提供方仅用于输出的 `created_by` 元数据，包括嵌套 `shell_call_output` 数据块上的 `created_by`。转换会重建受影响的映射，不会修改原始条目。

与 JavaScript SDK 不同，Python SDK 不提供单独的 `output` 属性来仅存放本次运行中新生成的模型格式条目。需要 SDK 元数据时，请使用 `new_items`；需要原始模型载荷时，请检查 `raw_responses`。

将计算机工具条目作为会话输入重新提交时，会使用 Responses API 原始载荷的结构。预览版模型的 `computer_call` 条目会保留单个 `action`，而 `gpt-5.5` 计算机工具调用可以保留成批的 `actions[]`。[`to_input_list()`][agents.result.RunResultBase.to_input_list] 和 [`RunState`][agents.run_state.RunState] 会保留模型实际生成的结构，因此无论是预览版还是正式发布版的计算机工具调用，手动重新提交这些条目作为会话输入、暂停和恢复流程以及存储的对话记录都能正常使用。本地执行结果仍以 `computer_call_output` 条目的形式出现在 `new_items` 中。

### 新增条目 {#new-items}

[`new_items`][agents.result.RunResultBase.new_items] 最全面地反映了运行期间发生的情况。常见的条目类型包括：

- [`InputItem`][agents.items.InputItem]：恢复后发起模型调用前，从 `RunState.pending_input` 接纳的输入
- [`MessageOutputItem`][agents.items.MessageOutputItem]：助手消息
- [`ReasoningItem`][agents.items.ReasoningItem]：推理条目
- [`ToolSearchCallItem`][agents.items.ToolSearchCallItem] 和 [`ToolSearchOutputItem`][agents.items.ToolSearchOutputItem]：Responses API 工具搜索请求及加载的搜索结果
- [`ToolCallItem`][agents.items.ToolCallItem] 和 [`ToolCallOutputItem`][agents.items.ToolCallOutputItem]：工具调用及其结果
- [`ToolApprovalItem`][agents.items.ToolApprovalItem]：因等待审批而暂停的工具调用
- [`MCPApprovalRequestItem`][agents.items.MCPApprovalRequestItem]、[`MCPApprovalResponseItem`][agents.items.MCPApprovalResponseItem] 和 [`MCPListToolsItem`][agents.items.MCPListToolsItem]：托管MCP的审批和工具目录
- [`HandoffCallItem`][agents.items.HandoffCallItem] 和 [`HandoffOutputItem`][agents.items.HandoffOutputItem]：任务转移请求和已完成的任务转移

需要了解条目关联的智能体、工具输出、任务转移或审批的边界时，请使用 `new_items`，而不是 `to_input_list()`。

使用托管工具搜索时，请检查 `ToolSearchCallItem.raw_item` 以查看模型发出的搜索请求，并检查 `ToolSearchOutputItem.raw_item` 以查看该轮加载了哪些命名空间、函数或托管MCP服务器。

使用程序化工具调用时，生成的 `program` 是一条 `ToolCallItem`，归属于该程序的普通子工具调用也是 `ToolCallItem` 条目，对应的 `program_output` 则是一条 `ToolCallOutputItem`。归属于该程序的托管MCP `mcp_approval_request` 和 `mcp_list_tools` 条目是例外：它们分别成为 `MCPApprovalRequestItem` 和 `MCPListToolsItem` 条目。

原始条目可以是带类型的 Responses API 对象，也可以是映射。具体而言，归属于程序的 shell 和 apply-patch 调用使用映射。请采用兼容映射的检查方式：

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

对于归属于程序的子调用，`caller` 的 `type` 字段为 `program`，而 `caller_id` 标识其父级程序调用。

## 会话的继续与恢复 {#continue-or-resume-the-conversation}

### 下一轮智能体 {#next-turn-agent}

[`last_agent`][agents.result.RunResultBase.last_agent] 包含最后一个运行的智能体。发生任务转移后，它通常最适合继续处理用户的下一轮输入。

在流式传输模式下，[`RunResultStreaming.current_agent`][agents.result.RunResultStreaming.current_agent] 会随运行进度更新，因此你可以在流结束前观察任务转移。

### 中断和运行状态 {#interruptions-and-run-state}

如果工具需要审批，待处理的审批可通过 [`RunResult.interruptions`][agents.result.RunResult.interruptions] 或 [`RunResultStreaming.interruptions`][agents.result.RunResultStreaming.interruptions] 获取。这可能包括直接调用的工具、任务转移后调用的工具，或嵌套 [`Agent.as_tool()`][agents.agent.Agent.as_tool] 运行发起的审批。

调用 [`to_state()`][agents.result.RunResult.to_state] 获取可用于恢复运行的 [`RunState`][agents.run_state.RunState]，批准或拒绝待处理条目，然后使用 `Runner.run(...)` 或 `Runner.run_streamed(...)` 恢复运行。

当 [`ToolCallOutputItem`][agents.items.ToolCallOutputItem] 的输出是 Pydantic 模型或数据类时，`RunState` 会将该输出序列化为结构化数据。`RunState` 还会遍历字典、列表和元组，并转换在这些容器中遇到的 Pydantic 模型或数据类；元组在经过 JSON 序列化和反序列化后会恢复为列表。其他与 JSON 不兼容的值可能会退回到其字符串表示形式，因此如果需要在序列化后精确保留自定义类型，请返回明确与 JSON 兼容的数据。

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

#### 恢复运行后的会话写入失败处理 {#recover-a-failed-resumed-session-write}

恢复运行后，SDK 可能完成已获批准的工具工作，并且仍需发起下一次模型调用，例如同一条模型响应还包含任务转移；此时，将已完成的工具调用及其输出写入客户端管理的 [`Session`][agents.memory.session.Session] 可能失败。请保留同一个 [`RunState`][agents.run_state.RunState]，或将其序列化后再还原，然后使用原来的会话后端和 `session_id` 重试 `Runner.run(...)` 或 `Runner.run_streamed(...)`。在后续模型调用之前，SDK 会将待写入的批次与会话历史记录进行核对。如果会话已提交整个批次，但返回确认时失败，SDK 会识别出历史记录的末尾与该批次完全匹配，不会重复附加。如果写入未提交，SDK 会重试附加。SDK 不会再次执行已完成的工具调用、工具安全防护措施、钩子或任务转移。恢复后的运行会由已完成的任务转移所选定的智能体继续执行。

如果会话历史记录无法完全匹配，SDK 会停止恢复。请使用原来的会话后端和 `session_id`，并确保恢复中的运行独占访问该历史记录。如果有其他写入方更改了历史记录末尾、待写入批次仅有一部分出现在历史中，或历史记录存在其他歧义，SDK 会在再次调用模型之前抛出 [`UserError`][agents.exceptions.UserError]。请先修复原会话的历史记录，再恢复运行；不要重新执行已完成的工作。待写入批次、选定的智能体以及累积的工具安全防护措施结果在 `RunState` 经 JSON 或字符串序列化再还原后仍会保留；即使恢复完成前再次因审批而中断，这些数据也不会丢失。[`stream_events()`][agents.result.RunResultStreaming.stream_events] 抛出会话写入错误后，[`RunResultStreaming.to_state()`][agents.result.RunResultStreaming.to_state] 也会返回一份独立的状态，其中保留相同的恢复数据。

如果运行已经接受最终输出、完成输出安全防护措施和结束钩子，随后却未能持久化最后一轮，则上述恢复机制不适用。重放该状态可能会重复触发运行结束时的生命周期副作用，因此 SDK 会将 `RunState` 标记为不可恢复。此后，使用该状态尝试 `Runner.run(...)` 或 `Runner.run_streamed(...)`，都会在进行会话核对、准备沙箱、调用模型、执行工具、安全防护措施或钩子之前抛出 [`UserError`][agents.exceptions.UserError]。该标记在 `RunState` 序列化后仍会保留。请启动一次新运行，而不要重试该状态。此限制也适用于直接结束运行的函数工具输出，以及已被接受纳入历史记录的 `max_turns` 处理程序输出。

#### 恢复前的输入添加 {#add-input-before-resuming}

如果运行暂停，或在完成一轮后停止，而未完成的运行尚未发起下一次模型调用，此时收到新的用户输入，请使用 [`RunState.add_input()`][agents.run_state.RunState.add_input] 添加。字符串会转换为用户消息，多次调用时会保留插入顺序。暂存输入属于序列化后的 `RunState` 的一部分，因此经 `to_json()` / `from_json()` 或 `to_string()` / `from_string()` 序列化再还原后仍会保留。

```python
state = result.to_state()
state.add_input("Also keep the generated report in the project folder.")

for interruption in state.get_interruptions():
    state.approve(interruption)

result = await Runner.run(agent, state)
```

恢复运行时，运行器仅对暂存输入应用当前智能体的输入安全防护措施和 [`RunConfig`][agents.run.RunConfig] 中配置的输入安全防护措施。配置了客户端管理的 [`Session`][agents.memory.session.Session] 时，运行器会将通过检查的暂存输入转换为可持久保存的 [`InputItem`][agents.items.InputItem]，并等待会话写入完成后再发出模型请求。如果既没有客户端管理的会话，也没有服务端管理的会话，运行器会在发出模型请求前，将通过检查的暂存输入转换为 `InputItem`。对于服务端管理的会话，输入会保持待处理状态，直到服务端接受包含该输入的请求。在序列化、恢复运行和可安全重放的重试过程中，SDK 只保留一个持久的 `InputItem` 条目实例。SDK 对条目实例的这一保证不等于对请求只送达提供方一次的保证：如果请求可能已经到达提供方，而重试策略返回 `RetryDecision(approve_unsafe_replay=True)`，运行器可能会重新发送暂存输入，导致提供方重复处理。成功接纳的输入会以 `InputItem` 条目的形式出现在 `new_items` 中。读取 [`RunState.pending_input`][agents.run_state.RunState.pending_input] 可获取独立副本，也可以在恢复运行前调用 [`RunState.clear_pending_input()`][agents.run_state.RunState.clear_pending_input] 丢弃所有暂存输入。

`RunState.add_input()` 不接受以下状态：运行已结束、没有剩余的模型调用轮次、已接受的模型响应正在等待本地处理，或运行已中断且待处理的工具结果可能在下次模型调用之前结束运行。在这些情况下，请先完成当前运行，再开启新一轮用户交互。

对于流式运行，请先完整消费 [`stream_events()`][agents.result.RunResultStreaming.stream_events]，再检查 `result.interruptions` 并从 `result.to_state()` 恢复运行。完整的审批流程请参阅[人工参与](human_in_the_loop.md)。

### 服务端管理的会话续接 {#server-managed-continuation}

[`last_response_id`][agents.result.RunResultBase.last_response_id] 是此次运行中最新的模型响应 ID。如果要继续OpenAI Responses API 的响应链，请在下一轮将它作为 `previous_response_id` 传入。

如果已经在使用 `to_input_list()`、`session` 或 `conversation_id` 延续会话，通常无需使用 `last_response_id`。如果需要获取一次多步骤运行中的所有模型响应，请改为检查 `raw_responses`。

## 智能体作为工具的元数据 {#agent-as-tool-metadata}

当结果来自嵌套的 [`Agent.as_tool()`][agents.agent.Agent.as_tool] 运行时，[`agent_tool_invocation`][agents.result.RunResultBase.agent_tool_invocation] 会提供外层 `Agent.as_tool()` 调用的不可变元数据：

- `tool_name`
- `tool_call_id`
- `tool_arguments`

对于普通的顶层运行，`agent_tool_invocation` 为 `None`。

这在 `custom_output_extractor` 中尤其有用：对嵌套结果进行后处理时，你可能需要获取外层 `Agent.as_tool()` 调用的工具名称、调用 ID 或原始参数。有关 `Agent.as_tool()` 的相关用法，请参阅[工具](tools.md)。

如果还需要获取该嵌套运行解析后的结构化输入，请读取 `context_wrapper.tool_input`。[`RunState`][agents.run_state.RunState] 通过通用机制序列化该字段以保存嵌套工具的输入，而 `agent_tool_invocation` 则直接在结果对象上提供当前嵌套调用的元数据。

## 流式传输的生命周期与诊断 {#streaming-lifecycle-and-diagnostics}

[`RunResultStreaming`][agents.result.RunResultStreaming] 继承了上述结果接口，并提供以下流式传输专用控制接口：

- [`stream_events()`][agents.result.RunResultStreaming.stream_events]：消费带有语义信息的流事件
- [`current_agent`][agents.result.RunResultStreaming.current_agent]：跟踪运行期间当前活跃的智能体
- [`is_complete`][agents.result.RunResultStreaming.is_complete]：判断流式运行是否已彻底结束
- [`cancel(...)`][agents.result.RunResultStreaming.cancel]：立即停止运行，或在当前轮结束后停止

请持续消费 `stream_events()`，直到异步迭代器结束。只有迭代器结束，流式运行才算完成。收到最后一个可见 token 后，`final_output`、`interruptions` 和 `raw_responses` 等汇总属性可能仍在更新，会话持久化操作也可能仍在进行。

如果调用 `cancel()`，请继续消费 `stream_events()`，以确保取消和清理操作能够正常完成。

Python 不提供单独的流式 `completed` Promise 或 `error` 属性。导致运行终止的流式传输错误由 `stream_events()` 抛出，而 `is_complete` 则反映运行是否已达到终止状态。

### 原始响应 {#raw-responses}

[`raw_responses`][agents.result.RunResultBase.raw_responses] 包含运行期间收集到的原始模型响应。多步骤运行可能产生多个响应，例如在任务转移时，或反复执行模型调用、工具调用、再调用模型的循环时。

[`last_response_id`][agents.result.RunResultBase.last_response_id] 仅是 `raw_responses` 中最后一条记录的 ID。

每个 [`ModelResponse`][agents.items.ModelResponse] 还提供两项针对该次模型调用的诊断信息：

- [`request_id`][agents.items.ModelResponse.request_id] 是传输层请求 ID，前提是模型适配器和传输层都传递了该值。内置的 `OpenAIResponsesModel` 和 `OpenAIChatCompletionsModel` 会通过各自的 HTTP 和 SSE 传输路径传递可用的、由服务端生成的 `x-request-id`。如果配置的端点是OpenAI API，请在生产环境中记录非 `None` 的值，以便向OpenAI支持团队反馈时关联故障；如果使用的是兼容OpenAI的提供方或代理，请改用该服务的支持渠道。`OpenAIResponsesWSModel` 目前将 `request_id` 保留为 `None`。第三方适配器不保证传递请求 ID。AnyLLM Chat Completions 适配器和 `LitellmModel` 目前将 `request_id` 保留为 `None`。如果Agents SDK的 AnyLLM Responses 适配器在规范化提供方响应时未保留传输层请求 ID，也可能将 `request_id` 保留为 `None`。
- [`raw_usage`][agents.items.ModelResponse.raw_usage] 是一项可选择启用的功能，用于获取提供方用量载荷在Agents SDK对其进行规范化之前的 JSON 兼容快照。请使用 `ModelSettings(preserve_raw_usage=True)` 启用 `raw_usage`；参阅[保留提供方的用量载荷](usage.md#preserving-provider-usage-payloads)。

`ModelResponse.request_id` 和 `ModelResponse.raw_usage` 都可能为 `None`，因此请将它们视为可选的诊断信息，而不是会话状态。

### 安全防护措施的结果 {#guardrail-results}

智能体级安全防护措施的结果可通过 [`input_guardrail_results`][agents.result.RunResultBase.input_guardrail_results] 和 [`output_guardrail_results`][agents.result.RunResultBase.output_guardrail_results] 获取。

工具安全防护措施的结果通过 [`tool_input_guardrail_results`][agents.result.RunResultBase.tool_input_guardrail_results] 和 [`tool_output_guardrail_results`][agents.result.RunResultBase.tool_output_guardrail_results] 单独提供。

这些数组会在整个运行过程中不断累积结果，因此适合用于记录安全防护措施的判定、保存额外元数据，或排查运行被拦截的原因。

当智能体级输出安全防护措施拦截由直接结束运行的函数工具生成的最终输出时，会应用一项脱敏规则。对于当前被拦截的响应，`output_guardrail_results` 会替换被拒绝的智能体输出，并清除承载载荷的输出元数据，而 `tool_output_guardrail_results` 会替换承载载荷的工具元数据。先前已接受的结果保持不变。脱敏后的输出安全防护措施结果通过 [`OutputGuardrailTripwireTriggered`][agents.exceptions.OutputGuardrailTripwireTriggered] 的 `guardrail_result` 属性提供。脱敏后的输出安全防护措施结果和工具输出安全防护措施结果也可通过流式运行的结果状态和 `RunState` 获取；请参阅[输出安全防护措施](guardrails.md#output-guardrails)。

### 上下文和用量 {#context-and-usage}

[`context_wrapper`][agents.result.RunResultBase.context_wrapper] 提供应用上下文和由 SDK 管理的运行时元数据，例如审批、用量和嵌套的 `tool_input`。

用量记录在 `context_wrapper.usage` 上。对于流式运行，用量总计可能要等到流中的最后几个数据块处理完毕才会更新。有关包装对象的完整结构和持久化注意事项，请参阅[上下文管理](context.md)。