---
search:
  exclude: true
---
# 模型

Agents SDK 开箱即用地支持以下两种 OpenAI 模型适配方式：

- **推荐**：[`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel]，使用新的 [Responses API](https://platform.openai.com/docs/api-reference/responses) 调用 OpenAI API。
- [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel]，使用 [Chat Completions API](https://platform.openai.com/docs/api-reference/chat) 调用 OpenAI API。

## Decisions API {#decisions-api}

使用 [OpenAI Decisions API](https://developers.openai.com/api/docs/guides/decisions) 为智能体运行提供分类能力。直接调用 `AsyncOpenAI.decisions.create()`，然后在现有的 Agents SDK 安全防护措施、审批回调或模型选择步骤中使用返回的答案。Decisions 不实现 Agents SDK 的 `Model` 接口。

安装 `openai>=3.26.0,<4` 以使用原生 Decisions 客户端。仅满足 Agents SDK 的最低依赖版本要求，并不能保证 Decisions 资源可用。请显式配置原生客户端，包括任何自定义凭据或基础 URL；`set_default_openai_client()` 等 Agents SDK 默认设置不会配置单独创建的 `AsyncOpenAI` 实例。

[可运行的 Decisions 代码示例](https://github.com/openai/openai-agents-python/tree/main/examples/decisions)展示了三种工作流：

| 工作流 | 现有 SDK API | 应用负责的事项 |
| --- | --- | --- |
| 检查初始请求 | `@input_guardrail(run_in_parallel=False)` | 选择判定条件和阈值；在智能体启动前处理拒答。 |
| 审查函数工具的内容 | `@tool_input_guardrail` 或可调用的 `needs_approval` | 定义内容政策，并决定是拒绝调用还是请求人工审批。 |
| 在运行前选择模型 | `agent.clone(model=...)` | 将选项答案映射到允许使用的模型，并为拒答选择回退方案。 |

### 按名称读取答案 {#read-answers-by-name}

一个 Decisions 请求可以包含判定题、选择题和评分题。原生响应包含一个 `answers` 列表。先按问题名称为答案建立索引，再检查每个答案的 `type`，然后读取相应类型的字段：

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

上述阈值仅供说明。请使用应用中的已标注样本选择阈值。拒答只针对单个问题；同一响应中的其他问题仍可能返回答案。请分别为每种工作流确定如何处理拒答、答案缺失或 API 错误。代码示例会向上传递 API 错误，不会在分类器不可用时将其视为肯定答案。

### 集成边界 {#define-the-integration-boundary}

输入安全防护措施的代码示例只接受一条文本请求，并在检查完成前阻止智能体执行。工具代码示例会评估公告的参数，且仅模拟发布。其分类器执行的是编辑审核政策，不负责判断用户是否有权执行操作。请在可信的应用代码中单独实施权限检查。

使用可调用的 `needs_approval` 时，如果参数校验需要类型转换、填充默认值或执行应用自定义校验，则由装饰器定义的函数工具需要人工审批。在这些情况下，SDK 不会调用条件审批回调。获得明确批准后，SDK 会恢复调用，不再运行该回调。工具输入安全防护措施是独立的检查，可以在调用工具前再次运行。请参阅[人工介入](../human_in_the_loop.md)和[工具安全防护措施](../guardrails.md#tool-guardrails)。

运行前路由只为起始智能体选择模型，不会自动为任务转移选择模型，也不会对恢复的运行重新路由。请自行提供分类所需的信息；这些仅处理文本的方案不会检索服务器保存的历史记录，也不会将任意对话项和附件转换为 Decisions 输入。

直接调用 Decisions 不经过 Runner 的模型适配器。可以在原生响应中查看这些调用的用量，但它们不会自动计入 `RunResult.context_wrapper.usage` 或 Agents SDK 的生成 span。请像代码示例一样，使用 `async with AsyncOpenAI() as client` 管理原生客户端的生命周期。

## 模型配置选择 {#choosing-a-model-setup}

请先选择满足需求的最简单方案：

| 目标 | 推荐方案 | 了解更多 |
| --- | --- | --- |
| 仅使用 OpenAI 模型 | 使用默认的 OpenAI 提供商，并采用 Responses 模型路径 | [OpenAI 模型](#openai-models) |
| 通过 WebSocket 传输使用 OpenAI Responses API | 保留 Responses 模型路径，并启用 WebSocket 传输 | [Responses WebSocket 传输](#responses-websocket-transport) |
| 使用由 OpenAI 托管的子智能体 | 使用实验性的托管多智能体模型 | [托管多智能体](#hosted-multi-agent-experimental) |
| 使用一家非 OpenAI 提供商 | 从内置的提供商集成接口入手 | [非 OpenAI 模型](#non-openai-models) |
| 在不同智能体之间混用模型或提供商 | 按运行或智能体选择提供商，并确认功能差异 | [在同一工作流中混用模型](#mixing-models-in-one-workflow)和[跨提供商混用模型](#mixing-models-across-providers) |
| 调整 OpenAI Responses 请求的高级设置 | 在 OpenAI Responses 路径上使用 `ModelSettings` | [OpenAI Responses 高级设置](#advanced-openai-responses-settings) |
| 使用第三方适配器路由到非 OpenAI 提供商或混合提供商 | 比较受支持的 Beta 版适配器，并验证计划部署的提供商路径 | [第三方适配器](#third-party-adapters) |

## OpenAI 模型 {#openai-models}

对于大多数仅使用 OpenAI 的应用，建议通过默认的 OpenAI 提供商使用字符串形式的模型名称，并继续采用 Responses 模型路径。

如果 [`Agent`][agents.agent.Agent] 未指定模型，Agents SDK 默认使用 [`gpt-5.6-luna`](https://developers.openai.com/api/docs/models/gpt-5.6-luna)，并采用 `reasoning.effort="none"` 和 `verbosity="low"`，适用于成本敏感的高吞吐量智能体工作流。需要前沿模型能力的应用可以显式设置 `model="gpt-6.2-sol"`，并根据工作负载选择合适的 `model_settings`。

如果此前使用已保存的 OpenAI 提示词选择模型或配置模型设置，请显式设置 `Agent.model` 和 `Agent.model_settings`。请在应用代码中构建 instructions 和运行输入。参阅[从已保存的提示词迁移](../agents.md#prompt-templates)。

如果想切换到 `gpt-6.2-sol` 等其他模型，可以通过以下两种方式配置智能体。

### 默认模型 {#default-model}

第一种方式：如果希望所有未自定义模型的智能体始终使用某个模型，请在运行智能体前设置 `OPENAI_DEFAULT_MODEL` 环境变量。

```bash
export OPENAI_DEFAULT_MODEL=gpt-6.2-sol
python3 my_awesome_agent.py
```

第二种方式：可以通过 `RunConfig` 为单次运行设置默认模型。如果某个智能体未指定模型，它就会使用该次运行的模型。

```python
from agents import Agent, RunConfig, Runner

agent = Agent(
    name="Assistant",
    instructions="You're a helpful agent.",
)

result = await Runner.run(
    agent,
    "Hello",
    run_config=RunConfig(model="gpt-6.2-sol"),
)
```

#### GPT-5 模型 {#gpt-5-models}

以这种方式使用 `gpt-5.6-sol` 等任意 GPT-5 模型时，SDK 会应用默认的 `ModelSettings`，采用适合大多数用例的设置。要调整默认模型的推理强度，请传入自定义的 `ModelSettings`：

```python
from openai.types.shared import Reasoning
from agents import Agent, ModelSettings

my_agent = Agent(
    name="My Agent",
    instructions="You're a helpful agent.",
    # If OPENAI_DEFAULT_MODEL=gpt-5.6-sol is set, passing only model_settings works.
    # It's also fine to pass a GPT-5 model name explicitly:
    model="gpt-5.6-sol",
    model_settings=ModelSettings(reasoning=Reasoning(effort="high"), verbosity="low"),
)
```

为降低延迟，建议将 `reasoning.effort="none"` 与 GPT-5 模型搭配使用。

GPT-5.6 还通过现有的 `reasoning` 设置支持推理模式、跨对话轮次保留推理上下文，以及 `"max"` 推理强度级别。以下配置可在 Responses API 路径上使用：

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

`reasoning.mode` 和 `reasoning.context` 是 Responses 专用设置。Chat Completions 仅使用 `reasoning.effort`，且支持的推理强度级别取决于模型和 API 接口。要在 GPT-5.6 上使用 `"max"` 推理强度，请使用 Responses API。Chat Completions 适配器会忽略推理模式和上下文设置并发出警告；在 OpenAI 提供商上设置 `strict_feature_validation=True`，可将该警告转为错误。

使用 `context="all_turns"` 时，请通过 `previous_response_id`、Responses API 的服务端对话，或在下一个请求中加入先前的推理项来保留对话。对于无状态的 `store=False` 调用，请求在响应中返回 `reasoning.encrypted_content`，然后将这些推理项作为输入传入下一个请求。

#### ComputerTool 的模型选择 {#computertool-model-selection}

如果智能体包含 [`ComputerTool`][agents.tool.ComputerTool]，SDK 会根据实际 Responses 请求使用的模型决定发送哪种计算机工具载荷。如果智能体未设置 `model`，则遵循 SDK 常规的模型选择优先级。SDK 当前的内置默认模型 [`gpt-5.6-luna`](https://developers.openai.com/api/docs/models/gpt-5.6-luna) 支持已正式发布的内置 `computer` 工具。如果 `OPENAI_DEFAULT_MODEL` 或 `RunConfig.model` 覆盖了该默认值，请选择支持计算机操作的模型。若要为计算机操作任务选择能力和成本不同的模型，请在智能体上设置 `model`；例如，`model="gpt-6.2-sol"` 会选择 GPT-6.2 Sol。显式指定 `computer-use-preview` 的请求仍使用旧版 `computer_use_preview` 载荷。

注册 [`ComputerTool`][agents.tool.ComputerTool] 后，`tool_choice="computer"`、`"computer_use"` 和 `"computer_use_preview"` 会被统一转换为与请求实际使用的模型匹配的内置选择器。如果未注册 `ComputerTool`，这些字符串仍会被视为普通函数名。

有关计算机工具载荷和提供商工厂的详细信息，请参阅[工具](../tools.md#computertool-and-the-responses-computer-tool)。

#### 非 GPT-5 模型 {#non-gpt-5-models}

对于 GPT-6.2 Sol，SDK 默认使用较低的文本详略程度，由 API 选择推理强度。传入 `ModelSettings(reasoning=Reasoning(effort="low"))` 可显式设置推理强度。对于不属于 GPT-5 及更新推理系列的模型，SDK 使用通用的 `ModelSettings`。

### Responses 专用工具功能 {#responses-only-tool-features}

以下工具功能仅在 OpenAI Responses 模型上受支持：

- [`ToolSearchTool`][agents.tool.ToolSearchTool]
- [`tool_namespace()`][agents.tool.tool_namespace]
- `@function_tool(defer_loading=True)` 及 Responses 的其他延迟加载工具接口
- [`ProgrammaticToolCallingTool`][agents.tool.ProgrammaticToolCallingTool]、`allowed_callers` 和 `tool_choice="programmatic_tool_calling"`

Chat Completions 模型和非 Responses 后端会拒绝使用这些功能。使用延迟加载工具时，请将 `ToolSearchTool()` 添加到智能体，并通过 `auto` 或 `required` 工具选择设置让模型加载工具，而不是强制指定不带限定的命名空间名称或只能延迟加载的函数名称。有关配置详情和当前限制，请参阅[托管工具搜索](../tools.md#hosted-tool-search)和[程序化工具调用](../tools.md#programmatic-tool-calling)。

### Responses WebSocket 传输 {#responses-websocket-transport}

默认情况下，OpenAI Responses API 请求使用 HTTP 传输。使用 OpenAI Responses 提供商路径时，可以选择启用 WebSocket 传输。

#### 基本配置 {#basic-setup}

```python
from agents import set_default_openai_responses_transport

set_default_openai_responses_transport("websocket")
```

此设置适用于默认的 OpenAI 提供商通过解析模型名称（包括 `"gpt-6.2-sol"` 等字符串形式的模型名称）而得到的 OpenAI Responses 模型。

SDK 将模型名称解析为模型实例时会选择传输方式。如果传入具体的 [`Model`][agents.models.interface.Model] 对象，其传输方式已经确定：[`OpenAIResponsesWSModel`][agents.models.openai_responses.OpenAIResponsesWSModel] 使用 WebSocket，[`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] 使用 HTTP，[`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel] 则仍使用 Chat Completions。如果传入 `RunConfig(model_provider=...)`，则由该提供商选择传输方式，而不是使用全局默认值。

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

通过 SDK 的 OpenAI 集成进行路由的提供商还接受可选的智能体注册配置。这是一个高级选项，适用于 OpenAI 配置需要提供商级注册元数据（例如 harness ID）的情况。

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

如果需要按前缀路由模型（例如在同一次运行中混用带 `openai/...` 和 `any-llm/...` 前缀的模型名称），请改用 [`MultiProvider`][agents.MultiProvider] 并在其中设置 `openai_use_responses_websocket=True`。

`MultiProvider` 保留了两项原有的默认行为：

- `openai/...` 被视为 OpenAI 提供商的别名，因此 `openai/gpt-6.2-sol` 会按模型 `gpt-6.2-sol` 进行路由。
- 遇到未知前缀时会抛出 `UserError`，而不是将其原样传递。

如果将 OpenAI 提供商指向一个要求按原样接收带命名空间的模型 ID 的 OpenAI 兼容端点，请显式启用透传。对于启用了 WebSocket 的配置，也请在 `MultiProvider` 上保留 `openai_use_responses_websocket=True`：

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

如果后端要求接收原样的 `openai/...` 字符串，请使用 `openai_prefix_mode="model_id"`。如果后端要求接收 `openrouter/openai/gpt-6.2-sol` 等其他带命名空间的模型 ID，请使用 `unknown_prefix_mode="model_id"`。不使用 WebSocket 传输时，这些选项也适用于 `MultiProvider`；本例保留 WebSocket，因为它是本节所述传输配置的一部分。这些选项也可在 [`responses_websocket_session()`][agents.responses_websocket_session] 上使用。

如果通过 `MultiProvider` 路由时也需要相同的提供商级注册元数据，请传入 `openai_agent_registration=OpenAIAgentRegistrationConfig(...)`，它会被转发给底层的 OpenAI 提供商。

如果使用自定义的 OpenAI 兼容端点或代理，WebSocket 传输还需要兼容的 WebSocket `/responses` 端点。在这些配置中，可能需要显式设置 `websocket_base_url`。

#### 注意事项 {#notes}

- 这里是通过 WebSocket 传输的 Responses API，而不是 [Realtime API](../realtime/guide.md)。它不适用于 Chat Completions。非 OpenAI 提供商只有在支持 Responses WebSocket `/responses` 端点时才能使用此传输方式。
- 如果环境中尚未安装 `websockets` 软件包，请先安装。
- 启用 WebSocket 传输后，可以直接使用 [`Runner.run_streamed()`][agents.run.Runner.run_streamed]。对于需要跨轮次（包括嵌套的智能体工具调用）复用同一 WebSocket 连接的多轮工作流，建议使用 [`responses_websocket_session()`][agents.responses_websocket_session] 辅助函数。请参阅[运行智能体](../running_agents.md)指南和 [`examples/basic/stream_ws.py`](https://github.com/openai/openai-agents-python/tree/main/examples/basic/stream_ws.py)。
- 对于推理时间较长的轮次或延迟可能突增的网络，可使用 `responses_websocket_options` 自定义 WebSocket 保活行为。增大 `ping_timeout` 可以容忍延迟到达的 pong 帧，或设置 `ping_timeout=None` 以禁用心跳超时，同时继续发送 ping。若可靠性比低延迟更重要，请优先使用 HTTP/SSE 传输。
- SDK 默认禁用入站消息大小限制（`max_size=None`）。对于位于代理之后或运行在内存受限容器中的常驻智能体进程，可设置 `responses_websocket_options={"max_size": 8 * 1024 * 1024}` 以限制每条消息的内存用量。
- [Responses API WebSocket 服务](https://developers.openai.com/api/docs/guides/websocket-mode)在每条连接上一次只处理一个响应，且每条连接最长持续 60 分钟。达到此限制后，请建立新连接；如需并行运行，请使用多条连接。
- 服务仅在连接本地内存中保留最近一次响应。`4xx` 或 `5xx` 轮次失败时，`previous_response_id` 引用的响应会从该内存中移除。重新连接后，如果已存储的响应仍可用，就可以基于该响应继续；但 `store=False` 和零数据保留（ZDR）流程没有持久化的回退数据。请使用 `previous_response_id=None` 开启新的响应链，并发送完整的输入上下文，或从本地管理的会话状态重建上下文。

### 托管多智能体（实验性） {#hosted-multi-agent-experimental}

OpenAI Responses API 的托管多智能体 Beta 功能允许 GPT-5.6 根模型创建和协调由服务端托管的子智能体。Agents SDK 可继续使用常规的 `Runner`：托管编排在服务端进行，而开发者定义的函数工具在应用中执行。

此集成是一项实验性功能，使用 Responses WebSocket 传输，以便通过 `response.inject` 将本地函数的输出返回给正在运行的托管智能体。它要求安装 2.45.0 或更高版本且提供 `client.beta.responses.connect` 的 `openai[realtime]` 构建版本。其接口和 Beta 版数据项架构可能在正式发布前发生变化。

#### 模型配置 {#configure-the-model}

从实验性模块导入该模型，并将其分配给 SDK 的 `Agent`：

```python
from agents import Agent
from agents.extensions.experimental.hosted_multi_agent import OpenAIHostedMultiAgentModel

agent = Agent(
    name="Research coordinator",
    instructions="Delegate independent research tasks, then synthesize the findings.",
    model=OpenAIHostedMultiAgentModel(model="gpt-6.2-sol", config={"max_concurrent_subagents": 3}),
)
```

构造 `OpenAIHostedMultiAgentModel` 时会启用 `multi_agent.enabled`，并发送 `OpenAI-Beta: responses_multi_agent=v1` WebSocket 请求头。除非提供 `openai_client`，否则该模型会使用默认的 OpenAI 客户端。如果省略 `max_concurrent_subagents`，则使用服务端默认值。

#### 本地函数工具 {#local-function-tools}

所有托管智能体共用为该请求配置的模型和工具。Responses API 决定由哪个托管智能体调用函数。SDK 的常规 Runner 会在本地执行函数，并将带有相同调用 ID 的 `function_call_output` 注入正在处理的 WebSocket 响应中，让服务恢复最初发起调用的托管智能体。函数执行仍会经过 Runner 常规的安全防护措施、钩子和失败转换流程。不支持因 SDK 工具审批而中断运行：如果任何函数工具的 `needs_approval` 设置不是 `False`，SDK 会在发送请求前拒绝使用该工具。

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

托管智能体的名称是用于观测的元数据，不是本地路由机制。请使用 SDK 提供的调用 ID 路由输出。对于会产生副作用的工具，请将该调用 ID 用作幂等键，并在执行工具之前或期间，在应用代码中实施必要的授权检查；请勿将 `needs_approval` 与此模型搭配使用。工具参数和输出会跨越 Responses API 边界。

#### 输出与流式传输行为 {#output-and-streaming-behavior}

只有归属于 `/root` 且阶段为 `final_answer` 的消息才会成为常规的最终消息。实验性适配器会从高层 `RunResult` 中滤除子智能体消息和托管编排记录；SDK 不会将这些记录作为本地函数执行。

原始流式传输仍会公开 Beta 版 Responses 事件，包括托管输出项和 `response.inject.created` 确认事件。每当有函数调用就绪时，适配器便将同一个正在进行的提供商响应拆分为 SDK 可见的逻辑模型轮次，并在 Runner 产生输出后恢复该响应。对原始托管项或 `ToolContext` 使用 `get_hosted_agent_metadata()`，可识别该项或工具调用归属的托管智能体。

#### 与 SDK 编排的关系 {#relationship-to-sdk-orchestration}

托管多智能体独立于 SDK 的任务转移和 Agents-as-tools：

- 托管多智能体在 OpenAI 服务上创建子智能体。应用无需创建或调度这些子智能体。
- SDK 的任务转移会更改当前活跃的本地 SDK `Agent`。使用此实验性模型时，任务转移会被拒绝，因为每个托管智能体都会收到相同的任务转移工具，导致控制权冲突。
- Agents-as-tools 仍然可用，但使用它们会形成客户端和服务端的嵌套编排。请仔细评估由此增加的延迟、成本和工具暴露范围。

#### 当前限制 {#current-limitations}

实验性模型会拒绝 `reasoning.summary`、`max_tool_calls`，以及调用方提供的 `multi_agent` 或 `betas` 覆盖设置。Beta 版不支持 Responses 的 `/compact` 端点。不过，由于服务会自动对每个托管智能体的上下文单独进行压缩，因此可以显式使用 `context_management.compact_threshold`。

一个 `OpenAIHostedMultiAgentModel` 实例同时最多只能持有一个正在进行的托管响应。如果运行在等待本地函数输出时被放弃，请调用 `await model.close()` 释放其 WebSocket。目前不支持在其他进程或事件循环中恢复尚未完成的托管响应。

有关底层 Responses API 的 Beta 版行为，请参阅 [OpenAI 多智能体指南](https://developers.openai.com/api/docs/guides/tools-multi-agent)。有关 SDK 的非流式和流式用法，请参阅 [`examples/agent_patterns/hosted_multi_agent_beta.py`](https://github.com/openai/openai-agents-python/tree/main/examples/agent_patterns/hosted_multi_agent_beta.py)。

## 非 OpenAI 模型 {#non-openai-models}

如果需要使用非 OpenAI 提供商，请从 SDK 内置的提供商集成接口入手。在许多配置中，无需添加第三方适配器。每种集成方式的代码示例都可在 [examples/model_providers](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/) 中找到。

### 非 OpenAI 提供商的集成方式 {#ways-to-integrate-non-openai-providers}

| 方式 | 适用场景 | 作用范围 |
| --- | --- | --- |
| [`set_default_openai_client`][agents.set_default_openai_client] | 将同一个 OpenAI 兼容端点用作大多数或所有智能体的默认端点 | 全局默认 |
| [`ModelProvider`][agents.models.interface.ModelProvider] | 将一个自定义提供商用于单次运行 | 按运行 |
| [`Agent.model`][agents.agent.Agent.model] | 不同智能体需要使用不同的提供商或具体模型对象 | 按智能体 |
| 第三方适配器 | 内置方式无法满足提供商覆盖范围或路由需求，需要通过适配器实现 | 参阅[第三方适配器](#third-party-adapters) |

可以通过以下内置方式集成其他 LLM 提供商：

1. 当需要在全局使用 `AsyncOpenAI` 的实例作为 LLM 客户端时，可以使用 [`set_default_openai_client`][agents.set_default_openai_client]。这适用于 LLM 提供商具有 OpenAI 兼容 API 端点的情况，此时可以设置 `base_url` 和 `api_key`。有关可配置的代码示例，请参阅 [examples/model_providers/custom_example_global.py](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/custom_example_global.py)。
2. [`ModelProvider`][agents.models.interface.ModelProvider] 在 `Runner.run` 层级生效，可为本次运行中的所有智能体使用同一个自定义模型提供商。有关可配置的代码示例，请参阅 [examples/model_providers/custom_example_provider.py](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/custom_example_provider.py)。
3. [`Agent.model`][agents.agent.Agent.model] 可在特定的 Agent 实例上指定模型，以便为不同智能体搭配不同的提供商。有关可配置的代码示例，请参阅 [examples/model_providers/custom_example_agent.py](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/custom_example_agent.py)。

如果没有来自 `platform.openai.com` 的 API 密钥，建议通过 `set_tracing_disabled()` 禁用追踪，或配置[其他追踪处理器](../tracing.md)。

``` python
from agents import Agent, AsyncOpenAI, OpenAIChatCompletionsModel, set_tracing_disabled

set_tracing_disabled(disabled=True)

client = AsyncOpenAI(api_key="Api_Key", base_url="Base URL of Provider")
model = OpenAIChatCompletionsModel(model="Model_Name", openai_client=client)

agent = Agent(name="Helping Agent", instructions="You are a Helping Agent", model=model)
```

!!! note

    这些代码示例使用 Chat Completions API 和模型，因为许多 LLM 提供商仍不支持 Responses API。如果你的 LLM 提供商支持 Responses，则建议使用 Responses。

## 同一工作流中的模型混用 {#mixing-models-in-one-workflow}

在同一个工作流中，可能需要为各个智能体使用不同的模型。例如，可以使用更小、更快的模型进行初步分流，并使用能力更强的大模型处理复杂任务。配置 [`Agent`][agents.Agent] 时，可以通过以下任一方式选择特定模型：

1. 传入模型名称。
2. 传入任意模型名称，以及能够将该名称映射到 Model 实例的 [`ModelProvider`][agents.models.interface.ModelProvider]。
3. 直接提供 [`Model`][agents.models.interface.Model] 的实现。

!!! note

    SDK 同时支持 [`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] 和 [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel] 两种模型形态，但由于二者支持的功能和工具不同，建议每个工作流只使用一种模型形态。如果工作流必须混用两种形态，请确保两者均支持所用的全部功能。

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

