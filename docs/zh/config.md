---
search:
  exclude: true
---
# 配置

本页介绍通常在应用启动时一次性设置的 SDK 全局默认值，例如默认 OpenAI 密钥或客户端、默认 OpenAI API 形式、追踪导出默认值以及日志记录行为。

这些默认值仍适用于基于沙箱的工作流，但沙箱工作区、沙箱客户端和会话复用需要单独配置。

如果需要配置特定智能体或运行，请从以下内容开始：

-   [智能体](agents.md)：普通 `Agent` 的 instructions、tools、输出类型、任务转移和安全防护措施。
-   [运行智能体](running_agents.md)：`RunConfig`、会话和对话状态选项。
-   [沙箱智能体](sandbox/guide.md)：`SandboxRunConfig`、清单、能力以及特定于沙箱客户端的工作区设置。
-   [模型](models/index.md)：模型选择和提供商配置。
-   [追踪](tracing.md)：每次运行的追踪元数据和自定义追踪处理器。

## 配置对象与字典 {#configuration-objects-and-dictionaries}

SDK 定义的配置参数通常既接受其强类型设置对象，也接受包含相同字段的字典。这适用于智能体、运行、模型、会话、沙箱和语音配置中类型注解包含字典的边界。SDK 定义的嵌套设置类型也可以使用字典。

```python
from agents import Agent

agent = Agent(
    name="Assistant",
    model="gpt-6.2-sol",
    model_settings={
        "reasoning": {"effort": "high"},
        "verbosity": "low",
    },
)
```

SDK 会将这些字典规范化为相应的设置对象。SDK 定义的数据类配置类型中出现未知字段时，会引发 `TypeError`，这有助于尽早发现拼写错误的选项名称。请查看参数的类型注解或 API 参考，确认特定边界是否接受字典。

## API 密钥与客户端 {#api-keys-and-clients}

默认情况下，SDK 使用 `OPENAI_API_KEY` 环境变量进行 LLM 请求和追踪。密钥会在 SDK 首次创建 OpenAI 客户端时解析（延迟初始化），因此请在首次调用模型之前设置该环境变量。如果无法在应用启动前设置该环境变量，可以使用 [set_default_openai_key()][agents.set_default_openai_key] 函数设置密钥。

```python
from agents import set_default_openai_key

set_default_openai_key("sk-...")
```

或者，也可以配置要使用的 OpenAI 客户端。默认情况下，SDK 会创建一个 `AsyncOpenAI` 实例，并使用环境变量中的 API 密钥或上述默认密钥。可以使用 [set_default_openai_client()][agents.set_default_openai_client] 函数更改此行为。

```python
from openai import AsyncOpenAI
from agents import set_default_openai_client

custom_client = AsyncOpenAI(base_url="...", api_key="...")
set_default_openai_client(custom_client)
```

向 [`OpenAIProvider`][agents.models.openai_provider.OpenAIProvider] 传入显式客户端时，该客户端拥有自己的连接和账户设置。请勿同时向 `OpenAIProvider` 传入 `api_key`、`base_url`、`websocket_base_url`、`organization` 或 `project`；将 `openai_client` 与这些参数中的任何一个组合使用时，会引发 [`UserError`][agents.exceptions.UserError]，而不是静默忽略重复值。请在构造 `AsyncOpenAI` 时设置预期值。

省略 `openai_client` 时，仅当 `api_key`、`base_url`、`websocket_base_url`、`organization` 和 `project` 均为 `None` 时，`OpenAIProvider` 才会复用 SDK 全局默认客户端。传入其中任何选项（包括空字符串）都会使提供商创建自己的客户端，并使提供商选项优先于 SDK 全局默认客户端。如果提供商应继承由 `set_default_openai_client()` 设置的客户端，请将所有提供商选项保留为 `None`。

[`OpenAIVoiceModelProvider`][agents.voice.models.openai_model_provider.OpenAIVoiceModelProvider] 对 `api_key`、`base_url`、`organization` 和 `project` 使用相同的所有权和优先级规则。其显式 `openai_client` 不能与这四个选项中的任何一个组合使用。

### 使用 `openai` v3 的自定义 HTTP 客户端 {#custom-http-clients-with-openai-v3}

