---
search:
  exclude: true
---
# 智能体

智能体是应用中的核心构建模块。智能体是一个大语言模型（LLM），配置有指令、工具，以及任务转移、安全防护措施和structured outputs等可选的运行时行为。

如果你想定义或自定义单个基础 `Agent`，而不是 `SandboxAgent`，请使用本页面。如果你正在考虑多个智能体应如何协作，请阅读[智能体编排](multi_agent.md)。如果智能体应在隔离的工作区中运行，并使用清单定义的文件和沙箱原生功能，请阅读[沙箱智能体概念](sandbox/guide.md)。

对于OpenAI模型，SDK 默认使用 Responses API，但这里的区别在于编排：通过 `Agent` 和 `Runner`，SDK 可以为你管理轮次、工具、安全防护措施、任务转移和会话。如果你想自行管理该循环，请改为直接使用 Responses API。

## 后续指南选择 {#choose-the-next-guide}

请将本页面用作智能体定义的中心页面。根据接下来需要做出的决策，跳转至相应的相邻指南。

| 如果你想…… | 接下来阅读 |
| --- | --- |
| 选择模型或提供商配置 | [模型](models/index.md) |
| 为智能体添加功能 | [工具](tools.md) |
| 让智能体针对真实代码仓库、文档集或隔离工作区运行 | [沙箱智能体快速入门](sandbox_agents.md) |
| 在管理器式编排和任务转移之间做出选择 | [智能体编排](multi_agent.md) |
| 配置任务转移行为 | [任务转移](handoffs.md) |
| 运行轮次、流式传输事件或管理对话状态 | [智能体运行](running_agents.md) |
| 检查最终输出、运行项或可恢复状态 | [结果](results.md) |
| 共享本地依赖项和运行时状态 | [上下文管理](context.md) |

## 基本配置 {#basic-configuration}

智能体最常用的属性如下：