1. 直接设置 OpenAI 模型的名称。
2. 提供 [`Model`][agents.models.interface.Model] 的实现。

如需进一步配置智能体使用的模型，可以传入 [`ModelSettings`][agents.model_settings.ModelSettings]，以设置 temperature 等可选模型参数。

使用 `gpt-6-luna` 时，请将推理强度设为 `"none"`，以便使用自定义的 temperature。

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

## OpenAI Responses 高级设置 {#advanced-openai-responses-settings}

如果在 OpenAI Responses 路径上需要更细粒度的控制，请从 `ModelSettings` 入手。

### 常用的高级 `ModelSettings` 选项 {#common-advanced-modelsettings-options}

使用 OpenAI Responses API 时，多个请求字段已在 `ModelSettings` 中提供对应的直接字段，因此无需为它们使用 `extra_args`。

- `parallel_tool_calls`：允许或禁止在同一轮中进行多次工具调用。
- `truncation`：设为 `"auto"`，可让 Responses API 在上下文即将超出限制时丢弃最早的对话项，而不是报错。
- `store`：控制是否在服务端存储生成的响应，以供后续检索。这会影响依赖响应 ID 的后续工作流，以及在 `store=False` 时可能需要回退到本地输入的会话压缩流程。
- `context_management`：配置服务端上下文处理方式，例如使用 `compact_threshold` 的 Responses 压缩。
- `prompt_cache_retention`：为较早的模型系列配置延长的保留期限，例如
  使用 `"24h"`。
