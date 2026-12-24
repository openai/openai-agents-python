---
search:
  exclude: true
---
# 流式传输

流式传输让你可以在智能体运行过程中订阅更新，以便向最终用户展示进度和部分回复。

要使用流式传输，可以调用[`Runner.run_streamed()`][agents.run.Runner.run_streamed]，它会返回一个[`RunResultStreaming`][agents.result.RunResultStreaming]。调用`result.stream_events()`会得到一个由[`StreamEvent`][agents.stream_events.StreamEvent]对象组成的异步流。下文将介绍这些对象。

持续消费`result.stream_events()`，直到异步迭代器结束。迭代器结束后，流式运行才算完成。会话持久化、审批记录处理或历史记录压缩等后处理工作，可能在最后一个可见词元到达后才完成。循环退出时，`result.is_complete`反映的是运行的最终状态。

## 用户可见内容的选择 {#choose-what-to-show-users}

`message_output_created`事件表示智能体已生成完一条消息。智能体仍可以调用工具并生成另一条消息。例如，它可以先起草报告，再调用工具保存报告，最后确认保存成功。两条消息都会出现在流中。在这个例子中，只有确认消息是[最终输出](results.md#final-output)。

如果一次运行中发生任务转移，你可能先收到第一个智能体的文本，再收到专家智能体的文本。如果应用分别运行路由智能体和专家智能体，则每次运行都可以有自己的最终输出。向客户端发送消息前，请先[选择要在聊天界面中显示的消息](results.md#choose-which-messages-to-show-in-chat)。

如果界面只需要最终答案，请等待`result.stream_events()`成功结束。读取`result.final_output`之前，请先检查[`result.checkpoint_reason`](results.md#final-output)和[`result.interruptions`](#streaming-and-approvals)。智能体暂停时，流可能以`is_complete=True`结束。

对于结构化输出，请从经过验证的对象中选择要显示的字段。文本增量可能将一个 JSON 字段拆分到多个事件中，也可能包含多个字段的片段。

请将 SDK 事件保留在服务器端。原始事件可能包含工具参数的片段，而运行项可能包含完整参数或工具结果。`trace_include_sensitive_data=False`等[追踪设置](tracing.md#sensitive-data)不会改变事件流。即使是文本增量，也可能复述私密数据。只发送应用已针对当前用户检查过的内容。

对于进度更新，请为客户端单独构造消息。如果允许用户知道某个工具已运行，可以报告工具的进度，但不要发送其名称、参数或输出。以下示例使用你配置的`agent`和应用中的异步函数`send_to_client`。

```python
from agents import Runner

result = Runner.run_streamed(agent, input="Check the order status.")
async for event in result.stream_events():
    if event.type == "run_item_stream_event" and event.name == "tool_output":
        await send_to_client({"status": "Tool result received"})
```

如果客户端断开连接，请[停止运行并等待清理完成](#stop-when-your-event-consumer-exits-early)。

要在函数工具运行*期间*报告进度，请通过[本地上下文](context.md#local-context)传入回调或队列。让工具通过回调或队列发布更新，并向智能体返回单个结果。运行器不会将本地上下文的变化或生成器产出的值转换为流事件。

## 原始响应事件 {#raw-response-events}

[`RawResponsesStreamEvent`][agents.stream_events.RawResponsesStreamEvent]对象封装来自模型的原始事件。每个对象的`data`字段都包含一个 OpenAI Responses API 事件，其类型可以是`response.created`或`response.output_text.delta`等。文本增量是一条消息的片段，可能在智能体调用工具或将任务转移给另一个智能体之前到达。

计算机工具的原始事件与存储的结果一样，区分预览版和正式版（GA）。预览版流程会流式传输包含单个`action`的`computer_call`项，而`gpt-5.5`可以流式传输包含一批`actions[]`的`computer_call`项。更高层的[`RunItemStreamEvent`][agents.stream_events.RunItemStreamEvent]接口不会为计算机工具单独添加事件名称：两种形式都仍以`tool_called`呈现，而屏幕截图结果以`tool_output`返回，其中封装了一个`computer_call_output`项。

此示例将所有文本增量打印到本地终端，其中包括所有中间消息。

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

## 流式传输与推理截止时间 {#streaming-and-reasoning-deadlines}

使用[持久化推理](running_agents.md#persistent-reasoning)时，原始`response.incomplete`事件可以通知你推理的截止时间。请让运行器检查能否恢复运行。如果流引发错误，请先处理错误，再使用结果。

要以流式方式运行[API 客户端迁移](running_agents.md#migrate-an-api-client)示例，请将此脚本保存为`stream_migration.py`，并与`export_tests.py`和`migration.py`放在同一目录。启动 Docker 并运行`python stream_migration.py`。测试辅助程序会打印每次修订及其测试报告。脚本会在收到截止时间时将其以 UTC 打印出来，并在流结束时打印最终答案或暂停提示。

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

如果`result.checkpoint_reason == "reasoning_deadline_exceeded"`，请[恢复`saved`并暂存续期操作](running_agents.md#resume-in-another-process)。如果工具需要审批，请[审查其参数](#streaming-and-approvals)。恢复运行时，可以在`Runner.run()`和`Runner.run_streamed()`之间切换。

## 流式传输与审批 {#streaming-and-approvals}

流式传输支持因工具审批而暂停的运行。如果工具需要审批，`result.stream_events()`会结束，待审批项会通过[`RunResultStreaming.interruptions`][agents.result.RunResultStreaming.interruptions]提供。使用`result.to_state()`将结果转换为[`RunState`][agents.run_state.RunState]，批准或拒绝该中断所对应的请求，然后使用`Runner.run_streamed(...)`恢复运行。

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

## 当前轮次结束后的流式传输取消 {#cancel-streaming-after-the-current-turn}

如果想在智能体继续工作时修正请求，可以[引导运行](running_agents.md#send-input-to-an-active-run)。如果引导操作中断了请求，运行器会丢弃该请求中尚未读取的事件。界面上可能已经显示了先前的文本；在流结束前，请将这些文本视为草稿。

如果需要中途停止流式运行，请调用[`result.cancel()`][agents.result.RunResultStreaming.cancel]。默认情况下，这会立即停止运行。要让当前轮次正常结束后再停止，请改用`result.cancel(mode="after_turn")`。

如果在运行器准备后续步骤时取消运行，运行器会跳过该步骤中尚未启动的输入安全防护措施。已经开始的本地会话写入可能会延迟取消。请为会话客户端设置超时。流结束后，请[检查是否有待处理的消息](running_agents.md#keep-messages-when-a-run-stops)。

`result.stream_events()`结束后，流式运行才算完成。最后一个可见词元到达后，SDK 可能仍在持久化会话项、完成审批状态处理或压缩历史记录。

如果你从[`result.to_input_list(mode="normalized")`][agents.result.RunResultBase.to_input_list]手动继续运行，且`cancel(mode="after_turn")`在工具轮次后停止，请将规范化后的输入传给`result.last_agent`重新运行，以继续尚未完成的用户轮次，而不是立即添加新的用户轮次。

- 如果在恢复未完成的运行之前收到了新的用户输入，请在消费完流后使用`result.to_state()`转换结果，调用[`state.add_input(...)`][agents.run_state.RunState.add_input]，然后从该状态恢复运行。运行器会在下一次模型调用前才纳入暂存的输入；请参阅[在恢复运行前添加输入](results.md#add-input-before-resuming)。
- 如果流式运行因工具审批而停止，请不要将其视为新的轮次。消费完流后，检查`result.interruptions`，然后从`result.to_state()`恢复运行。
- 使用[`RunConfig.session_input_callback`][agents.run.RunConfig.session_input_callback]自定义在下一次模型调用前如何合并检索到的会话历史和新的用户输入。请参阅[控制历史记录与新输入的合并方式](sessions/index.md#control-how-history-and-new-input-merge)，其中的示例展示了如何改写并保存重复的消息。

### 事件消费者提前退出时停止运行 {#stop-when-your-event-consumer-exits-early}

后台运行和事件消费者的生命周期彼此独立。如果应用提前跳出遍历事件的`async for`循环、在处理事件时引发异常，或在消费者处理事件时取消消费者，运行仍可能继续调用模型和工具。仅使用`aclose()`关闭事件迭代器只会等待运行结束，不会请求取消。如果在消费者等待下一个事件时取消消费者，则会请求取消运行。因此，不要依赖取消发生的位置来停止不再需要的工作。

当一个消费者独占运行时，请在提前退出时显式取消运行并等待清理完成。在此示例中，`agent`是你的智能体，`handle_event(event)`在服务器端处理每个事件。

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

正常消费完流不会改变结果。提前执行`break`、事件处理程序引发异常或消费者被取消，都会进入清理块。`cancel()`会请求取消；消费清理流会执行 SDK 的流清理流程。无论是`result.is_complete`还是消费完清理流，都不能保证工具内部的所有异步终结器都已执行完毕。依赖这些终结器的应用必须单独跟踪工具的清理工作，并等待其完成。

此示例假设只有一个消费者，且异步工具会配合取消。清理期间再次收到取消请求，可能会中断清理块；清理失败也可能掩盖原始异常。必须处理这些情况的应用需要由应用监督的清理任务，并制定明确的错误处理策略。取消无法撤销工具已产生的效果。

## 运行项事件与智能体事件 {#run-item-events-and-agent-events}

[`RunItemStreamEvent`][agents.stream_events.RunItemStreamEvent]是更高层级的事件，会在某个运行项生成完毕时发出通知。这样，你可以按"消息已生成"或"工具已运行"等阶段推送进度，而不是逐词元推送。类似地，当当前智能体发生变化时（例如发生任务转移后），[`AgentUpdatedStreamEvent`][agents.stream_events.AgentUpdatedStreamEvent]会提供更新。

### 运行项事件名称 {#run-item-event-names}

`RunItemStreamEvent.name`使用一组固定的语义事件名称：

- `message_output_created`
- `handoff_requested`
- `handoff_occured`
- `tool_called`
- `tool_search_called`
- `tool_search_output_created`
- `tool_output`
- `provider_item_created`
- `reasoning_item_created`
- `mcp_approval_requested`
- `mcp_approval_response`
- `mcp_list_tools`

出于向后兼容的考虑，`handoff_occured`故意保留了拼写错误。

`provider_item_created`携带一个[`ProviderItem`][agents.items.ProviderItem]。例如，`event.item.raw_item["type"]`可以是`reasoning_deadline`、`current_time_reminder`、`clock_call`或`clock_call_output`。执行流程由 Responses API 驱动。你无需发送工具结果。

任务转移调用只会作为`handoff_requested`发出，不会同时作为`tool_called`发出。同一轮次中的普通函数工具调用仍会发出`tool_called`。

使用托管工具搜索时，模型发出工具搜索请求时会发出`tool_search_called`，Responses API 返回已加载的工具子集时会发出`tool_search_output_created`。

使用程序化工具调用时，生成的`program`和由程序发起的普通子工具调用都会触发`tool_called`。子工具输出以及与生成的`program`相对应的`program_output`都会触发`tool_output`。由程序发起的托管 MCP 项`mcp_approval_request`和`mcp_list_tools`是例外：它们分别以`mcp_approval_requested`和`mcp_list_tools`发出，并分别封装[`MCPApprovalRequestItem`][agents.items.MCPApprovalRequestItem]和[`MCPListToolsItem`][agents.items.MCPListToolsItem]。请检查原始项的`type`来区分其余各项；由程序发起的子工具调用还带有`caller`，其类型为`program`，其中的调用方 ID 标识父程序。

此示例将运行项和智能体变更打印到本地控制台，供调试使用。它会跳过原始事件，但仍会打印工具结果和中间消息。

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