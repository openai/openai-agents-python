---
search:
  exclude: true
---
# 智能体运行

你可以通过 [`Runner`][agents.run.Runner] 类运行智能体。你有 3 种选择：

1. [`Runner.run()`][agents.run.Runner.run]：异步运行并返回 [`RunResult`][agents.result.RunResult]。
2. [`Runner.run_sync()`][agents.run.Runner.run_sync]：同步方法，底层直接运行 `.run()`。
3. [`Runner.run_streamed()`][agents.run.Runner.run_streamed]：异步运行并返回 [`RunResultStreaming`][agents.result.RunResultStreaming]。它会以流式传输模式调用 LLM，并在收到事件时将其流式传输给你。

```python
from agents import Agent, Runner


async def main():
    agent = Agent(name="Assistant", instructions="You are a helpful assistant")

    result = await Runner.run(agent, "Write a haiku about recursion in programming.")
    print(result.final_output)
    # Code within the code,
    # Functions calling themselves,
    # Infinite loop's dance
```

更多信息请参阅[结果指南](results.md)。

## Runner 生命周期与配置 {#runner-lifecycle-and-configuration}

### 智能体循环 {#the-agent-loop}

调用上述三个 `Runner` 方法中的任意一个时，你需要传入一个起始智能体和输入。输入可以是：