- `prompt_cache_options`：选择隐式或显式提示词缓存。在 GPT-5.6 及后续支持显式缓存的模型中，可以将缓存的生存时间（TTL）设为 `"30m"`。
- `response_include`：请求包含更多数据的响应载荷，例如 `web_search_call.action.sources`、`file_search_call.results` 或 `reasoning.encrypted_content`。
- `top_logprobs`：如需获取概率最高的词元的对数概率，请选择支持关闭推理的模型，并设置 `reasoning={"effort": "none"}`。SDK 还会自动添加 `message.output_text.logprobs`。
- `retry`：选择启用由 Runner 管理的模型调用重试设置。请参阅[由 Runner 管理的重试](#runner-managed-retries)。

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

使用显式提示词缓存时，请在可复用前缀的最后一个内容部分添加断点。Responses 和 Chat Completions 请求都会透传同一个 `ModelSettings.prompt_cache_options` 字段，且 Chat Completions 转换器会保留文本、图像、音频和文件内容部分中的断点。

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

对于使用旧版保留控制的早期模型系列，仍可使用 `prompt_cache_retention`。
不要在 `ModelSettings` 中直接设置某个字段，同时又在 `extra_args` 中提供同名键。

设置 `store=False` 后，Responses API 不会保留该响应供后续在服务端检索。这适用于无状态或类似零数据保留的流程，但原本会复用响应 ID 的功能必须改用本地管理的状态。例如，如果上一个响应未被存储，[`OpenAIResponsesCompactionSession`][agents.memory.openai_responses_compaction_session.OpenAIResponsesCompactionSession] 会将其默认的 `"auto"` 压缩路径切换为基于输入的压缩。请参阅[会话指南](../sessions/index.md#openai-responses-compaction-sessions)。

服务端压缩不同于 [`OpenAIResponsesCompactionSession`][agents.memory.openai_responses_compaction_session.OpenAIResponsesCompactionSession]。每个 Responses API 请求都会发送 `context_management=[{"type": "compaction", "compact_threshold": ...}]`，当实际构建的上下文超过阈值时，API 可以在响应中返回压缩项。`OpenAIResponsesCompactionSession` 则在轮次之间调用独立的 `responses.compact` 端点，并重写本地会话历史记录。

### `extra_args` 的传入方式 {#passing-extra_args}

如果需要使用提供商专有或较新的请求字段，而 SDK 尚未在顶层直接提供这些字段，请使用 `extra_args`。

使用 OpenAI 模型时，`extra_args` 可以向 Responses API 和 Chat Completions API 传递可选参数（例如 `user` 和 `service_tier`）。对于支持的模型，可设置 `extra_args={"service_tier": "fast"}` 以使用[快速模式](https://developers.openai.com/api/docs/guides/fast-mode)；`"priority"` 仍然具有相同效果。请勿再通过 `ModelSettings` 的直接字段设置同一个请求字段。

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

如需使用[后台模式](https://developers.openai.com/api/docs/guides/background)，请直接调用 Responses API。`OpenAIResponsesModel` 会转发 `extra_args={"background": True}`，但 `Runner.run()` 不会轮询请求是否完成。如果 API 返回 `queued` 或 `in_progress`，运行可能在请求仍在处理时返回空的 `final_output`。

如果已启动后台响应，且运行返回了 [`result.last_response_id`][agents.result.RunResultBase.last_response_id]，请在提交新请求前检查响应状态。使用同一个 `AsyncOpenAI` 客户端调用 `await client.responses.retrieve(result.last_response_id)`。检索响应不会恢复智能体运行。

## 模型调用超时 {#model-call-timeouts}

将 [`ModelSettings.timeout`][agents.model_settings.ModelSettings.timeout] 设为正数（单位为秒），可限制每次模型调用尝试的时长。该超时适用于流式和非流式调用，并覆盖整个尝试过程，包括传输等待时间。它不限制整个智能体运行、函数工具执行或重试退避的时长。

```python
from agents import Agent, ModelSettings

agent = Agent(
    name="Assistant",
    model_settings=ModelSettings(timeout=30.0),
)
```

如果某次尝试超时，SDK 会取消该尝试，等待清理完毕后再抛出 [`ModelTimeoutError`][agents.exceptions.ModelTimeoutError]。启用由 Runner 管理的重试时，SDK 会将超时失败传给重试策略，并将 `context.normalized.is_timeout` 设为 `True`；例如，`retry_policies.network_error()` 能匹配这类失败。每次获准重试时，都会重新计算该次尝试的超时时限。SDK 在重试前仍会应用常规的[安全重放规则](#safety-boundaries)。

## 由 Runner 管理的重试 {#runner-managed-retries}

若要让 Runner 重试失败的模型调用，请在 `ModelSettings(retry=...)` 中设置策略。该策略仅在运行时生效。在[可以安全重试](#safety-boundaries)的情况下，Runner 可以重复该调用，而不必重新执行前几轮的工具。

[OpenAI Python 客户端](https://github.com/openai/openai-python#retries)默认也会重试某些 HTTP 请求，包括因速率限制而失败的请求（429）。首次尝试无状态模型调用时，客户端可能在 Runner 收到错误之前就进行重试。这些请求不计入 `ModelRetrySettings.max_retries`。

若要让 Runner 独自管理这些错误的重试，请在传给模型的 `AsyncOpenAI` 或 `AsyncAzureOpenAI` 客户端上设置 `max_retries=0`。下面的代码示例使用 `retry_policies.retry_after()` 遵循服务端要求的等待时间；对于未指定等待时间的响应，则采用退避策略。

在 Responses WebSocket 传输中，`retry_policies.provider_suggested()` 会把响应前收到的过载帧和不带错误码的 `server_error` 帧识别为重试建议。这本身不会启用重试：仍需设置 `ModelRetrySettings`，并且仍须通过常规的重放安全检查。如果已经收到任何响应事件，SDK 不会重放请求。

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
| `backoff` | `ModelRetryBackoffSettings | dict | None` | 当策略允许重试但未返回明确的等待时间时，使用的默认延迟策略。`backoff.max_delay` 只限制计算得出的退避时间，不限制策略明确返回的等待时间或 retry-after 提示所指定的时间。 |
| `policy` | `RetryPolicy | None` | 决定是否重试的回调。此字段仅在运行时使用，不会被序列化。 |

</div>

重试策略会收到一个 [`RetryPolicyContext`][agents.retry.RetryPolicyContext]，其中包含：

- `attempt` 和 `max_retries`，便于根据尝试情况作出决定。
- `stream`，便于对流式和非流式调用采用不同的处理方式。
- `error`，便于检查原始信息。
- `normalized` 下的事实信息，例如 `status_code`、`retry_after`、`error_code`、`is_network_error`、`is_timeout` 和 `is_abort`。
- `provider_advice`，在底层模型适配器能提供重试建议时可用。
- `response_started`、`replay_safety` 和 `stateful_request`，它们是在策略运行前获取的、不会变化的重放安全信息。`replay_safety` 的值为 `"safe"`、`"unsafe"` 或 `"unknown"`；当请求使用 `previous_response_id` 或 `conversation_id` 时，`stateful_request` 为真。

策略可以返回以下任一种结果：

- `True` / `False`，用于简单决定是否重试。
- [`RetryDecision`][agents.retry.RetryDecision]，用于覆盖等待时间、附加诊断原因，或显式批准范围严格限定的不安全重放。

SDK 在 `retry_policies` 上提供以下现成的辅助函数：

| 辅助函数 | 行为 |
| --- | --- |
| `retry_policies.never()` | 始终不重试。 |
| `retry_policies.provider_suggested()` | 在有提供商重试建议时遵循该建议。 |
| `retry_policies.network_error()` | 匹配暂时性的传输失败和超时失败。 |
| `retry_policies.http_status([...])` | 匹配指定的 HTTP 状态码。 |
| `retry_policies.retry_after()` | 仅在有 retry-after 提示时重试，并按提示等待。此辅助函数将 retry-after 值视为策略明确指定的等待时间，因此 `backoff.max_delay` 不会限制该值。 |
| `retry_policies.any(...)` | 只要有任一嵌套策略同意，就进行重试。 |
| `retry_policies.all(...)` | 只有所有嵌套策略都同意时才重试。 |

组合策略时，`provider_suggested()` 是最安全的首选组件，因为当提供商能区分应禁止重放和可安全重放的情况时，它会保留提供商作出的否决或批准决定。

##### 安全边界 {#safety-boundaries}

以下某些失败绝不会触发重试：

- 中止错误。
- 流式运行已经开始输出，且重放会带来风险。
- 受单独的本地副作用重放否决规则约束的请求，包括程序化工具调用请求，除非提供商已独立确认可安全重放。

如果提供商将失败标记为不安全，默认也不会重试。对于没有受到单独的本地副作用否决规则约束的非流式请求，应用可以返回 `RetryDecision(retry=True, approve_unsafe_replay=True)`，以接受提供商端的重放风险。作出此批准前，请检查 `context.response_started`、`context.replay_safety` 和 `context.stateful_request`，并且仅在可以接受提供商重复执行相关工作时才批准。普通的 `RetryDecision(retry=True)` 无法绕过重放保护，`approve_unsafe_replay=True` 也不能批准流式重试或批准重放会产生本地副作用的请求。

使用 `previous_response_id` 或 `conversation_id` 的有状态后续请求，在无法判定重放是否安全时默认拒绝重试。对于此类请求，仅使用 `network_error()` 或 `http_status([500])` 等非提供商判定条件并不足够。请纳入提供商关于可安全重放的明确批准（通常通过 `retry_policies.provider_suggested()`），或者按照上文所述，对提供商标记为不安全的非流式失败作出明确批准。

##### Runner 与智能体的合并行为 {#runner-and-agent-merge-behavior}

`retry` 会在 Runner 级和智能体级的 `ModelSettings` 之间进行深度合并：

- 智能体可以只覆盖 `retry.max_retries`，并继续继承 Runner 的 `policy`。
- 智能体可以只覆盖 `retry.backoff` 的部分字段，同时保留 Runner 中同级的其他退避字段。
- `policy` 仅在运行时使用，因此序列化后的 `ModelSettings` 会保留 `max_retries` 和 `backoff`，但会省略回调本身。

如需更完整的代码示例，请参阅 [`examples/basic/retry.py`](https://github.com/openai/openai-agents-python/tree/main/examples/basic/retry.py) 和[使用适配器的重试示例](https://github.com/openai/openai-agents-python/tree/main/examples/basic/retry_litellm.py)。

## 非 OpenAI 提供商的故障排查 {#troubleshooting-non-openai-providers}

### 追踪客户端 401 错误 {#tracing-client-error-401}

如果遇到与追踪有关的错误，原因是追踪记录会上传到 OpenAI 服务器，而你没有 OpenAI API 密钥。可以通过以下三种方式解决：

1. 完全禁用追踪：[`set_tracing_disabled(True)`][agents.set_tracing_disabled]。
2. 为追踪设置 OpenAI 密钥：[`set_tracing_export_api_key(...)`][agents.set_tracing_export_api_key]。此 API 密钥仅用于上传追踪记录，且必须来自 [platform.openai.com](https://platform.openai.com/)。
3. 使用非 OpenAI 的追踪处理器。请参阅[追踪文档](../tracing.md#custom-tracing-processors)。

### Responses API 支持 {#responses-api-support}

SDK 默认使用 Responses API，但许多其他 LLM 提供商仍不支持该 API，因此可能遇到 404 或类似错误。可以通过以下两种方式解决：

1. 调用 [`set_default_openai_api("chat_completions")`][agents.set_default_openai_api]。如果通过环境变量设置 `OPENAI_API_KEY` 和 `OPENAI_BASE_URL`，则可以采用此方式。
2. 使用 [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel]。请参阅[此处的代码示例](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/)。

### Chat Completions 兼容性选项 {#chat-completions-compatibility-options}

启动 Chat Completions 运行时，请省略 `conversation_id` 和 `previous_response_id`，并保留 `auto_previous_response_id=False`。否则，Runner 可能会发送不带对应调用的工具结果。恢复运行时，这些默认值不会更改保存在 `RunState` 中的设置。

要[跨运行保留历史记录](../running_agents.md#choose-a-memory-strategy)，请使用会话，或随下一条用户消息传入 `result.to_input_list()`。如果在 `call_model_input_filter` 中对数据做了脱敏，请在 Runner 每次纳入先前的条目时检查这些条目。

当 OpenAI Chat Completions 适配器忽略显式指定的对话 ID、响应 ID 或旧版 `prompt` 配置时，会发出警告。替换不含文本的工具结果时，它也会发出警告。设置 `strict_feature_validation=True` 可以在这些情况下抛出错误。如果只设置 `auto_previous_response_id=True`，新启动的运行中没有可供验证的响应 ID。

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

OpenAI Chat Completions API 可以返回音频输出，但 [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel] 目前不会将音频输出转换为 Agents SDK 的运行项。如果非流式消息或流式增量中包含音频输出，适配器会抛出 `AgentsException("Audio is not currently supported")`，而不是返回部分结果或空结果。对于由 SDK 管理的音频工作流，请使用[实时智能体](../realtime/guide.md)或[语音智能体](../voice/quickstart.md)。

如果流式或非流式 Chat Completions 响应在生成助手文本、工具调用或拒答之前就以 `finish_reason="length"` 结束，适配器会抛出 [`ModelBehaviorError`][agents.exceptions.ModelBehaviorError]。SDK 会将此类空结果视为 token 预算或推理预算耗尽，而不是因内容政策而拒答，因此不会执行模型拒答处理程序。

某些提供商会返回 `finish_reason="content_filter:<reason>"`，但不包含文本、拒绝或工具调用。若要将这些响应识别为拒绝，请在 `OpenAIChatCompletionsModel` 上设置 `recognize_extended_content_filter=True`。这也会处理缺少消息的裸 `content_filter`，并适用于流式传输，包括缓冲流。默认情况下，适配器仅针对消息为空或流为空的裸 `content_filter` 合成拒绝。

若要让 SDK 等到参数完整后再发出函数调用，请设置 `buffer_streamed_tool_calls=True`。这样，SDK 会在 Chat Completions 流结束时发出这些调用。

```python
from agents import OpenAIProvider

provider = OpenAIProvider(
    use_responses=False,
    buffer_streamed_tool_calls=True,
)
```

对于 [`MultiProvider`][agents.MultiProvider]，请使用 `openai_buffer_streamed_tool_calls=True`。

SDK 根据每个工具调用的 `index`，将参数片段与对应的调用匹配。如果提供商省略索引，SDK 可能会将不同调用的参数拼接在一起。启用缓冲后，SDK 可以改为拒绝此响应。如果提供商能以非流式方式返回完整的调用，请对同一模型使用 `await Runner.run(agent, prompt)`。

### 后续轮次中的工具结果缺失 {#missing-tool-results-on-later-turns}

如果 Chat Completions 请求遗漏了已保存的工具结果，请使用 `await session.get_items()` 对比 `function_call` 项上的 `call_id` 值。当不同轮次中的不同调用共用一个 ID 时，Runner 可能会遗漏早先的结果，并将最新的调用放在错误的用户消息下发送。

提供商或网关应为对话中的每个新调用分配唯一 ID，并在重放同一调用时保留原有 ID。更新提供商或网关不会更改现有会话历史记录。

### structured outputs 支持 {#structured-outputs-support}

某些模型提供商不支持 [structured outputs](https://platform.openai.com/docs/guides/structured-outputs)。这有时会导致如下错误：

```

BadRequestError: Error code: 400 - {'error': {'message': "'response_format.type' : value is not one of the allowed values ['text','json_object']", 'type': 'invalid_request_error'}}

```

这是部分模型提供商的限制：它们支持 JSON 输出，但不允许通过 `json_schema` 指定输出格式。我们正在着手解决这个问题，但建议选用支持 JSON Schema 输出的提供商，否则应用可能会因 JSON 格式错误而频繁出错。

## 跨提供商的模型混用 {#mixing-models-across-providers}

请留意模型提供商之间的功能差异，否则可能会遇到错误。例如，OpenAI 支持 structured outputs、多模态输入，以及托管的文件检索和网络检索，但许多其他提供商并不支持这些功能。请注意以下限制：

- 不要向无法识别 `tools` 的提供商发送此类不受支持的内容
- 在调用仅支持文本的模型之前，滤除多模态输入
- 部分不支持结构化 JSON 输出的提供商偶尔会返回无效的 JSON

## 第三方适配器 {#third-party-adapters}

只有在 SDK 内置的提供商集成接口无法满足需求时，才需要使用第三方适配器。如果仅在此 SDK 中使用 OpenAI 模型，建议采用内置的 [`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] 路径，而不是 Any-LLM 或 LiteLLM。第三方适配器适用于需要混用 OpenAI 模型和非 OpenAI 模型，或者需要适配器独有的提供商覆盖范围或路由能力的情况。适配器在 SDK 与上游模型提供商之间增加了一层兼容层，因此支持的功能和请求语义可能因提供商而异。SDK 目前提供 Any-LLM 和 LiteLLM 的 Beta 版适配器集成，按尽力而为的原则提供支持。

### Any-LLM {#any-llm}

在需要由 Any-LLM 提供的模型提供商覆盖范围或路由能力时，可以使用此 Beta 版集成，支持按尽力而为的原则提供。

具体取决于上游提供商的接入方式，Any-LLM 可能使用 Responses API、与 Chat Completions 兼容的 API，或提供商专用的兼容层。

如果需要 Any-LLM，请安装 `openai-agents[any-llm]`，然后参考 [`examples/model_providers/any_llm_auto.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/any_llm_auto.py) 或 [`examples/model_providers/any_llm_provider.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/any_llm_provider.py)。可以在 [`MultiProvider`][agents.MultiProvider] 中使用 `any-llm/...` 形式的模型名称，也可以直接实例化 `AnyLLMModel`，或在单次运行的作用范围内使用 `AnyLLMProvider`。如需明确指定模型使用的 API 接口，请在构造 `AnyLLMModel` 时传入 `api="responses"` 或 `api="chat_completions"`。

在 Any-LLM 的 Chat Completions 路径上，[`ModelSettings.extra_body`][agents.model_settings.ModelSettings.extra_body] 仍以嵌套的 `extra_body` 参数传递。Agents SDK 不会将此映射合并到 Any-LLM 的顶层调用参数中，因此请将提供商专用的请求正文​​字段保留在 `extra_body` 映射内。

Any-LLM 仍是第三方适配层，因此提供商依赖项和功能限制由上游决定，而不是由 SDK 决定。上游提供商返回用量指标时，这些指标会自动传递，但使用流式传输的 Chat Completions 后端可能需要设置 `ModelSettings(include_usage=True)` 才会发出包含用量数据的分块。如果依赖 structured outputs、工具调用、用量报告或 Responses 专属行为，请验证计划部署时所用的具体提供商后端。

### LiteLLM {#litellm}

在需要 LiteLLM 特有的提供商覆盖范围或路由能力时，可以使用此 Beta 版集成，支持按尽力而为的原则提供。

如果需要 LiteLLM，请安装 `openai-agents[litellm]`，然后参考 [`examples/model_providers/litellm_auto.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/litellm_auto.py) 或 [`examples/model_providers/litellm_provider.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/litellm_provider.py)。可以使用 `litellm/...` 形式的模型名称，或直接实例化 [`LitellmModel`][agents.extensions.models.litellm_model.LitellmModel]。

通过 LiteLLM 适配器访问时，部分提供商默认不会填充 SDK 的用量指标。如果需要用量报告，请传入 `ModelSettings(include_usage=True)`；如果依赖 structured outputs、工具调用、用量报告或适配器特有的路由行为，请验证计划部署时所用的具体提供商后端。

如果 LiteLLM 针对响应对象发出 Pydantic 序列化器警告，可以在导入 LiteLLM 适配器前选择启用 SDK 的兼容性补丁：

```bash
export OPENAI_AGENTS_ENABLE_LITELLM_SERIALIZER_PATCH=true
```

该补丁默认禁用，仅当值为 `1` 或 `true` 时才会启用。它通过包装 LiteLLM 的一个私有日志辅助函数来抑制一类特定的响应序列化警告，因此应将其视为针对特定问题的临时解决方案，而不是通用的序列化设置。由于该补丁依赖 LiteLLM 的私有 API，升级 LiteLLM 时请重新验证；当上游不再发出该警告时，请移除相应的环境变量。