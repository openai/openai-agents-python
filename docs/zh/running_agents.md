---
search:
  exclude: true
---
# 智能体的运行

你可以通过 [`Runner`][agents.run.Runner] 类运行智能体。以下是 3 种方式：

1. [`Runner.run()`][agents.run.Runner.run]：异步运行并返回 [`RunResult`][agents.result.RunResult]。
2. [`Runner.run_sync()`][agents.run.Runner.run_sync]：同步方法，内部直接调用 `.run()`。
3. [`Runner.run_streamed()`][agents.run.Runner.run_streamed]：异步运行并返回 [`RunResultStreaming`][agents.result.RunResultStreaming]。它以流式模式调用LLM，并在收到事件时将其流式传输给你。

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

详见[结果指南](results.md)。

## Runner 的生命周期与配置 {#runner-lifecycle-and-configuration}

### 智能体循环 {#the-agent-loop}

调用上述三个 `Runner` 方法中的任意一个时，都需要传入起始智能体和输入。输入可以是：

-   字符串（视为用户消息）；
-   采用OpenAI Responses API 格式的输入项列表；或
-   在恢复已暂停的运行或因 `cancel(mode="after_turn")` 而停止的运行时，传入 [`RunState`][agents.run_state.RunState]。该状态还可以携带[为恢复后的下一次模型调用预先准备的输入](results.md#add-input-before-resuming)。

默认情况下，Runner 会调用当前智能体的模型，并根据模型的响应决定下一步操作。

| 模型响应 | Runner 的操作 |
| --- | --- |
| 最终答案 | 执行输出安全防护措施检查并返回[结果](results.md#final-output)。 |
| 任务转移 | 切换到接收任务的智能体并调用其模型。 |
| 工具调用 | 调用工具或暂停以等待[审批](human_in_the_loop.md)。默认情况下，Runner 会将工具结果发回模型。 |
| 带有 `end_turn=False` 的进度更新 | 再次调用模型。启用[持续推理](#persistent-reasoning)后，即使模型发出的消息不包含工具调用，也可以继续工作。 |
| 检查点 | 暂停运行并返回结果，你可以[保存结果并恢复运行](#resume-in-another-process)，例如在模型达到推理时限时。 |

如果再执行一轮就会超出 `max_turns` 的限制，Runner 默认会抛出 [`MaxTurnsExceeded`][agents.exceptions.MaxTurnsExceeded] 异常。你可以[查看已完成的工作](#inspect-completed-work-after-a-turn-limit)，也可以传入 `max_turns=None` 来禁用此限制。

### 流式传输 {#streaming}

通过流式传输，你还可以在LLM运行期间接收流式事件。流式传输结束后，[`RunResultStreaming`][agents.result.RunResultStreaming] 将包含此次运行的完整信息，其中包括生成的所有新输出。你可以调用 `.stream_events()` 获取流式事件。详见[流式传输指南](streaming.md)。

#### Responses WebSocket 传输（可选辅助工具） {#responses-websocket-transport-optional-helper}

如果启用了OpenAI Responses WebSocket 传输，仍可继续使用常规的 `Runner` API。建议使用 WebSocket 会话辅助工具来复用连接，但这不是必需的。

这是通过 WebSocket 传输的 Responses API，不是[Realtime API](realtime/guide.md)。

有关传输方式的选择规则，以及使用具体模型对象或自定义提供方时的注意事项，请参阅[模型](models/index.md#responses-websocket-transport)。

##### 模式 1：不使用会话辅助工具（可正常使用） {#pattern-1-no-session-helper-works}

如果你只需要 WebSocket 传输，无需 SDK 代为管理共享提供方或共享会话，可以使用此模式。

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

此模式适用于单次运行。如果反复调用 `Runner.run()` / `Runner.run_streamed()`，每次运行都可能重新建立连接，除非你手动复用同一个 `RunConfig` / 提供方实例。

仅当省略 `run_config`，或基于 `dict` 的配置中省略 `model_provider` 时，Runner 才拥有该模型提供方。非流式运行返回后，或流式运行结束后，Runner 会关闭这个隐式创建的提供方，即使运行出错或被取消也不例外。如果传入 `RunConfig` 实例，或传入包含 `model_provider` 的 `dict`，则该提供方归你的应用所有。Runner 不会关闭它，以便你重复使用；你的应用最终必须调用该提供方的 `aclose()` 方法。

##### 模式 2：使用 `responses_websocket_session()`（推荐用于多轮复用） {#pattern-2-use-responses_websocket_session-recommended-for-multi-turn-reuse}

如果希望在多次运行之间共享支持 WebSocket 的提供程序和 `RunConfig`，请使用 [`responses_websocket_session()`][agents.responses_websocket_session]。这也适用于继承同一 `run_config` 的嵌套智能体工具调用。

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

请在退出上下文前读完流式传输的结果。如果退出时仍有 WebSocket 请求正在处理，共享连接可能会被强制关闭。

服务在每条 WebSocket 连接上一次只处理一个响应，且每条连接的最长持续时间为 60 分钟。此辅助工具会复用连接，但不会解除这些限制。重新连接后，`store=False` 和 ZDR 流程无法恢复未缓存的 `previous_response_id`；请使用完整的输入上下文启动新的响应链，或根据本地维护的会话状态重建响应链。有关完整的恢复机制，请参阅 [Responses WebSocket 传输说明](models/index.md#responses-websocket-transport)。

如果耗时较长的推理轮次触发 WebSocket 保活超时，请增大 `ping_timeout` 的值，或设置 `ping_timeout=None` 以禁用心跳超时。如果运行更看重可靠性而非 WebSocket 的低延迟，请使用 HTTP/SSE 传输。

### 运行配置 {#run-config}

`run_config` 参数用于为智能体运行配置一些全局设置：

#### 常见运行配置类别 {#common-run-config-categories}

使用 `RunConfig` 可覆盖单次运行的行为，无需修改各个智能体的定义。

##### 模型、提供程序和会话默认设置 {#model-provider-and-session-defaults}

- [`model`][agents.run.RunConfig.model]：设置全局使用的LLM，不受各智能体的 `model` 设置影响。
- [`model_provider`][agents.run.RunConfig.model_provider]：用于按名称查找模型的模型提供程序，默认为OpenAI。
- [`model_settings`][agents.run.RunConfig.model_settings]：覆盖各智能体的设置。例如，可以全局设置 `temperature` 或 `top_p`。
- [`session_settings`][agents.run.RunConfig.session_settings]：在运行期间检索历史记录时，覆盖会话级默认设置（例如 `SessionSettings(limit=...)`）。
- [`session_input_callback`][agents.run.RunConfig.session_input_callback]：使用会话时，自定义每次 `Runner` 运行前如何将新的用户输入与会话历史记录合并。回调可以是同步的，也可以是异步的。

##### 安全防护措施、任务转移和模型输入调整 {#guardrails-handoffs-and-model-input-shaping}

- [`input_queue`][agents.run.RunConfig.input_queue] 允许用户[在运行期间补充输入或作出更正](#send-input-to-an-active-run)。
- [`input_guardrails`][agents.run.RunConfig.input_guardrails]、[`output_guardrails`][agents.run.RunConfig.output_guardrails]：应用于所有运行的输入或输出安全防护措施列表。
- [`run_handoff_input_guardrails`][agents.run.RunConfig.run_handoff_input_guardrails]（默认值为 `False`）：每次任务转移后，在接收方智能体首次调用模型之前，等待其输入安全防护措施执行完毕。有关历史记录和恢复运行的要求，请参阅[任务转移后的输入安全防护措施](guardrails.md#input-guardrails-after-a-handoff)。
- [`handoff_input_filter`][agents.run.RunConfig.handoff_input_filter]：全局输入过滤器，适用于所有未单独设置输入过滤器的任务转移。输入过滤器可修改发送给下一个智能体的输入。有关详情，请参阅 [`Handoff.input_filter`][agents.handoffs.Handoff.input_filter] 中的文档。
- [`nest_handoff_history`][agents.run.RunConfig.nest_handoff_history]：需主动启用的 Beta 功能。在调用下一个智能体之前，此功能会将可摘要的历史记录压缩为按顺序排列的助手摘要片段，同时在原有位置无损保留消息项。在嵌套任务转移功能稳定之前，此设置默认关闭。将其设为 `True` 可启用，保留 `False` 则会原样传递对话记录。如果 SDK 默认生成的嵌套历史记录已包含某次出现的消息，会话、`RunState` 和 `RunResult.to_input_list()` 不会再次追加这条消息，但仍会保留内容相同的其他独立消息。如果未传入 `RunConfig`，所有 [Runner 方法][agents.run.Runner]都会自动创建一个，因此快速入门和代码示例仍沿用关闭状态的默认设置，任何显式指定的 [`Handoff.input_filter`][agents.handoffs.Handoff.input_filter] 回调也仍然优先。各次任务转移可通过 [`Handoff.nest_handoff_history`][agents.handoffs.Handoff.nest_handoff_history] 覆盖此设置。
- [`handoff_history_mapper`][agents.run.RunConfig.handoff_history_mapper]：可选的可调用对象。启用 `nest_handoff_history` 后，它会收到规范化的对话记录（历史记录和任务转移项）。它必须返回要转发给下一个智能体的确切输入项列表，以替换内置的有序摘要片段，无需编写完整的任务转移过滤器。
- [`call_model_input_filter`][agents.run.RunConfig.call_model_input_filter]：在调用模型之前修改已准备就绪的模型输入（instructions 和输入项）的钩子，例如可用于裁剪历史记录或注入系统提示词。
- [`reasoning_item_id_policy`][agents.run.RunConfig.reasoning_item_id_policy]：控制运行器将先前的输出转换为下一轮模型输入时，是保留还是省略推理项 ID。

##### 追踪与可观测性 {#tracing-and-observability}

-   [`tracing_disabled`][agents.run.RunConfig.tracing_disabled]：允许为整个运行禁用[追踪](tracing.md)。
-   [`tracing`][agents.run.RunConfig.tracing]：传入一个 [`TracingConfig`][agents.tracing.TracingConfig]，以覆盖追踪导出设置，例如本次运行使用的追踪 API 密钥。
-   [`trace_include_sensitive_data`][agents.run.RunConfig.trace_include_sensitive_data]：配置追踪记录是否包含可能敏感的数据，例如 LLM 和工具调用的输入与输出。
-   [`workflow_name`][agents.run.RunConfig.workflow_name]、[`trace_id`][agents.run.RunConfig.trace_id]、[`group_id`][agents.run.RunConfig.group_id]：分别设置本次运行的追踪工作流名称、追踪 ID 和追踪组 ID。建议至少设置 `workflow_name`。组 ID 是可选字段，可用于关联多次运行的追踪记录。
-   [`trace_metadata`][agents.run.RunConfig.trace_metadata]：要添加到所有追踪记录中的元数据。

##### 工具执行、审批与错误处理行为 {#tool-execution-approval-and-tool-error-behavior}

-   [`tool_execution`][agents.run.RunConfig.tool_execution]：配置 SDK 端本地工具调用的执行行为，例如限制可同时执行的本地函数工具调用数量。
-   [`tool_not_found_behavior`][agents.run.RunConfig.tool_not_found_behavior]：配置运行器如何处理模型发出的函数工具调用中工具名称与当前智能体可用的任何函数工具均不匹配的情况。默认抛出 `ModelBehaviorError`；也可选择改为返回模型可见的错误输出。
-   [`tool_name_collision_policy`][agents.run.RunConfig.tool_name_collision_policy]：配置运行器如何处理未使用命名空间的函数工具与任务转移之间的名称冲突。默认值 `"warn"` 会记录一条包含处理建议的警告，并仅公开当前调度时优先选中的项；`"error"` 则会在调用模型前抛出 `UserError`。对使用命名空间的工具和延迟加载工具的严格校验保持不变。
-   [`tool_error_formatter`][agents.run.RunConfig.tool_error_formatter]：自定义模型可见的工具错误消息，例如审批被拒的消息，以及选择返回工具未找到的错误时生成的输出。

嵌套任务转移是一项需要主动启用的 Beta 功能。传入 `RunConfig(nest_handoff_history=True)` 可启用保留顺序的对话记录压缩，也可设置 `handoff(..., nest_handoff_history=True)` 为特定任务转移启用该功能。内置映射器会把生成的助手摘要片段穿插在无损保留的消息项之间，而不是把整份对话记录压缩成一条消息。如果希望保留原始对话记录（默认行为），请不要设置该标志，或提供 `handoff_input_filter`（或 `handoff_history_mapper`），以完全按照你的需要转发对话。若要更改生成的摘要片段所用的包裹文本，而不编写自定义映射器，请调用 [`set_conversation_history_wrappers`][agents.handoffs.set_conversation_history_wrappers]（如需恢复默认值，请调用 [`reset_conversation_history_wrappers`][agents.handoffs.reset_conversation_history_wrappers]）。

#### 运行配置详情 {#run-config-details}

##### `tool_execution` {#tool_execution}

如果要配置 SDK 端本地函数工具的执行行为，例如限制单次运行中本地函数工具的并发调用数量，请使用 `tool_execution`。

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

`max_function_tool_concurrency=None` 保留默认行为：当模型在一个轮次中发出多个函数工具调用时，SDK 会启动其中所有本地函数工具调用。将其设为整数可限制这些本地函数工具调用的并发执行数量。

此设置与提供方端的 [`ModelSettings.parallel_tool_calls`][agents.model_settings.ModelSettings.parallel_tool_calls] 相互独立。`parallel_tool_calls` 控制是否允许模型在单个响应中发出多个工具调用。`tool_execution.max_function_tool_concurrency` 控制模型发出本地函数工具调用后，SDK 如何执行这些调用。

`pre_approval_tool_input_guardrails=False` 保留默认审批流程：如果函数工具需要审批，运行会先暂停，工具输入安全防护措施仅在审批通过后、执行前立即运行。如果希望在发出等待审批的中断之前运行函数工具的输入安全防护措施，请将其设为 `True`。通过审批前检查的调用，在审批通过后仍会再次运行相同的输入安全防护措施，以便在执行前重新验证对时效敏感的检查项。

##### `tool_not_found_behavior` {#tool_not_found_behavior}

默认情况下，如果模型发出的函数工具调用与当前智能体可用的任何函数工具都不匹配，运行器会引发 `ModelBehaviorError`。

如果希望运行能够从这类错误中恢复，请设置 `tool_not_found_behavior="return_error_to_model"`。在此模式下，SDK 会为未找到对应工具的调用追加一个 `function_call_output`，然后再次运行模型，让模型选择可用的工具，或不使用该工具直接作答。

```python
from agents import Agent, RunConfig, Runner

agent = Agent(name="Assistant", tools=[...])

result = await Runner.run(
    agent,
    "Handle this request with the available tools.",
    run_config=RunConfig(tool_not_found_behavior="return_error_to_model"),
)
```

此选项目前仅适用于按名称查找工具失败的函数工具调用。其他无效的工具调用载荷仍按原有方式处理错误。

##### `tool_error_formatter` {#tool_error_formatter}

当 SDK 生成模型可见的工具错误输出时，可以使用 `tool_error_formatter` 自定义返回给模型的消息。

格式化函数接收 [`ToolErrorFormatterArgs`][agents.run_config.ToolErrorFormatterArgs]，其中包含：

- `kind`：错误类别，例如 `"approval_rejected"` 或 `"tool_not_found"`。
- `tool_type`：工具运行时（`"function"`、`"computer"`、`"shell"`、`"apply_patch"` 或 `"custom"`）。
- `tool_name`：工具名称。
- `call_id`：工具调用 ID。
- `default_message`：SDK 默认提供给模型的消息。
- `run_context`：当前运行的上下文包装器。

返回字符串可替换消息，返回 `None` 则使用 SDK 默认消息。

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

当运行器将历史记录传递给下一轮时（例如使用 `RunResult.to_input_list()` 或基于会话运行时），`reasoning_item_id_policy` 控制如何将推理项转换为下一轮的模型输入。

- `None` 或 `"preserve"`（默认）：保留推理项 ID。
- `"omit"`：从生成的下一轮输入中移除推理项 ID。

`"omit"` 主要用于按需缓解一类 Responses API 400 错误：发送的推理项带有 `id`，但缺少必须紧随其后的项（例如 `Item 'rs_...' of type 'reasoning' was provided without its required following item.`）。

在多轮智能体运行中，SDK 根据先前的输出构建后续输入时（包括会话持久化、由服务器管理的对话增量、流式和非流式后续轮次，以及恢复运行的路径），可能会保留推理项 ID，但提供方要求该 ID 必须与对应的后续项保持配对，此时就可能出现这类错误。

设置 `reasoning_item_id_policy="omit"` 会保留推理内容，但移除推理项的 `id`，从而避免 SDK 生成的后续输入触发这条 API 校验规则。

适用范围：

- 此设置仅影响 SDK 构建后续输入时生成或转发的推理项。
- 它不会改写用户提供的初始输入项。
- 应用此策略后，`call_model_input_filter` 仍可有意重新引入推理项 ID。

## 持久推理 {#persistent-reasoning}

对于可能需要多次尝试的任务，请使用[持久推理](https://developers.openai.com/api/docs/guides/persistent-reasoning)。[智能体循环](#the-agent-loop)本身就允许模型反复调用工具。借助持久推理，模型可以在多次调用之间分配时间。请为智能体提供验证每项改动的方法，并明确何时停止。

| 任务 | 智能体如何检查工作结果 |
| --- | --- |
| 迁移 API 客户端 | 每次更新一个软件包。先运行该软件包的测试，再运行完整测试套件，找出仍在使用旧 API 的调用方。 |
| 修复结账流程中的缺陷 | 在测试站点复现故障。每次修复后，分别在桌面端和移动端浏览器中重新尝试结账。 |
| 核对两份报告 | 按 ID 匹配记录，调查差异，并列出仍无法匹配的条目。 |

如果时间用完，运行器可以返回一个**检查点**。你可以保存尚未完成的运行，并给智能体更多时间继续处理，无需从头开始。如果你只需要在特定时间收到提醒，请[安排一次等待](human_in_the_loop.md#resume-a-run-on-a-timer)。

持久推理功能目前在 Responses API 中处于 Beta 阶段。运行示例之前，请[设置 API 密钥](quickstart.md#set-an-openai-api-key)，并将 [`OPENAI_DEFAULT_MODEL`](models/index.md#default-model) 设为 `gpt-6.3-astra` 等受支持的模型。请使用 `openai` 3.67.0，或其他包含 `ResponseReasoningDeadline` 的 Python 客户端版本。

将 `reasoning.experimental.persistent.deadline` 设为唯一受支持的值 `"24h"`。不要设置 `reasoning.effort`。SDK 会添加托管工具 `clock`，并请求加密后的推理内容，供后续调用使用。请参阅[哪些设置可以组合使用](models/index.md#reasoning-deadlines)。

### API 客户端迁移 {#migrate-an-api-client}

一个导出任务调用 `fetch()` 获取用户列表。API 变更后，`fetch()` 返回一个包含两个键的字典：`items` 和 `next_cursor`。旧代码现在遍历的是字典的键，因此 `user["id"]` 会引发 `TypeError`。

脚本运行两项回归测试，并将失败结果发送给智能体。智能体每次修改后都可以调用 `run_tests` [函数工具](tools.md#function-tools)。在此示例中，第二项测试能发现悄悄遗漏部分用户的修复。

| `export_ids` 的行为 | 单页 | 两页 |
| --- | --- | --- |
| 遍历 `fetch()` | `TypeError` | `TypeError` |
| 读取 `fetch()["items"]` | 通过 | 返回 `[101]`，而不是 `[101, 102]`。 |
| 将 `next_cursor` 传给 `fetch()`，直到游标为 `None` | 通过 | 通过 |

智能体可能在第一次尝试时就修复两处问题。如果第二项测试失败后，运行器返回了检查点，则保存的运行状态会包含拟议的代码和测试报告。智能体可以结合两者决定接下来要修改什么。

启动 Docker，并安装[支持 Docker 的 SDK](sandbox/clients.md#local-clients)。工具会在禁用网络的全新容器中测试每个版本。它使用示例数据，不会修改你的项目文件。

```bash
pip install "openai-agents[docker]"
docker pull python:3.14-slim
```

将以下辅助脚本保存为 `export_tests.py`。它会打印函数的每个版本，并将测试报告发送给智能体。如果代码反复获取同一页，工具可在 10 秒后报告超时。智能体可以在同一个推理截止时间内再次尝试修改。

??? example "测试辅助脚本和回归测试 (export_tests.py)"

    ```python
    from contextlib import closing

    from docker import from_env  # type: ignore[import-untyped]

    from agents.sandbox import ExecTimeoutError, Manifest
    from agents.sandbox.entries import File
    from agents.sandbox.sandboxes.docker import DockerSandboxClient, DockerSandboxClientOptions

    original = """def export_ids(fetch):
        return [user["id"] for user in fetch()]
    """

    tests = """import unittest
    from export import export_ids


    class ExportTests(unittest.TestCase):
        def test_one_page(self):
            def fetch(cursor=None):
                return {"items": [{"id": 101}], "next_cursor": None}

            self.assertEqual(export_ids(fetch), [101])

        def test_two_pages(self):
            pages = {
                None: {"items": [{"id": 101}], "next_cursor": "abc"},
                "abc": {"items": [{"id": 102}], "next_cursor": None},
            }
            self.assertEqual(export_ids(lambda cursor=None: pages[cursor]), [101, 102])
    """


    async def run_tests(source: str) -> str:
        """Run both tests against the complete source of export.py."""
        manifest = Manifest(
            entries={
                "export.py": File(content=source.encode()),
                "test_export.py": File(content=tests.encode()),
            }
        )
        with closing(from_env()) as docker:
            client = DockerSandboxClient(docker)
            session = await client.create(
                manifest=manifest,
                options=DockerSandboxClientOptions(image="python:3.14-slim", network_mode="none"),
            )
            try:
                async with session:
                    try:
                        result = await session.exec("python -m unittest -v", timeout=10)
                    except ExecTimeoutError:
                        report = "Tests timed out after 10 seconds. Check that the cursor advances."
                    else:
                        output = result.stderr.decode(errors="replace")
                        report = f"Exit code {result.exit_code}\n{output}"
            finally:
                await client.delete(session)
        print(source, report, sep="\n")
        return report
    ```

### 启动运行与一次期限延长 {#start-a-run-and-renew-the-deadline-once}

此示例可以在几轮内完成。涉及多个软件包的迁移可能需要更长时间。24 小时的期限包含等待工具的时间。正在执行的步骤可以在截止时间之后完成。客户端、代理或[模型调用超时](models/index.md#model-call-timeouts)都可能让请求提前结束。

每一轮都计入 `max_turns`（默认值为 10），即使模型只报告进度也不例外。延长期限不会重置已用轮数，也不会更改轮数上限。运行时间更长可能会产生更多费用。

将此脚本保存为 `migration.py`，与 `export_tests.py` 放在同一目录中。脚本最多允许 12 轮模型交互，并且最多延长一次期限。检查点保存在内存中。

```python
import asyncio

from export_tests import original, run_tests

from agents import Agent, ModelSettings, OpenAIResponsesModel, Runner, RunState
from agents.decorators import tool


async def migration_task() -> str:
    failures = await run_tests(original)
    return f"""Migrate export_ids(fetch) to the new API. fetch(cursor=None) returns
a page with items and next_cursor. Keep every user ID in the original order.
Call run_tests with the full source after each edit. Use the failures to guide
your next change. When both tests pass, summarize the fix. If you get stuck,
report the remaining failure.

Original export.py:
{original}
Test results:
{failures}"""


def make_agent() -> Agent:
    return Agent(
        name="Migration assistant",
        tools=[tool(run_tests)],
        model_settings=ModelSettings(
            reasoning={"experimental": {"persistent": {"deadline": "24h"}}},
        ),
    )


async def migrate():
    task = await migration_task()
    result = await Runner.run(make_agent(), task, max_turns=12)
    if result.checkpoint_reason == "reasoning_deadline_exceeded":
        saved = result.to_state().to_string()

        # Another process can start here with the same agent definition.
        agent = make_agent()
        state = await RunState.from_string(agent, saved)
        if state.has_remaining_turns:
            state.add_input([OpenAIResponsesModel.persistent_reasoning_update()])
            result = await Runner.run(agent, state)
    return result


if __name__ == "__main__":
    result = asyncio.run(migrate())
    if result.checkpoint_reason or result.interruptions:
        saved_state = result.to_state().to_string()
        print("The run paused for review.")
    else:
        print(result.final_output)
```

运行 `python migration.py`。第一份报告会显示两个错误。在通过测试的版本下方查找 `Ran 2 tests` 和 `OK`。使用前请审查该代码。如果运行再次暂停，或到达截止时间时已没有剩余轮次，脚本会打印暂停消息。

如果想在不使用 Docker、无需 API 密钥且不必等待 24 小时的情况下尝试延长期限，请在仓库根目录运行[推理截止时间代码示例](https://github.com/openai/openai-agents-python/blob/main/examples/agent_patterns/reasoning_deadlines.py)。

```bash
uv run python examples/agent_patterns/reasoning_deadlines.py
```

该示例会模拟到达截止时间的情况，然后恢复报告审查。它会打印 30 个单位的缺口。如果想查看暂停效果，请将 `max_renewals=0` 传给示例的 `main()`。应用可以自行决定允许延长多少次。

### 在另一进程中恢复运行 {#resume-in-another-process}

当 `result.checkpoint_reason` 为 `"reasoning_deadline_exceeded"` 时，模型已暂停。此时，`result.final_output` 为 `None`，且 `result.interruptions` 为空。对于[流式运行](streaming.md#streaming-and-reasoning-deadlines)，请先读完整个流。

1. 将 `result.to_state().to_string()` 保存到[受信任的服务器存储](human_in_the_loop.md#keep-approval-state-on-the-server)中。仅凭会话或 `previous_response_id` 无法恢复轮次计数。
2. 只允许一个进程认领检查点。确保该进程使用[兼容的 SDK 版本](human_in_the_loop.md#versioning-pending-tasks)。使用 `RunState.from_string()` 和原来的智能体定义恢复状态，保持指令、工具和截止时间不变。
3. 检查 `state.has_remaining_turns`。如果截止时间在最后一轮到期，请保留检查点以供审查。如果还有剩余轮次，请在发送请求前记录本次续期尝试和原截止时间。
4. 使用 `state.add_input()` 暂存一项[配置更新][agents.models.openai_responses.OpenAIResponsesModel.persistent_reasoning_update]。在智能体上设置 `"24h"` 不会改变截止时间。该更新请求将截止时间延长 24 小时。
5. 将状态传给 `Runner.run()` 或 `Runner.run_streamed()`，并沿用原来的安全防护措施、钩子和[会话](sessions/index.md#resuming-interrupted-runs-with-the-same-session)。运行器会在发送更新前，使用[输入安全防护措施](guardrails.md#input-guardrails)检查该更新。请先检查[新结果](results.md#final-output)，再展示答案。

如果模型在最后一轮通过 `end_turn=False` 请求继续处理，运行器默认会抛出 [`MaxTurnsExceeded`][agents.exceptions.MaxTurnsExceeded]。

### 续期结果确认 {#check-whether-a-renewal-succeeded}

再次续期前，请确认服务已延长截止时间。[推理截止时间代码示例](https://github.com/openai/openai-agents-python/blob/main/examples/agent_patterns/reasoning_deadlines.py)会在 `result.raw_responses` 中查找带有 `reason="updated"` 且 `deadline` 与原值不同的 `reasoning_deadline` 项。[压缩](models/index.md#advanced-openai-responses-settings)之后，API 可能会发送截止时间未变的 `reason="activated"`。这不会延长可用时间。

如果请求超时，你可能拿不到可供检查的结果。请保留该次尝试的记录。在确认上一次请求的处理结果之前，请勿再次发送续期请求。

!!! warning "工具在截止时间之后完成"

    仅当运行器返回检查点时，才能使用上面的续期代码。如果在截止时间过后只发送工具结果，API 可能会在你拿到检查点之前返回 HTTP 400。要通过 Responses API 继续当前轮次，请在同一个请求中先发送工具结果，再发送一个 `configuration_update`。参见[处理已过期的截止时间](https://developers.openai.com/api/docs/guides/persistent-reasoning#handle-an-expired-deadline)。

## 状态和对话管理 {#state-and-conversation-management}

### 记忆策略的选择 {#choose-a-memory-strategy}

有四种常见策略可将状态延续到下一轮：

| 策略 | 状态存储位置 | 适用场景 | 下一轮传入的内容 |
| --- | --- | --- | --- |
| `result.to_input_list()` | 应用内存 | 可搭配任意提供商、由应用选择发送哪些历史记录的简单聊天循环 | `result.to_input_list()` 返回的列表，加上下一条用户消息 |
| `session` | 应用的存储系统和 SDK | 持久化聊天状态、可恢复的运行、自定义存储 | 同一个 `session` 实例，或指向同一存储的另一个实例 |
| `conversation_id` | OpenAI Conversations API | 需要在多个工作进程或服务之间共享的具名服务端对话 | 同一个 `conversation_id`，加上本轮新增的用户输入，不传历史记录 |
| `previous_response_id` | OpenAI Responses API | 无需创建对话资源、由服务端管理的轻量级续接 | `result.last_response_id`，加上本轮新增的用户输入，不传历史记录 |

`result.to_input_list()` 和 `session` 由客户端管理。`conversation_id` 和 `previous_response_id` 由OpenAI管理，仅在使用OpenAI Responses API 时适用。在大多数应用中，每个对话只需选择一种持久化策略。将客户端管理的历史记录与OpenAI管理的状态混用，可能会造成上下文重复，除非你有意对两层状态进行协调。

!!! note

    会话持久化不能与服务端管理的对话设置
    （`conversation_id`、`previous_response_id` 或 `auto_previous_response_id`）在同一次运行中使用。
    每次调用请选择一种方式。

### 向进行中的运行发送输入 {#send-input-to-an-active-run}

假设用户请智能体撰写会议通知，却在智能体撰写时更改了会议时间。将 [`RunInputQueue`][agents.run_config.RunInputQueue] 传给运行器，用户就能更正时间，无需启动第二次运行。无需启用持久化推理，即可将该队列与 `Runner.run()` 或 `Runner.run_streamed()` 一起使用。

| 用户的目标 | 调用方式 | 执行结果 |
| --- | --- | --- |
| 补充细节 | `updates.add_input("Include Room 2.")` | 当前请求可以继续完成。运行器可在下一次模型调用中发送补充消息，即使模型已经给出了回答。 |
| 更正错误 | `updates.steer("Start at 7 PM instead.")` | 如果可以安全地重新发送正在处理的请求，运行器就会中断该请求。否则，会将更正消息加入队列。 |
| 在当前轮次结束后停止 | [`result.cancel(mode="after_turn")`](streaming.md#cancel-streaming-after-the-current-turn) | 流式运行会在该轮结束后停止。请查看队列中是否还有运行器未取走的消息。 |

为一次进行中的运行创建一个队列。`Runner.run_streamed()` 一返回，同一事件循环中的输入处理程序就可以调用任一队列方法。这两个方法都接受一个字符串并立即返回。此示例使用你的[OpenAI API 密钥](quickstart.md#set-an-openai-api-key)。

```python
import asyncio

from agents import Agent, RunInputQueue, Runner


async def main():
    updates = RunInputQueue()
    result = Runner.run_streamed(
        Agent(name="Editor"),
        "Announce that book club starts at 6 PM.",
        run_config={"input_queue": updates},
    )

    # Simulate a correction from the user.
    updates.steer("Start at 7 PM instead.")
    async for _event in result.stream_events():
        pass

    if result.checkpoint_reason or result.interruptions:
        print("The run paused for review.")
    else:
        print(result.final_output)


if __name__ == "__main__":
    asyncio.run(main())
```

在此示例中，更正消息在第一个请求开始前到达，因此运行器会在同一轮中发送两条消息。运行器发出请求后，即使请求因收到更正消息而中断，该轮也会计入 `max_turns`。重试仍计入同一轮。提供商可能会对中断的请求收费，但不报告 token 用量。

更正消息不会停止已开始执行的工具。如果使用了托管工具，或对话可被修改，运行器可以将更正消息加入队列，以免重复执行工作。

[任务转移](handoffs.md)后，接手的智能体可以看到补充消息。它的[输入安全防护措施](guardrails.md#input-guardrails-for-live-messages)会检查新消息。嵌套的[用作工具的智能体](agents.md#manager-agents-as-tools)不会继承该队列。

请核实哪些发送者有权发送消息，并限制每位发送者的发送速率。队列最多可容纳 64 条待处理消息，UTF-8 文本总量不得超过 64 KiB。正在等待模型响应的消息也计入这两项限额。如果加入某条消息会超出任一限额，两种方法都会抛出 `UserError`，既不会将该消息加入队列，也不会中断请求。

如果没有 API 密钥，可以从仓库根目录运行[实时输入代码示例](https://github.com/openai/openai-agents-python/blob/main/examples/agent_patterns/live_input.py)，试用 `add_input()`。

```bash
uv run python examples/agent_patterns/live_input.py
```

收到第一条回答时，示例会添加一个房间。结束钩子会运行两次。应用只打印最后一条回答，其中包含 Room 2。

#### 运行停止后的消息保留 {#keep-messages-when-a-run-stops}

队列保存在你的进程中。`RunState` 不会保存仍在队列中的消息。如果进程可能重启，请在消息入队前将用户消息保存到应用中。记录智能体已收到的消息，以免重复发送。

即使已经收到最终回答，也要在运行停止后检查 `updates.pending_input`。它会返回运行器尚未取走的消息的副本。例如，智能体可能在最后一轮给出回答，却在队列中留下一条后续消息。请保留该消息，供用户下一轮交互时使用。

如果运行已暂停，恢复时可以传入同一个队列。要将消息转交给另一个工作进程，请在运行停止后调用 `updates.take_pending_input()`。它会按顺序移除并返回消息。在运行期间调用它会引发 `UserError`。

遇到推理截止时间时，请调用 `state = result.to_state()` 并检查 `state.has_remaining_turns`。如果还有剩余轮次且你想延长推理时限，请先调用 `state.add_input([OpenAIResponsesModel.persistent_reasoning_update()])`。然后对每条消息[调用 `state.add_input(text)`](results.md#add-input-before-resuming)。保留 `state.pending_input` 中已有的所有输入。在保存更新后的状态之前，请保留这些消息。

处理审批时，请检查工具的返回结果是否可能结束运行。如果可能，即使还有剩余轮次，`state.add_input()` 也可能引发 `UserError`。请单独保留这条消息，供用户下一轮交互时使用。添加输入不会批准任何工具调用。

### 对话与聊天线程 {#conversationschat-threads}

默认情况下，一次运行对应聊天对话中的一轮交互。多个智能体和多次模型调用可以共同完成这一轮。例如：

1. 用户轮次：用户输入文本
2. 运行器执行：第一个智能体调用 LLM、运行工具，然后将任务转移给第二个智能体；第二个智能体运行更多工具，最后生成输出。

智能体运行结束后，你可以选择向用户展示哪些内容。例如，你可以展示智能体生成的每个新条目，也可以只展示最终输出。无论采用哪种方式，用户都可能继续提问，此时可以再次调用运行方法。

#### 手动管理对话 {#manual-conversation-management}

你可以使用 [`RunResultBase.to_input_list()`][agents.result.RunResultBase.to_input_list] 方法获取下一轮的输入，从而手动管理对话历史：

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

请将之前的工具调用视为智能体曾发出哪些请求的记录。`to_input_list()` 可以保留函数调用的 `id`。如果 Responses API 已存储该条目，就可以使用该 ID 检索原始调用。修改本地副本中的 `arguments` 不会更新已存储的调用。

例如，假设某个工具展示了一份订单表单，其中数量为 1。用户将数量改为 3 后提交了表单。请将[新信息追加](https://developers.openai.com/api/docs/guides/keep-prefix-unchanged)为一条用户消息。此示例使用展示表单的那次运行中的 `agent` 和 `result`。

```python
from agents import Runner

history = result.to_input_list()
history.append({"role": "user", "content": "I changed the quantity to 3."})
result = await Runner.run(agent, history)
```

使用[会话](sessions/index.md)时，只需将新消息和同一个会话传给运行器。

#### 使用会话自动管理对话 {#automatic-conversation-management-with-sessions}

更简单的做法是使用[会话](sessions/index.md)自动管理对话历史，无需手动调用 `.to_input_list()`：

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

-   在每次运行前检索对话历史
-   在每次运行后保存新消息
-   为不同的会话 ID 分别维护对话

更多详情请参阅[会话文档](sessions/index.md)。


#### 服务器管理的对话 {#server-managed-conversations}

除了使用`to_input_list()`或`Sessions`在本地管理对话状态，你也可以使用OpenAI的对话状态功能在服务端管理状态。这样，无需手动重新发送之前的所有消息，也能保留对话历史。使用下面任一种服务端管理方式时，每次请求只需传入新一轮的输入，并复用已保存的 ID。有关更多详情，请参阅[OpenAI对话状态指南](https://platform.openai.com/docs/guides/conversation-state?api-mode=responses)。

OpenAI提供两种跨轮次跟踪状态的方式：

##### 1. `conversation_id`用法 {#1-using-conversation_id}

先通过OpenAI Conversations API 创建一个对话，再在后续每次调用中复用该对话的 ID：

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

##### 2. `previous_response_id`用法 {#2-using-previous_response_id}

另一种方式是**响应链式衔接**，即每一轮都显式引用上一轮的响应 ID。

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

如果某次运行暂停以等待审批，而你从[`RunState`][agents.run_state.RunState]恢复运行，SDK 会保留已保存的`conversation_id` / `previous_response_id` / `auto_previous_response_id`设置，让恢复后的轮次在同一个由服务端管理的对话中继续。

`conversation_id`和`previous_response_id`互斥。如果需要一个可以跨系统共享的具名对话资源，请使用`conversation_id`。如果只需要 Responses API 中用于衔接相邻轮次的最轻量机制，请使用`previous_response_id`。

!!! note

    遇到`conversation_locked`错误时，SDK 会采用退避策略自动重试。对于由服务端管理对话状态的运行，
    SDK 会在重试前将内部对话跟踪器的输入恢复到先前状态，以便重新发送相同的已准备好的输入项。

    对于基于本地会话的运行（不能与`conversation_id`、
    `previous_response_id`或`auto_previous_response_id`结合使用），SDK 也会尽可能
    回滚最近持久化的输入项，以减少重试后出现的重复历史记录。

    即使未配置`ModelSettings.retry`，此兼容性重试也会执行。有关可主动启用、适用范围更广的模型请求重试行为，
    请参阅[由 Runner 管理的重试](models/index.md#runner-managed-retries)。

## 钩子与自定义 {#hooks-and-customization}

### 模型调用输入过滤器 {#call-model-input-filter}

使用 `call_model_input_filter` 在调用模型之前修改模型输入。此钩子接收当前智能体、上下文以及合并后的输入项（如果有会话历史记录，也会包含在内），并返回新的 `ModelInputData`。

返回值必须是 [`ModelInputData`][agents.run.ModelInputData] 对象。其 `input` 字段为必填项，且必须是输入项列表。返回其他任何结构都会引发 `UserError`。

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

此示例不会修改包含其他类型条目的历史记录。对包含工具调用及其输出的历史记录进行切片时，可能会保留某个输出，却丢掉对应的调用。过滤这类历史记录时，请将每个调用与其输出一并保留，并保留所有[必需的推理项](https://developers.openai.com/api/docs/guides/reasoning#keeping-reasoning-items-in-context)。

运行器会将准备好的输入列表的副本传给钩子，因此你可以删减、替换或重新排序其中的条目，而不会就地修改调用方的原始列表。

如果使用会话，`call_model_input_filter` 会在会话历史记录加载完毕并与当前轮次的输入合并之后运行。如果要自定义前面的合并步骤，请使用 [`session_input_callback`][agents.run.RunConfig.session_input_callback]。

如果通过 `conversation_id`、`previous_response_id` 或 `auto_previous_response_id` 使用由OpenAI服务器管理的对话状态，钩子会处理为下一次 Responses API 调用准备好的请求数据。该数据可能只包含新一轮的增量，而不是完整重放此前的历史记录。在使用服务器管理的状态继续对话时，只有钩子返回的条目才会被标记为已发送。

通过 `run_config` 为每次运行设置钩子，可用于遮盖敏感数据、删减过长的历史记录或注入额外的系统指引。

## 错误与恢复 {#errors-and-recovery}

### 重复运行时的事件循环错误 {#event-loop-errors-in-repeated-runs}

如果运行因 `Event loop is closed` 或 `bound to a different event loop` 而失败，HTTP 客户端可能复用了来自另一个事件循环的连接。服务器可能已经处理了该请求。请先确认处理结果，再重试。

如果可以，请只调用一次 `asyncio.run()`，然后在同一事件循环中对每条提示使用 `await Runner.run(...)`。

如果各工作单元需要独立的事件循环，请在各自的循环中创建并关闭OpenAI客户端。此示例使用 HTTP，并从环境变量中读取 `OPENAI_API_KEY`。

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

在同步工作单元中调用该辅助函数。

```python
def run_worker(prompt):
    return asyncio.run(run_batch([prompt]))
```

在异步工作单元中，请使用 `await run_batch(prompts)`。使用流式传输时，请在关闭客户端之前读完整个流。

`RunConfig.model_provider` 负责解析模型名称。如果传入 `OpenAIResponsesModel` 实例，请在 `async with` 代码块内创建该实例，并向其传入同一个客户端。模型提供方无法替换已有模型实例的客户端。

### 达到轮次上限后对已完成操作的检查 {#inspect-completed-work-after-a-turn-limit}

模型在单个轮次中可以请求调用多个工具。即使智能体在回答前就已达到轮次上限，这些工具也可能已经执行完毕。重试之前，请先确认哪些操作已经执行。例如，某个工具可能已经发出了电子邮件，只是智能体尚未确认。

捕获 `MaxTurnsExceeded`，并检查 `exc.run_data` 上的[运行详情][agents.exceptions.RunErrorDetails]。`input` 字段保存本次运行的输入。`new_items` 列表包含运行器收集的条目，包括工具调用及其结果。此示例使用你配置的 `agent`，并从该列表中收集输出。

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

对于[流式传输运行](streaming.md)，请在遍历 `result.stream_events()` 的 `async for` 循环外捕获异常。异常发生后，也可以检查 `result.new_items`。如果使用了[会话](sessions/index.md)，请调用 `await session.get_items()` 读取会话保存的历史记录。请勿将同一批条目重复添加到会话中。

若要在智能体耗尽可用轮次时返回备用答案，请使用 [`"max_turns"` 错误处理程序](#error-handlers)。

### 错误处理程序 {#error-handlers}

所有 `Runner` 入口点均接受 `error_handlers`，这是一个以错误类型为键的字典。支持的键为 `"max_turns"`、`"model_refusal"` 和 `"invalid_final_output"`。如果希望返回可控的最终输出，而不是因相应错误而终止运行，可以使用这些处理程序。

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

当模型消息未通过智能体的结构化 `output_type` 验证，或模型未返回结构化的最终消息时，请使用 `"invalid_final_output"`。处理程序可以返回应用专用的备用输出，SDK 会使用同一个 `output_type` 对其进行验证。此处理程序不会重试模型调用，也不会重放任何工具调用产生的副作用。返回 `None` 表示不进行恢复。如果没有备用输出，非空响应未通过验证时仍会抛出 `ModelBehaviorError`，而空的结构化响应仍会按原有行为进入下一轮。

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

`RunErrorHandlerResult.include_in_history` 默认为 `True`。对于最大轮次错误处理程序，此设置会将生成的备用输出追加到对话历史记录中，并将其持久化到已配置的会话中。如果只想将备用输出返回给调用方，而不将其添加到结果历史记录或会话存储中，请设置 `include_in_history=False`。

如果希望模型拒绝时返回应用专用的备用输出，而不是以 `ModelRefusalError` 错误结束运行，请使用 `"model_refusal"`。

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

## 持久化执行集成与人工参与 {#durable-execution-integrations-and-human-in-the-loop}

有关工具审批中的暂停和恢复模式，请先参阅专门的[人工参与指南](human_in_the_loop.md)。当运行可能涉及长时间等待、重试或进程重启时，可以使用以下集成实现持久化编排。

### Apache Airflow {#apache-airflow}

你可以使用Agents SDK的 [Apache Airflow](https://airflow.apache.org/) 集成，将智能体作为 Airflow 任务运行。智能体可以通过 Airflow 连接查询数据仓库，并从存储桶中读取文件。任务重试时，可以复用已完成的模型调用和函数工具调用的结果。你可以在 Airflow UI 中审核需要批准的工具调用。有关配置方法和支持的版本，请参阅 [Airflow 集成指南](https://airflow.apache.org/docs/apache-airflow-providers-common-ai/stable/frameworks/openai_agents.html)。

### Dapr {#dapr}

你可以使用Agents SDK的 [Dapr](https://dapr.io) Diagrid 集成来运行可自动从故障中恢复的持久化长时间运行智能体，并支持人工参与工作流。Dapr 是一个不依赖特定供应商的 [CNCF](https://cncf.io) 工作流编排工具。请参阅[Dapr 与OpenAI智能体入门指南](https://docs.diagrid.io/getting-started/quickstarts/ai-agents/?agentframework=openai)。

### Temporal {#temporal}

你可以使用Agents SDK的 [Temporal](https://temporal.io/) 集成来运行持久化的长时间工作流，包括需要人工参与的任务。你可以观看[此视频](https://www.youtube.com/watch?v=fFBZqzT4DD8)，了解 Temporal 如何与Agents SDK协作完成长时间运行的任务，也可以[查看文档](https://github.com/temporalio/sdk-python/tree/main/temporalio/contrib/openai_agents)。

### Restate {#restate}

你可以使用Agents SDK的 [Restate](https://restate.dev/) 集成来运行轻量级的持久化智能体，并支持人工审批、任务转移和会话管理。此集成依赖 Restate 的单二进制运行时，支持将智能体作为进程、容器或无服务器函数运行。有关更多信息，请阅读[概览](https://www.restate.dev/blog/durable-orchestration-for-ai-agents-with-restate-and-openai-sdk)或查阅[文档](https://docs.restate.dev/ai)。

### DBOS {#dbos}

你可以使用Agents SDK的 [DBOS](https://dbos.dev/) 集成来运行可靠的智能体，在发生故障或重启后仍能保留运行进度。此集成支持长时间运行的智能体、人工参与工作流和任务转移，也支持同步和异步方法。此集成只需要一个 SQLite 或 Postgres 数据库。有关更多信息，请参阅集成的[代码仓库](https://github.com/dbos-inc/dbos-openai-agents)和[文档](https://docs.dbos.dev/integrations/openai-agents)。

## 异常 {#exceptions}

SDK 在某些情况下会引发异常。完整列表见 [`agents.exceptions`][]。以下是概览：

-   [`AgentsException`][agents.exceptions.AgentsException]: 这是 SDK 引发的所有异常的基类。其他所有具体异常类型均派生自此类。
-   [`MaxTurnsExceeded`][agents.exceptions.MaxTurnsExceeded]: 当智能体运行超过传给 `Runner.run`、`Runner.run_sync` 或 `Runner.run_streamed` 方法的 `max_turns` 上限时，会引发此异常。这表示智能体未能在指定的循环轮数（即 LLM 调用次数）内完成任务。设置 `max_turns=None` 可取消此限制。
-   [`ModelTimeoutError`][agents.exceptions.ModelTimeoutError]: 当单次模型调用尝试超过 [`ModelSettings.timeout`][agents.model_settings.ModelSettings.timeout] 指定的时限时，会引发此异常。有关适用范围和重试行为，请参阅[模型调用超时](models/index.md#model-call-timeouts)。
-   [`ModelBehaviorError`][agents.exceptions.ModelBehaviorError]: 当底层模型（LLM）生成意外或无效的输出时，会引发此异常。可能的情况包括：
    -   JSON 格式错误：模型在工具调用或直接输出中提供了格式错误的 JSON，尤其是在定义了特定的 `output_type` 时。
    -   意外的工具相关故障：模型未按预期使用工具。
    -   对于失败或不完整的非流式传输响应，`OpenAIResponsesModel` 和 `AnyLLMModel` 中的 Responses 路径会引发此异常。异常包含响应状态和可用的详细信息。启用[持久化推理](#persistent-reasoning)时，如果 SDK 能够安全地重放输出，`OpenAIResponsesModel` 可以针对 `reasoning_deadline_exceeded` 返回检查点。如果工具调用不完整，或响应因其他原因（例如 `max_output_tokens`）被截断，仍会引发错误。
-   [`ToolTimeoutError`][agents.exceptions.ToolTimeoutError]: 当函数工具调用超过配置的时限，且该工具使用 `timeout_behavior="raise_exception"` 时，会引发此异常。
-   [`UserError`][agents.exceptions.UserError]: 当你（使用 SDK 编写代码的开发者）在使用 SDK 时出错，会引发此异常。常见原因包括代码实现有误、配置无效或 SDK API 使用不当。
-   [`InputGuardrailTripwireTriggered`][agents.exceptions.InputGuardrailTripwireTriggered]、[`OutputGuardrailTripwireTriggered`][agents.exceptions.OutputGuardrailTripwireTriggered]: 当满足输入安全防护措施的触发条件时，会引发 `InputGuardrailTripwireTriggered`；当满足输出安全防护措施的触发条件时，会引发 `OutputGuardrailTripwireTriggered`。输入安全防护措施会在处理前检查传入的消息，输出安全防护措施则会在发送前检查智能体的最终响应。