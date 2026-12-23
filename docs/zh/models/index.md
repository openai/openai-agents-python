---
search:
  exclude: true
---
# 模型

Agents SDK 开箱即用地支持两种 OpenAI 模型适配器：

- **推荐**：[`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel]，通过新的 [Responses API](https://platform.openai.com/docs/api-reference/responses) 调用 OpenAI API。
- [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel]，通过 [Chat Completions API](https://platform.openai.com/docs/api-reference/chat) 调用 OpenAI API。

## Decisions API {#decisions-api}

使用 [OpenAI Decisions API](https://developers.openai.com/api/docs/guides/decisions) 为智能体运行提供分类。直接调用 `AsyncOpenAI.decisions.create()`，再将答案用于现有的 Agents SDK 安全防护措施、审批回调或模型选择步骤。Decisions 不实现 Agents SDK 的 `Model` 接口。

安装 `openai>=3.26.0,<4` 以使用原生 Decisions 客户端。仅满足 Agents SDK 的最低依赖版本要求，并不能保证 Decisions 资源可用。请显式配置原生客户端，包括任何自定义凭据或基础 URL；`set_default_openai_client()` 等 Agents SDK 默认设置不会配置单独构造的 `AsyncOpenAI` 实例。

[可运行的 Decisions 代码示例](https://github.com/openai/openai-agents-python/tree/main/examples/decisions)演示了三种工作流程：

| 工作流程 | 现有 SDK API | 应用负责的事项 |
| --- | --- | --- |
| 检查初始请求 | `@input_guardrail(run_in_parallel=False)` | 选择谓词和阈值，并在智能体启动前处理拒绝。 |
| 审核函数工具的内容 | `@tool_input_guardrail` 或可调用的 `needs_approval` | 定义内容政策，并决定是拒绝调用还是请求人工审批。 |
| 在运行前选择模型 | `agent.clone(model=...)` | 将选项型答案映射到允许使用的模型，并选择遇到拒绝时的回退方案。 |

### 按名称读取答案 {#read-answers-by-name}

一个 Decisions 请求可以包含谓词型、选项型和评分型问题。原生响应包含一个 `answers` 列表。按问题名称为答案建立索引，然后先检查每个答案的 `type`，再读取对应类型的字段：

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

上述阈值仅供示例。请使用应用中的已标注样本来选择阈值。拒绝只针对单个问题；同一响应中的其他问题仍可返回答案。请分别确定每个工作流程如何处理拒绝、答案缺失或 API 错误。代码示例会向上传播 API 错误，不会在分类器不可用时将其视为肯定答案。

### 定义集成边界 {#define-the-integration-boundary}

输入安全防护措施的代码示例接收单条文本请求，并阻止智能体执行，直到检查完成。工具示例评估公告发布的参数，且只模拟发布操作。其分类器执行的是编辑审核政策，不判断用户是否有权限。请在可信的应用代码中单独实施权限检查。

使用可调用的 `needs_approval` 时，如果参数验证需要类型转换、默认值或应用自定义的验证，使用装饰器定义的函数工具就需要人工审批。在这些情况下，SDK 不会调用条件审批回调。获得明确批准后，SDK 会恢复调用，不再重新执行该回调。工具输入安全防护措施是独立的检查，可以在实际调用工具前再次运行。参见[人工介入](../human_in_the_loop.md)和[工具安全防护措施](../guardrails.md#tool-guardrails)。

运行前路由只选择起始智能体的模型，不会自动为任务转移选择模型，也不会在恢复运行时重新路由。请自行提供用于分类的材料；这些纯文本示例不会检索服务器保存的历史记录，也不会将任意对话条目和附件转换为 Decisions 输入。

直接调用 Decisions 不经过 Runner 的模型适配器。用量数据可从原生响应中获取，不会自动计入 `RunResult.context_wrapper.usage` 或 Agents SDK 的生成 span。请像代码示例一样，使用 `async with AsyncOpenAI() as client` 管理原生客户端的生命周期。

## 模型配置选择 {#choosing-a-model-setup}

请从满足需求的最简单方案开始：

| 如果你想…… | 推荐方案 | 了解更多 |
| --- | --- | --- |
| 仅使用 OpenAI 模型 | 使用默认的 OpenAI 提供方，并采用 Responses 模型路径 | [OpenAI 模型](#openai-models) |
| 通过 WebSocket 传输使用 OpenAI Responses API | 保留 Responses 模型路径，并启用 WebSocket 传输 | [Responses WebSocket 传输](#responses-websocket-transport) |
| 使用 OpenAI 托管的子智能体 | 使用实验性的托管多智能体模型 | [托管多智能体（实验性）](#hosted-multi-agent-experimental) |
| 使用单个非 OpenAI 提供方 | 从内置的提供方集成方式入手 | [非 OpenAI 模型](#non-openai-models) |
| 在不同智能体中混用模型或提供方 | 按运行或智能体选择提供方，并查看功能差异 | [在同一工作流程中混用模型](#mixing-models-in-one-workflow)和[跨提供方混用模型](#mixing-models-across-providers) |
| 调整 OpenAI Responses 的高级请求设置 | 在 OpenAI Responses 路径中使用 `ModelSettings` | [OpenAI Responses 高级设置](#advanced-openai-responses-settings) |
| 使用第三方适配器实现非 OpenAI 或混合提供方路由 | 比较受支持的 Beta 适配器，并验证计划部署的提供方路径 | [第三方适配器](#third-party-adapters) |

## OpenAI 模型 {#openai-models}

对于大多数仅使用 OpenAI 的应用，建议使用字符串形式的模型名称和默认的 OpenAI 提供方，并沿用 Responses 模型路径。

如果 [`Agent`][agents.agent.Agent] 未指定模型，Agents SDK 默认使用 [`gpt-5.6-luna`](https://developers.openai.com/api/docs/models/gpt-5.6-luna)，并采用 `reasoning.effort="none"` 和 `verbosity="low"`，以满足成本敏感、高吞吐量的智能体工作流程。需要前沿模型能力的应用可以显式设置 `model="gpt-6.2-sol"`，并选择适合工作负载的 `model_settings`。

如果之前使用已保存的 OpenAI 提示词来选择模型或配置模型设置，请显式设置 `Agent.model` 和 `Agent.model_settings`。在应用代码中构建 instructions 和运行输入。参见[从已保存的提示词迁移](../agents.md#prompt-templates)。

如果要切换到 `gpt-6.2-sol` 等其他模型，可以通过以下两种方式配置智能体。

### 默认模型 {#default-model}

第一种方式：如果希望所有未自定义模型的智能体始终使用同一个模型，请在运行智能体前设置环境变量 `OPENAI_DEFAULT_MODEL`。

```bash
export OPENAI_DEFAULT_MODEL=gpt-6.2-sol
python3 my_awesome_agent.py
```

第二种方式：通过 `RunConfig` 为单次运行设置默认模型。如果没有为某个智能体设置模型，该智能体就会使用本次运行的默认模型。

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

以这种方式使用 `gpt-5.6-sol` 等任意 GPT-5 模型时，SDK 会应用默认的 `ModelSettings`。这些设置适用于大多数使用场景。要调整默认模型的推理强度，请传入自定义的 `ModelSettings`：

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

为降低延迟，建议在 GPT-5 模型中使用 `reasoning.effort="none"`。

GPT-5.6 还支持通过现有的 `reasoning` 设置指定推理模式、跨对话轮次保留推理上下文，以及使用 `"max"` 推理强度级别。这些控制项可在 Responses API 路径中使用：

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

`reasoning.mode` 和 `reasoning.context` 是 Responses 专用设置。Chat Completions 仅使用 `reasoning.effort`，且支持的推理强度级别取决于模型和 API 接口。要使用 GPT-5.6 的 `"max"` 推理强度，请使用 Responses API。Chat Completions 适配器会忽略模式和上下文并发出警告；在 OpenAI 提供方上设置 `strict_feature_validation=True`，可将该警告转换为错误。

使用 `context="all_turns"` 时，请通过 `previous_response_id`、Responses API 的服务器端对话，或在下一个请求中附上先前的推理条目来保留对话。对于无状态的 `store=False` 调用，请求在响应中包含 `reasoning.encrypted_content`，然后将这些推理条目作为下一个请求的输入。

#### ComputerTool 模型选择 {#computertool-model-selection}

如果智能体包含 [`ComputerTool`][agents.tool.ComputerTool]，SDK 会根据实际 Responses 请求所用的模型决定发送哪种计算机工具负载。当智能体未设置 `model` 时，适用 SDK 通常的模型选择优先级。SDK 当前的内置默认模型 [`gpt-5.6-luna`](https://developers.openai.com/api/docs/models/gpt-5.6-luna) 支持已正式发布的内置 `computer` 工具。如果 `OPENAI_DEFAULT_MODEL` 或 `RunConfig.model` 覆盖了该默认值，请选择支持计算机操作的模型。若要为计算机操作工作负载选择具有不同能力和成本的模型，请在智能体上设置 `model`；例如，`model="gpt-6.2-sol"` 会选择 GPT-6.2 Sol。显式指定 `computer-use-preview` 的请求仍使用旧版 `computer_use_preview` 负载。

注册 [`ComputerTool`][agents.tool.ComputerTool] 后，`tool_choice="computer"`、`"computer_use"` 和 `"computer_use_preview"` 会统一转换为与请求所用模型匹配的内置选择器。如果未注册 `ComputerTool`，这些字符串仍按普通函数名称处理。

有关计算机工具负载和提供方工厂的详细信息，请参见[工具](../tools.md#computertool-and-the-responses-computer-tool)。

#### 非 GPT-5 模型 {#non-gpt-5-models}

对于 GPT-6.2 Sol，SDK 默认使用较低的文本详细程度，由 API 选择推理强度。传入 `ModelSettings(reasoning=Reasoning(effort="low"))` 可显式设置推理强度。对于不属于 GPT-5 及更新推理模型系列的模型，SDK 使用通用的 `ModelSettings`。

### Responses 专用工具功能 {#responses-only-tool-features}

以下工具功能仅受 OpenAI Responses 模型支持：

- [`ToolSearchTool`][agents.tool.ToolSearchTool]
- [`tool_namespace()`][agents.tool.tool_namespace]
- `@function_tool(defer_loading=True)` 和其他支持延迟加载的 Responses 工具接口
- [`ProgrammaticToolCallingTool`][agents.tool.ProgrammaticToolCallingTool]、`allowed_callers` 和 `tool_choice="programmatic_tool_calling"`

Chat Completions 模型和非 Responses 后端会拒绝这些功能。使用延迟加载的工具时，请将 `ToolSearchTool()` 添加到智能体，并让模型通过 `auto` 或 `required` 工具选择方式加载工具，而不要强制指定不带限定的命名空间名称或只能延迟加载的函数名称。有关设置详情和当前限制，请参见[托管工具搜索](../tools.md#hosted-tool-search)和[程序化工具调用](../tools.md#programmatic-tool-calling)。

### Responses WebSocket 传输 {#responses-websocket-transport}

默认情况下，OpenAI Responses API 请求使用 HTTP 传输。使用 OpenAI Responses 提供方路径时，可以选择启用 WebSocket 传输。

#### 基本配置 {#basic-setup}

```python
from agents import set_default_openai_responses_transport

set_default_openai_responses_transport("websocket")
```

这项设置适用于默认 OpenAI 提供方根据模型名称解析得到的 OpenAI Responses 模型，包括 `"gpt-6.2-sol"` 等字符串形式的模型名称。

SDK 将模型名称解析为模型实例时会确定传输方式。如果传入具体的 [`Model`][agents.models.interface.Model] 对象，其传输方式已经固定：[`OpenAIResponsesWSModel`][agents.models.openai_responses.OpenAIResponsesWSModel] 使用 WebSocket，[`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] 使用 HTTP，[`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel] 则继续使用 Chat Completions。如果传入 `RunConfig(model_provider=...)`，则由该提供方选择传输方式，而不是使用全局默认设置。

#### 提供方级或运行级配置 {#provider-or-run-level-setup}

也可以按提供方或按运行配置 WebSocket 传输：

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

通过 SDK 的 OpenAI 集成进行路由的提供方还接受可选的智能体注册配置。这是一项高级选项，适用于 OpenAI 配置需要提供方级注册元数据（例如 harness ID）的场景。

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

如果需要基于前缀的模型路由（例如在同一次运行中混用 `openai/...` 和 `any-llm/...` 模型名称），请使用 [`MultiProvider`][agents.MultiProvider] 并在其中设置 `openai_use_responses_websocket=True`。

`MultiProvider` 保留了两项原有的默认行为：

- `openai/...` 被视为 OpenAI 提供方的别名，因此 `openai/gpt-6.2-sol` 会按模型 `gpt-6.2-sol` 路由。
- 遇到未知前缀时会引发 `UserError`，而不是将名称原样传递。

如果将 OpenAI 提供方指向要求原样传入带命名空间的模型 ID 的 OpenAI 兼容端点，请显式启用透传。在启用 WebSocket 的配置中，还请在 `MultiProvider` 上保留 `openai_use_responses_websocket=True`：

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

如果后端要求原样传入字符串 `openai/...`，请使用 `openai_prefix_mode="model_id"`。如果后端要求其他带命名空间的模型 ID，例如 `openrouter/openai/gpt-6.2-sol`，请使用 `unknown_prefix_mode="model_id"`。即使不使用 WebSocket 传输，这些选项也适用于 `MultiProvider`；本示例保留 WebSocket，因为它是本节所述传输配置的一部分。[`responses_websocket_session()`][agents.responses_websocket_session] 也提供相同的选项。

如果通过 `MultiProvider` 路由时需要相同的提供方级注册元数据，请传入 `openai_agent_registration=OpenAIAgentRegistrationConfig(...)`，它会被转发给底层 OpenAI 提供方。

如果使用自定义的 OpenAI 兼容端点或代理，WebSocket 传输还要求提供兼容的 WebSocket `/responses` 端点。在这类配置中，可能需要显式设置 `websocket_base_url`。

#### 注意事项 {#notes}

- 这里介绍的是通过 WebSocket 传输的 Responses API，而不是 [Realtime API](../realtime/guide.md)。该传输不适用于 Chat Completions。对于非 OpenAI 提供方，仅在其支持 Responses WebSocket `/responses` 端点时适用。
- 如果环境中尚未安装 `websockets` 包，请安装该包。
- 启用 WebSocket 传输后，可以直接使用 [`Runner.run_streamed()`][agents.run.Runner.run_streamed]。对于需要在多个轮次及嵌套的智能体工具调用之间复用同一 WebSocket 连接的工作流程，建议使用 [`responses_websocket_session()`][agents.responses_websocket_session] 辅助函数。参见[运行智能体](../running_agents.md)指南和 [`examples/basic/stream_ws.py`](https://github.com/openai/openai-agents-python/tree/main/examples/basic/stream_ws.py)。
- 如果推理轮次耗时较长或网络延迟会突然升高，可通过 `responses_websocket_options` 自定义 WebSocket 保活行为。增大 `ping_timeout` 以容忍较晚到达的 pong 帧，或设置 `ping_timeout=None`，在保持 ping 启用的同时禁用心跳超时。如果可靠性比 WebSocket 带来的低延迟更重要，请优先使用 HTTP/SSE 传输。
- SDK 默认不限制传入消息的大小（`max_size=None`）。对于通过代理运行的长期智能体进程，或在内存受限的容器中运行的进程，请设置 `responses_websocket_options={"max_size": 8 * 1024 * 1024}`，以限制每条消息的内存用量。
- [Responses API WebSocket 服务](https://developers.openai.com/api/docs/guides/websocket-mode)在每条连接上一次只处理一个响应，每条连接最长持续 60 分钟。达到时限后请建立新连接；如需并行运行，请使用多条连接。
- 服务仅在连接本地内存中保留最近一次响应。如果某个 `4xx` 或 `5xx` 轮次失败，`previous_response_id` 引用的响应将从这块内存中移除。重新连接后，如果已存储的响应仍可用，则可以继续该响应，但 `store=False` 和 ZDR 工作流程没有持久化数据可以回退。请使用 `previous_response_id=None` 开启一条新链并发送完整的输入上下文，或从本地管理的会话状态重建上下文。

### 托管多智能体（实验性） {#hosted-multi-agent-experimental}

OpenAI Responses API 的托管多智能体 Beta 功能允许 GPT-5.6 根模型创建和协调在服务器上托管的子智能体。Agents SDK 可以继续使用常规的 `Runner`：托管编排在服务端进行，而开发者定义的函数工具在应用中执行。

此集成处于实验阶段，使用 Responses WebSocket 传输，以便通过 `response.inject` 将本地函数的输出返回给正在运行的托管智能体。它要求使用 2.45.0 或更高版本且公开 `client.beta.responses.connect` 的 `openai[realtime]` 构建版本。接口和 Beta 条目架构可能会在正式发布前发生变化。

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

构造 `OpenAIHostedMultiAgentModel` 会启用 `multi_agent.enabled` 并发送 WebSocket 标头 `OpenAI-Beta: responses_multi_agent=v1`。除非提供 `openai_client`，否则模型使用默认的 OpenAI 客户端。如果省略 `max_concurrent_subagents`，则使用服务默认值。

#### 本地函数工具 {#local-function-tools}

所有托管智能体共享为该请求配置的模型和工具。Responses API 决定由哪个托管智能体调用函数。常规的 SDK Runner 在本地执行函数，并向正在进行的 WebSocket 响应注入具有相同调用 ID 的 `function_call_output`，以便服务恢复原调用方的执行。函数执行仍经过 Runner 的常规安全防护措施、钩子和失败转换流程。此模型不支持 SDK 工具审批中断：如果某个函数工具的 `needs_approval` 设置不为 `False`，则会在发送请求前被拒绝。

当工具需要根据调用方记录日志或执行授权检查时，请使用 `get_hosted_agent_metadata()`：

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

托管智能体名称仅是用于观测的元数据，并非本地路由机制。请使用 SDK 提供的调用 ID 路由输出。对于会产生副作用的工具，请将该调用 ID 用作幂等键，并在工具执行前或执行期间于应用代码中实施所有必要的授权检查；不要将 `needs_approval` 与此模型一起使用。工具参数和输出会跨越 Responses API 边界。

#### 输出与流式传输行为 {#output-and-streaming-behavior}

只有归属于 `/root` 且阶段为 `final_answer` 的消息才会成为常规的最终消息。实验性适配器会从高层级的 `RunResult` 中筛除子智能体消息和托管编排记录；SDK 不会将这些记录作为本地函数执行。

原始流式传输仍会提供 Beta 版 Responses 事件，包括托管输出条目和 `response.inject.created` 确认消息。当某个函数调用已就绪时，适配器会将同一个正在进行的提供方响应划分为 SDK 可见的逻辑模型轮次，然后在 Runner 生成输出后恢复同一个提供方响应。对原始托管条目或 `ToolContext` 使用 `get_hosted_agent_metadata()`，可以确定该条目或工具调用归属于哪个托管智能体。

#### 与 SDK 编排的关系 {#relationship-to-sdk-orchestration}

托管多智能体与 SDK 的任务转移和 Agents-as-tools 相互独立：

- 托管多智能体在 OpenAI 服务上创建子智能体。应用不会创建或调度这些子智能体。
- SDK 任务转移会更改当前活跃的本地 SDK `Agent`。使用此实验性模型时，任务转移会被拒绝，因为每个托管智能体都会收到相同的任务转移工具，导致归属冲突。
- Agents-as-tools 仍可使用，但会形成客户端和服务端的嵌套编排。请仔细评估由此增加的延迟、成本和工具暴露范围。

#### 当前限制 {#current-limitations}

实验性模型会拒绝 `reasoning.summary`、`max_tool_calls`，以及调用方提供的 `multi_agent` 或 `betas` 覆盖设置。Beta 版不支持 Responses 的 `/compact` 端点，但可以显式使用 `context_management.compact_threshold`，因为服务会自动独立压缩每个托管智能体的上下文。

一个 `OpenAIHostedMultiAgentModel` 实例一次最多管理一个正在进行的托管响应。如果某次运行在等待本地函数输出时被放弃，请调用 `await model.close()` 释放其 WebSocket 连接。目前不支持在不同的进程或事件循环中恢复正在进行的托管响应。

有关底层 Responses API Beta 版的行为，请参见 [OpenAI 多智能体指南](https://developers.openai.com/api/docs/guides/tools-multi-agent)。有关 SDK 的非流式和流式用法，请参见 [`examples/agent_patterns/hosted_multi_agent_beta.py`](https://github.com/openai/openai-agents-python/tree/main/examples/agent_patterns/hosted_multi_agent_beta.py)。

## 非 OpenAI 模型 {#non-openai-models}

如果需要使用非 OpenAI 提供方，请先尝试 SDK 的内置提供方集成方式。在许多场景下，无需添加第三方适配器。每种方式的代码示例都位于 [examples/model_providers](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/)。

### 非 OpenAI 提供方的集成方式 {#ways-to-integrate-non-openai-providers}

| 方式 | 适用场景 | 作用范围 |
| --- | --- | --- |
| [`set_default_openai_client`][agents.set_default_openai_client] | 将一个 OpenAI 兼容端点设为大多数或所有智能体的默认端点 | 全局默认 |
| [`ModelProvider`][agents.models.interface.ModelProvider] | 为单次运行使用一个自定义提供方 | 按运行 |
| [`Agent.model`][agents.agent.Agent.model] | 不同的智能体需要不同的提供方或具体的模型对象 | 按智能体 |
| 第三方适配器 | 内置方式不支持所需的提供方或路由方式，需要借助适配器 | 参见[第三方适配器](#third-party-adapters) |

可以通过以下内置方式集成其他 LLM 提供方：

1. 当需要在全局范围内使用 `AsyncOpenAI` 实例作为 LLM 客户端时，可以使用 [`set_default_openai_client`][agents.set_default_openai_client]。这种方式适用于 LLM 提供方具有 OpenAI 兼容 API 端点的情况，此时可以设置 `base_url` 和 `api_key`。有关可配置的代码示例，请参见 [examples/model_providers/custom_example_global.py](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/custom_example_global.py)。
2. [`ModelProvider`][agents.models.interface.ModelProvider] 在 `Runner.run` 层级配置，可以为本次运行中的所有智能体指定同一个自定义模型提供方。有关可配置的代码示例，请参见 [examples/model_providers/custom_example_provider.py](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/custom_example_provider.py)。
3. [`Agent.model`][agents.agent.Agent.model] 允许为特定的 Agent 实例指定模型，从而为不同的智能体搭配不同的提供方。有关可配置的代码示例，请参见 [examples/model_providers/custom_example_agent.py](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/custom_example_agent.py)。

如果没有来自 `platform.openai.com` 的 API 密钥，建议通过 `set_tracing_disabled()` 禁用追踪，或设置[其他追踪处理器](../tracing.md)。

``` python
from agents import Agent, AsyncOpenAI, OpenAIChatCompletionsModel, set_tracing_disabled

set_tracing_disabled(disabled=True)

client = AsyncOpenAI(api_key="Api_Key", base_url="Base URL of Provider")
model = OpenAIChatCompletionsModel(model="Model_Name", openai_client=client)

agent = Agent(name="Helping Agent", instructions="You are a Helping Agent", model=model)
```

!!! note

    这些代码示例使用 Chat Completions API 和对应模型，因为许多 LLM 提供方仍不支持 Responses API。如果你的 LLM 提供方支持 Responses API，建议使用 Responses。

## 同一工作流程中的模型混用 {#mixing-models-in-one-workflow}

在同一工作流程中，可以为不同的智能体选择不同的模型。例如，可以使用规模较小、速度较快的模型进行初步分流，使用规模较大、能力较强的模型处理复杂任务。配置 [`Agent`][agents.Agent] 时，可以通过以下任一方式选择特定模型：

1. 传入模型名称。
2. 传入任意模型名称，并提供能够将该名称映射到 Model 实例的 [`ModelProvider`][agents.models.interface.ModelProvider]。
3. 直接提供 [`Model`][agents.models.interface.Model] 的实现。

!!! note

    SDK 同时支持 [`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] 和 [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel] 两种模型接口，但两者支持的功能和工具不同，因此建议每个工作流程只使用一种模型接口。如果工作流程必须混用两种接口，请确保所用的全部功能在两种接口上都可用。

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