| 属性 | 必需 | 说明 |
| --- | --- | --- |
| `name` | 是 | 人类可读的智能体名称。 |
| `instructions` | 否 | 系统提示词或动态指令回调。强烈建议设置。请参阅[动态指令](#dynamic-instructions)。 |
| `handoff_description` | 否 | 当此智能体作为任务转移目标提供时显示的简短说明。 |
| `handoffs` | 否 | 将对话委托给专业智能体。请参阅[任务转移](handoffs.md)。 |
| `model` | 否 | 要使用的 LLM。请参阅[模型](models/index.md)。 |
| `model_settings` | 否 | 模型调优参数，例如 `temperature`、`top_p` 和 `tool_choice`。 |
| `tools` | 否 | 智能体可调用的工具。请参阅[工具](tools.md)。 |
| `mcp_servers` | 否 | 为智能体提供由 MCP 支持的工具的 MCP 服务器。请参阅 [MCP 指南](mcp.md)。 |
| `mcp_config` | 否 | 微调 MCP 工具的准备方式，例如将其架构转换为严格模式，以及设置 MCP 故障的格式。请参阅 [MCP 指南](mcp.md#agent-level-mcp-configuration)。 |
| `input_guardrails` | 否 | 此智能体开始运行时检查输入。如需在另一个智能体将任务转移给此智能体时也检查输入，请启用[任务转移后的输入安全防护措施](guardrails.md#input-guardrails-after-a-handoff)。 |
| `output_guardrails` | 否 | 针对此智能体的最终输出运行的安全防护措施。请参阅[安全防护措施](guardrails.md)。 |
| `output_type` | 否 | 使用structured outputs类型，而非纯文本。请参阅[输出类型](#output-types)。 |
| `hooks` | 否 | 智能体作用域内的生命周期回调。请参阅[生命周期事件（钩子）](#lifecycle-events-hooks)。 |
| `tool_use_behavior` | 否 | 控制工具结果是回传给模型，还是结束运行。请参阅[工具使用行为](#tool-use-behavior)。 |
| `reset_tool_choice` | 否 | 在工具调用后重置 `tool_choice`（默认值：`True`），以避免工具使用循环。请参阅[强制使用工具](#forcing-tool-use)。 |

```python
from agents import Agent
from agents.decorators import tool


@tool
def get_weather(city: str) -> str:
    """returns weather info for the specified city."""
    return f"The weather in {city} is sunny"


agent = Agent(
    name="Haiku agent",
    instructions="Always respond in haiku form",
    model="gpt-6.2-sol",
    tools=[get_weather],
)
```

本节中的所有内容都适用于 `Agent`。`SandboxAgent` 以相同理念为基础，并进一步添加 `default_manifest`、`base_instructions`、`capabilities` 和 `run_as`，以支持工作区作用域内的运行。请参阅[沙箱智能体概念](sandbox/guide.md)。

## 已保存提示词迁移 {#prompt-templates}

OpenAI 已于 2026 年 11 月 30 日停止支持已保存的提示词对象。请从智能体配置中移除 `prompt`，并在应用程序代码中构建指令和输入。

- 对可信指令使用 `Agent.instructions`。提供字符串或[返回指令的函数](#dynamic-instructions)。
- 将输入传递给 `Runner.run()`。将用户提供的值保留在用户消息中。如果已保存的提示词包含多条消息，请在输入列表中保留其角色和顺序。
- 如果已保存的提示词指定了模型、模型设置或工具，请分别使用 `Agent.model`、`Agent.model_settings` 和 `Agent.tools` 在智能体上进行配置。

有关重新创建和测试每个提示词版本的步骤，请参阅 [OpenAI 迁移指南](https://developers.openai.com/api/docs/guides/prompting/migrate-from-prompt-object)。

## 上下文 {#context}

智能体以其 `context` 类型作为泛型参数。上下文是一种依赖注入工具：它是由你创建并传递给 `Runner.run()` 的对象，该对象会传递给每个智能体、工具和任务转移等，并作为智能体运行所需依赖项和状态的集合。你可以提供任何 Python 对象作为上下文。

有关完整的 `RunContextWrapper` 接口、共享用量追踪、嵌套的 `tool_input` 和序列化注意事项，请阅读[上下文指南](context.md)。

```python
from dataclasses import dataclass


@dataclass
class Purchase:
    id: str


@dataclass
class UserContext:
    name: str
    uid: str
    is_pro_user: bool

    async def fetch_purchases(self) -> list[Purchase]:
        # implement your logic here
        return []


agent = Agent[UserContext](
    ...,
)
```

## 输出类型 {#output-types}

默认情况下，智能体生成纯文本（即 `str`）输出。如果你希望智能体生成特定类型的输出，可以使用 `output_type` 参数。常见选择是使用 [Pydantic](https://docs.pydantic.dev/) 对象，但我们支持任何可封装在 Pydantic [TypeAdapter](https://docs.pydantic.dev/latest/api/type_adapter/) 中的类型，例如数据类、列表和 TypedDict 等。

```python
from pydantic import BaseModel
from agents import Agent


class CalendarEvent(BaseModel):
    name: str
    date: str
    participants: list[str]


agent = Agent(
    name="Calendar extractor",
    instructions="Extract calendar events from text",
    output_type=CalendarEvent,
)
```

!!! note

    当你传入 `output_type` 时，即表示要求模型使用 [structured outputs](https://platform.openai.com/docs/guides/structured-outputs)，而非常规的纯文本响应。

## 多智能体系统设计模式 {#multi-agent-system-design-patterns}

多智能体系统有多种设计方式，但我们通常会看到两种广泛适用的模式：

1. 管理器（agents as tools）：由中央管理器/编排器将专业子智能体作为工具调用，并保留对对话的控制权。
2. 任务转移：对等智能体将控制权转移给专业智能体，由后者接管对话。这是一种去中心化模式。

有关更多详细信息，请参阅[构建智能体的实用指南](https://cdn.openai.com/business-guides-and-resources/a-practical-guide-to-building-agents.pdf)。

### 管理器（agents as tools） {#manager-agents-as-tools}

`customer_facing_agent` 负责处理所有用户交互，并调用以工具形式提供的专业子智能体。请在[工具](tools.md#agents-as-tools)文档中了解更多信息。

```python
from agents import Agent

booking_agent = Agent(...)
refund_agent = Agent(...)

customer_facing_agent = Agent(
    name="Customer-facing agent",
    instructions=(
        "Handle all direct user communication. "
        "Call the relevant tools when specialized expertise is needed."
    ),
    tools=[
        booking_agent.as_tool(
            tool_name="booking_expert",
            tool_description="Handles booking questions and requests.",
        ),
        refund_agent.as_tool(
            tool_name="refund_expert",
            tool_description="Handles refund questions and requests.",
        ),
    ],
)
```

### 任务转移 {#handoffs}

配置的任务转移目标是智能体可将任务委托给的子智能体。发生任务转移时，受委托的智能体会接收对话历史记录并接管对话。此模式支持模块化的专业智能体，使其能够出色地完成单一任务。请在[任务转移](handoffs.md)文档中了解更多信息。

```python
from agents import Agent

booking_agent = Agent(...)
refund_agent = Agent(...)

triage_agent = Agent(
    name="Triage agent",
    instructions=(
        "Help the user with their questions. "
        "If they ask about booking, hand off to the booking agent. "
        "If they ask about refunds, hand off to the refund agent."
    ),
    handoffs=[booking_agent, refund_agent],
)
```

## 动态指令 {#dynamic-instructions}

要根据每次运行调整指令，请将 `Agent.instructions` 设置为普通函数或 `async` 函数。SDK 会依次将运行上下文包装器和智能体传递给该函数。该函数返回指令文本。

[动态指令代码示例](https://github.com/openai/openai-agents-python/blob/main/examples/basic/dynamic_system_prompt.py)使用运行上下文选择响应风格，并将用户消息单独传递给 `Runner.run()`。

```python
from agents import Agent, RunContextWrapper


def dynamic_instructions(context: RunContextWrapper[UserContext], agent: Agent[UserContext]) -> str:
    return f"The user's name is {context.context.name}. Help them with their questions."


agent = Agent[UserContext](
    name="Triage agent",
    instructions=dynamic_instructions,
)
```

## 生命周期事件（钩子） {#lifecycle-events-hooks}

有时，你需要观察智能体的生命周期。例如，你可能希望在特定事件发生时记录事件日志、预取数据或记录用量。

钩子有两个作用域：

-   [`RunHooks`][agents.lifecycle.RunHooks] 观察整个 `Runner.run(...)` 调用，包括向其他智能体的任务转移。
-   [`AgentHooks`][agents.lifecycle.AgentHooks] 通过 `agent.hooks` 附加到特定的智能体实例。

回调上下文也会根据事件而变化：

-   智能体开始/结束钩子接收 [`AgentHookContext`][agents.run_context.AgentHookContext]，它封装你的原始上下文，并携带共享的运行用量状态。
-   LLM、工具和任务转移钩子接收 [`RunContextWrapper`][agents.run_context.RunContextWrapper]。

典型的钩子触发时机：

-   `on_agent_start`：特定智能体开始运行时；`on_agent_end`：该智能体完成最终输出时。
-   `on_llm_start` / `on_llm_end`：每次模型调用前后。
- `on_tool_start` / `on_tool_end`：每次本地工具调用前后。对于函数工具，钩子 `context` 通常是 `ToolContext`，因此你可以检查 `tool_call_id` 等工具调用元数据。
-   `on_handoff`：控制权从一个智能体转移到另一个智能体时。

如果你希望使用单个观察器监控整个工作流，请使用 `RunHooks`；如果你希望生命周期回调的作用域限定于特定智能体，请使用 `AgentHooks`。

```python
from agents import Agent, RunHooks, Runner


class LoggingHooks(RunHooks):
    async def on_agent_start(self, context, agent):
        print(f"Starting {agent.name}")

    async def on_llm_end(self, context, agent, response):
        print(f"{agent.name} produced {len(response.output)} output items")

    async def on_agent_end(self, context, agent, output):
        print(f"{agent.name} finished with usage: {context.usage}")


agent = Agent(name="Assistant", instructions="Be concise.")
result = await Runner.run(agent, "Explain quines", hooks=LoggingHooks())
print(result.final_output)
```

有关完整的回调接口，请参阅[生命周期 API 参考](ref/lifecycle.md)。

## 安全防护措施 {#guardrails}

安全防护措施允许你在智能体运行的同时并行检查/验证用户输入，并在智能体生成输出后检查其输出。例如，你可以筛查用户输入和智能体输出的相关性。请在[安全防护措施](guardrails.md)文档中了解更多信息。

## 智能体克隆/复制 {#cloningcopying-agents}

通过对智能体使用 `clone()` 方法，你可以复制智能体，并可选择更改任意属性。

```python
pirate_agent = Agent(
    name="Pirate",
    instructions="Write like a pirate",
    model="gpt-6.2-sol",
)

robot_agent = pirate_agent.clone(
    name="Robot",
    instructions="Write like a robot",
)
```

`clone()` 使用 `dataclasses.replace`，因此执行的是浅复制。任何未被覆盖的列表属性（例如 `tools`、`handoffs`、`mcp_servers`、`input_guardrails` 或 `output_guardrails`）仍然是原始智能体所持有的同一个列表。因此，通过任一智能体修改该列表都会影响两个智能体。若要让克隆体拥有独立的列表容器，请传入一个新列表，例如 `pirate_agent.clone(tools=[*pirate_agent.tools, extra_tool])`。除非你同时替换其中的条目，否则复制到该新列表中的条目仍然是相同的工具或任务转移对象。

## 强制使用工具 {#forcing-tool-use}

提供工具列表并不总意味着 LLM 会使用工具。你可以通过设置 [`ModelSettings.tool_choice`][agents.model_settings.ModelSettings.tool_choice] 强制使用工具。有效值如下：

1. `auto`，允许 LLM 自行决定是否使用工具。
2. `required`，要求 LLM 使用工具，并允许其从可用工具中进行选择。
3. `none`，要求 LLM _不_使用工具。
4. 设置特定字符串，例如 `my_tool`，要求 LLM 使用该特定工具。

对于只读请求，仅提供只读工具。例如，如果用户询问工单状态，而唯一可用的工具只能添加评论或关闭工单，`required` 可能导致首次工具调用就修改工单。`Agent.reset_tool_choice` 仅在智能体使用过工具后生效。如果模型也应能够在不调用工具的情况下作答，请使用 `auto`。

使用 OpenAI Responses 工具搜索时，具名工具选择受到更多限制：不能通过 `tool_choice` 指定单独的命名空间名称或仅延迟加载的工具，并且 `tool_choice="tool_search"` 无法指定 [`ToolSearchTool`][agents.tool.ToolSearchTool]。在这些情况下，优先使用 `auto` 或 `required`。有关 Responses 特有的限制，请参阅[托管工具搜索](tools.md#hosted-tool-search)。

```python
from agents import Agent, ModelSettings
from agents.decorators import tool


@tool
def get_weather(city: str) -> str:
    """Returns weather info for the specified city."""
    return f"The weather in {city} is sunny"


agent = Agent(
    name="Weather Agent",
    instructions="Retrieve weather details.",
    tools=[get_weather],
    model_settings=ModelSettings(tool_choice="get_weather"),
)
```

## 工具使用行为 {#tool-use-behavior}

`Agent` 配置中的 `tool_use_behavior` 参数控制如何处理工具输出：

- `"run_llm_again"`：默认值。运行工具后，由 LLM 处理结果并生成最终响应。
- `"stop_on_first_tool"`：将首次工具调用的输出用作最终响应，不再由 LLM 进一步处理。

```python
from agents import Agent
from agents.decorators import tool


@tool
def get_weather(city: str) -> str:
    """Returns weather info for the specified city."""
    return f"The weather in {city} is sunny"


agent = Agent(
    name="Weather Agent",
    instructions="Retrieve weather details.",
    tools=[get_weather],
    tool_use_behavior="stop_on_first_tool",
)
```

- `StopAtTools(stop_at_tool_names=[...])`：如果调用了任何指定工具，则停止运行，并将其输出用作最终响应。

```python
from agents import Agent
from agents.agent import StopAtTools
from agents.decorators import tool


@tool
def get_weather(city: str) -> str:
    """Returns weather info for the specified city."""
    return f"The weather in {city} is sunny"


@tool
def sum_numbers(a: int, b: int) -> int:
    """Adds two numbers."""
    return a + b


agent = Agent(
    name="Stop At Stock Agent",
    instructions="Get weather or sum numbers.",
    tools=[get_weather, sum_numbers],
    tool_use_behavior=StopAtTools(stop_at_tool_names=["get_weather"]),
)
```

- `ToolsToFinalOutputFunction`：自定义函数，用于处理工具结果，并决定是以最终输出结束运行，还是继续由 LLM 处理。

```python
from agents import Agent, FunctionToolResult, RunContextWrapper
from agents.agent import ToolsToFinalOutputResult
from agents.decorators import tool
from typing import List, Any


@tool
def get_weather(city: str) -> str:
    """Returns weather info for the specified city."""
    return f"The weather in {city} is sunny"


def custom_tool_handler(
    context: RunContextWrapper[Any], tool_results: List[FunctionToolResult]
) -> ToolsToFinalOutputResult:
    """Processes tool results to decide final output."""
    for result in tool_results:
        if result.output and "sunny" in result.output:
            return ToolsToFinalOutputResult(
                is_final_output=True, final_output=f"Final weather: {result.output}"
            )
    return ToolsToFinalOutputResult(is_final_output=False, final_output=None)


agent = Agent(
    name="Weather Agent",
    instructions="Retrieve weather details.",
    tools=[get_weather],
    tool_use_behavior=custom_tool_handler,
)
```

!!! note

    为防止无限循环，框架会在工具调用后自动将 `tool_choice` 重置为“auto”。可以通过 [`agent.reset_tool_choice`][agents.agent.Agent.reset_tool_choice] 配置此行为。之所以会出现无限循环，是因为工具结果会发送给 LLM，而 LLM 随后会因 `tool_choice` 再次生成工具调用，如此无限重复。