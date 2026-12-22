---
search:
  exclude: true
---
# 流式传输

通过流式传输，你可以在智能体运行期间订阅运行更新。这有助于向最终用户展示进度更新和部分响应。

要使用流式传输，可以调用 [`Runner.run_streamed()`][agents.run.Runner.run_streamed]，它会返回一个 [`RunResultStreaming`][agents.result.RunResultStreaming]。调用 `result.stream_events()` 会返回一个由 [`StreamEvent`][agents.stream_events.StreamEvent] 对象组成的异步流。下文将介绍这些对象。

请持续消费 `result.stream_events()`，直到异步迭代器结束。只有迭代器结束，流式运行才算完成。会话持久化、审批记录更新或历史记录压缩等后处理工作，可能在最后一个可见 token 到达后才完成。循环退出时，`result.is_complete` 反映运行的最终状态。

## 面向用户的内容选择 {#choose-what-to-show-users}

`message_output_created` 事件表示智能体已完成一条消息。智能体仍可调用工具并生成另一条消息。例如，它可能先起草一份报告，再调用工具保存报告，最后确认保存成功。流中会出现两条消息。在这个例子里，只有确认消息是[最终输出](results.md#final-output)。

如果一次运行中发生任务转移，你可能先收到第一个智能体的文本，再收到专用智能体的文本。如果应用分别运行路由智能体和专用智能体，每次运行都可以有各自的最终输出。向客户端发送消息之前，请先[选择要在聊天中显示的消息](results.md#choose-which-messages-to-show-in-chat)。

如果界面只需要最终答案，请等待 `result.stream_events()` 成功结束，并检查是否有[待处理的审批](#streaming-and-approvals)，再读取 `result.final_output`。对于结构化输出，请从已验证的对象中选择要显示的字段。文本增量可能将一个 JSON 字段拆分到多个事件中，也可能同时包含多个字段的片段。

请将 SDK 事件保留在服务器端。原始事件可能包含工具实参的片段，而运行项可能包含完整的实参或工具结果。`trace_include_sensitive_data=False` 等[追踪设置](tracing.md#sensitive-data)不会改变事件流。即使是文本增量，也可能复述私密数据。请只发送应用已确认可向当前用户展示的内容。

要报告进度，请为客户端单独构建消息。如果允许用户知道某个工具已运行，可以报告其进度，但不要发送工具名称、实参或输出。以下示例使用你配置的 `agent` 和应用中的异步函数 `send_to_client`。

```python
from agents import Runner

result = Runner.run_streamed(agent, input="Check the order status.")
async for event in result.stream_events():
    if event.type == "run_item_stream_event" and event.name == "tool_output":
        await send_to_client({"status": "Tool result received"})
```

如果客户端断开连接，请[停止运行并等待清理完成](#stop-when-your-event-consumer-exits-early)。

要在函数工具*运行期间*报告进度，请在[本地上下文](context.md#local-context)中传入回调或队列。让工具通过回调或队列发布更新，并向智能体返回单个结果。运行器不会将本地上下文的变化或生成器产出的值转换成流事件。

## 原始响应事件 {#raw-response-events}

[`RawResponsesStreamEvent`][agents.stream_events.RawResponsesStreamEvent] 对象封装模型发出的原始事件。每个对象的 `data` 字段都包含一个 OpenAI Responses API 事件，其类型可以是 `response.created` 或 `response.output_text.delta` 等。文本增量是消息的一个片段，可能在智能体调用工具或将任务转移给另一个智能体之前到达。

与存储的结果一样，计算机工具的原始事件也区分预览版和正式发布版（GA）。预览版流程以流式方式传输包含一个 `action` 的 `computer_call` 项，而 `gpt-5.5` 可以流式传输包含批量 `actions[]` 的 `computer_call` 项。更高层的 [`RunItemStreamEvent`][agents.stream_events.RunItemStreamEvent] 接口不会为此添加计算机工具专用的事件名称：两种形式都以 `tool_called` 的形式呈现，截图结果则以 `tool_output` 的形式返回，其中封装了一个 `computer_call_output` 项。

以下示例将每个文本增量都打印到本地终端，包括任何中间消息的文本增量。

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

流式传输支持因工具审批而暂停的运行。如果某个工具需要审批，`result.stream_events()` 会结束，待处理的审批会通过 [`RunResultStreaming.interruptions`][agents.result.RunResultStreaming.interruptions] 提供。使用 `result.to_state()` 将结果转换为 [`RunState`][agents.run_state.RunState]，批准或拒绝相应的中断请求，然后使用 `Runner.run_streamed(...)` 恢复运行。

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

有关暂停和恢复的完整操作流程，请参阅[人工介入指南](human_in_the_loop.md)。

## 流式传输在当前轮结束后的取消 {#cancel-streaming-after-the-current-turn}

如果需要中途停止流式运行，请调用 [`result.cancel()`][agents.result.RunResultStreaming.cancel]。默认情况下，这会立即停止运行。如果希望当前轮正常结束后再停止，请改用 `result.cancel(mode="after_turn")`。

只有 `result.stream_events()` 结束后，流式运行才算完成。最后一个可见 token 到达后，SDK 可能仍在持久化会话项、确定最终审批状态或压缩历史记录。

如果你使用 [`result.to_input_list(mode="normalized")`][agents.result.RunResultBase.to_input_list] 手动继续运行，且 `cancel(mode="after_turn")` 在一个工具轮结束后停止，请使用规范化后的输入重新运行 `result.last_agent`，以继续尚未完成的用户轮次，而不是立即追加一个新的用户轮次。

-   如果在恢复尚未完成的运行之前收到新的用户输入，请用 `result.to_state()` 转换已消费完事件流的运行结果，调用 [`state.add_input(...)`][agents.run_state.RunState.add_input]，再从该状态恢复运行。运行器会在下一次模型调用之前接纳暂存的输入；请参阅[恢复运行前添加输入](results.md#add-input-before-resuming)。
-   如果流式运行因工具审批而暂停，请不要将其视为新一轮。先消费完事件流，检查 `result.interruptions`，然后从 `result.to_state()` 恢复运行。
-   使用 [`RunConfig.session_input_callback`][agents.run.RunConfig.session_input_callback] 自定义在下一次模型调用前如何合并取回的会话历史和新的用户输入。有关先改写重复消息再保存的示例，请参阅[控制历史记录与新输入的合并方式](sessions/index.md#control-how-history-and-new-input-merge)。

### 事件消费者提前退出时的运行停止 {#stop-when-your-event-consumer-exits-early}

后台运行和事件消费者各有独立的生命周期。如果应用提前退出遍历事件的 `async for` 循环、在处理事件时抛出异常，或在消费者处理事件时取消它，后台运行仍可能继续调用模型和工具。仅使用 `aclose()` 关闭事件迭代器只会等待运行结束，不会请求取消。如果在消费者等待下一个事件时取消它，则会请求取消运行。因此，不要依赖取消恰好发生在某个执行点来停止不需要的工作。

如果运行由单个消费者负责，请在提前退出时显式取消运行，并等待清理完成。在以下示例中，`agent` 是你的智能体，`handle_event(event)` 在服务器端处理每个事件。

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

正常消费完事件流不会改变结果。提前执行 `break`、事件处理程序抛出异常或消费者被取消，都会进入清理代码块。`cancel()` 会请求取消运行；消费清理流会触发 SDK 的流清理流程。无论是 `result.is_complete` 还是消费完清理流，都不能保证工具内部的每个异步终结器都已执行完毕。依赖这些终结器的应用必须单独跟踪工具清理并等待其完成。

此示例假定只有一个消费者，且异步工具支持协作式取消。清理期间再次发生取消可能会中断清理代码块，而清理失败可能会覆盖原始异常。需要处理这些情况的应用应对清理任务进行监督，并制定明确的错误处理策略。取消无法撤销工具已经产生的效果。

## 运行项事件与智能体事件 {#run-item-events-and-agent-events}

[`RunItemStreamEvent`][agents.stream_events.RunItemStreamEvent] 是较高层级的事件，会在某个运行项完整生成时通知你。这样，你就可以按“消息已生成”“工具已运行”等粒度推送进度更新，而不是逐个推送 token。同样，[`AgentUpdatedStreamEvent`][agents.stream_events.AgentUpdatedStreamEvent] 会在当前智能体发生变化时通知你，例如发生任务转移时。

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

为保持向后兼容，`handoff_occured` 有意保留了拼写错误。

任务转移调用只会发出 `handoff_requested`，不会同时发出 `tool_called`。同一轮中的普通函数工具调用仍会发出 `tool_called`。

使用托管工具搜索时，模型发出工具搜索请求时会发出 `tool_search_called`，而 Responses API 返回已加载的工具子集时会发出 `tool_search_output_created`。

使用程序化工具调用时，生成 `program` 或发生由程序发起的普通子工具调用，都会发出 `tool_called`。子工具返回输出，或出现与生成的 `program` 相匹配的 `program_output` 时，都会发出 `tool_output`。由程序发起的托管 MCP 项 `mcp_approval_request` 和 `mcp_list_tools` 是例外：它们分别以 `mcp_approval_requested` 和 `mcp_list_tools` 的形式发出，分别封装 [`MCPApprovalRequestItem`][agents.items.MCPApprovalRequestItem] 和 [`MCPListToolsItem`][agents.items.MCPListToolsItem]。请检查原始项的 `type` 以区分其余各项；由程序发起的子调用还会携带一个 `caller`，其类型为 `program`，其调用方 ID 标识父程序。

以下示例将运行项和智能体变更打印到本地控制台，以便调试。它会跳过原始事件，但仍会打印工具结果和中间消息。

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