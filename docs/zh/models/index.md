---
search:
  exclude: true
---
# 模型

对于大多数智能体，建议先使用默认的OpenAI提供商和 Responses API。省略 `model` 即可使用[默认模型](#default-model)，也可以向 [`Agent`][agents.agent.Agent] 传入模型名称，为该智能体指定模型。

```python
from agents import Agent

assistant = Agent(name="Assistant")
researcher = Agent(name="Researcher", model="gpt-6.2-sol")
```

## 模型配置的选择 {#choosing-a-model-setup}

| 目标 | 入门指南 |
| --- | --- |
| 为单个智能体、一次运行或整个应用设置模型 | [OpenAI模型](#openai-models) |
| 连接其他提供商 | [非OpenAI模型](#non-openai-models)和[第三方适配器](#third-party-adapters) |
| 为不同智能体使用不同模型 | [在同一工作流中混用模型](#mixing-models-in-one-workflow) |
| 在多次 Responses API 调用之间复用连接 | [Responses WebSocket 传输](#responses-websocket-transport) |
| 在OpenAI基础设施上运行子智能体 | [托管式多智能体](#hosted-multi-agent-experimental) |
| 调整推理设置或给模型更多时间检查结果 | [OpenAI Responses 高级设置](#advanced-openai-responses-settings)和[持久推理](../running_agents.md#persistent-reasoning) |
| 限制模型调用时长或在失败后重试 | [模型调用超时](#model-call-timeouts)和[由运行器管理的重试](#runner-managed-retries) |

## OpenAI模型 {#openai-models}

默认情况下，SDK 将OpenAI模型名称解析为使用 [Responses API](https://platform.openai.com/docs/api-reference/responses) 的 [`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel]。如果应用需要使用 [Chat Completions API](https://platform.openai.com/docs/api-reference/chat)，请使用 [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel]，或调用 [`set_default_openai_api("chat_completions")`][agents.set_default_openai_api]。

### 默认模型 {#default-model}

使用默认的OpenAI提供商时，SDK 按以下顺序检查设置，并采用第一个已设置的值。

1. **整次运行**：`RunConfig.model` 覆盖该次运行中所有智能体的模型。
2. **单个智能体**：`Agent.model` 设置该智能体的模型。
3. **整个应用**：如果运行和智能体都未指定模型，则 `OPENAI_DEFAULT_MODEL` 设置默认模型。

如果这三项都未设置，SDK 会使用 [`gpt-5.6-luna`](https://developers.openai.com/api/docs/models/gpt-5.6-luna)，并采用 `reasoning.effort="none"` 和 `verbosity="low"`。

要更改应用的默认模型，请在启动应用之前设置环境变量。

```bash
export OPENAI_DEFAULT_MODEL=gpt-6.2-sol
python3 my_awesome_agent.py
```

要仅在一次运行中覆盖智能体的模型，请向 `Runner.run()` 传入 `RunConfig`。在此示例中，本次运行使用 `gpt-6.2-sol`，而智能体在后续运行中仍使用原来的模型。

```python
from agents import Agent, RunConfig, Runner

agent = Agent(name="Assistant", model="gpt-5.6-luna")

result = await Runner.run(
    agent,
    "Hello",
    run_config=RunConfig(model="gpt-6.2-sol"),
)
```

如果之前通过保存的OpenAI提示词选择模型或配置模型设置，请显式设置 `Agent.model` 和 `Agent.model_settings`。请在应用代码中构建指令和运行输入。参见[从保存的提示词迁移](../agents.md#prompt-templates)。

<a id="gpt-5-models"></a>
<a id="non-gpt-5-models"></a>

### 推理与文本详细程度 {#reasoning-and-verbosity}

建议先使用所选模型的默认设置。例如，对于 [GPT-6.2 Sol](https://developers.openai.com/api/docs/models/gpt-6.2-sol)，SDK 将文本详细程度设为低，并由 API 决定推理强度。虽然 SDK 的内置默认模型使用 `effort="none"`，但 GPT-6.2 Sol 不接受该值。

要缩短推理时间，可以尝试使用模型支持的较低推理强度。使用 [`ModelSettings`][agents.model_settings.ModelSettings] 可分别调整推理强度和文本详细程度。

```python
from openai.types.shared import Reasoning
from agents import Agent, ModelSettings

agent = Agent(
    name="Assistant",
    model="gpt-6.2-sol",
    model_settings=ModelSettings(reasoning=Reasoning(effort="low"), verbosity="low"),
)
```

有关各模型和 API 支持的推理强度级别，请参阅[推理指南](https://developers.openai.com/api/docs/guides/reasoning)。要进一步控制模型如何在不同轮次中使用推理，请参阅[推理模式与上下文](#reasoning-mode-and-context)。

### ComputerTool 的模型选择 {#computertool-model-selection}

对于浏览器任务，可以尝试使用 [GPT-6.1 Terra](https://developers.openai.com/api/docs/models/gpt-6.1-terra) 解读屏幕截图并选择操作。在智能体上设置 `model="gpt-6.1-terra"`，并注册 [`ComputerTool`][agents.tool.ComputerTool]。

[内置默认模型](#default-model) [`gpt-5.6-luna`](https://developers.openai.com/api/docs/models/gpt-5.6-luna) 也支持计算机操作。

Responses 请求中的模型决定 SDK 发送哪种载荷。GPT-6.1 Terra 和 GPT-5.6 Luna 使用内置的 `computer` 工具。显式请求 `computer-use-preview` 时，仍使用较旧的 `computer_use_preview` 载荷。

如果注册了 [`ComputerTool`][agents.tool.ComputerTool]，`tool_choice="computer"`、`"computer_use"` 和 `"computer_use_preview"` 会统一转换为与实际请求模型匹配的内置选择器。如果未注册 `ComputerTool`，这些字符串仍按普通函数名称处理。

有关计算机工具载荷和提供商工厂的详细信息，请参阅[工具](../tools.md#computertool-and-the-responses-computer-tool)。

### Responses 专属工具功能 {#responses-only-tool-features}

以下工具功能仅在OpenAI Responses 模型中受支持：

- [`ToolSearchTool`][agents.tool.ToolSearchTool]
- [`tool_namespace()`][agents.tool.tool_namespace]
- `@function_tool(defer_loading=True)` 和其他支持延迟加载的 Responses 工具接口
- [`ProgrammaticToolCallingTool`][agents.tool.ProgrammaticToolCallingTool]、`allowed_callers` 和 `tool_choice="programmatic_tool_calling"`

Chat Completions 模型和非 Responses 后端均不接受这些功能。使用延迟加载的工具时，请将 `ToolSearchTool()` 添加到智能体，并让模型通过 `auto` 或 `required` 工具选择来加载工具，而不要强制指定裸命名空间名称或只能延迟加载的函数名称。有关配置详情和当前限制，请参阅[托管式工具搜索](../tools.md#hosted-tool-search)和[编程式工具调用](../tools.md#programmatic-tool-calling)。

### Responses WebSocket 传输 {#responses-websocket-transport}

默认情况下，OpenAI Responses API 请求使用 HTTP 传输。使用OpenAI Responses 提供商路径时，可以选择启用 WebSocket 传输。

#### 基本配置 {#basic-setup}

```python
from agents import set_default_openai_responses_transport

set_default_openai_responses_transport("websocket")
```

此配置影响默认OpenAI提供商解析模型名称时产生的OpenAI Responses 模型，其中包括 `"gpt-6.2-sol"` 等字符串形式的模型名称。

SDK 将模型名称解析为模型实例时，会选择传输方式。如果传入具体的 [`Model`][agents.models.interface.Model] 对象，其传输方式已经确定：[`OpenAIResponsesWSModel`][agents.models.openai_responses.OpenAIResponsesWSModel] 使用 WebSocket，[`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] 使用 HTTP，[`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel] 则继续使用 Chat Completions。如果传入 `RunConfig(model_provider=...)`，则由该提供商决定传输方式，而不是采用全局默认设置。

#### 提供商级或运行级配置 {#provider-or-run-level-setup}

也可以按提供商或按运行配置 WebSocket 传输：

```python
from agents import Agent, OpenAIProvider, RunConfig, Runner

provider = OpenAIProvider(
    use_responses_websocket=True,
    # Optional; if omitted, OPENAI_WEBSOCKET_BASE_URL is used when set.
    websocket_base_url="wss://your-proxy.example/v1",
    # Optional low-level websocket keepalive settings.
    responses_websocket_options={"ping_interval": 20.0, "ping_timeout": 60.0},
)

agent = Agent(name="Assistant")
result = await Runner.run(
    agent,
    "Hello",
    run_config=RunConfig(model_provider=provider),
)
```

通过 SDK 的OpenAI集成进行路由的提供商还接受可选的智能体注册配置。这是一项高级选项，适用于OpenAI配置需要提供商级注册元数据（例如 harness ID）的情况。

```python
from agents import (
    Agent,
    OpenAIAgentRegistrationConfig,
    OpenAIProvider,
    RunConfig,
    Runner,
)

provider = OpenAIProvider(
    use_responses_websocket=True,
    agent_registration=OpenAIAgentRegistrationConfig(harness_id="your-harness-id"),
)

agent = Agent(name="Assistant")
result = await Runner.run(
    agent,
    "Hello",
    run_config=RunConfig(model_provider=provider),
)
```

#### 使用 `MultiProvider` 的高级路由 {#advanced-routing-with-multiprovider}

如果需要基于前缀进行模型路由，例如在同一次运行中混用 `openai/...` 和 `any-llm/...` 模型名称，请使用 [`MultiProvider`][agents.MultiProvider]，并在其中设置 `openai_use_responses_websocket=True`。

`MultiProvider` 保留了两个历史默认行为：

- `openai/...` 被视为OpenAI提供商的别名，因此 `openai/gpt-6.2-sol` 会被路由到模型 `gpt-6.2-sol`。
- 遇到未知前缀时，会引发 `UserError`，而不会原样传递。

如果将OpenAI提供商指向要求使用带命名空间的原始模型 ID 的OpenAI兼容端点，请显式启用透传行为。在启用了 WebSocket 的配置中，也请保留 `MultiProvider` 上的 `openai_use_responses_websocket=True`：

```python
from agents import Agent, MultiProvider, RunConfig, Runner

provider = MultiProvider(
    openai_base_url="https://openrouter.ai/api/v1",
    openai_api_key="...",
    openai_use_responses_websocket=True,
    openai_prefix_mode="model_id",
    unknown_prefix_mode="model_id",
)

agent = Agent(
    name="Assistant",
    instructions="Be concise.",
    model="openai/gpt-6.2-sol",
)

result = await Runner.run(
    agent,
    "Hello",
    run_config=RunConfig(model_provider=provider),
)
```

后端要求使用原样的 `openai/...` 字符串时，请使用 `openai_prefix_mode="model_id"`。后端要求使用 `openrouter/openai/gpt-6.2-sol` 等其他带命名空间的模型 ID 时，请使用 `unknown_prefix_mode="model_id"`。不使用 WebSocket 传输时，这些选项也适用于 `MultiProvider`。本示例保留了 WebSocket，因为它是本节所述传输配置的一部分。[`responses_websocket_session()`][agents.responses_websocket_session] 也提供相同的选项。

如果通过 `MultiProvider` 路由时需要相同的提供商级注册元数据，请传入 `openai_agent_registration=OpenAIAgentRegistrationConfig(...)`，它会被转发到底层OpenAI提供商。

如果使用自定义的OpenAI兼容端点或代理，WebSocket 传输还需要兼容的 WebSocket `/responses` 端点。在这类配置中，可能需要显式设置 `websocket_base_url`。

#### 注意事项 {#notes}

- 这是通过 WebSocket 传输的 Responses API，不是 [Realtime API](../realtime/guide.md)。它不适用于 Chat Completions。对于非OpenAI提供商，只有在该提供商支持 Responses WebSocket `/responses` 端点时才适用。
- 如果环境中尚未安装 `websockets` 包，请先安装。
- 启用 WebSocket 传输后，可以直接使用 [`Runner.run_streamed()`][agents.run.Runner.run_streamed]。对于希望在多个轮次间（以及将智能体用作工具的嵌套调用中）复用同一 WebSocket 连接的工作流，建议使用 [`responses_websocket_session()`][agents.responses_websocket_session] 辅助函数。请参阅[运行智能体](../running_agents.md)指南和 [`examples/basic/stream_ws.py`](https://github.com/openai/openai-agents-python/tree/main/examples/basic/stream_ws.py)。
- 对于耗时较长的推理轮次或延迟会突然升高的网络，可以使用 `responses_websocket_options` 自定义 WebSocket 保活行为。增大 `ping_timeout` 以容忍延迟到达的 pong 帧，或者设置 `ping_timeout=None`，在保留 ping 的同时禁用心跳超时。当可靠性比 WebSocket 延迟更重要时，优先使用 HTTP/SSE 传输。
- 默认情况下，SDK 不限制传入消息的大小（`max_size=None`）。对于在代理后方或内存受限的容器中长时间运行的智能体进程，请设置 `responses_websocket_options={"max_size": 8 * 1024 * 1024}`，为单条消息的内存占用设定上限。
- [Responses API WebSocket 服务](https://developers.openai.com/api/docs/guides/websocket-mode)在每条连接上一次只处理一个响应，且每条连接最长可持续 60 分钟。达到时限后请建立新连接；需要并行运行时，请使用多条连接。
- 服务在连接的本地内存中只保留最新的响应。`4xx` 或 `5xx` 轮次失败时，`previous_response_id` 引用的响应会从该内存中移除。重新连接后，如果已存储的响应仍可用，就可以继续使用它，但 `store=False` 和 ZDR 流程没有持久化的后备数据。请使用 `previous_response_id=None` 开启新的响应链并发送完整的输入上下文，或根据本地管理的会话状态重建上下文。

### 托管式多智能体（实验性） {#hosted-multi-agent-experimental}

借助 [Responses API 多智能体 Beta 版](https://developers.openai.com/api/docs/guides/responses-multi-agent)，受支持的模型可以在OpenAI基础设施上创建和协调子智能体。你仍然使用 `Runner` 运行智能体，应用则负责执行你定义的函数工具。

此集成尚处于实验阶段，并使用 Responses WebSocket 传输，以便通过 `response.inject` 将本地函数的输出返回给正在运行的托管智能体。它要求使用 `openai[realtime]` 2.45.0 或更高版本中提供 `client.beta.responses.connect` 的构建版本。接口和 Beta 版条目架构在正式发布前可能会发生变化。

#### 模型配置 {#configure-the-model}

从实验性模块导入模型，并将其分配给 SDK 的 `Agent`：

```python
from agents import Agent
from agents.extensions.experimental.hosted_multi_agent import OpenAIHostedMultiAgentModel

agent = Agent(
    name="Research coordinator",
    instructions="Delegate independent research tasks, then synthesize the findings.",
    model=OpenAIHostedMultiAgentModel(model="gpt-6.2-sol", config={"max_concurrent_subagents": 3}),
)
```

构造 `OpenAIHostedMultiAgentModel` 会启用 `multi_agent.enabled`，并发送 `OpenAI-Beta: responses_multi_agent=v1` WebSocket 标头。除非提供 `openai_client`，否则模型会使用默认的OpenAI客户端。如果省略 `max_concurrent_subagents`，则使用服务的默认值。

#### 本地函数工具 {#local-function-tools}

所有托管智能体共享为该请求配置的模型和工具。Responses API 决定由哪个托管智能体调用函数。SDK 的常规运行器在本地执行该函数，并将具有相同调用 ID 的 `function_call_output` 注入正在进行的 WebSocket 响应，使服务能够恢复原托管调用方的执行。工具执行仍会经过运行器常规的安全防护措施、钩子和失败转换。不支持因 SDK 工具审批而中断运行：任何 `needs_approval` 设置不为 `False` 的函数工具，都会在请求发出前被拒绝。

如果工具需要根据调用方记录日志或进行授权，请使用 `get_hosted_agent_metadata()`：

```python
from typing import Any

from agents.decorators import tool
from agents.extensions.experimental.hosted_multi_agent import get_hosted_agent_metadata
from agents.tool_context import ToolContext


@tool
def lookup_document(ctx: ToolContext[Any], section: str) -> str:
    metadata = get_hosted_agent_metadata(ctx)
    caller = metadata.agent_name if metadata else "unknown"
    print(f"tool caller: {caller}; call ID: {ctx.tool_call_id}")
    return f"Contents for {section}"
```

托管智能体名称是用于观测的元数据，不是本地路由机制。请使用 SDK 提供的调用 ID 路由输出。对于具有副作用的工具，请将该调用 ID 用作幂等键，并在工具执行前或执行过程中通过应用代码实施必要的授权；不要将 `needs_approval` 与此模型一起使用。工具参数和输出会跨越 Responses API 边界。

#### 输出与流式传输行为 {#output-and-streaming-behavior}

只有归属于 `/root` 且阶段为 `final_answer` 的消息，才会成为常规的最终消息。实验性适配器会从高层 `RunResult` 中滤除子智能体消息和托管编排记录；SDK 不会将这些记录作为本地函数执行。

原始流式传输仍会公开 Beta 版 Responses 事件，包括托管输出条目和 `response.inject.created` 确认消息。函数调用就绪时，适配器会将同一个正在进行的提供商响应划分为 SDK 可见的逻辑模型轮次；运行器生成输出后，适配器会恢复同一个提供商响应。将 `get_hosted_agent_metadata()` 与原始托管条目或 `ToolContext` 一起使用，可识别条目或工具调用归属的托管智能体。

#### 与 SDK 编排的关系 {#relationship-to-sdk-orchestration}

托管式多智能体独立于 SDK 的任务转移和 Agents-as-tools：

- 托管式多智能体在OpenAI服务上创建子智能体。应用不会创建或调度这些子智能体。
- SDK 的任务转移会改变当前活跃的本地 SDK `Agent`。使用此实验性模型时，任务转移会被拒绝，因为每个托管智能体都会收到相同的任务转移工具，导致归属冲突。
- Agents-as-tools 仍然可用，但使用它会形成嵌套的客户端和服务端编排。请仔细评估额外的延迟、成本以及工具的暴露范围。

#### 当前限制 {#current-limitations}

此实验性模型不接受 `reasoning.summary`、`max_tool_calls`，以及调用方提供的 `multi_agent` 或 `betas` 覆盖设置。Beta 版不支持 Responses 的 `/compact` 端点，但可以显式使用 `context_management.compact_threshold`，因为服务会独立对每个托管智能体的上下文进行自动压缩。

一个 `OpenAIHostedMultiAgentModel` 实例同时最多持有一个正在进行的托管响应。如果运行在等待本地函数输出时被放弃，请调用 `await model.close()` 释放其 WebSocket 连接。目前不支持在其他进程或事件循环中恢复进行中的托管响应。

有关底层 Responses API Beta 版的行为，请参阅 [OpenAI多智能体指南](https://developers.openai.com/api/docs/guides/tools-multi-agent)。有关 SDK 的非流式和流式传输用法，请参阅 [`examples/agent_patterns/hosted_multi_agent_beta.py`](https://github.com/openai/openai-agents-python/tree/main/examples/agent_patterns/hosted_multi_agent_beta.py)。

## 非OpenAI模型 {#non-openai-models}

如果需要使用非OpenAI提供商，建议先使用 SDK 内置的提供商集成接口。在许多配置中，无需添加第三方适配器，只使用这些接口即可。各种模式的代码示例位于 [examples/model_providers](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/)。

### 非OpenAI提供商的集成方式 {#ways-to-integrate-non-openai-providers}

| 方式 | 适用场景 | 作用范围 |
| --- | --- | --- |
| [`set_default_openai_client`][agents.set_default_openai_client] | 大多数或所有智能体都应默认使用同一个OpenAI兼容端点 | 全局默认 |
| [`ModelProvider`][agents.models.interface.ModelProvider] | 仅在一次运行中使用某个自定义提供商 | 单次运行 |
| [`Agent.model`][agents.agent.Agent.model] | 不同智能体需要不同的提供商或具体模型对象 | 单个智能体 |
| 第三方适配器 | 需要适配器提供内置方式不具备的提供商覆盖范围或路由能力 | 参见[第三方适配器](#third-party-adapters) |

可以通过以下内置方式集成其他LLM提供商：

1. 如果希望在全局范围内使用某个 `AsyncOpenAI` 实例作为LLM客户端，可以使用 [`set_default_openai_client`][agents.set_default_openai_client]。此方式适用于LLM提供商拥有OpenAI兼容 API 端点，并且你可以设置 `base_url` 和 `api_key` 的情况。可配置的代码示例见 [examples/model_providers/custom_example_global.py](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/custom_example_global.py)。
2. [`ModelProvider`][agents.models.interface.ModelProvider] 在 `Runner.run` 层级生效。借此可以指定「本次运行中的所有智能体均使用自定义模型提供商」。可配置的代码示例见 [examples/model_providers/custom_example_provider.py](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/custom_example_provider.py)。
3. [`Agent.model`][agents.agent.Agent.model] 让你可以在特定智能体实例上指定模型。借此可以为不同智能体搭配不同的提供商。可配置的代码示例见 [examples/model_providers/custom_example_agent.py](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/custom_example_agent.py)。

如果提供商接受[实时输入](../running_agents.md#send-input-to-an-active-run)，[`Model.get_live_input_mode()`][agents.models.interface.Model.get_live_input_mode] 会告知运行器何时传递这些输入。默认值 `"steer"` 允许运行器在检查工具和对话设置之后中断请求。如果取消请求可能导致远程任务继续运行，请返回 `"queue"`。如果提供商必须先收到其他输入（例如工具结果），请返回 `"defer"`。

如果没有来自 `platform.openai.com` 的 API 密钥，建议通过 `set_tracing_disabled()` 禁用追踪，或配置[其他追踪处理器](../tracing.md)。

``` python
from agents import Agent, AsyncOpenAI, OpenAIChatCompletionsModel, set_tracing_disabled

set_tracing_disabled(disabled=True)

client = AsyncOpenAI(api_key="Api_Key", base_url="Base URL of Provider")
model = OpenAIChatCompletionsModel(model="Model_Name", openai_client=client)

agent = Agent(name="Helping Agent", instructions="You are a Helping Agent", model=model)
```

!!! note

    这些代码示例使用 Chat Completions API/模型，因为许多LLM提供商仍不支持 Responses API。如果你的LLM提供商支持 Responses API，建议使用 Responses。

### 进度报告与运行暂停 {#report-progress-or-pause-a-run}

如果实现自定义 [`Model`][agents.models.interface.Model]，请在 [`ModelResponse`][agents.items.ModelResponse] 上设置 `end_turn=False`，以便在发送进度消息后请求下一轮。要在下次模型调用之前暂停，请将 `checkpoint_reason` 设为应用可以处理的原因。只有在能够重放输出且没有待执行操作时，才返回检查点。

对于流式传输，请验证终止事件，并通过 yield 产出 [`Model.with_turn_decision()`][agents.models.interface.Model.with_turn_decision] 返回的副本。运行器采用适配器作出的决定。原始事件中的同名字段不会控制运行。

## 第三方适配器 {#third-party-adapters}

只有在 SDK 内置的提供商集成接口无法满足需求时，才使用第三方适配器。如果使用此 SDK 时只使用OpenAI模型，请优先选择内置的 [`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] 路径，而不是 Any-LLM 或 LiteLLM。第三方适配器适用于需要将OpenAI模型与非OpenAI提供商搭配使用，或需要只有适配器才能提供的提供商覆盖范围或路由能力的情况。适配器在 SDK 与上游模型提供商之间增加了一层兼容层，因此功能支持和请求语义可能因提供商而异。SDK 目前以尽力支持的方式提供 Any-LLM 和 LiteLLM 的 Beta 版适配器集成。

### Any-LLM {#any-llm}

Any-LLM 支持目前处于 Beta 阶段，以尽力支持的方式提供，适用于需要由 Any-LLM 管理提供商覆盖范围或路由的场景。

根据所选的上游提供商路径，Any-LLM 可能使用 Responses API、Chat Completions 兼容 API，或提供商专用的兼容层。

Any-LLM 适配器要求 Python 3.11 或更高版本。在 Python 3.10 上，pip 会安装基础 SDK，但会跳过 `any-llm` extra 中的依赖项。

如果需要 Any-LLM，请安装 `openai-agents[any-llm]`，然后从 [`examples/model_providers/any_llm_auto.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/any_llm_auto.py) 或 [`examples/model_providers/any_llm_provider.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/any_llm_provider.py) 入手。可以将 `any-llm/...` 模型名称与 [`MultiProvider`][agents.MultiProvider] 一起使用，也可以直接实例化 `AnyLLMModel`，或在单次运行的范围内使用 `AnyLLMProvider`。如果需要显式固定模型接口，请在构造 `AnyLLMModel` 时传入 `api="responses"` 或 `api="chat_completions"`。

在 Any-LLM 的 Chat Completions 路径上，[`ModelSettings.extra_body`][agents.model_settings.ModelSettings.extra_body] 仍作为嵌套的 `extra_body` 参数传递。Agents SDK 不会将该映射合并到 Any-LLM 的顶层调用参数中，因此请将提供商专用的请求正文​​字段保留在 `extra_body` 映射中。

Any-LLM 仍然是第三方适配器层，因此提供商依赖项和功能缺口由上游决定，而不是由 SDK 决定。当上游提供商返回用量指标时，这些指标会自动传递，但使用流式传输的 Chat Completions 后端可能需要 `ModelSettings(include_usage=True)` 才会发出用量数据块。如果应用依赖 structured outputs、工具调用、用量报告或 Responses 特有的行为，请验证实际计划部署的提供商后端。

### LiteLLM {#litellm}

LiteLLM 支持目前处于 Beta 阶段，以尽力支持的方式提供，适用于需要 LiteLLM 特有的提供商覆盖范围或路由能力的场景。

如果需要 LiteLLM，请安装 `openai-agents[litellm]`，然后从 [`examples/model_providers/litellm_auto.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/litellm_auto.py) 或 [`examples/model_providers/litellm_provider.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/litellm_provider.py) 入手。可以使用 `litellm/...` 模型名称，或直接实例化 [`LitellmModel`][agents.extensions.models.litellm_model.LitellmModel]。

通过 LiteLLM 适配器访问的部分提供商默认不会填充 SDK 用量指标。如果需要用量报告，请传入 `ModelSettings(include_usage=True)`；如果应用依赖 structured outputs、工具调用或适配器特有的路由行为，请验证实际计划部署的提供商后端。

如果 LiteLLM 针对响应对象发出 Pydantic 序列化器警告，可以在导入 LiteLLM 适配器之前启用 SDK 的兼容性补丁：

```bash
export OPENAI_AGENTS_ENABLE_LITELLM_SERIALIZER_PATCH=true
```

此补丁默认禁用，仅在使用 `1` 或 `true` 值时启用。它通过封装 LiteLLM 的一个私有日志辅助函数来屏蔽一类特定的响应序列化警告，因此应将其视为针对特定问题的临时解决方法，而不是通用的序列化设置。由于它依赖 LiteLLM 的私有 API，请在升级 LiteLLM 时重新验证，并在上游不再发出该警告后移除环境变量。

## 同一工作流中的模型混用 {#mixing-models-in-one-workflow}

分流智能体可以使用快速模型，并将复杂请求移交给使用更强模型的智能体。请在每个智能体上设置 `model`，并保持 `RunConfig.model` 未设置，使运行器采用各智能体各自的模型设置。

如果要根据请求选择初始模型，请参阅[使用 Decisions API 进行可选分类](#decisions-api)。

传入模型名称即可使用默认提供商，也可以将 `RunConfig.model_provider` 设为负责解析工作流中模型名称的 [`ModelProvider`][agents.models.interface.ModelProvider]。还可以直接向智能体传入 [`Model`][agents.models.interface.Model] 实例。

以下示例同时使用 Responses 和 Chat Completions，展示指定模型的两种方式。对于大多数工作流，请让所有智能体使用同一个 API。如果混用不同 API，请确认它们都支持工作流所需的工具和功能。

```python
import asyncio

from agents import Agent, Runner, AsyncOpenAI, OpenAIChatCompletionsModel

spanish_agent = Agent(
    name="Spanish agent",
    instructions="You only speak Spanish.",
    model="gpt-6.2-sol",  # (1)!
)

english_agent = Agent(
    name="English agent",
    instructions="You only speak English",
    model=OpenAIChatCompletionsModel(  # (2)!
        model="gpt-6.2-sol", openai_client=AsyncOpenAI()
    ),
)

triage_agent = Agent(
    name="Triage agent",
    instructions="Handoff to the appropriate agent based on the language of the request.",
    handoffs=[spanish_agent, english_agent],
    model="gpt-6-luna",
)


async def main():
    result = await Runner.run(triage_agent, input="Hola, ¿cómo estás?")
    print(result.final_output)


if __name__ == "__main__":
    asyncio.run(main())
```

1.  直接设置OpenAI模型的名称。
2.  提供一个 [`Model`][agents.models.interface.Model] 实现。

也可以分别调整各智能体的设置。例如，要为 `gpt-6-luna` 使用自定义 temperature，请将推理强度设置为 `"none"`。

```python
from openai.types.shared import Reasoning
from agents import Agent, ModelSettings

english_agent = Agent(
    name="English agent",
    instructions="You only speak English",
    model="gpt-6-luna",
    model_settings=ModelSettings(temperature=0.1, reasoning=Reasoning(effort="none")),
)
```

### 跨提供商的模型混用 {#mixing-models-across-providers}

在智能体之间传递对话历史记录和工具之前，请检查各提供商支持的功能。请省略不受支持的工具，为仅支持文本的模型滤除多模态输入，并在提供商无法强制遵循结构化输出架构时验证输出。

## OpenAI Responses 高级设置 {#advanced-openai-responses-settings}

### 推理模式与上下文 {#reasoning-mode-and-context}

对于难度较高的任务，`reasoning.mode="pro"` 让受支持的模型可以花更多时间生成答案。使用 `reasoning.context` 可控制模型能否使用先前轮次中的推理。请分别检查各项设置是否受支持。例如，以下组合适用于 Responses API 上的 GPT-5.6 Sol。

```python
from openai.types.shared import Reasoning
from agents import Agent, ModelSettings

agent = Agent(
    name="Deep research agent",
    model="gpt-5.6-sol",
    model_settings=ModelSettings(
        reasoning=Reasoning(
            mode="pro",
            effort="max",
            context="all_turns",
        ),
    ),
)
```

在这三项设置中，Chat Completions 适配器只转发 `reasoning.effort`。它会忽略 `mode` 和 `context` 并发出警告。要将该警告视为错误，请在OpenAI提供商上设置 `strict_feature_validation=True`。

使用 `context="all_turns"` 时，请通过 `previous_response_id`、服务端 Responses API 对话或在下一次请求中加入先前的推理条目来保留对话。对于无状态的 `store=False` 调用，请在响应中请求 `reasoning.encrypted_content`，然后将这些推理条目作为输入加入下一次请求。

### 推理截止时间 {#reasoning-deadlines}

使用[持久推理](../running_agents.md#persistent-reasoning)，让模型有时间在多次调用中检查自己的结果。要控制单次请求中的推理量，请改为设置 `reasoning.effort`。两项设置不能同时使用。

请将标准的OpenAI Responses 模型用于顶层智能体。父智能体无法从[用作工具的智能体](../agents.md#manager-agents-as-tools)的检查点恢复运行。请单独运行该智能体，或不为子智能体设置截止时间。设置了截止时间的顶层智能体仍可调用普通工具。

请不要设置 `truncation`。SDK 将 `clock` 命名空间保留给托管工具。持久推理不支持 Chat Completions、`conversation_id`、`OpenAIConversationsSession` 或[托管式多智能体](#hosted-multi-agent-experimental)。可以使用本地历史记录，或使用 `previous_response_id` [串联已存储的响应](../results.md#server-managed-continuation)。

恢复已批准的工具调用之前，请检查工作进程的截止时间设置。在到达截止时间形成检查点后，或使用分阶段续期时，[`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] 实例可让 SDK 在执行工具之前检查设置。使用模型名称或默认模型时，工具可能会先执行。如果 SDK 随后报告缺少设置，请修正设置，并从更新后的 `RunState` 恢复，以保留工具结果。

### 常用高级 `ModelSettings` 选项 {#common-advanced-modelsettings-options}

使用OpenAI Responses API 时，多个请求字段在 `ModelSettings` 中已有对应的直接字段，因此无需为这些字段使用 `extra_args`。

- `parallel_tool_calls`：允许或禁止在同一轮次中发起多个工具调用。
- `truncation`：设为 `"auto"`，让 Responses API 在上下文将要超出限制时丢弃最早的对话条目，而不是直接报错。
- `store`：控制是否将生成的响应存储在服务端以供后续检索。这会影响依赖响应 ID 的后续工作流，以及在 `store=False` 时可能需要回退到本地输入的会话压缩流程。
- `context_management`：配置服务端上下文处理，例如使用 `compact_threshold` 进行 Responses 压缩。
- `prompt_cache_retention`：为较早的模型系列配置延长保留时间，例如使用
  `"24h"`。
- `prompt_cache_options`：选择隐式或显式提示词缓存。对于支持显式缓存的 GPT-5.6 及更新的模型，可以将缓存 TTL 设为 `"30m"`。
- `response_include`：请求包含更多内容的响应载荷，例如 `web_search_call.action.sources`、`file_search_call.results` 或 `reasoning.encrypted_content`。
- `top_logprobs`：要请求概率最高的词元的对数概率，请选择支持禁用推理的模型，并设置 `reasoning={"effort": "none"}`。SDK 还会自动添加 `message.output_text.logprobs`。
- `retry`：为模型调用启用由运行器管理的重试设置。请参阅[由运行器管理的重试](#runner-managed-retries)。

```python
from agents import Agent, ModelSettings

research_agent = Agent(
    name="Research agent",
    model="gpt-6.1-terra",
    model_settings=ModelSettings(
        parallel_tool_calls=False,
        truncation="auto",
        store=True,
        context_management=[{"type": "compaction", "compact_threshold": 200000}],
        prompt_cache_options={"mode": "explicit", "ttl": "30m"},
        response_include=["web_search_call.action.sources"],
        reasoning={"effort": "none"},
        top_logprobs=5,
    ),
)
```

使用显式提示词缓存时，请在可复用前缀的最后一个内容片段上添加断点。Responses 和 Chat Completions 请求都会透传同一个 `ModelSettings.prompt_cache_options` 字段，Chat Completions 转换器也会保留文本、图像、音频和文件内容片段上的断点。

```python
from agents import Runner

result = await Runner.run(
    research_agent,
    [
        {
            "role": "user",
            "content": [
                {
                    "type": "input_text",
                    "text": "Reusable background material...",
                    "prompt_cache_breakpoint": {"mode": "explicit"},
                },
                {
                    "type": "input_text",
                    "text": "Analyze the latest question.",
                },
            ],
        }
    ],
)
```

`prompt_cache_retention` 仍可用于采用旧版保留控制机制的早期模型系列。不要同时设置 `ModelSettings` 直接字段和
`extra_args` 中的同名键。

设置 `store=False` 后，Responses API 不会保留该响应供后续在服务端检索。这适用于无状态或零数据保留类型的流程，但原本依赖复用响应 ID 的功能也必须改用本地管理的状态。例如，如果最后一个响应未被存储，[`OpenAIResponsesCompactionSession`][agents.memory.openai_responses_compaction_session.OpenAIResponsesCompactionSession] 会将默认的 `"auto"` 压缩路径切换为基于输入的压缩。请参阅[会话指南](../sessions/index.md#openai-responses-compaction-sessions)。

服务端压缩不同于 [`OpenAIResponsesCompactionSession`][agents.memory.openai_responses_compaction_session.OpenAIResponsesCompactionSession]。`context_management=[{"type": "compaction", "compact_threshold": ...}]` 会随每次 Responses API 请求发送，当渲染后的上下文超过阈值时，API 可以在响应中发出压缩条目。`OpenAIResponsesCompactionSession` 会在轮次之间调用独立的 `responses.compact` 端点，并重写本地会话历史记录。

### `extra_args` 的传递 {#passing-extra_args}

需要传递 SDK 尚未在顶层直接公开的提供商专用字段或较新的请求字段时，请使用 `extra_args`。

使用OpenAI模型时，`extra_args` 可以向 Responses API 和 Chat Completions API 传递可选参数（例如 `user` 和 `service_tier`）。对于受支持的模型，设置 `extra_args={"service_tier": "fast"}` 即可使用[快速模式](https://developers.openai.com/api/docs/guides/fast-mode)；`"priority"` 的用法仍与之等效。请勿同时通过 `ModelSettings` 的直接字段设置同一个请求字段。

```python
from openai.types.shared import Reasoning
from agents import Agent, ModelSettings

english_agent = Agent(
    name="English agent",
    instructions="You only speak English",
    model="gpt-6-luna",
    model_settings=ModelSettings(
        temperature=0.1,
        reasoning=Reasoning(effort="none"),
        extra_args={"service_tier": "flex", "user": "user_12345"},
    ),
)
```

要使用[后台模式](https://developers.openai.com/api/docs/guides/background)，请直接调用 Responses API。`OpenAIResponsesModel` 会转发 `extra_args={"background": True}`，但 `Runner.run()` 不会轮询请求是否完成。如果 API 返回 `queued` 或 `in_progress`，运行可能会在请求仍在执行时返回空的 `final_output`。

如果已启动后台响应且运行返回了 [`result.last_response_id`][agents.result.RunResultBase.last_response_id]，请在提交另一个请求前检查响应状态。使用同一个 `AsyncOpenAI` 客户端调用 `await client.responses.retrieve(result.last_response_id)`。检索响应不会恢复智能体运行。

## 模型调用超时 {#model-call-timeouts}

将 [`ModelSettings.timeout`][agents.model_settings.ModelSettings.timeout] 设为正数（单位为秒），以限制每次模型调用尝试的时长。超时适用于流式和非流式调用，涵盖整个调用尝试，包括传输等待时间。它不限制整次智能体运行、函数工具的执行或重试退避。

```python
from agents import Agent, ModelSettings

agent = Agent(
    name="Assistant",
    model_settings=ModelSettings(timeout=30.0),
)
```

如果一次尝试超出时限，SDK 会取消该尝试并等待清理结束，然后引发 [`ModelTimeoutError`][agents.exceptions.ModelTimeoutError]。启用由运行器管理的重试后，SDK 会将超时失败传递给重试策略，并将 `context.normalized.is_timeout` 设为 `True`；例如，`retry_policies.network_error()` 可匹配这一分类。每次获准的重试都会重新计时。SDK 在重试前仍会应用常规的[重放安全规则](#safety-boundaries)。

## 由运行器管理的重试 {#runner-managed-retries}

如需让运行器重试失败的模型调用，请在 `ModelSettings(retry=...)` 中设置策略。该策略仅在运行时生效。当[可以安全地重试](#safety-boundaries)时，运行器可以重复该调用，而不会重新执行之前轮次中的工具。

[OpenAI Python 客户端](https://github.com/openai/openai-python#retries)默认也会重试某些 HTTP 请求，包括速率限制错误（429）。在首次尝试无状态模型调用时，客户端可能会在运行器收到错误之前自行重试。这些请求不计入 `ModelRetrySettings.max_retries`。

要让运行器独自控制这些错误的重试，请在传给模型的 `AsyncOpenAI` 或 `AsyncAzureOpenAI` 客户端上设置 `max_retries=0`。以下示例使用 `retry_policies.retry_after()` 遵守服务端要求的延迟，并在响应未指定延迟时使用退避策略。

使用 Responses WebSocket 传输时，`retry_policies.provider_suggested()` 会将响应开始前的过载帧和不带错误代码的 `server_error` 帧识别为重试建议。这本身不会启用重试：仍需设置 `ModelRetrySettings`，且常规的重放安全检查仍然适用。如果已经收到任何响应事件，SDK 不会重放请求。

```python
from agents import Agent, ModelRetrySettings, ModelSettings, retry_policies

agent = Agent(
    name="Assistant",
    model="gpt-6.2-sol",
    model_settings=ModelSettings(
        retry=ModelRetrySettings(
            max_retries=4,
            backoff={
                "initial_delay": 0.5,
                "max_delay": 5.0,
                "multiplier": 2.0,
                "jitter": True,
            },
            policy=retry_policies.any(
                retry_policies.provider_suggested(),
                retry_policies.retry_after(),
                retry_policies.network_error(),
                retry_policies.http_status([408, 409, 429, 500, 502, 503, 504]),
            ),
        )
    ),
)
```

`ModelRetrySettings` 有三个字段：

<div class="field-table" markdown="1">

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `max_retries` | `int | None` | 初始请求之后允许的重试次数。 |
| `backoff` | `ModelRetryBackoffSettings | dict | None` | 策略决定重试但未返回显式延迟时使用的默认延迟策略。`backoff.max_delay` 仅限制计算出的退避延迟，不限制策略返回的显式延迟或 retry-after 提示指定的延迟。 |
| `policy` | `RetryPolicy | None` | 决定是否重试的回调。此字段仅在运行时使用，不会被序列化。 |

</div>

重试策略会收到一个 [`RetryPolicyContext`][agents.retry.RetryPolicyContext]，其中包含：

- `attempt` 和 `max_retries`，可用于根据尝试情况作出决定。
- `stream`，可用于区分流式和非流式行为。
- `error`，可用于检查原始信息。
- `normalized` 中的信息，例如 `status_code`、`retry_after`、`error_code`、`is_network_error`、`is_timeout` 和 `is_abort`。
- `provider_advice`，当底层模型适配器能够提供重试建议时可用。
- `response_started`、`replay_safety` 和 `stateful_request`，这些是在策略运行之前记录且保持不变的重放安全信息。`replay_safety` 的值为 `"safe"`、`"unsafe"` 或 `"unknown"`；当请求使用 `previous_response_id` 或 `conversation_id` 时，`stateful_request` 为真。

策略可以返回以下任一结果：

- `True` 或 `False`，用于简单决定是否重试。
- [`RetryDecision`][agents.retry.RetryDecision]，用于覆盖延迟、附加诊断原因，或显式批准范围严格限定的不安全重放。

SDK 在 `retry_policies` 上导出了可直接使用的辅助函数：

| 辅助函数 | 行为 |
| --- | --- |
| `retry_policies.never()` | 始终不重试。 |
| `retry_policies.provider_suggested()` | 提供商给出重试建议时遵循该建议。 |
| `retry_policies.network_error()` | 匹配暂时性的传输故障和超时故障。 |
| `retry_policies.http_status([...])` | 匹配指定的 HTTP 状态码。 |
| `retry_policies.retry_after()` | 仅在有 retry-after 提示时重试，并采用该提示指定的延迟。此辅助函数将 retry-after 值视为显式的策略延迟，因此 `backoff.max_delay` 不会限制它。 |
| `retry_policies.any(...)` | 只要有任一嵌套策略决定重试，就进行重试。 |
| `retry_policies.all(...)` | 只有所有嵌套策略都决定重试时，才进行重试。 |

组合策略时，`provider_suggested()` 是最安全的基础组件，因为当提供商能够区分禁止重试与允许安全重放时，它会保留这两类判断。

### 安全边界 {#safety-boundaries}

以下某些失败在任何情况下都不会重试：

- 中止错误。
- 流式运行已经开始输出，且重放会因此变得不安全。
- 请求因本地副作用而被单独禁止重放（包括编程式工具调用请求），除非提供商已独立确认重放安全。

被提供商标记为不安全的失败默认也会被阻止重放。对于未因本地副作用而被单独禁止重放的非流式请求，应用可以通过返回 `RetryDecision(retry=True, approve_unsafe_replay=True)` 来接受提供商侧的重放风险。批准前，请检查 `context.response_started`、`context.replay_safety` 和 `context.stateful_request`，且仅在可以接受提供商侧工作被重复执行时才批准。普通的 `RetryDecision(retry=True)` 无法绕过重放保护，`approve_unsafe_replay=True` 也不能授权流式重试或本地副作用。

对于使用 `previous_response_id` 或 `conversation_id` 的有状态后续请求，如果无法确定重放是否安全，系统默认禁止重放。对于这些请求，仅使用 `network_error()` 或 `http_status([500])` 等不依赖提供商的判断条件并不足够。请纳入提供商对安全重放的明确批准，通常可通过 `retry_policies.provider_suggested()` 获取；或者按照上述方式，显式批准提供商标记为不安全的非流式失败重放。

### 运行器与智能体设置的合并行为 {#runner-and-agent-merge-behavior}

`retry` 和 `retry.backoff` 逐字段合并。`RunConfig.model_settings` 中每个非 `None` 字段的优先级都高于 `Agent.model_settings` 中的同名字段。如果未设置对应的运行级字段，智能体字段仍然生效。

- 要共享重试策略，同时保留各智能体各自的重试次数上限，请在 `RunConfig.model_settings.retry` 中设置 `policy`，并保持其中的 `max_retries` 未设置。在每个智能体上分别设置 `max_retries`。
- 显式设置运行级 `max_retries=0` 会禁用由运行器管理的重试，即使智能体设置了大于零的重试次数上限。
- 如果智能体设置了 `backoff.initial_delay=0`，而 `RunConfig` 只设置了 `backoff.max_delay=0.2`，则合并后的退避设置会同时使用这两个值。
- `policy` 仅在运行时使用，因此序列化后的 `ModelSettings` 会保留 `max_retries` 和 `backoff`，但不包含回调本身。

有关更完整的代码示例，请参阅 [`examples/basic/retry.py`](https://github.com/openai/openai-agents-python/tree/main/examples/basic/retry.py) 和[使用适配器的重试代码示例](https://github.com/openai/openai-agents-python/tree/main/examples/basic/retry_litellm.py)。

## 非OpenAI提供商的故障排查 {#troubleshooting-non-openai-providers}

### 追踪客户端 401 错误 {#tracing-client-error-401}

如果遇到与追踪相关的错误，这是因为追踪记录会上传到OpenAI服务器，而你没有OpenAI API 密钥。有三种解决方法：

1. 完全禁用追踪：[`set_tracing_disabled(True)`][agents.set_tracing_disabled]。
2. 为追踪设置OpenAI密钥：[`set_tracing_export_api_key(...)`][agents.set_tracing_export_api_key]。此 API 密钥仅用于上传追踪记录，且必须来自 [platform.openai.com](https://platform.openai.com/)。
3. 使用非OpenAI追踪处理器。请参阅[追踪文档](../tracing.md#custom-tracing-processors)。

### Responses API 支持 {#responses-api-support}

SDK 默认使用 Responses API，但许多其他LLM提供商仍不支持该 API，因此可能会出现 404 或类似错误。有两种解决方法：

1. 调用 [`set_default_openai_api("chat_completions")`][agents.set_default_openai_api]。如果通过环境变量设置 `OPENAI_API_KEY` 和 `OPENAI_BASE_URL`，可以使用此方法。
2. 使用 [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel]。代码示例见[此处](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/)。

### Chat Completions 兼容性选项 {#chat-completions-compatibility-options}

启动 Chat Completions 运行时，请省略 `conversation_id` 和 `previous_response_id`，并保留 `auto_previous_response_id=False`。否则，运行器可能会发送没有对应调用的工具结果。恢复运行时，这些默认设置不会修改保存在 `RunState` 中的设置。

要[跨运行保留历史记录](../running_agents.md#choose-a-memory-strategy)，请使用会话，或随用户的下一条消息传入 `result.to_input_list()`。如果在 `call_model_input_filter` 中对数据做了脱敏处理，请在运行器每次纳入较早的条目时检查这些条目。

当OpenAI Chat Completions 适配器忽略显式指定的对话 ID、响应 ID 或旧版 `prompt` 配置时，会发出警告。它在替换不含文本的工具结果时也会发出警告。设置 `strict_feature_validation=True` 可在这些情况下引发错误。如果只设置 `auto_previous_response_id=True`，新运行没有可供验证的响应 ID。

```python
from agents import Agent, OpenAIProvider, RunConfig, Runner

provider = OpenAIProvider(
    use_responses=False,
    strict_feature_validation=True,
)

agent = Agent(name="Assistant")
result = await Runner.run(
    agent,
    "Hello",
    run_config=RunConfig(model_provider=provider),
)
```

如果使用 [`MultiProvider`][agents.MultiProvider]，请改为传入 `openai_strict_feature_validation=True`。

OpenAI Chat Completions API 可以返回音频输出，但 [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel] 目前无法将音频输出转换为Agents SDK 运行条目。如果非流式消息或流式增量包含音频输出，适配器会引发 `AgentsException("Audio is not currently supported")`，而不是返回不完整或空的结果。对于由 SDK 管理的音频工作流，请使用[实时智能体](../realtime/guide.md)或[语音智能体](../voice/quickstart.md)。

如果流式或非流式 Chat Completions 响应在生成助手文本、工具调用或拒绝信息之前因 `finish_reason="length"` 结束，适配器会引发 [`ModelBehaviorError`][agents.exceptions.ModelBehaviorError]。SDK 会将这一空结果视为词元预算或推理预算耗尽，而不是内容政策拒绝，因此不会运行模型拒绝处理程序。

有些提供商返回 `finish_reason="content_filter:<reason>"`，其中不包含文本、拒绝信息或工具调用。要将这些响应识别为拒绝，请在 `OpenAIChatCompletionsModel` 上设置 `recognize_extended_content_filter=True`。此设置还可以处理没有消息、仅有 `content_filter` 的情况，并适用于流式传输，包括启用了缓冲的流。默认情况下，适配器仅在收到不带其他内容的 `content_filter` 且消息为空，或收到空流时，才会生成拒绝信息。

要让 SDK 在收到完整参数之前不发出任何函数调用，请设置 `buffer_streamed_tool_calls=True`。这样，SDK 会在 Chat Completions 流结束时发出这些调用。

```python
from agents import OpenAIProvider

provider = OpenAIProvider(
    use_responses=False,
    buffer_streamed_tool_calls=True,
)
```

对于 [`MultiProvider`][agents.MultiProvider]，请使用 `openai_buffer_streamed_tool_calls=True`。

SDK 使用每个工具调用的 `index`，将参数片段匹配到正确的调用。如果提供商省略索引，SDK 可能会把不同调用的参数合并在一起。如果启用缓冲，SDK 则可以拒绝该响应。如果提供商可以通过非流式方式返回完整的调用，请对同一个模型使用 `await Runner.run(agent, prompt)`。

### 后续轮次中缺少工具结果 {#missing-tool-results-on-later-turns}

如果 Chat Completions 请求遗漏了已保存的工具结果，请使用 `await session.get_items()` 比较 `function_call` 条目上的 `call_id` 值。如果不同轮次中的不同调用使用了同一个 ID，运行器可能会遗漏较早的结果，并将最新的调用放在错误的用户消息下发送。

提供商或网关应在同一对话中为每次新调用分配唯一 ID，并在重放同一次调用时保留原 ID。更新提供商或网关不会更改已有的会话历史记录。

### structured outputs 支持 {#structured-outputs-support}

有些模型提供商不支持 [structured outputs](https://platform.openai.com/docs/guides/structured-outputs)。这有时会导致如下错误：

```

BadRequestError: Error code: 400 - {'error': {'message': "'response_format.type' : value is not one of the allowed values ['text','json_object']", 'type': 'invalid_request_error'}}

```

这是部分模型提供商的局限：它们支持 JSON 输出，但不允许指定输出所用的 `json_schema`。我们正在着手解决这个问题，但建议使用支持 JSON Schema 输出的提供商，否则应用往往会因为收到格式有误的 JSON 而出错。

## Decisions API（可选） {#decisions-api}

如果应用需要先对请求进行分类，再选择模型，可以单独调用 [OpenAI Decisions API](https://developers.openai.com/api/docs/guides/decisions)。例如，[模型路由器](https://github.com/openai/openai-agents-python/blob/main/examples/decisions/model_router.py)会将分类结果映射到允许使用的模型名称，然后将 `agent.clone(model=...)` 传给运行器。如果分类器拒绝回答，由应用决定采用哪种后备方案。

Decisions 不实现 SDK 的 `Model` 接口。请直接从应用调用 `AsyncOpenAI.decisions.create()`。[可运行的代码示例](https://github.com/openai/openai-agents-python/tree/main/examples/decisions)还展示了如何在另外两处使用返回结果。

- **智能体启动前**：[阻塞式输入安全防护措施](https://github.com/openai/openai-agents-python/blob/main/examples/decisions/classify.py)使用 `@input_guardrail(run_in_parallel=False)` 检查文本请求是否在允许的范围内。
- **函数工具运行前**：[内容审核检查](https://github.com/openai/openai-agents-python/blob/main/examples/decisions/tool_risk_gate.py)使用 `@tool_input_guardrail` 拒绝调用，或使用 `needs_approval` 回调请求人工批准。

请在创建的客户端上配置自定义凭据或基础 URL。`set_default_openai_client()` 不会为独立的 `AsyncOpenAI` 实例配置这些设置。代码示例使用 `async with AsyncOpenAI() as client` 在用完后关闭客户端。

### 按名称读取答案 {#read-answers-by-name}

一个 Decisions 请求可以包含判定题、选择题和评分题。请按问题名称查找相应答案，并在读取特定类型的字段之前检查其 `type`。例如，以下检查要求判定题答案的概率至少为 `0.8`。

```python
from openai import AsyncOpenAI


async def is_support_request(client: AsyncOpenAI, text: str) -> bool:
    decision = await client.decisions.create(
        model="gpt-6-luna",
        input=text,
        questions=[
            {
                "type": "predicate",
                "name": "in_scope",
                "instructions": "Is this a request for help with a software product?",
            }
        ],
    )
    answers = {answer.name: answer for answer in decision.answers}
    answer = answers.get("in_scope")
    if answer is None or answer.type != "predicate":
        return False
    return answer.probability >= 0.8
```

请使用应用中的已标注样本选择阈值。拒绝只针对单个问题。同一响应中的其他问题仍可能有答案。遇到拒绝或缺少答案时，此检查会返回 `False`，并让 API 错误继续向上传播。

### 集成边界 {#define-the-integration-boundary}

- **路由**仅适用于初始智能体。代码示例不会为任务转移选择模型，也不会对已恢复的运行重新路由。仅处理文本的代码示例使用你提供的输入，不会检索服务端保留的历史记录，也不会转换附件。
- **内容审核**会检查公告参数并模拟发布。请在受信任的应用代码中单独实施用户权限控制。
- **条件审批**使用可调用的 `needs_approval`。如果使用装饰器定义且配置了该回调的函数工具需要进行参数转换、应用默认值或执行应用自定义验证，SDK 会跳过回调并要求人工批准。获得明确批准后，SDK 会恢复调用，而不再重新评估该回调。工具的输入安全防护措施可在调用前再次运行。请参阅[人工介入](../human_in_the_loop.md)和[工具安全防护措施](../guardrails.md#tool-guardrails)。
- **用量**可从直接调用 Decisions 得到的原生响应中获取。运行器不会自动将该用量纳入 `RunResult.context_wrapper.usage` 或Agents SDK 的生成跨度（span）。