- 字符串（作为用户消息处理）；
- OpenAI Responses API 格式的输入项列表；或
- 在恢复暂停的运行或因 `cancel(mode="after_turn")` 而停止的运行时，传入 [`RunState`][agents.run_state.RunState]。该状态还可携带[为下一次恢复后的模型调用暂存的输入](results.md#add-input-before-resuming)。

然后，Runner 会执行一个循环：

1. 使用当前输入调用当前智能体的 LLM。
2. LLM 生成输出。
    1. 如果 Runner 将 LLM 的输出归类为最终输出，则循环结束并返回结果。
    2. 如果 LLM 请求任务转移，则更新当前智能体和输入，并重新运行循环。
    3. 如果 LLM 生成工具调用，则运行这些工具调用、追加结果，然后重新运行循环。
3. 如果超过传入的 `max_turns`，则抛出 [`MaxTurnsExceeded`][agents.exceptions.MaxTurnsExceeded] 异常。传入 `max_turns=None` 可禁用此轮次限制。

!!! note

    判断 LLM 输出是否被视为“最终输出”的规则是：它生成了具有所需类型的文本输出，并且没有工具调用。

### 流式传输 {#streaming}

流式传输允许你在 LLM 运行时额外接收流式事件。流结束后，[`RunResultStreaming`][agents.result.RunResultStreaming] 将包含有关此次运行的完整信息，包括生成的所有新输出。你可以调用 `.stream_events()` 获取流式事件。更多信息请参阅[流式传输指南](streaming.md)。

#### Responses WebSocket 传输（可选辅助工具） {#responses-websocket-transport-optional-helper}

如果启用 OpenAI Responses WebSocket 传输，你仍可继续使用常规的 `Runner` API。建议使用 WebSocket 会话辅助工具来复用连接，但这不是必需的。

这是通过 WebSocket 传输运行的 Responses API，而不是 [Realtime API](realtime/guide.md)。

有关传输方式选择规则，以及使用具体模型对象或自定义提供商时的注意事项，请参阅[模型](models/index.md#responses-websocket-transport)。

##### 模式 1：不使用会话辅助工具（可用） {#pattern-1-no-session-helper-works}

如果你只需要 WebSocket 传输，而不需要 SDK 为你管理共享的提供商或会话，请使用此模式。

```python
import asyncio

from agents import Agent, Runner, set_default_openai_responses_transport


async def main():
    set_default_openai_responses_transport("websocket")

    agent = Agent(name="Assistant", instructions="Be concise.")
    result = Runner.run_streamed(agent, "Summarize recursion in one sentence.")

    async for event in result.stream_events():
        if event.type == "raw_response_event":
            continue
        print(event.type)


asyncio.run(main())
```

此模式适用于单次运行。如果重复调用 `Runner.run()` / `Runner.run_streamed()`，除非手动复用同一个 `RunConfig` / 提供商实例，否则每次运行都可能重新连接。

仅当省略 `run_config`，或基于 `dict` 的配置省略 `model_provider` 时，Runner 才拥有模型提供商。非流式运行返回后，或流式运行结束后（包括错误和取消路径），Runner 会关闭这个隐式创建的提供商。如果传入 `RunConfig` 实例，或传入包含 `model_provider` 的 `dict`，则该提供商归你的应用所有；Runner 会保持其打开状态以便复用，而你的应用最终必须调用其 `aclose()` 方法。

##### 模式 2：使用 `responses_websocket_session()`（建议用于多轮复用） {#pattern-2-use-responses_websocket_session-recommended-for-multi-turn-reuse}

如果希望在多次运行之间共享支持 WebSocket 的提供商和 `RunConfig`，请使用 [`responses_websocket_session()`][agents.responses_websocket_session]；这也包括继承同一 `run_config` 的嵌套“智能体作为工具”调用。

```python
import asyncio

from agents import Agent, responses_websocket_session


async def main():
    agent = Agent(name="Assistant", instructions="Be concise.")

    async with responses_websocket_session(
        responses_websocket_options={"ping_interval": 20.0, "ping_timeout": 60.0},
    ) as ws:
        first = ws.run_streamed(agent, "Say hello in one short sentence.")
        async for _event in first.stream_events():
            pass

        second = ws.run_streamed(
            agent,
            "Now say goodbye.",
            previous_response_id=first.last_response_id,
        )
        async for _event in second.stream_events():
            pass


asyncio.run(main())
```

请在上下文退出前完成对流式结果的消费。在 WebSocket 请求仍在进行时退出上下文，可能会强制关闭共享连接。

服务会在每个 WebSocket 连接上逐个处理响应，并将单个连接限制为 60 分钟。该辅助工具会复用连接，但不会消除这些限制。重新连接后，`store=False` 和 ZDR 流程无法恢复未缓存的 `previous_response_id`；请使用完整输入上下文启动新的链，或根据本地管理的会话状态重新构建。有关完整的恢复行为，请参阅 [Responses WebSocket 传输说明](models/index.md#responses-websocket-transport)。

如果长时间推理轮次触发 WebSocket 保活超时，请增大 `ping_timeout`，或将 `ping_timeout=None` 设为禁用心跳超时。对于可靠性比 WebSocket 延迟更重要的运行，请使用 HTTP/SSE 传输。

### 运行配置 {#run-config}

`run_config` 参数允许你为智能体运行配置一些全局设置：

#### 常见运行配置类别 {#common-run-config-categories}

使用 `RunConfig` 可覆盖单次运行的行为，而无需更改每个智能体的定义。

##### 模型、提供商与会话默认设置 {#model-provider-and-session-defaults}

- [`model`][agents.run.RunConfig.model]：允许设置全局使用的 LLM 模型，而不受每个智能体所用 `model` 的影响。
- [`model_provider`][agents.run.RunConfig.model_provider]：用于查找模型名称的模型提供商，默认为OpenAI。
- [`model_settings`][agents.run.RunConfig.model_settings]：覆盖智能体特有的设置。例如，你可以设置全局 `temperature` 或 `top_p`。
- [`session_settings`][agents.run.RunConfig.session_settings]：在运行期间检索历史记录时，覆盖会话级默认设置（例如 `SessionSettings(limit=...)`）。
- [`session_input_callback`][agents.run.RunConfig.session_input_callback]：使用会话时，自定义每次运行 `Runner` 前如何将新的用户输入与会话历史记录合并。回调可以是同步或异步的。

##### 安全防护措施、任务转移与模型输入调整 {#guardrails-handoffs-and-model-input-shaping}

- [`input_guardrails`][agents.run.RunConfig.input_guardrails]、[`output_guardrails`][agents.run.RunConfig.output_guardrails]：在所有运行中包含的输入或输出安全防护措施列表。
- [`run_handoff_input_guardrails`][agents.run.RunConfig.run_handoff_input_guardrails]（默认为 `False`）：每次任务转移后，在目标智能体首次调用模型之前，等待其输入安全防护措施执行完毕。有关历史记录和恢复要求，请参阅[任务转移后的输入安全防护措施](guardrails.md#input-guardrails-after-a-handoff)。
- [`handoff_input_filter`][agents.run.RunConfig.handoff_input_filter]：应用于所有任务转移的全局输入过滤器，前提是相应任务转移尚未设置过滤器。输入过滤器允许你编辑发送给新智能体的输入。有关更多详细信息，请参阅 [`Handoff.input_filter`][agents.handoffs.Handoff.input_filter] 文档。
- [`nest_handoff_history`][agents.run.RunConfig.nest_handoff_history]：可选择启用的 Beta 功能，在调用下一个智能体前，将可摘要的历史记录压缩成有序的助手摘要片段，同时将无损消息项保留在原始位置。在我们稳定嵌套任务转移功能期间，此选项默认禁用；将其设为 `True` 可启用，保留为 `False` 则会原样传递原始对话记录。当 SDK 默认的嵌套历史记录已拥有某条消息时，会话、`RunState` 和 `RunResult.to_input_list()` 会避免再次追加该消息的同一实例，同时仍保留彼此独立但内容相同的消息。如果未传入 `RunConfig`，所有 [Runner 方法][agents.run.Runner]都会自动创建一个，因此快速入门和代码示例仍默认关闭此功能，并且任何显式的 [`Handoff.input_filter`][agents.handoffs.Handoff.input_filter] 回调仍会覆盖该设置。单个任务转移可通过 [`Handoff.nest_handoff_history`][agents.handoffs.Handoff.nest_handoff_history] 覆盖此设置。
- [`handoff_history_mapper`][agents.run.RunConfig.handoff_history_mapper]：可选的可调用对象，在你选择启用 `nest_handoff_history` 时接收规范化的对话记录（历史记录 + 任务转移项）。它必须返回要转发给下一个智能体的确切输入项列表，以替换内置的有序摘要片段，而无需编写完整的任务转移过滤器。
- [`call_model_input_filter`][agents.run.RunConfig.call_model_input_filter]：在模型调用之前立即编辑已完整准备的模型输入（instructions 和输入项）的钩子，例如裁剪历史记录或注入系统提示词。
- [`reasoning_item_id_policy`][agents.run.RunConfig.reasoning_item_id_policy]：控制 Runner 将先前输出转换为下一轮模型输入时，是保留还是省略推理项 ID。

##### 追踪与可观测性 {#tracing-and-observability}

- [`tracing_disabled`][agents.run.RunConfig.tracing_disabled]：允许你为整个运行禁用[追踪](tracing.md)。
- [`tracing`][agents.run.RunConfig.tracing]：传入 [`TracingConfig`][agents.tracing.TracingConfig]，以覆盖追踪导出设置，例如每次运行使用的追踪 API 密钥。
- [`trace_include_sensitive_data`][agents.run.RunConfig.trace_include_sensitive_data]：配置追踪中是否包含可能的敏感数据，例如 LLM 和工具调用的输入/输出。
- [`workflow_name`][agents.run.RunConfig.workflow_name]、[`trace_id`][agents.run.RunConfig.trace_id]、[`group_id`][agents.run.RunConfig.group_id]：设置此次运行的追踪工作流名称、追踪 ID 和追踪组 ID。我们建议至少设置 `workflow_name`。组 ID 是可选字段，可用于关联多次运行的追踪。
- [`trace_metadata`][agents.run.RunConfig.trace_metadata]：要包含在所有追踪中的元数据。

##### 工具执行、审批与工具错误行为 {#tool-execution-approval-and-tool-error-behavior}

- [`tool_execution`][agents.run.RunConfig.tool_execution]：配置本地工具调用在 SDK 端的执行行为，例如限制可同时运行的本地函数工具调用数量。
- [`tool_not_found_behavior`][agents.run.RunConfig.tool_not_found_behavior]：配置当模型发出的函数工具调用名称与当前智能体可用的任何函数工具均不匹配时，Runner 的处理方式。默认行为是抛出 `ModelBehaviorError`；也可以选择改为返回模型可见的错误输出。
- [`tool_name_collision_policy`][agents.run.RunConfig.tool_name_collision_policy]：配置当未命名空间化的函数工具名称与任务转移名称发生冲突时，Runner 的处理方式。默认值 `"warn"` 会记录可操作的警告，并仅公开当前分派所选的对象；`"error"` 则会在调用模型之前抛出 `UserError`。对已命名空间化工具和延迟加载工具的严格验证保持不变。
- [`tool_error_formatter`][agents.run.RunConfig.tool_error_formatter]：自定义模型可见的工具错误消息，例如审批被拒以及选择启用的工具未找到输出。

嵌套任务转移是一项可选择启用的 Beta 功能。传入 `RunConfig(nest_handoff_history=True)` 可启用有序对话记录压缩，也可以设置 `handoff(..., nest_handoff_history=True)`，仅为特定任务转移启用该功能。内置映射器会围绕无损消息项放置生成的助手摘要片段，而不是将整个对话记录折叠为一条消息。如果希望保留原始对话记录（默认行为），请勿设置该标志，或提供一个 `handoff_input_filter`（或 `handoff_history_mapper`），以完全按照你的需要转发对话。如果希望更改生成的摘要片段中使用的包装文本，而无需编写自定义映射器，请调用 [`set_conversation_history_wrappers`][agents.handoffs.set_conversation_history_wrappers]（调用 [`reset_conversation_history_wrappers`][agents.handoffs.reset_conversation_history_wrappers] 可恢复默认值）。

#### 运行配置详情 {#run-config-details}

##### `tool_execution` {#tool_execution}

如果希望配置本地函数工具在 SDK 端的行为，例如限制一次运行中本地函数工具的并发数量，请使用 `tool_execution`。

```python
from agents import Agent, RunConfig, Runner, ToolExecutionConfig

agent = Agent(name="Assistant", tools=[...])

result = await Runner.run(
    agent,
    "Run the required tool calls.",
    run_config=RunConfig(
        tool_execution=ToolExecutionConfig(
            max_function_tool_concurrency=2,
            pre_approval_tool_input_guardrails=True,
        ),
    ),
)
```

`max_function_tool_concurrency=None` 会保留默认行为：当模型在一轮中发出多个函数工具调用时，SDK 会启动所有已发出的本地函数工具调用。设置整数值可限制这些本地函数工具调用的并发运行数量。

这与提供商端的 [`ModelSettings.parallel_tool_calls`][agents.model_settings.ModelSettings.parallel_tool_calls] 相互独立。`parallel_tool_calls` 控制是否允许模型在单个响应中发出多个工具调用。`tool_execution.max_function_tool_concurrency` 控制模型发出工具调用后，SDK 如何执行本地函数工具调用。

`pre_approval_tool_input_guardrails=False` 会保留默认审批流程：如果函数工具需要审批，运行会先暂停，并且只有在审批通过后、即将执行前才运行工具输入安全防护措施。如果希望函数工具输入安全防护措施在发出待审批中断之前运行，请将其设为 `True`。通过这项审批前检查的调用，在审批后仍会再次运行相同的输入安全防护措施，因此会在执行前重新验证时效性检查。

##### `tool_not_found_behavior` {#tool_not_found_behavior}

默认情况下，如果模型发出的函数工具调用与当前智能体可用的任何函数工具均不匹配，Runner 会抛出 `ModelBehaviorError`。

如果希望运行仍可恢复，请设置 `tool_not_found_behavior="return_error_to_model"`。在此模式下，SDK 会为无法解析的工具调用追加一个 `function_call_output`，并再次运行模型，使模型能够选择可用工具或在不使用该工具的情况下作答。

```python
from agents import Agent, RunConfig, Runner

agent = Agent(name="Assistant", tools=[...])

result = await Runner.run(
    agent,
    "Handle this request with the available tools.",
    run_config=RunConfig(tool_not_found_behavior="return_error_to_model"),
)
```

目前，此选项仅适用于因工具名称查找失败而无法执行的函数工具调用。其他无效工具载荷仍沿用现有的错误处理方式。

##### `tool_error_formatter` {#tool_error_formatter}

使用 `tool_error_formatter` 可自定义 SDK 创建模型可见的工具错误输出时返回给模型的消息。

格式化程序会接收 [`ToolErrorFormatterArgs`][agents.run_config.ToolErrorFormatterArgs]，其中包含：

- `kind`：错误类别，例如 `"approval_rejected"` 或 `"tool_not_found"`。
- `tool_type`：工具运行时（`"function"`、`"computer"`、`"shell"`、`"apply_patch"` 或 `"custom"`）。
- `tool_name`：工具名称。
- `call_id`：工具调用 ID。
- `default_message`：SDK 默认的模型可见消息。
- `run_context`：当前运行上下文包装器。

返回字符串可替换该消息，返回 `None` 则使用 SDK 默认值。

```python
from agents import Agent, RunConfig, Runner, ToolErrorFormatterArgs


def format_rejection(args: ToolErrorFormatterArgs[None]) -> str | None:
    if args.kind == "approval_rejected":
        return (
            f"Tool call '{args.tool_name}' was rejected by a human reviewer. "
            "Ask for confirmation or propose a safer alternative."
        )
    if args.kind == "tool_not_found":
        return f"Tool '{args.tool_name}' is not available. Choose one of the listed tools."
    return None


agent = Agent(name="Assistant")
result = Runner.run_sync(
    agent,
    "Please delete the production database.",
    run_config=RunConfig(tool_error_formatter=format_rejection),
)
```

##### `reasoning_item_id_policy` {#reasoning_item_id_policy}

当 Runner 继续传递历史记录时（例如使用 `RunResult.to_input_list()` 或由会话支持的运行），`reasoning_item_id_policy` 控制如何将推理项转换为下一轮模型输入。

- `None` 或 `"preserve"`（默认值）：保留推理项 ID。
- `"omit"`：从生成的下一轮输入中移除推理项 ID。

`"omit"` 主要用于选择性缓解某类 Responses API 400 错误：发送的推理项带有 `id`，但缺少所需的后续项（例如 `Item 'rs_...' of type 'reasoning' was provided without its required following item.`）。

这种情况可能发生在多轮智能体运行中：SDK 根据先前输出构建后续输入（包括会话持久化、服务器管理的对话增量、流式/非流式后续轮次以及恢复路径），保留了推理项 ID，但提供商要求该 ID 必须与其对应的后续项保持配对。

设置 `reasoning_item_id_policy="omit"` 会保留推理内容，但移除推理项的 `id`，从而避免 SDK 生成的后续输入触发该 API 不变量。

适用范围说明：

- 这只会更改 SDK 构建后续输入时生成或转发的推理项。
- 它不会重写用户提供的初始输入项。
- 应用此策略后，`call_model_input_filter` 仍可有意重新引入推理 ID。

## 状态与对话管理 {#state-and-conversation-management}

### 记忆策略选择 {#choose-a-memory-strategy}

有四种常见方式可将状态带入下一轮：

| 策略 | 状态存储位置 | 最适用场景 | 下一轮传入的内容 |
| --- | --- | --- | --- |
| `result.to_input_list()` | 你的应用内存 | 小型聊天循环、完全手动控制、任何提供商 | `result.to_input_list()` 返回的列表，加上下一条用户消息 |
| `session` | 你的存储加 SDK | 持久化聊天状态、可恢复运行、自定义存储 | 同一个 `session` 实例，或指向同一存储的另一个实例 |
| `conversation_id` | OpenAI Conversations API | 希望在多个工作进程或服务之间共享的具名服务器端对话 | 同一个 `conversation_id`，加上且仅加上新的用户轮次 |
| `previous_response_id` | OpenAI Responses API | 无需创建对话资源的轻量级服务器托管续接 | `result.last_response_id`，加上且仅加上新的用户轮次 |

`result.to_input_list()` 和 `session` 由客户端管理。`conversation_id` 和 `previous_response_id` 由OpenAI管理，并且仅适用于使用 OpenAI Responses API 的情况。在大多数应用中，每个对话应选择一种持久化策略。除非你有意协调这两个层级，否则混合使用客户端管理的历史记录和OpenAI管理的状态可能会造成上下文重复。

!!! note

    在同一次运行中，会话持久化不能与服务器管理的对话设置
    （`conversation_id`、`previous_response_id` 或 `auto_previous_response_id`）结合使用。
    每次调用请选择一种方式。

### 对话与聊天线程 {#conversationschat-threads}

调用任一运行方法都可能使一个或多个智能体运行（因此会调用一次或多次 LLM），但从逻辑上看，这只代表聊天对话中的一个轮次。例如：

1. 用户轮次：用户输入文本
2. Runner 运行：第一个智能体调用 LLM、运行工具并将任务转移给第二个智能体；第二个智能体运行更多工具，然后生成输出。

智能体运行结束时，你可以选择向用户显示哪些内容。例如，可以向用户显示智能体生成的每个新项目，也可以只显示最终输出。无论采用哪种方式，用户都可能继续提出后续问题，此时可以再次调用运行方法。

#### 手动对话管理 {#manual-conversation-management}

你可以使用 [`RunResultBase.to_input_list()`][agents.result.RunResultBase.to_input_list] 方法手动管理对话历史记录，以获取下一轮的输入：

```python
from agents import Agent, Runner, trace


async def main():
    agent = Agent(name="Assistant", instructions="Reply very concisely.")

    thread_id = "thread_123"  # Example thread ID
    with trace(workflow_name="Conversation", group_id=thread_id):
        # First turn
        result = await Runner.run(agent, "What city is the Golden Gate Bridge in?")
        print(result.final_output)
        # San Francisco

        # Second turn
        new_input = result.to_input_list() + [{"role": "user", "content": "What state is it in?"}]
        result = await Runner.run(agent, new_input)
        print(result.final_output)
        # California
```

#### 使用会话自动管理对话 {#automatic-conversation-management-with-sessions}

更简单的方式是使用[会话](sessions/index.md)自动处理对话历史记录，而无需手动调用 `.to_input_list()`：

```python
from agents import Agent, Runner, SQLiteSession, trace


async def main():
    agent = Agent(name="Assistant", instructions="Reply very concisely.")

    # Create session instance
    session = SQLiteSession("conversation_123")

    thread_id = "thread_123"  # Example thread ID
    with trace(workflow_name="Conversation", group_id=thread_id):
        # First turn
        result = await Runner.run(agent, "What city is the Golden Gate Bridge in?", session=session)
        print(result.final_output)
        # San Francisco

        # Second turn - agent automatically remembers previous context
        result = await Runner.run(agent, "What state is it in?", session=session)
        print(result.final_output)
        # California
```

会话会自动：

- 在每次运行前检索对话历史记录
- 在每次运行后存储新消息
- 为不同的会话 ID 维护独立对话

有关更多详细信息，请参阅[会话文档](sessions/index.md)。


#### 服务器管理的对话 {#server-managed-conversations}

你也可以让OpenAI的对话状态功能在服务器端管理对话状态，而不是使用 `to_input_list()` 或 `Sessions` 在本地处理。这样无需手动重新发送所有历史消息，即可保留对话历史记录。使用以下任一服务器管理方式时，每次请求仅传入新轮次的输入，并复用已保存的 ID。有关更多详细信息，请参阅 [OpenAI 对话状态指南](https://platform.openai.com/docs/guides/conversation-state?api-mode=responses)。

OpenAI提供两种跨轮次追踪状态的方式：

##### 1. 使用 `conversation_id` {#1-using-conversation_id}

首先使用 OpenAI Conversations API 创建对话，然后在之后的每次调用中复用其 ID：

```python
from agents import Agent, Runner
from openai import AsyncOpenAI

client = AsyncOpenAI()


async def main():
    agent = Agent(name="Assistant", instructions="Reply very concisely.")

    # Create a server-managed conversation
    conversation = await client.conversations.create()
    conv_id = conversation.id

    while True:
        user_input = input("You: ")
        result = await Runner.run(agent, user_input, conversation_id=conv_id)
        print(f"Assistant: {result.final_output}")
```

##### 2. 使用 `previous_response_id` {#2-using-previous_response_id}

另一种选择是**响应链式连接**，其中每一轮都显式链接到上一轮的响应 ID。

```python
from agents import Agent, Runner


async def main():
    agent = Agent(name="Assistant", instructions="Reply very concisely.")

    previous_response_id = None

    while True:
        user_input = input("You: ")

        # Setting auto_previous_response_id=True enables response chaining automatically
        # for the first turn, even when there's no actual previous response ID yet.
        result = await Runner.run(
            agent,
            user_input,
            previous_response_id=previous_response_id,
            auto_previous_response_id=True,
        )
        previous_response_id = result.last_response_id
        print(f"Assistant: {result.final_output}")
```

如果运行因等待审批而暂停，并且你从 [`RunState`][agents.run_state.RunState] 恢复运行，SDK 会保留已保存的 `conversation_id` / `previous_response_id` / `auto_previous_response_id` 设置，使恢复后的轮次继续在同一个服务器管理的对话中运行。

`conversation_id` 和 `previous_response_id` 互斥。如果希望使用可在多个系统之间共享的具名对话资源，请使用 `conversation_id`。如果希望使用最轻量的 Responses API 基本组件在轮次之间续接，请使用 `previous_response_id`。

!!! note

    SDK 会通过退避机制自动重试 `conversation_locked` 错误。在服务器管理的
    对话运行中，它会在重试前回退内部对话追踪器的输入，从而能够干净地重新发送
    已准备的相同项目。

    在基于本地会话的运行中（不能与 `conversation_id`、
    `previous_response_id` 或 `auto_previous_response_id` 结合使用），SDK 还会尽力
    回滚最近持久化的输入项，以减少重试后出现重复的历史记录条目。

    即使未配置 `ModelSettings.retry`，也会执行此兼容性重试。有关针对模型请求的
    更广泛可选重试行为，请参阅 [Runner 管理的重试](models/index.md#runner-managed-retries)。

## 钩子与自定义 {#hooks-and-customization}

### 模型调用输入过滤器 {#call-model-input-filter}

使用 `call_model_input_filter` 可在模型调用之前编辑模型输入。该钩子会接收当前智能体、上下文和合并后的输入项（包括存在时的会话历史记录），并返回新的 `ModelInputData`。

返回值必须是 [`ModelInputData`][agents.run.ModelInputData] 对象。其 `input` 字段为必填项，并且必须是输入项列表。返回任何其他结构都会抛出 `UserError`。

```python
from agents import Agent, Runner, RunConfig
from agents.run import CallModelData, ModelInputData


def drop_old_messages(data: CallModelData[None]) -> ModelInputData:
    # Keep only the last 5 items and preserve existing instructions.
    trimmed = data.model_data.input[-5:]
    return ModelInputData(input=trimmed, instructions=data.model_data.instructions)


agent = Agent(name="Assistant", instructions="Answer concisely.")
result = Runner.run_sync(
    agent,
    "Explain quines",
    run_config=RunConfig(call_model_input_filter=drop_old_messages),
)
```

Runner 会将已准备输入列表的副本传给钩子，因此你可以对其进行裁剪、替换或重新排序，而无需就地修改调用方的原始列表。

如果使用会话，`call_model_input_filter` 会在会话历史记录已加载并与当前轮次合并后运行。如果希望自定义此前的合并步骤本身，请使用 [`session_input_callback`][agents.run.RunConfig.session_input_callback]。

如果通过 `conversation_id`、`previous_response_id` 或 `auto_previous_response_id` 使用OpenAI服务器管理的对话状态，则该钩子会对下一次 Responses API 调用已准备的载荷运行。该载荷可能已经只表示新轮次增量，而不是对先前历史记录的完整重放。只有你返回的项目会被标记为已发送到该服务器管理的续接中。

通过 `run_config` 为每次运行设置该钩子，以便隐去敏感数据、裁剪过长的历史记录或注入额外的系统指导。

## 错误与恢复 {#errors-and-recovery}

### 重复运行中的事件循环错误 {#event-loop-errors-in-repeated-runs}

如果运行因 `Event loop is closed` 或 `bound to a different event loop` 而失败，HTTP 客户端可能复用了来自另一个循环的连接。服务器可能已经处理了该请求。重试前请先检查结果。

如有可能，请调用一次 `asyncio.run()`，并在该循环中针对每个提示词使用 `await Runner.run(...)`。

如果工作进程需要独立的循环，请在每个循环中创建并关闭一个 OpenAI 客户端。以下代码示例使用 HTTP，并从环境中读取 `OPENAI_API_KEY`。

```python
import asyncio

from openai import AsyncOpenAI

from agents import Agent, RunConfig, Runner
from agents.models.openai_provider import OpenAIProvider


async def run_batch(prompts):
    async with AsyncOpenAI() as client:
        config = RunConfig(
            model_provider=OpenAIProvider(openai_client=client, use_responses_websocket=False)
        )
        agent = Agent(name="Assistant")
        outputs = []
        for prompt in prompts:
            result = await Runner.run(agent, prompt, run_config=config)
            outputs.append(result.final_output)
        return outputs


if __name__ == "__main__":
    print(asyncio.run(run_batch(["Hello", "Goodbye"])))
```

从同步工作进程中调用该辅助函数。

```python
def run_worker(prompt):
    return asyncio.run(run_batch([prompt]))
```

在异步工作进程中，请使用 `await run_batch(prompts)`。对于流式传输，请在客户端关闭之前完成对流的读取。

`RunConfig.model_provider` 用于解析模型名称。如果传入 `OpenAIResponsesModel` 实例，请在 `async with` 块内创建它，并向其传入同一个客户端。提供商无法替换现有模型上的客户端。

### 错误处理程序 {#error-handlers}

所有 `Runner` 入口点都接受 `error_handlers`，这是一个以错误类型为键的字典。支持的键包括 `"max_turns"`、`"model_refusal"` 和 `"invalid_final_output"`。如果希望返回可控的最终输出，而不是以相应错误结束运行，请使用这些键。

```python
from agents import (
    Agent,
    RunErrorHandlerInput,
    RunErrorHandlerResult,
    Runner,
)

agent = Agent(name="Assistant", instructions="Be concise.")


def on_max_turns(_data: RunErrorHandlerInput[None]) -> RunErrorHandlerResult:
    return RunErrorHandlerResult(
        final_output="I couldn't finish within the turn limit. Please narrow the request.",
        include_in_history=False,
    )


result = Runner.run_sync(
    agent,
    "Analyze this long transcript",
    max_turns=3,
    error_handlers={"max_turns": on_max_turns},
)
print(result.final_output)
```

当模型消息无法通过智能体的结构化 `output_type` 验证，或者模型未返回结构化最终消息时，请使用 `"invalid_final_output"`。处理程序可以返回应用特定的回退值，SDK 会依据同一个 `output_type` 对其进行验证。它不会重试模型调用，也不会重放任何工具副作用。返回 `None` 表示拒绝恢复。如果没有回退值，非空验证失败仍会抛出 `ModelBehaviorError`，而空结构化响应则保留现有的下一轮行为。

```python
from pydantic import BaseModel

from agents import Agent, ModelBehaviorError, RunErrorHandlerInput, Runner


class Recipe(BaseModel):
    ingredients: list[str]
    recovered_from_invalid_output: bool = False


def on_invalid_final_output(data: RunErrorHandlerInput[None]) -> Recipe:
    assert isinstance(data.error, ModelBehaviorError)
    return Recipe(ingredients=[], recovered_from_invalid_output=True)


agent = Agent(
    name="Recipe assistant",
    instructions="Return a structured recipe.",
    output_type=Recipe,
)

result = Runner.run_sync(
    agent,
    "Plan tonight's dinner.",
    error_handlers={"invalid_final_output": on_invalid_final_output},
)
print(result.final_output)
```

`RunErrorHandlerResult.include_in_history` 默认为 `True`。对于最大轮次处理程序，这会将合成的回退输出追加到对话历史记录中，并将其持久化到已配置的会话。如果希望将回退值返回给调用方，而不将其添加到结果历史记录或会话存储中，请设置 `include_in_history=False`。

如果希望模型拒绝时生成应用特定的回退值，而不是以 `ModelRefusalError` 结束运行，请使用 `"model_refusal"`。

```python
from pydantic import BaseModel

from agents import Agent, ModelRefusalError, RunErrorHandlerInput, Runner


class Recipe(BaseModel):
    ingredients: list[str]
    refusal_reason: str | None = None


def on_model_refusal(data: RunErrorHandlerInput[None]) -> Recipe:
    assert isinstance(data.error, ModelRefusalError)
    return Recipe(ingredients=[], refusal_reason=data.error.refusal)


agent = Agent(
    name="Recipe assistant",
    instructions="Return a structured recipe.",
    output_type=Recipe,
)

result = Runner.run_sync(
    agent,
    "Make me something unsafe.",
    error_handlers={"model_refusal": on_model_refusal},
)
print(result.final_output)
```

## 持久执行集成与人工介入 {#durable-execution-integrations-and-human-in-the-loop}

有关工具审批的暂停/恢复模式，请先参阅专门的[人工介入指南](human_in_the_loop.md)。以下集成适用于运行可能经历长时间等待、重试或进程重启的持久编排场景。

### Apache Airflow {#apache-airflow}

你可以使用 Agents SDK 的 [Apache Airflow](https://airflow.apache.org/) 集成，将智能体作为 Airflow 任务运行。智能体可以通过 Airflow 连接查询数据仓库，并从存储桶中读取文件。重试时，任务可以复用已完成的模型调用和函数工具调用的结果。你可以在 Airflow UI 中审核需要审批的工具调用。有关设置和支持的版本，请参阅 [Airflow 集成指南](https://airflow.apache.org/docs/apache-airflow-providers-common-ai/stable/frameworks/openai_agents.html)。

### Dapr {#dapr}

你可以使用 Agents SDK 的 [Dapr](https://dapr.io) Diagrid 集成运行持久、长时间运行的智能体，使其能够从故障中自动恢复并支持人工介入工作流。Dapr 是一个供应商中立的 [CNCF](https://cncf.io) 工作流编排器。在[此处](https://docs.diagrid.io/getting-started/quickstarts/ai-agents/?agentframework=openai)开始使用 Dapr 和OpenAI智能体。

### Temporal {#temporal}

你可以使用 Agents SDK 的 [Temporal](https://temporal.io/) 集成运行持久、长时间运行的工作流，包括人工介入任务。你可以在[此视频](https://www.youtube.com/watch?v=fFBZqzT4DD8)中观看 Temporal 与 Agents SDK 协同完成长时间运行任务的演示，并在[此处查看文档](https://github.com/temporalio/sdk-python/tree/main/temporalio/contrib/openai_agents)。

### Restate {#restate}

你可以使用 Agents SDK 的 [Restate](https://restate.dev/) 集成构建轻量级、持久的智能体，包括人工审批、任务转移和会话管理。该集成依赖 Restate 的单二进制运行时，并支持将智能体作为进程/容器或无服务器函数运行。有关更多详细信息，请阅读[概述](https://www.restate.dev/blog/durable-orchestration-for-ai-agents-with-restate-and-openai-sdk)或查看[文档](https://docs.restate.dev/ai)。

### DBOS {#dbos}

你可以使用 Agents SDK 的 [DBOS](https://dbos.dev/) 集成运行可靠的智能体，使其能够在故障和重启期间保留进度。它支持长时间运行的智能体、人工介入工作流和任务转移，并同时支持同步和异步方法。该集成只需要 SQLite 或 Postgres 数据库。有关更多详细信息，请查看集成[仓库](https://github.com/dbos-inc/dbos-openai-agents)和[文档](https://docs.dbos.dev/integrations/openai-agents)。

## 异常 {#exceptions}

SDK 会在某些情况下抛出异常。完整列表位于 [`agents.exceptions`][]。概览如下：

- [`AgentsException`][agents.exceptions.AgentsException]：这是 SDK 抛出的所有异常的基类。它作为通用类型，所有其他特定异常均派生自此类。
- [`MaxTurnsExceeded`][agents.exceptions.MaxTurnsExceeded]：当智能体的运行超过传给 `Runner.run`、`Runner.run_sync` 或 `Runner.run_streamed` 方法的 `max_turns` 限制时，会抛出此异常。它表示智能体未能在指定的智能体循环轮次（LLM 调用）内完成任务。设置 `max_turns=None` 可禁用此限制。
- [`ModelTimeoutError`][agents.exceptions.ModelTimeoutError]：当一次模型调用尝试超过 [`ModelSettings.timeout`][agents.model_settings.ModelSettings.timeout] 时，会抛出此异常。有关适用范围和重试行为，请参阅[模型调用超时](models/index.md#model-call-timeouts)。
- [`ModelBehaviorError`][agents.exceptions.ModelBehaviorError]：当底层模型（LLM）生成意外或无效的输出时，会发生此异常。这可能包括：
    - 格式错误的 JSON：模型为工具调用或直接输出提供格式错误的 JSON 结构，尤其是在定义了特定 `output_type` 的情况下。
    - 意外的工具相关失败：模型未按预期方式使用工具。
    - 失败或未完成的非流式 Responses 调用：当返回的响应终止状态为 `failed` 或 `incomplete` 时，`OpenAIResponsesModel` 和 `AnyLLMModel` 中的 Responses 路径会抛出此异常。该异常会标明终止状态，并包含响应中可用的错误或未完成详情。
- [`ToolTimeoutError`][agents.exceptions.ToolTimeoutError]：当函数工具调用超过其配置的超时时间，并且该工具使用 `timeout_behavior="raise_exception"` 时，会抛出此异常。
- [`UserError`][agents.exceptions.UserError]：当你（编写使用 SDK 的代码的人）在使用 SDK 时出错，会抛出此异常。这通常由错误的代码实现、无效配置或误用 SDK API 导致。
- [`InputGuardrailTripwireTriggered`][agents.exceptions.InputGuardrailTripwireTriggered]、[`OutputGuardrailTripwireTriggered`][agents.exceptions.OutputGuardrailTripwireTriggered]：满足输入安全防护措施的条件时会抛出 `InputGuardrailTripwireTriggered`，满足输出安全防护措施的条件时会抛出 `OutputGuardrailTripwireTriggered`。输入安全防护措施在处理前检查传入消息，而输出安全防护措施在交付前检查智能体的最终响应。