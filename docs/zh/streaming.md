---
search:
  exclude: true
---
# 流式传输

流式传输可让你订阅智能体运行过程中的更新。这对于向最终用户显示进度更新和部分响应非常有用。

若要进行流式传输，可以调用 [`Runner.run_streamed()`][agents.run.Runner.run_streamed]，它会返回一个 [`RunResultStreaming`][agents.result.RunResultStreaming]。调用 `result.stream_events()` 会得到由 [`StreamEvent`][agents.stream_events.StreamEvent] 对象组成的异步流，下文将对这些对象进行说明。

持续消费 `result.stream_events()`，直至异步迭代器结束。只有迭代器结束后，流式运行才算完成；会话持久化、审批记录维护或历史压缩等后处理操作可能会在最后一个可见词元到达后才完成。循环退出时，`result.is_complete` 会反映最终的运行状态。

## 原始响应事件 {#raw-response-events}

[`RawResponsesStreamEvent`][agents.stream_events.RawResponsesStreamEvent] 对象封装了直接从LLM传递的原始事件。每个对象的 `data` 字段都包含一个OpenAI Responses API事件，其类型可能是 `response.created` 或 `response.output_text.delta`。如果你希望在响应消息生成后立即以流式方式将其传输给用户，这些事件会很有用。

计算机工具原始事件与存储结果一样，保留了预览版与正式发布版（GA）之间的区别。预览版流程会流式传输包含一个 `action` 的 `computer_call` 项，而 `gpt-5.5` 可以流式传输包含批量 `actions[]` 的 `computer_call` 项。更高层级的 [`RunItemStreamEvent`][agents.stream_events.RunItemStreamEvent] 接口不会为此添加仅用于计算机工具的特殊事件名称：这两种形式仍然都以 `tool_called` 的形式呈现，而截图结果则以封装 `computer_call_output` 项的 `tool_output` 形式返回。

例如，以下代码会逐词元输出LLM生成的文本。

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

## 流式传输与审批 {#streaming-and-approvals}

流式传输兼容因工具审批而暂停的运行。如果某个工具需要审批，`result.stream_events()` 会结束，待处理的审批会显示在 [`RunResultStreaming.interruptions`][agents.result.RunResultStreaming.interruptions] 中。使用 `result.to_state()` 将结果转换为 [`RunState`][agents.run_state.RunState]，批准或拒绝中断，然后使用 `Runner.run_streamed(...)` 恢复运行。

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

有关完整的暂停和恢复演练，请参阅[人在回路指南](human_in_the_loop.md)。

## 当前轮次结束后的流式传输取消 {#cancel-streaming-after-the-current-turn}

如果需要中途停止流式运行，请调用 [`result.cancel()`][agents.result.RunResultStreaming.cancel]。默认情况下，这会立即停止运行。若要让当前轮次完整结束后再停止，请改为调用 `result.cancel(mode="after_turn")`。

只有 `result.stream_events()` 结束后，流式运行才算完成。在最后一个可见词元到达后，SDK可能仍在持久化会话项、完成审批状态处理或压缩历史记录。

如果你要从 [`result.to_input_list(mode="normalized")`][agents.result.RunResultBase.to_input_list] 手动继续运行，并且 `cancel(mode="after_turn")` 在工具轮次之后停止，请使用该规范化输入重新运行 `result.last_agent`，以继续尚未完成的现有用户轮次，而不是立即追加新的用户轮次。