1.  直接指定 OpenAI 模型的名称。
2.  提供 [`Model`][agents.models.interface.Model] 的实现。

若要进一步配置智能体使用的模型，可以传入 [`ModelSettings`][agents.model_settings.ModelSettings]，用于设置 temperature 等可选的模型配置参数。

使用 `gpt-6-luna` 时，请将推理强度设为 `"none"`，以便使用自定义 temperature。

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

如果使用的是 OpenAI Responses 路径且需要更细致的控制，请先使用 `ModelSettings`。

### 常用高级 `ModelSettings` 选项 {#common-advanced-modelsettings-options}

使用 OpenAI Responses API 时，多个请求字段已经有直接对应的 `ModelSettings` 字段，无需为它们使用 `extra_args`。

- `parallel_tool_calls`：允许或禁止在同一轮中发起多个工具调用。
- `truncation`：设置为 `"auto"`，使 Responses API 在上下文即将溢出时丢弃最早的对话条目，而不是报错。
- `store`：控制是否将生成的响应存储在服务器端，以供后续检索。这会影响依赖响应 ID 的后续工作流程，以及在 `store=False` 时可能需要回退到本地输入的会话压缩流程。
- `context_management`：配置服务器端的上下文处理，例如使用 `compact_threshold` 进行 Responses 压缩。
- `prompt_cache_retention`：为较早的模型系列配置延长保留时间，例如
  使用 `"24h"`。
