---
search:
  exclude: true
---
# 智能体运行

你可以通过 [`Runner`][agents.run.Runner] 类运行智能体。有 3 种方式：

1. [`Runner.run()`][agents.run.Runner.run]：异步运行，返回 [`RunResult`][agents.result.RunResult]。
2. [`Runner.run_sync()`][agents.run.Runner.run_sync]：同步方法，底层只是调用 `.run()`。
3. [`Runner.run_streamed()`][agents.run.Runner.run_streamed]：异步运行，返回 [`RunResultStreaming`][agents.result.RunResultStreaming]。它以流式传输模式调用 LLM，并在收到事件时立即将其传给你。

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

更多信息请参阅[运行结果指南](results.md)。

## Runner 生命周期和配置 {#runner-lifecycle-and-configuration}

### 智能体循环 {#the-agent-loop}

调用上述三种 `Runner` 方法中的任意一种时，都需要传入起始智能体和输入。输入可以是：

-   字符串（视为一条用户消息）；
-   符合 OpenAI Responses API 格式的输入项列表；
-   [`RunState`][agents.run_state.RunState]，用于恢复已暂停或因 `cancel(mode="after_turn")` 而停止的运行。该状态还可以携带[为恢复后的下一次模型调用预先准备的输入](results.md#add-input-before-resuming)。

随后，Runner 执行以下循环：

1. 使用当前输入调用当前智能体的 LLM。
2. LLM 生成输出。
    1. 如果 Runner 将 LLM 的输出判定为最终输出，则结束循环并返回结果。
    2. 如果 LLM 请求任务转移，则更新当前智能体和输入，然后重新执行循环。
    3. 如果 LLM 生成工具调用，则执行这些调用、追加结果，然后重新执行循环。
3. 如果再执行一轮就会超过 `max_turns`，Runner 将抛出 [`MaxTurnsExceeded`][agents.exceptions.MaxTurnsExceeded]。你可以[查看已完成的工作](#inspect-completed-work-after-a-turn-limit)，也可以传入 `max_turns=None` 来禁用此限制。

!!! note

    当 LLM 生成了所需类型的文本输出，且未发起任何工具调用时，该输出才会被视为“最终输出”。

### 流式传输 {#streaming}

使用流式传输时，还可以在 LLM 运行期间接收流式事件。流结束后，[`RunResultStreaming`][agents.result.RunResultStreaming] 将包含此次运行的完整信息，包括生成的所有新输出。你可以调用 `.stream_events()` 来获取流式事件。更多信息请参阅[流式传输指南](streaming.md)。

#### Responses WebSocket 传输（可选辅助工具） {#responses-websocket-transport-optional-helper}

启用 OpenAI Responses WebSocket 传输后，仍可照常使用 `Runner` API。建议使用 WebSocket 会话辅助工具来复用连接，但这并非必需。

这里指的是通过 WebSocket 传输的 Responses API，而不是 [Realtime API](realtime/guide.md)。

有关传输方式的选择规则，以及使用具体模型对象或自定义提供方时的注意事项，请参阅[模型](models/index.md#responses-websocket-transport)。

##### 方式 1：不使用会话辅助工具（可行） {#pattern-1-no-session-helper-works}

如果只需要 WebSocket 传输，无需 SDK 为你管理共享的提供方实例或会话，可以使用此方式。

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

这种方式适合单次运行。如果反复调用 `Runner.run()` / `Runner.run_streamed()`，每次运行都可能重新连接，除非你手动复用同一个 `RunConfig` 或提供方实例。

只有在未传入 `run_config`，或基于 `dict` 的配置未指定 `model_provider` 时，提供方实例才由 Runner 管理。非流式运行返回后，或流式运行结束后（包括出错和取消），Runner 会关闭这个隐式创建的提供方实例。如果你传入 `RunConfig` 实例，或传入包含 `model_provider` 的 `dict`，则该提供方实例由你的应用管理。Runner 不会关闭它，以便你继续复用；你的应用最终必须调用其 `aclose()` 方法。

##### 方式 2：使用 `responses_websocket_session()`（建议用于多轮复用） {#pattern-2-use-responses_websocket_session-recommended-for-multi-turn-reuse}

如果希望在多次运行之间共享支持 WebSocket 的提供方实例和 `RunConfig`，请使用 [`responses_websocket_session()`][agents.responses_websocket_session]。这也适用于继承同一个 `run_config` 的嵌套智能体工具调用。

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

请在退出上下文之前读完流式结果。如果退出上下文时仍有 WebSocket 请求正在进行，共享连接可能会被强制关闭。

服务在每条 WebSocket 连接上一次只处理一个响应，每条连接最长可持续 60 分钟。辅助工具可以复用连接，但不会解除这些限制。重新连接后，`store=False` 和 ZDR 流程无法恢复未缓存的 `previous_response_id`；请使用完整的输入上下文启动新的响应链，或根据本地管理的会话状态重建响应链。完整的恢复行为请参阅 [Responses WebSocket 传输说明](models/index.md#responses-websocket-transport)。

如果耗时较长的推理轮次遇到 WebSocket 保活超时，请增大 `ping_timeout`，或设置 `ping_timeout=None` 来禁用心跳超时。如果可靠性比 WebSocket 带来的低延迟更重要，请使用 HTTP/SSE 传输。

### 运行配置 {#run-config}

`run_config` 参数用于设置本次智能体运行的全局配置：

#### 常见运行配置类别 {#common-run-config-categories}

使用 `RunConfig` 可以覆盖单次运行的行为，而无需修改各个智能体的定义。

##### 模型、提供方和会话默认设置 {#model-provider-and-session-defaults}

-   [`model`][agents.run.RunConfig.model]：为本次运行统一指定 LLM，不受各智能体自身的 `model` 设置影响。
-   [`model_provider`][agents.run.RunConfig.model_provider]：用于按模型名称查找模型的提供方，默认为 OpenAI。
-   [`model_settings`][agents.run.RunConfig.model_settings]：覆盖各智能体的模型设置。例如，可以统一设置 `temperature` 或 `top_p`。
-   [`session_settings`][agents.run.RunConfig.session_settings]：在运行期间读取历史记录时，覆盖会话级默认设置（例如 `SessionSettings(limit=...)`）。
-   [`session_input_callback`][agents.run.RunConfig.session_input_callback]：使用会话时，自定义每次 `Runner` 运行前如何将新的用户输入与会话历史记录合并。回调可以是同步的，也可以是异步的。

##### 安全防护措施、任务转移和模型输入处理 {#guardrails-handoffs-and-model-input-shaping}

-   [`input_guardrails`][agents.run.RunConfig.input_guardrails]、[`output_guardrails`][agents.run.RunConfig.output_guardrails]：应用于所有运行的输入或输出安全防护措施列表。
-   [`run_handoff_input_guardrails`][agents.run.RunConfig.run_handoff_input_guardrails]（默认值为 `False`）：每次任务转移后，在接收任务的智能体首次调用模型之前，等待其输入安全防护措施完成检查。有关历史记录和恢复运行的要求，请参阅[任务转移后的输入安全防护措施](guardrails.md#input-guardrails-after-a-handoff)。
-   [`handoff_input_filter`][agents.run.RunConfig.handoff_input_filter]：应用于所有未单独配置输入过滤器的任务转移的全局输入过滤器。它可以修改发送给新智能体的输入。更多信息请参阅 [`Handoff.input_filter`][agents.handoffs.Handoff.input_filter] 的文档。
-   [`nest_handoff_history`][agents.run.RunConfig.nest_handoff_history]：需主动启用的测试版功能。在调用下一个智能体之前，将可摘要的历史记录压缩成按顺序排列的助手摘要片段，同时将需要无损保留的消息项留在原位。在嵌套任务转移功能稳定之前，此选项默认关闭；设为 `True` 可启用此功能，保留 `False` 则会原样传递原始对话记录。对于已由 SDK 默认的嵌套历史记录机制保留的某一次消息出现，Sessions、`RunState` 和 `RunResult.to_input_list()` 不会重复追加，但仍会保留分别出现的内容相同的消息。未传入配置时，所有 [Runner 方法][agents.run.Runner]都会自动创建 `RunConfig`，因此快速入门和示例仍默认关闭此功能；任何显式指定的 [`Handoff.input_filter`][agents.handoffs.Handoff.input_filter] 回调仍优先于此设置。也可以通过 [`Handoff.nest_handoff_history`][agents.handoffs.Handoff.nest_handoff_history] 为单次任务转移覆盖此设置。
-   [`handoff_history_mapper`][agents.run.RunConfig.handoff_history_mapper]：可选的可调用对象。启用 `nest_handoff_history` 后，它会收到经过规范化的对话记录（历史记录 + 任务转移项）。它必须返回要转发给下一个智能体的确切输入项列表。这样无需编写完整的任务转移过滤器，即可替换内置的有序摘要片段。
-   [`call_model_input_filter`][agents.run.RunConfig.call_model_input_filter]：在模型调用前的最后一步修改已准备好的模型输入（instructions 和输入项）的钩子，例如用于裁剪历史记录或注入系统提示词。
-   [`reasoning_item_id_policy`][agents.run.RunConfig.reasoning_item_id_policy]：控制 Runner 将先前输出转换为下一轮模型输入时，保留还是省略推理项 ID。

##### 追踪和可观测性 {#tracing-and-observability}

-   [`tracing_disabled`][agents.run.RunConfig.tracing_disabled]：为整次运行禁用[追踪](tracing.md)。
-   [`tracing`][agents.run.RunConfig.tracing]：传入 [`TracingConfig`][agents.tracing.TracingConfig]，覆盖追踪导出设置，例如为本次运行指定追踪 API 密钥。
-   [`trace_include_sensitive_data`][agents.run.RunConfig.trace_include_sensitive_data]：配置追踪记录是否包含可能敏感的数据，例如 LLM 和工具调用的输入与输出。
-   [`workflow_name`][agents.run.RunConfig.workflow_name]、[`trace_id`][agents.run.RunConfig.trace_id]、[`group_id`][agents.run.RunConfig.group_id]：设置本次运行的追踪工作流名称、追踪 ID 和追踪组 ID。建议至少设置 `workflow_name`。组 ID 是可选字段，可用于关联多次运行的追踪记录。
-   [`trace_metadata`][agents.run.RunConfig.trace_metadata]：添加到所有追踪记录中的元数据。

##### 工具执行、审批和错误处理行为 {#tool-execution-approval-and-tool-error-behavior}

-   [`tool_execution`][agents.run.RunConfig.tool_execution]：配置 SDK 端对本地工具调用的执行行为，例如限制可同时执行的本地函数工具调用数量。
-   [`tool_not_found_behavior`][agents.run.RunConfig.tool_not_found_behavior]：配置模型发出函数工具调用、但工具名称与当前智能体可用的任何函数工具均不匹配时，Runner 的处理方式。默认抛出 `ModelBehaviorError`；也可以显式配置为向模型返回可见的错误输出。
-   [`tool_name_collision_policy`][agents.run.RunConfig.tool_name_collision_policy]：配置不带命名空间的函数工具与任务转移发生名称冲突时，Runner 的处理方式。默认值 `"warn"` 会记录一条说明如何处理的警告，并且只公开当前分派规则选中的对象；`"error"` 会在调用模型之前抛出 `UserError`。带命名空间的工具和延迟加载工具仍按原有规则进行严格验证。
-   [`tool_error_formatter`][agents.run.RunConfig.tool_error_formatter]：自定义模型可见的工具错误消息，例如审批被拒绝时的消息，以及显式启用相关选项后工具未找到时的输出。

嵌套任务转移是一项需主动启用的测试版功能。传入 `RunConfig(nest_handoff_history=True)` 可启用按顺序压缩对话记录的功能，也可以设置 `handoff(..., nest_handoff_history=True)` 为特定任务转移启用该功能。内置映射器会将生成的助手摘要片段放在无损保留的消息项前后，而不是将整份对话记录压缩成一条消息。如果希望保留原始记录（默认行为），请保持此标志未设置，或提供 `handoff_input_filter`（或 `handoff_history_mapper`），按你的要求转发对话。要在不编写自定义映射器的情况下更改生成的摘要片段的包裹文本，请调用 [`set_conversation_history_wrappers`][agents.handoffs.set_conversation_history_wrappers]（调用 [`reset_conversation_history_wrappers`][agents.handoffs.reset_conversation_history_wrappers] 可恢复默认值）。

#### 运行配置详解 {#run-config-details}

##### `tool_execution` {#tool_execution}

如需配置 SDK 端对本地函数工具的执行行为，例如限制单次运行中本地函数工具的并发数量，请使用 `tool_execution`。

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

`max_function_tool_concurrency=None` 保留默认行为：当模型在一轮中发出多个函数工具调用时，SDK 会启动其中的所有本地函数工具调用。设为整数即可限制同时执行的本地函数工具调用数量。

此设置与提供方端的 [`ModelSettings.parallel_tool_calls`][agents.model_settings.ModelSettings.parallel_tool_calls] 相互独立。`parallel_tool_calls` 控制模型能否在单个响应中发出多个工具调用。`tool_execution.max_function_tool_concurrency` 控制模型发出这些调用后，SDK 如何执行本地函数工具调用。

`pre_approval_tool_input_guardrails=False` 保留默认审批流程：如果函数工具需要审批，运行会先暂停；获批后，才会在执行工具前立即运行工具输入安全防护措施。如果希望在发出等待审批的中断之前运行函数工具的输入安全防护措施，请将其设为 `True`。通过审批前检查的调用在获批后仍会运行同样的输入安全防护措施，以便在执行前重新验证有时效性的检查结果。

##### `tool_not_found_behavior` {#tool_not_found_behavior}

默认情况下，如果模型发出的函数工具调用与当前智能体可用的任何函数工具均不匹配，Runner 会抛出 `ModelBehaviorError`。

如果希望运行在此类错误发生后仍可继续，请设置 `tool_not_found_behavior="return_error_to_model"`。在此模式下，SDK 会为无法解析的工具调用追加一个 `function_call_output`，然后再次调用模型，让模型选择可用的工具，或在不使用该工具的情况下作答。

```python
from agents import Agent, RunConfig, Runner

agent = Agent(name="Assistant", tools=[...])

result = await Runner.run(
    agent,
    "Handle this request with the available tools.",
    run_config=RunConfig(tool_not_found_behavior="return_error_to_model"),
)
```

目前，此选项仅适用于按工具名称查找失败的函数工具调用。其他无效的工具调用载荷仍按原有方式处理。

##### `tool_error_formatter` {#tool_error_formatter}

当 SDK 生成模型可见的工具错误输出时，可以使用 `tool_error_formatter` 自定义返回给模型的消息。

格式化函数接收 [`ToolErrorFormatterArgs`][agents.run_config.ToolErrorFormatterArgs]，其中包含：

-   `kind`：错误类别，例如 `"approval_rejected"` 或 `"tool_not_found"`。
-   `tool_type`：工具运行时（`"function"`、`"computer"`、`"shell"`、`"apply_patch"` 或 `"custom"`）。
-   `tool_name`：工具名称。
-   `call_id`：工具调用 ID。
-   `default_message`：SDK 默认提供给模型的消息。
-   `run_context`：当前运行的上下文包装器。

返回字符串可替换消息，返回 `None` 则使用 SDK 的默认消息。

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

当 Runner 将历史记录带入后续轮次时（例如，使用 `RunResult.to_input_list()` 或由会话管理历史记录的运行），`reasoning_item_id_policy` 控制如何将推理项转换为下一轮模型输入。

-   `None` 或 `"preserve"`（默认）：保留推理项 ID。
-   `"omit"`：从生成的下一轮输入中移除推理项 ID。

`"omit"` 主要用于主动规避一类 Responses API 400 错误：请求中发送了带有 `id` 的推理项，却没有发送必须紧跟在其后的项（例如 `Item 'rs_...' of type 'reasoning' was provided without its required following item.`）。

在多轮智能体运行中，如果 SDK 根据先前输出构造后续输入时保留了推理项 ID，而提供方要求该 ID 必须与其对应的后续项一起传入，就可能发生这种错误。构造后续输入的场景包括会话持久化、服务端管理的对话增量、流式和非流式后续轮次，以及恢复运行。

设置 `reasoning_item_id_policy="omit"` 会保留推理内容，但移除推理项的 `id`，从而避免 SDK 生成的后续输入违反这项 API 约束。

适用范围说明：

-   此设置只影响 SDK 在构造后续输入时生成或转发的推理项。
-   它不会改写用户提供的初始输入项。
-   应用此策略后，`call_model_input_filter` 仍可显式重新添加推理项 ID。

## 状态和对话管理 {#state-and-conversation-management}

### 记忆策略的选择 {#choose-a-memory-strategy}

将状态带入下一轮通常有四种方式：

| 策略 | 状态存储位置 | 适用场景 | 下一轮传入的内容 |
| --- | --- | --- | --- |
| `result.to_input_list()` | 应用内存 | 由你决定发送哪些历史记录的简单聊天循环，可使用任意提供方 | `result.to_input_list()` 返回的列表，以及下一条用户消息 |
| `session` | 由你的存储与 SDK 共同管理 | 持久化聊天状态、可恢复的运行、自定义存储 | 同一个 `session` 实例，或指向同一存储的另一个实例 |
| `conversation_id` | OpenAI Conversations API | 需要在多个工作进程或服务间共享的具名服务端对话 | 同一个 `conversation_id`，以及本轮的新用户输入 |
| `previous_response_id` | OpenAI Responses API | 无需创建对话资源的轻量级服务端续接 | `result.last_response_id`，以及本轮的新用户输入 |

`result.to_input_list()` 和 `session` 由客户端管理。`conversation_id` 和 `previous_response_id` 由 OpenAI 管理，仅适用于 OpenAI Responses API。对于大多数应用，每段对话选择一种持久化策略即可。除非你有意协调这两层状态，否则混用客户端管理的历史记录和 OpenAI 管理的状态可能导致上下文重复。

!!! note

    同一次运行中，不能同时使用会话持久化和服务端管理的对话设置
    （`conversation_id`、`previous_response_id` 或 `auto_previous_response_id`）。
    每次调用请选择其中一种方式。

### 对话与聊天线程 {#conversationschat-threads}

调用任一运行方法都可能执行一个或多个智能体（因此也可能调用 LLM 一次或多次），但对聊天来说，这只算一个逻辑轮次。例如：

1. 用户轮次：用户输入文本
2. Runner 运行：第一个智能体调用 LLM、执行工具并将任务转移给第二个智能体；第二个智能体执行更多工具，然后生成输出。

智能体运行结束后，你可以选择向用户展示哪些内容。例如，可以展示智能体生成的每个新项目，也可以只展示最终输出。无论哪种方式，用户都可能继续提问，这时可以再次调用运行方法。

#### 手动管理对话 {#manual-conversation-management}

你可以使用 [`RunResultBase.to_input_list()`][agents.result.RunResultBase.to_input_list] 方法获取下一轮的输入，从而手动管理对话历史记录：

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

请将先前的工具调用视为智能体当时所请求操作的记录。`to_input_list()` 可以保留函数调用的 `id`。如果 Responses API 已存储该项，就可以通过其 ID 检索原始调用。在本地副本中编辑 `arguments` 不会更新已存储的调用。

例如，假设某个工具展示了一张订购表单，数量为 1。用户把数量改为 3，然后提交了表单。请[将新信息追加](https://developers.openai.com/api/docs/guides/keep-prefix-unchanged)为一条用户消息。此示例使用展示该表单的那次运行中的 `agent` 和 `result`。

```python
from agents import Runner

history = result.to_input_list()
history.append({"role": "user", "content": "I changed the quantity to 3."})
result = await Runner.run(agent, history)
```

如果使用[会话](sessions/index.md)，只需向 Runner 传入新消息和同一个会话即可。

#### 使用会话自动管理对话 {#automatic-conversation-management-with-sessions}

更简单的做法是使用[会话](sessions/index.md)自动管理对话历史记录，无需手动调用 `.to_input_list()`：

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

会话会自动执行以下操作：

-   在每次运行前读取对话历史记录
-   在每次运行后保存新消息
-   为不同的会话 ID 分别维护对话

更多详情请参阅[会话文档](sessions/index.md)。


#### 服务端管理的对话 {#server-managed-conversations}

你也可以使用 OpenAI 的对话状态功能在服务端管理对话状态，而不用在本地使用 `to_input_list()` 或 `Sessions` 来管理。这样可以保留对话历史记录，而不必手动重新发送所有先前的消息。使用下述任一服务端管理方式时，每次请求只需传入新一轮的输入，并复用已保存的 ID。更多信息请参阅 [OpenAI 对话状态指南](https://platform.openai.com/docs/guides/conversation-state?api-mode=responses)。

OpenAI 提供两种跨轮次跟踪状态的方式：

##### 1. 使用 `conversation_id` {#1-using-conversation_id}

先使用 OpenAI Conversations API 创建一个对话，然后在后续每次调用中复用其 ID：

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

另一种方式是**响应链式续接**，即每一轮都显式引用上一轮的响应 ID。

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

如果运行因等待审批而暂停，且你从 [`RunState`][agents.run_state.RunState] 恢复运行，SDK 会保留已保存的 `conversation_id` / `previous_response_id` / `auto_previous_response_id` 设置，使恢复的轮次在同一个服务端管理的对话中继续。

`conversation_id` 和 `previous_response_id` 互斥。如果需要一个可在多个系统之间共享的具名对话资源，请使用 `conversation_id`。如果只需要 Responses API 提供的最轻量的跨轮续接机制，请使用 `previous_response_id`。

!!! note

    SDK 会对 `conversation_locked` 错误自动执行退避重试。在使用服务端管理对话的运行中，SDK 会在重试前将内部对话跟踪器的输入恢复到发送前的状态，以便重新发送同一批已准备好的输入项。

    在使用本地会话的运行中（不能与 `conversation_id`、`previous_response_id` 或 `auto_previous_response_id` 同时使用），SDK 也会尽力回滚最近持久化的输入项，以减少重试后历史记录中的重复项。

    即使未配置 `ModelSettings.retry`，也会执行此兼容性重试。有关可主动启用、适用范围更广的模型请求重试行为，请参阅 [Runner 管理的重试](models/index.md#runner-managed-retries)。

## 钩子和自定义 {#hooks-and-customization}

### 模型调用输入过滤器 {#call-model-input-filter}

使用 `call_model_input_filter` 可以在调用模型之前修改模型输入。该钩子接收当前智能体、上下文和合并后的输入项（如果有会话历史记录，也包含在内），并返回新的 `ModelInputData`。

返回值必须是 [`ModelInputData`][agents.run.ModelInputData] 对象。其 `input` 字段为必填项，必须是输入项列表。返回其他结构会抛出 `UserError`。

```python
from agents import Agent, Runner, RunConfig
from agents.run import CallModelData, ModelInputData


def drop_old_messages(data: CallModelData[None]) -> ModelInputData:
    # Trim only histories made of user and assistant messages.
    items = data.model_data.input
    if all(
        item.get("type") in (None, "message") and item.get("role") in ("user", "assistant")
        for item in items
    ):
        items = items[-5:]
    return ModelInputData(input=items, instructions=data.model_data.instructions)


agent = Agent(name="Assistant", instructions="Answer concisely.")
result = Runner.run_sync(
    agent,
    "Explain quines",
    run_config=RunConfig(call_model_input_filter=drop_old_messages),
)
```

此示例不会修改包含其他类型项的历史记录。对包含工具调用及其输出的历史记录进行切片，可能会保留输出，却丢掉对应的调用。过滤这类历史记录时，请将每个调用及其输出一起保留，并保留所有[必需的推理项](https://developers.openai.com/api/docs/guides/reasoning#keeping-reasoning-items-in-context)。

Runner 会将已准备好的输入列表的副本传给钩子，因此可以裁剪、替换或重新排序列表，而不会就地修改调用方的原始列表。

如果使用会话，`call_model_input_filter` 会在会话历史记录加载完毕并与当前轮输入合并后运行。如果要自定义前面的合并步骤，请使用 [`session_input_callback`][agents.run.RunConfig.session_input_callback]。

如果使用 `conversation_id`、`previous_response_id` 或 `auto_previous_response_id` 来管理 OpenAI 服务端对话状态，钩子会处理为下一次 Responses API 调用准备好的请求载荷。此载荷可能已只包含本轮新增的内容，而不会重发之前的完整历史记录。在服务端续接过程中，只有钩子返回的项才会被标记为已发送。

可通过 `run_config` 为单次运行设置此钩子，用于隐去敏感数据、裁剪过长的历史记录或注入额外的系统指引。

## 错误与恢复 {#errors-and-recovery}

### 重复运行时的事件循环错误 {#event-loop-errors-in-repeated-runs}

如果运行因 `Event loop is closed` 或 `bound to a different event loop` 而失败，可能是 HTTP 客户端复用了另一个事件循环中的连接。服务端可能已处理该请求。请先确认请求的处理结果，再决定是否重试。

条件允许时，请只调用一次 `asyncio.run()`，然后在同一个事件循环中使用 `await Runner.run(...)` 处理每个提示词。

如果工作进程需要使用不同的事件循环，请在每个循环中分别创建和关闭 OpenAI 客户端。此示例使用 HTTP，并从环境中读取 `OPENAI_API_KEY`。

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

在同步工作进程中调用该辅助函数。

```python
def run_worker(prompt):
    return asyncio.run(run_batch([prompt]))
```

在异步工作进程中，使用 `await run_batch(prompts)`。使用流式传输时，请在客户端关闭之前读完整个流。

`RunConfig.model_provider` 负责解析模型名称。如果传入 `OpenAIResponsesModel` 实例，请在 `async with` 块内创建该实例，并向其传入同一个客户端。提供方无法替换现有模型实例所用的客户端。

### 达到轮次上限后已完成工作的检查 {#inspect-completed-work-after-a-turn-limit}

模型可以在一轮中请求调用多个工具。即使智能体在给出答复之前就已用完轮次，工具也可能已经执行完毕。重试前，请检查哪些操作已经发生。例如，即使智能体从未确认发送成功，工具也可能已经发出了电子邮件。

捕获 `MaxTurnsExceeded`，然后查看 `exc.run_data` 上的[运行详情][agents.exceptions.RunErrorDetails]。`input` 字段包含本次运行的输入。`new_items` 列表包含 Runner 收集的各项内容，包括工具调用及其结果。此示例使用你配置的 `agent`，并从该列表中收集输出。

```python
from agents import MaxTurnsExceeded, Runner, ToolCallOutputItem

try:
    result = await Runner.run(agent, "Look up the order status.", max_turns=1)
except MaxTurnsExceeded as exc:
    if exc.run_data is None:
        raise
    tool_outputs = [
        item.output for item in exc.run_data.new_items if isinstance(item, ToolCallOutputItem)
    ]
```

对于[流式运行](streaming.md)，请在遍历 `result.stream_events()` 的 `async for` 循环外捕获异常。发生异常后，也可以查看 `result.new_items`。如果使用了[会话](sessions/index.md)，请调用 `await session.get_items()` 来读取该会话保存的历史记录。请勿将相同的项再次添加到会话中。

如果希望智能体用完轮次时返回备用答案，请使用 [`"max_turns"` 错误处理程序](#error-handlers)。

### 错误处理程序 {#error-handlers}

所有 `Runner` 入口都接受 `error_handlers`，该字典以错误类型为键。支持的键为 `"max_turns"`、`"model_refusal"` 和 `"invalid_final_output"`。如果希望返回预先定义的最终输出，而不是以对应的错误结束运行，可以使用这些键。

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

当模型消息未通过智能体的结构化 `output_type` 验证，或模型未返回结构化的最终消息时，请使用 `"invalid_final_output"`。处理程序可返回应用专用的备用值，SDK 会用同一个 `output_type` 验证该值。处理程序不会重试模型调用，也不会重复执行任何具有副作用的工具操作。返回 `None` 表示不进行恢复。如果没有备用值，非空响应验证失败时仍会抛出 `ModelBehaviorError`，空的结构化响应则仍按原有方式进入下一轮。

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

`RunErrorHandlerResult.include_in_history` 默认为 `True`。对于达到轮次上限时调用的处理程序，该默认设置会将生成的备用输出追加到对话历史记录，并将其持久化到配置的会话中。如果只想将备用输出返回给调用方，而不将其添加到结果历史记录或会话存储中，请设置 `include_in_history=False`。

如果希望模型拒绝回答时返回应用专用的备用值，而不是以 `ModelRefusalError` 结束运行，请使用 `"model_refusal"`。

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

## 持久化执行集成与人工介入 {#durable-execution-integrations-and-human-in-the-loop}

有关工具审批的暂停和恢复方式，请先参阅专门的[人工介入指南](human_in_the_loop.md)。以下集成用于持久化编排，适合运行过程中可能需要长时间等待、重试或经历进程重启的场景。

### Apache Airflow {#apache-airflow}

通过 Agents SDK 的 [Apache Airflow](https://airflow.apache.org/) 集成，可以将智能体作为 Airflow 任务运行。智能体可以通过 Airflow 连接查询数据仓库，并从存储桶读取文件。重试时，任务可以复用已完成的模型调用和函数工具调用的结果。你可以在 Airflow 界面中审核需要审批的工具调用。有关设置方法和支持的版本，请参阅 [Airflow 集成指南](https://airflow.apache.org/docs/apache-airflow-providers-common-ai/stable/frameworks/openai_agents.html)。

### Dapr {#dapr}

通过 Agents SDK 的 [Dapr](https://dapr.io) Diagrid 集成，可以运行支持故障自动恢复和人工介入工作流的持久化长时运行智能体。Dapr 是由 [CNCF](https://cncf.io) 托管、不受特定供应商限制的工作流编排器。请[在此](https://docs.diagrid.io/getting-started/quickstarts/ai-agents/?agentframework=openai)开始使用 Dapr 和 OpenAI 智能体。

### Temporal {#temporal}

通过 Agents SDK 的 [Temporal](https://temporal.io/) 集成，可以运行持久化的长时工作流，包括需要人工介入的任务。[此视频](https://www.youtube.com/watch?v=fFBZqzT4DD8)演示了 Temporal 与 Agents SDK 如何协作完成长时间运行的任务，也可以[在此查看文档](https://github.com/temporalio/sdk-python/tree/main/temporalio/contrib/openai_agents)。 

### Restate {#restate}

通过 Agents SDK 的 [Restate](https://restate.dev/) 集成，可以运行支持人工审批、任务转移和会话管理的轻量级持久化智能体。此集成依赖 Restate 的单二进制运行时，支持将智能体作为进程、容器或无服务器函数运行。更多详情请阅读[概览](https://www.restate.dev/blog/durable-orchestration-for-ai-agents-with-restate-and-openai-sdk)，或查看[文档](https://docs.restate.dev/ai)。

### DBOS {#dbos}

通过 Agents SDK 的 [DBOS](https://dbos.dev/) 集成，可以运行在发生故障或重启后仍能保留进度的可靠智能体。它支持长时间运行的智能体、人工介入工作流和任务转移，并提供同步与异步方法。此集成只需要一个 SQLite 或 Postgres 数据库。更多详情请参阅[集成代码仓库](https://github.com/dbos-inc/dbos-openai-agents)或[文档](https://docs.dbos.dev/integrations/openai-agents)。

## 异常 {#exceptions}

SDK 在特定情况下会抛出异常。完整列表请参阅 [`agents.exceptions`][]。以下是概览：

-   [`AgentsException`][agents.exceptions.AgentsException]：SDK 抛出的所有异常的基类，其他具体异常类型均派生自此通用类型。
-   [`MaxTurnsExceeded`][agents.exceptions.MaxTurnsExceeded]：如果智能体运行超出了传给 `Runner.run`、`Runner.run_sync` 或 `Runner.run_streamed` 方法的 `max_turns` 上限，就会抛出此异常。这表明智能体未能在指定的智能体循环轮数（LLM 调用次数）内完成任务。设置 `max_turns=None` 可禁用此限制。
-   [`ModelTimeoutError`][agents.exceptions.ModelTimeoutError]：当一次模型调用尝试超过 [`ModelSettings.timeout`][agents.model_settings.ModelSettings.timeout] 时，会抛出此异常。有关适用范围和重试行为，请参阅[模型调用超时](models/index.md#model-call-timeouts)。
-   [`ModelBehaviorError`][agents.exceptions.ModelBehaviorError]：当底层模型（LLM）生成不符合预期或无效的输出时，会抛出此异常。可能的情况包括：
    -   JSON 格式错误：模型为工具调用或直接输出生成了格式错误的 JSON，尤其是在定义了特定 `output_type` 的情况下。
    -   意外的工具相关故障：模型未按预期使用工具。
    -   非流式 Responses 调用失败或未完成：当返回的响应的终止状态为 `failed` 或 `incomplete` 时，`OpenAIResponsesModel` 和 `AnyLLMModel` 中的 Responses 调用路径会抛出此异常。此异常会指出终止状态，并附上响应中可用的错误详情或未完成详情。
-   [`ToolTimeoutError`][agents.exceptions.ToolTimeoutError]：当函数工具调用超过配置的超时时间，且工具使用 `timeout_behavior="raise_exception"` 时，会抛出此异常。
-   [`UserError`][agents.exceptions.UserError]：当你（使用 SDK 编写代码的开发者）在使用 SDK 时出错，会抛出此异常。通常是由代码实现不正确、配置无效或使用 SDK API 的方式不当所致。
-   [`InputGuardrailTripwireTriggered`][agents.exceptions.InputGuardrailTripwireTriggered]、[`OutputGuardrailTripwireTriggered`][agents.exceptions.OutputGuardrailTripwireTriggered]：满足输入安全防护措施的触发条件时，会抛出 `InputGuardrailTripwireTriggered`；满足输出安全防护措施的触发条件时，会抛出 `OutputGuardrailTripwireTriggered`。输入安全防护措施在处理传入消息前对其进行检查，输出安全防护措施在交付智能体的最终响应前对其进行检查。