0.21.0 版本要求使用 `openai>=3.0.0,<4`。默认 OpenAI 提供商使用 HTTPX2，因此大多数应用不需要直接配置 HTTP 客户端。如果应用向 `AsyncOpenAI` 传入 `http_client=`，请为自定义客户端及其面向传输层的选项使用 HTTPX2 类型：

```python
import httpx2
from openai import AsyncOpenAI, DefaultAsyncHttpx2Client

from agents import set_default_openai_client

http_client = DefaultAsyncHttpx2Client(
    timeout=httpx2.Timeout(30.0, connect=5.0),
)
custom_client = AsyncOpenAI(
    api_key="...",
    http_client=http_client,
)
set_default_openai_client(custom_client)
```

同样的迁移也适用于自定义传输、身份验证、事件钩子、模拟传输、URL、请求、响应和传输异常处理。请使用它们对应的 `httpx2`。Agents SDK 不会将任意旧版 `httpx` 对象转换为 HTTPX2。当应用显式安装 `httpx` 时，OpenAI Python SDK 会为旧版客户端提供临时兼容路径，但新代码和迁移后的代码都应使用 HTTPX2。

此 OpenAI 客户端边界与本地 MCP 传输自定义相互独立。MCP Python SDK v1 使用其自己的旧版 `httpx` 依赖项，而 MCP Python SDK v2 使用 `httpx2`；请参阅 [MCP Python SDK v1 与 v2](mcp.md#mcp-python-sdk-v1-and-v2)。

如果倾向于使用基于环境变量的端点配置，默认 OpenAI 提供商还会读取 `OPENAI_BASE_URL`。启用 Responses websocket 传输时，它还会读取用于 websocket `/responses` 端点的 `OPENAI_WEBSOCKET_BASE_URL`。

```bash
export OPENAI_BASE_URL="https://your-openai-compatible-endpoint.example/v1"
export OPENAI_WEBSOCKET_BASE_URL="wss://your-openai-compatible-endpoint.example/v1"
```

最后，还可以自定义所使用的 OpenAI API。默认情况下，我们使用 OpenAI Responses API。可以使用 [set_default_openai_api()][agents.set_default_openai_api] 函数，将其覆盖为使用 Chat Completions API。

```python
from agents import set_default_openai_api

set_default_openai_api("chat_completions")
```

## OpenAI 提供商默认值 {#openai-provider-defaults}

使用 SDK OpenAI 后端的提供商在将模型名称字符串映射到模型时，也会读取 SDK 全局默认值。使用 [`set_default_openai_responses_transport()`][agents.set_default_openai_responses_transport] 可使 OpenAI Responses 模型默认使用 websocket 传输：

```python
from agents import set_default_openai_responses_transport

set_default_openai_responses_transport("websocket")
```

当默认 OpenAI 提供商解析模型名称时，此设置会影响由此产生的 OpenAI Responses 模型。有关提供商级设置、连接复用、keepalive 选项和自定义 websocket 端点，请参阅 [Responses WebSocket 传输](models/index.md#responses-websocket-transport)。

如果 OpenAI 设置需要提供商级智能体注册元数据，请在启动时配置一次默认运行框架 ID：

```python
from agents import set_default_openai_harness

set_default_openai_harness("your-harness-id")
```

也可以传入完整的注册对象：

```python
from agents import OpenAIAgentRegistrationConfig, set_default_openai_agent_registration

set_default_openai_agent_registration(OpenAIAgentRegistrationConfig(harness_id="your-harness-id"))
```

如果未设置 SDK 默认值，使用 SDK OpenAI 后端的提供商会回退到 `OPENAI_AGENT_HARNESS_ID` 环境变量。配置运行框架 ID 后，SDK 会将其作为 `agent_harness_id` 添加到追踪元数据中，除非 `RunConfig.trace_metadata` 中已存在该键。

## 追踪 {#tracing}

追踪默认启用。默认情况下，它使用与上一节模型请求相同的 OpenAI API 密钥（即环境变量或设置的默认密钥）。可以使用 [`set_tracing_export_api_key`][agents.set_tracing_export_api_key] 函数专门设置用于追踪的 API 密钥。

```python
from agents import set_tracing_export_api_key

set_tracing_export_api_key("sk-...")
```

如果模型流量使用一个密钥或客户端，但追踪应使用其他 OpenAI 密钥，请在设置默认密钥或客户端时传入 `use_for_tracing=False`，然后单独配置追踪。如果未使用自定义客户端，同样的模式也适用于 [`set_default_openai_key()`][agents.set_default_openai_key]。

```python
from openai import AsyncOpenAI
from agents import (
    set_default_openai_client,
    set_tracing_export_api_key,
)

custom_client = AsyncOpenAI(
    base_url="https://your-openai-compatible-endpoint.example/v1", api_key="provider-key"
)
set_default_openai_client(custom_client, use_for_tracing=False)

set_tracing_export_api_key("sk-tracing")
```

使用默认导出器时，如果需要将追踪归属到特定组织或项目，请在应用启动前设置以下环境变量：

```bash
export OPENAI_ORG_ID="org_..."
export OPENAI_PROJECT_ID="proj_..."
```

也可以为每次运行设置追踪 API 密钥，而不更改全局导出器。

```python
from agents import Runner, RunConfig

await Runner.run(
    agent,
    input="Hello",
    run_config=RunConfig(tracing={"api_key": "sk-tracing-123"}),
)
```

还可以使用 [`set_tracing_disabled()`][agents.set_tracing_disabled] 函数完全禁用追踪。

```python
from agents import set_tracing_disabled

set_tracing_disabled(True)
```

如果希望保持追踪启用，但从追踪载荷中排除可能敏感的输入/输出，请将 [`RunConfig.trace_include_sensitive_data`][agents.run.RunConfig.trace_include_sensitive_data] 设置为 `False`：

```python
from agents import Runner, RunConfig

await Runner.run(
    agent,
    input="Hello",
    run_config=RunConfig(trace_include_sensitive_data=False),
)
```

也可以在应用启动前设置以下环境变量，以便在不修改代码的情况下更改默认行为：

```bash
export OPENAI_AGENTS_TRACE_INCLUDE_SENSITIVE_DATA=0
```

有关完整的追踪控制，请参阅[追踪指南](tracing.md)。

## 调试日志 {#debug-logging}

SDK 定义了两个 Python 日志记录器（`openai.agents` 和 `openai.agents.tracing`），默认不附加处理程序。日志会遵循应用的 Python 日志配置。

若要启用详细日志记录，请使用 [`enable_verbose_stdout_logging()`][agents.enable_verbose_stdout_logging] 函数。

```python
from agents import enable_verbose_stdout_logging

enable_verbose_stdout_logging()
```

或者，也可以通过添加处理程序、过滤器、格式化器等来自定义日志。更多信息请参阅 [Python 日志指南](https://docs.python.org/3/howto/logging.html)。

```python
import logging

logger = logging.getLogger("openai.agents")  # or openai.agents.tracing for the Tracing logger

# To make all logs show up
logger.setLevel(logging.DEBUG)
# To make info and above show up
logger.setLevel(logging.INFO)
# To make warning and above show up
logger.setLevel(logging.WARNING)
# etc

# You can customize this as needed, but this will output to `stderr` by default
logger.addHandler(logging.StreamHandler())
```

### 日志与诊断中的敏感数据 {#sensitive-data-in-logs-and-diagnostics}

某些日志和诊断异常可能包含敏感数据（例如模型或工具的输入和输出）。

默认情况下，SDK **不会**记录 LLM 输入/输出或工具输入/输出。以下设置控制这些保护措施：

```bash
OPENAI_AGENTS_DONT_LOG_MODEL_DATA=1
OPENAI_AGENTS_DONT_LOG_TOOL_DATA=1
```

如果需要临时包含这些数据以进行调试，请在应用启动前将任一变量设置为 `0`（或 `false`）：

```bash
export OPENAI_AGENTS_DONT_LOG_MODEL_DATA=0
export OPENAI_AGENTS_DONT_LOG_TOOL_DATA=0
```

这些标志还控制受影响的失败是否保留包含载荷的诊断详细信息。例如，启用工具数据脱敏后，`FunctionTool` 的无效参数会引发通用的 `ModelBehaviorError`，而不会链接底层验证错误。将任一变量设置为 `0` 可能会在日志、异常消息、异常链和其他诊断上下文中暴露原始模型或工具数据，因此只能在受控的开发环境中启用。