- `prompt_cache_options`：选择隐式或显式提示词缓存。在支持显式缓存的 GPT-5.6 及更新模型上，可以将缓存 TTL 设置为 `"30m"`。
- `response_include`：请求更丰富的响应数据，例如 `web_search_call.action.sources`、`file_search_call.results` 或 `reasoning.encrypted_content`。
- `top_logprobs`：要请求概率最高的词元的对数概率，请选择支持禁用推理的模型，并设置 `reasoning={"effort": "none"}`。SDK 还会自动添加 `message.output_text.logprobs`。
- `retry`：启用由 Runner 管理的模型调用重试设置。参见 [Runner 管理的重试](#runner-managed-retries)。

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

`prompt_cache_retention` 仍可用于采用旧版保留控制的较早模型系列。
不要同时直接设置 `ModelSettings` 字段又在 `extra_args` 中设置同名键。

设置 `store=False` 后，Responses API 不会保留该响应以供以后从服务器端检索。这适用于无状态或零数据保留模式的流程，但也意味着原本会复用响应 ID 的功能必须改用本地管理的状态。例如，如果上一次响应未存储，[`OpenAIResponsesCompactionSession`][agents.memory.openai_responses_compaction_session.OpenAIResponsesCompactionSession] 会将默认的 `"auto"` 压缩方式切换为基于输入的压缩。参见[会话指南](../sessions/index.md#openai-responses-compaction-sessions)。

服务器端压缩不同于 [`OpenAIResponsesCompactionSession`][agents.memory.openai_responses_compaction_session.OpenAIResponsesCompactionSession]。`context_management=[{"type": "compaction", "compact_threshold": ...}]` 随每次 Responses API 请求发送，当构建出的上下文超过阈值时，API 可以在响应中返回压缩条目。`OpenAIResponsesCompactionSession` 则会在轮次之间调用独立的 `responses.compact` 端点，并重写本地会话历史记录。

### `extra_args` 的传递方式 {#passing-extra_args}

需要使用提供方特有的请求字段，或 SDK 尚未在顶层提供的较新请求字段时，请使用 `extra_args`。

使用 OpenAI 模型时，`extra_args` 可以向 Responses API 和 Chat Completions API 传递可选参数，例如 `user` 和 `service_tier`。对于受支持的模型，设置 `extra_args={"service_tier": "fast"}` 可启用[快速模式](https://developers.openai.com/api/docs/guides/fast-mode)；`"priority"` 仍具有相同效果。不要通过直接对应的 `ModelSettings` 字段重复设置同一请求字段。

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

如需使用[后台模式](https://developers.openai.com/api/docs/guides/background)，请直接调用 Responses API。`OpenAIResponsesModel` 会转发 `extra_args={"background": True}`，但 `Runner.run()` 不会轮询请求是否完成。如果 API 返回 `queued` 或 `in_progress`，运行可能会在请求仍在执行时返回空的 `final_output`。

如果已经启动后台响应，且运行返回了 [`result.last_response_id`][agents.result.RunResultBase.last_response_id]，请在提交另一个请求前检查响应状态。使用同一个 `AsyncOpenAI` 客户端调用 `await client.responses.retrieve(result.last_response_id)`。检索响应不会恢复智能体运行。

## 模型调用超时 {#model-call-timeouts}

将 [`ModelSettings.timeout`][agents.model_settings.ModelSettings.timeout] 设置为一个以秒为单位的正数，以限制每次模型调用尝试的时长。超时设置同时适用于流式和非流式调用，覆盖整个尝试过程，包括传输等待时间。它不限制整个智能体运行、函数工具执行或重试退避的时长。

```python
from agents import Agent, ModelSettings

agent = Agent(
    name="Assistant",
    model_settings=ModelSettings(timeout=30.0),
)
```

如果某次尝试超出时限，SDK 会取消该尝试，等待清理完成，再引发 [`ModelTimeoutError`][agents.exceptions.ModelTimeoutError]。启用由 Runner 管理的重试后，SDK 会将超时失败传递给重试策略，并将 `context.normalized.is_timeout` 设为 `True`；例如，`retry_policies.network_error()` 可匹配该分类。每次获准的重试都会重新计时。SDK 在重试前仍会应用常规的[重放安全规则](#safety-boundaries)。

## Runner 管理的重试 {#runner-managed-retries}

要让 Runner 重试失败的模型调用，请在 `ModelSettings(retry=...)` 中设置策略。该策略仅在运行时生效。在[可以安全重试](#safety-boundaries)的情况下，Runner 可以重复该次模型调用，而无需重新执行此前轮次的工具。

[OpenAI Python 客户端](https://github.com/openai/openai-python#retries)默认也会重试某些 HTTP 请求，包括遇到速率限制错误（429）的请求。首次尝试进行无状态模型调用时，客户端可能会在 Runner 收到错误前先自行重试。这些请求不计入 `ModelRetrySettings.max_retries`。

要让 Runner 单独控制此类错误的重试，请在传给模型的 `AsyncOpenAI` 或 `AsyncAzureOpenAI` 客户端上设置 `max_retries=0`。以下代码示例使用 `retry_policies.retry_after()` 遵循服务器要求的延迟，并在响应未指定延迟时使用退避策略。

在 Responses WebSocket 传输中，`retry_policies.provider_suggested()` 会将响应前的过载帧和不带代码的 `server_error` 帧识别为重试建议。这本身不会启用重试：仍需配置 `ModelRetrySettings`，并且常规的重放安全检查仍然适用。如果已经收到任何响应事件，SDK 就不会重放该请求。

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
| `backoff` | `ModelRetryBackoffSettings | dict | None` | 策略决定重试但未返回明确延迟时使用的默认延迟策略。`backoff.max_delay` 只限制计算出的退避延迟，不限制策略明确返回的延迟或 retry-after 提示指定的延迟。 |
| `policy` | `RetryPolicy | None` | 决定是否重试的回调。此字段仅在运行时使用，不会被序列化。 |

</div>

重试策略会接收 [`RetryPolicyContext`][agents.retry.RetryPolicyContext]，其中包含：

- `attempt` 和 `max_retries`，用于根据尝试次数作出决定。
- `stream`，用于区分流式和非流式行为。
- `error`，用于检查原始错误。
- `normalized` 事实信息，例如 `status_code`、`retry_after`、`error_code`、`is_network_error`、`is_timeout` 和 `is_abort`。
- `provider_advice`，在底层模型适配器能够提供重试建议时可用。
- `response_started`、`replay_safety` 和 `stateful_request`，即策略执行前记录的、保持不变的重放安全信息。`replay_safety` 的值为 `"safe"`、`"unsafe"` 或 `"unknown"`；当请求使用 `previous_response_id` 或 `conversation_id` 时，`stateful_request` 为 true。

策略可以返回以下任一形式：

- `True` / `False`，用于简单决定是否重试。
- [`RetryDecision`][agents.retry.RetryDecision]，用于覆盖延迟、附加诊断原因，或显式批准范围明确的不安全重放。

SDK 在 `retry_policies` 上导出以下现成的辅助函数：

| 辅助函数 | 行为 |
| --- | --- |
| `retry_policies.never()` | 始终不重试。 |
| `retry_policies.provider_suggested()` | 遵循提供方给出的重试建议（如有）。 |
| `retry_policies.network_error()` | 匹配暂时性传输故障和超时错误。 |
| `retry_policies.http_status([...])` | 匹配指定的 HTTP 状态码。 |
| `retry_policies.retry_after()` | 仅在存在 retry-after 提示时重试，并采用该提示指定的延迟。此辅助函数将 retry-after 值视为策略明确指定的延迟，因此 `backoff.max_delay` 不会限制该值。 |
| `retry_policies.any(...)` | 只要有任一嵌套策略允许，就进行重试。 |
| `retry_policies.all(...)` | 仅当所有嵌套策略均允许时，才进行重试。 |

组合策略时，`provider_suggested()` 是最安全的起点，因为在提供方能够区分这两种情况时，它会保留提供方对重放的否决和安全批准。

##### 安全边界 {#safety-boundaries}

以下失败情形一律不重试：

- 中止错误。
- 流式运行已开始输出，导致无法安全重放。
- 因可能产生本地副作用而另有重放否决的请求，包括程序化工具调用请求，除非提供方已独立确认重放是安全的。

提供方标为不安全的失败默认也会阻止重试。对于没有单独的本地副作用否决的非流式请求，应用可以返回 `RetryDecision(retry=True, approve_unsafe_replay=True)`，接受提供方侧的重放风险。授予批准前，请检查 `context.response_started`、`context.replay_safety` 和 `context.stateful_request`，且仅在可以接受重复执行提供方侧操作时才批准。普通的 `RetryDecision(retry=True)` 绝不会绕过重放保护，`approve_unsafe_replay=True` 也不能授权重试流式请求或重复触发本地副作用。

使用 `previous_response_id` 或 `conversation_id` 的有状态后续请求，在重放安全性未知时不会重试。对于这些请求，仅使用 `network_error()` 或 `http_status([500])` 等非提供方谓词并不足够。请加入提供方对安全重放的批准（通常通过 `retry_policies.provider_suggested()`），或者按上述方式，显式批准对提供方标记为不安全的非流式失败进行重放。

##### Runner 与智能体设置的合并行为 {#runner-and-agent-merge-behavior}

`retry` 和 `retry.backoff` 按字段合并。`RunConfig.model_settings` 中每个不为 `None` 的字段都优先于 `Agent.model_settings` 中的同名字段。未设置相应的运行级字段时，智能体的字段仍然有效。

- 要共享重试策略，同时保留每个智能体自己的重试次数上限，请在 `RunConfig.model_settings.retry` 中设置 `policy`，但不要设置其 `max_retries`。在各个智能体上设置 `max_retries`。
- 显式设置运行级 `max_retries=0` 会禁用由 Runner 管理的重试，即使智能体的重试次数上限为正数。
- 如果智能体设置了 `backoff.initial_delay=0`，而 `RunConfig` 仅设置了 `backoff.max_delay=0.2`，那么合并后的退避配置会同时使用这两个值。
- `policy` 仅在运行时使用，因此序列化后的 `ModelSettings` 会保留 `max_retries` 和 `backoff`，但不会包含回调本身。

有关更完整的代码示例，请参见 [`examples/basic/retry.py`](https://github.com/openai/openai-agents-python/tree/main/examples/basic/retry.py) 和[使用适配器的重试代码示例](https://github.com/openai/openai-agents-python/tree/main/examples/basic/retry_litellm.py)。

## 非 OpenAI 提供方的故障排查 {#troubleshooting-non-openai-providers}

### 追踪客户端 401 错误 {#tracing-client-error-401}

如果遇到与追踪相关的错误，原因是追踪记录会上传到 OpenAI 服务器，而你没有 OpenAI API 密钥。可以通过以下三种方式解决：

1. 完全禁用追踪：[`set_tracing_disabled(True)`][agents.set_tracing_disabled]。
2. 为追踪设置 OpenAI 密钥：[`set_tracing_export_api_key(...)`][agents.set_tracing_export_api_key]。此 API 密钥仅用于上传追踪记录，且必须来自 [platform.openai.com](https://platform.openai.com/)。
3. 使用非 OpenAI 的追踪处理器。参见[追踪文档](../tracing.md#custom-tracing-processors)。

### Responses API 支持 {#responses-api-support}

SDK 默认使用 Responses API，但许多其他 LLM 提供方尚不支持该 API。因此，你可能会遇到 404 等错误。可以通过以下两种方式解决：

1. 调用 [`set_default_openai_api("chat_completions")`][agents.set_default_openai_api]。如果通过环境变量设置 `OPENAI_API_KEY` 和 `OPENAI_BASE_URL`，可以使用此方法。
2. 使用 [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel]。代码示例见[此处](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/)。

### Chat Completions 兼容性选项 {#chat-completions-compatibility-options}

启动 Chat Completions 运行时，请省略 `conversation_id` 和 `previous_response_id`，并保留 `auto_previous_response_id=False`。否则，Runner 可能发送工具结果，却未发送对应的调用。恢复运行时，这些默认设置不会更改保存在 `RunState` 中的设置。

要[在多次运行之间保留历史记录](../running_agents.md#choose-a-memory-strategy)，请使用会话，或在传入下一条用户消息时一并传入 `result.to_input_list()`。如果在 `call_model_input_filter` 中对数据进行了脱敏，请在 Runner 每次纳入较早的条目时检查这些条目。

当 OpenAI Chat Completions 适配器忽略显式指定的对话 ID、响应 ID 或旧版 `prompt` 配置时，会发出警告。它在替换不含文本的工具结果时也会发出警告。设置 `strict_feature_validation=True` 可在这些情况下引发错误。如果仅设置了 `auto_previous_response_id=True`，新启动的运行没有可供验证的响应 ID。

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

OpenAI Chat Completions API 可以返回音频输出，但 [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel] 目前不会将音频输出转换为 Agents SDK 运行条目。如果非流式消息或流式增量数据中包含音频输出，适配器会引发 `AgentsException("Audio is not currently supported")`，而不是返回不完整或空的结果。对于由 SDK 管理的音频工作流程，请使用[实时智能体](../realtime/guide.md)或[语音智能体](../voice/quickstart.md)。

如果流式或非流式 Chat Completions 响应以 `finish_reason="length"` 结束，且尚未生成助手文本、工具调用或拒绝，适配器会引发 [`ModelBehaviorError`][agents.exceptions.ModelBehaviorError]。SDK 将这种空结果视为词元预算或推理预算耗尽，而不是内容政策导致的拒绝，因此不会运行模型拒绝处理程序。

有些提供方会返回 `finish_reason="content_filter:<reason>"`，但不包含文本、拒绝或工具调用。要将此类响应识别为拒绝，请在 `OpenAIChatCompletionsModel` 上设置 `recognize_extended_content_filter=True`。该设置也会处理仅返回 `content_filter` 而缺少消息的情况，并适用于流式传输，包括启用缓冲的流。默认情况下，只有在仅返回 `content_filter` 且消息为空或流为空时，适配器才会构造拒绝响应。

如果希望 SDK 在收到完整参数后才发出函数调用，请设置 `buffer_streamed_tool_calls=True`。这样，SDK 会在 Chat Completions 流结束时发出调用。

```python
from agents import OpenAIProvider

provider = OpenAIProvider(
    use_responses=False,
    buffer_streamed_tool_calls=True,
)
```

对于 [`MultiProvider`][agents.MultiProvider]，请使用 `openai_buffer_streamed_tool_calls=True`。

SDK 使用每个工具调用的 `index` 将参数片段匹配到正确的调用。如果提供方省略索引，SDK 可能会把不同调用的参数合并在一起。启用缓冲后，SDK 则可能拒绝该响应。如果提供方在非流式模式下能返回完整的调用，请对同一个模型使用 `await Runner.run(agent, prompt)`。

### 后续轮次缺少工具结果 {#missing-tool-results-on-later-turns}

如果 Chat Completions 请求遗漏了已保存的工具结果，请使用 `await session.get_items()` 比较 `function_call` 条目中的 `call_id` 值。如果不同轮次中的不同调用共用一个 ID，Runner 可能会遗漏较早的结果，并把最新的调用放在错误的用户消息下发送。

提供方或网关应为对话中的每次新调用分配唯一 ID，并在重放同一调用时保留原始 ID。更新提供方或网关不会更改现有的会话历史记录。

### structured outputs 支持 {#structured-outputs-support}

某些模型提供方不支持 [structured outputs](https://platform.openai.com/docs/guides/structured-outputs)。这有时会导致类似以下的错误：

```

BadRequestError: Error code: 400 - {'error': {'message': "'response_format.type' : value is not one of the allowed values ['text','json_object']", 'type': 'invalid_request_error'}}

```

这是部分模型提供方的局限：它们支持 JSON 输出，但不允许指定输出所用的 `json_schema`。我们正在着手修复这一问题，但建议优先选择支持 JSON Schema 输出的提供方，否则应用可能经常因 JSON 格式错误而运行失败。

## 跨提供方的模型混用 {#mixing-models-across-providers}

请留意不同模型提供方的功能差异，否则可能会遇到错误。例如，OpenAI 支持 structured outputs、多模态输入、托管文件检索和网络检索，但许多其他提供方不支持这些功能。请注意以下限制：

- 不要向无法识别 `tools` 的提供方发送该设置
- 调用仅支持文本的模型前，请过滤掉多模态输入
- 不支持结构化 JSON 输出的提供方偶尔会生成无效的 JSON。

## 第三方适配器 {#third-party-adapters}

只有在 SDK 的内置提供方集成方式无法满足需求时，才考虑使用第三方适配器。如果在此 SDK 中仅使用 OpenAI 模型，请优先使用内置的 [`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] 路径，而不是 Any-LLM 或 LiteLLM。第三方适配器适用于需要组合 OpenAI 模型与非 OpenAI 模型，或需要仅由适配器提供的提供方覆盖范围或路由能力的场景。适配器在 SDK 和上游模型提供方之间额外增加了一层兼容层，因此功能支持和请求语义可能因提供方而异。SDK 目前以尽力支持的方式提供 Any-LLM 和 LiteLLM 的 Beta 版适配器集成。

### Any-LLM {#any-llm}

Any-LLM 集成处于 Beta 阶段，以尽力支持的方式提供，适用于需要由 Any-LLM 提供模型提供方覆盖或管理路由的场景。

根据所用的上游提供方路径，Any-LLM 可能使用 Responses API、兼容 Chat Completions 的 API，或提供方特有的兼容层。

Any-LLM 适配器需要 Python 3.11 或更高版本。在 Python 3.10 上，pip 会安装基础 SDK，但会跳过 `any-llm` 这一 extra 的依赖项。

如果需要 Any-LLM，请安装 `openai-agents[any-llm]`，然后参考 [`examples/model_providers/any_llm_auto.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/any_llm_auto.py) 或 [`examples/model_providers/any_llm_provider.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/any_llm_provider.py)。可以将 `any-llm/...` 模型名称与 [`MultiProvider`][agents.MultiProvider] 一起使用，也可以直接实例化 `AnyLLMModel`，或在单次运行的作用范围内使用 `AnyLLMProvider`。如果需要显式指定模型 API 接口，请在构造 `AnyLLMModel` 时传入 `api="responses"` 或 `api="chat_completions"`。

在 Any-LLM 的 Chat Completions 路径上，[`ModelSettings.extra_body`][agents.model_settings.ModelSettings.extra_body] 仍作为嵌套的 `extra_body` 参数传递。Agents SDK 不会将该映射合并到 Any-LLM 调用的顶层参数中，因此请将提供方特有的请求正文字段保留在 `extra_body` 映射内。

Any-LLM 仍然是第三方适配层，因此提供方依赖项和功能限制由上游的 Any-LLM 决定，而不是由 SDK 决定。如果上游提供方返回用量指标，这些指标会自动传递，但支持流式传输的 Chat Completions 后端可能需要 `ModelSettings(include_usage=True)` 才会返回用量数据块。如果应用依赖 structured outputs、工具调用、用量报告或 Responses 特有的行为，请验证计划部署的具体提供方后端。

### LiteLLM {#litellm}

LiteLLM 集成处于 Beta 阶段，以尽力支持的方式提供，适用于需要 LiteLLM 特有的提供方覆盖范围或路由能力的场景。

如果需要 LiteLLM，请安装 `openai-agents[litellm]`，然后参考 [`examples/model_providers/litellm_auto.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/litellm_auto.py) 或 [`examples/model_providers/litellm_provider.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/litellm_provider.py)。可以使用 `litellm/...` 模型名称，也可以直接实例化 [`LitellmModel`][agents.extensions.models.litellm_model.LitellmModel]。

通过 LiteLLM 适配器访问的某些提供方默认不会填充 SDK 用量指标。如果需要用量报告，请传入 `ModelSettings(include_usage=True)`。如果应用依赖工具调用、用量报告或适配器特有的路由行为，请验证计划部署的具体提供方后端。

如果 LiteLLM 针对响应对象发出 Pydantic 序列化器警告，可以在导入 LiteLLM 适配器之前选择启用 SDK 的兼容性补丁：

```bash
export OPENAI_AGENTS_ENABLE_LITELLM_SERIALIZER_PATCH=true
```

该补丁默认禁用，仅当值为 `1` 或 `true` 时才会启用。它通过包装一个 LiteLLM 私有日志辅助函数来抑制特定类型的 LiteLLM 响应序列化警告，因此请将其视为针对特定问题的临时解决方案，而非通用的序列化设置。由于它依赖 LiteLLM 的私有 API，升级 LiteLLM 时请重新验证；上游不再发出该警告后，请移除相应的环境变量。