-   如果在恢复尚未完成的运行之前收到了新的用户输入，请使用 `result.to_state()` 转换已消费完流的结果，调用 [`state.add_input(...)`][agents.run_state.RunState.add_input]，然后从该状态恢复运行。运行器会在下一次模型调用之前立即接纳暂存的输入；有关在重写重复消息后保存这些消息的示例，请参阅[恢复前添加输入](results.md#add-input-before-resuming)。
-   如果流式运行因工具审批而停止，请勿将其视为新的轮次。完成流的消费，检查 `result.interruptions`，然后从 `result.to_state()` 恢复运行。
-   使用 [`RunConfig.session_input_callback`][agents.run.RunConfig.session_input_callback] 可自定义在下一次模型调用之前合并检索到的会话历史记录与新用户输入的方式。有关在重写重复消息后保存这些消息的示例，请参阅[控制历史记录与新输入的合并方式](sessions/index.md#control-how-history-and-new-input-merge)。

### 事件消费者提前退出时的停止机制 {#stop-when-your-event-consumer-exits-early}

后台运行与事件消费者具有各自独立的生命周期。如果应用程序跳出遍历事件的 `async for` 循环、在处理事件时引发异常，或者在消费者处理事件时取消消费者，运行仍可能继续执行模型调用和工具调用。仅使用 `aclose()` 关闭事件迭代器会等待运行结束，并不会请求取消。在消费者等待下一个事件时取消消费者，会请求取消运行，因此不要依赖取消发生的位置来停止不需要的工作。

当一个消费者独占该运行时，请在提前退出时显式取消运行并等待清理完成。在此示例中，`agent` 是你的智能体，`forward(event)` 是应用程序的异步事件处理程序：

```python
from agents import Runner

result = Runner.run_streamed(agent, input="Please tell me 5 jokes.")
events = result.stream_events()
exhausted = False
try:
    async for event in events:
        await forward(event)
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

正常消费完毕不会改变结果。提前执行 `break`、处理程序发生异常或消费者被取消时，都会进入清理代码块。`cancel()` 会请求取消；消费清理流会执行SDK的流清理路径。无论是 `result.is_complete` 还是清理流处理完毕，都不能保证工具内部的每个异步终结器都已完成。依赖这些终结器的应用程序必须单独跟踪并等待工具清理完成。

此示例假设只有一个消费者，并且异步工具采用协作式取消。清理期间再次取消可能会中断清理代码块，而清理失败可能会取代原始异常。必须处理这些情况的应用程序需要使用受监督的清理任务和明确的错误处理策略。取消操作无法撤销已经发生的工具影响。

## 运行项事件与智能体事件 {#run-item-events-and-agent-events}

[`RunItemStreamEvent`][agents.stream_events.RunItemStreamEvent] 是更高层级的事件。它们会在某个项完全生成后通知你。这样，你就可以按“消息已生成”“工具已运行”等层级推送进度更新，而不是逐词元推送。同样，[`AgentUpdatedStreamEvent`][agents.stream_events.AgentUpdatedStreamEvent] 会在当前智能体发生变化时向你提供更新（例如由任务转移导致的变化）。

### 运行项事件名称 {#run-item-event-names}

`RunItemStreamEvent.name` 使用一组固定的语义事件名称：

-   `message_output_created`
-   `handoff_requested`
-   `handoff_occured`
-   `tool_called`
-   `tool_search_called`
-   `tool_search_output_created`
-   `tool_output`
-   `reasoning_item_created`
-   `mcp_approval_requested`
-   `mcp_approval_response`
-   `mcp_list_tools`

为保持向后兼容，`handoff_occured` 是有意拼错的。

任务转移调用只会以 `handoff_requested` 的形式发出；不会同时以 `tool_called` 的形式发出。同一轮次中的普通函数工具调用仍会发出 `tool_called`。

使用托管工具搜索时，模型发出工具搜索请求时会发出 `tool_search_called`，而 Responses API 返回已加载的子集时会发出 `tool_search_output_created`。

使用程序化工具调用时，生成的 `program` 和由程序拥有的普通子工具调用都会发出 `tool_called`。子工具输出以及与生成的 `program` 匹配的 `program_output` 都会发出 `tool_output`。由程序拥有的托管 MCP `mcp_approval_request` 和 `mcp_list_tools` 项属于例外：它们分别以 `mcp_approval_requested` 和 `mcp_list_tools` 的形式发出，并分别封装 [`MCPApprovalRequestItem`][agents.items.MCPApprovalRequestItem] 和 [`MCPListToolsItem`][agents.items.MCPListToolsItem]。检查原始项的 `type` 可区分其余各项；由程序拥有的子调用还会带有类型为 `program` 的 `caller`，其调用方 ID 用于标识父程序。

例如，以下代码会忽略原始事件，并以流式方式向用户传输更新。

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