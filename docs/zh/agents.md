---
search:
  exclude: true
---
# 智能体

智能体是应用的核心构建模块。智能体是一个配置了指令和工具的大语言模型（LLM），还可以配置任务转移、安全防护措施和structured outputs等运行时行为。

如果你要定义或自定义单个基础 `Agent`，而不是 `SandboxAgent`，请参阅本页。如果你正在决定多个智能体应如何协作，请阅读[智能体编排](multi_agent.md)。如果智能体需要在隔离工作区中运行，并使用清单定义的文件和沙盒原生能力，请阅读[沙盒智能体概念](sandbox/guide.md)。

SDK 默认对OpenAI模型使用 Responses API，但这里的区别在于编排：结合使用 `Agent` 和 `Runner`，可由 SDK 代为管理对话轮次、工具、安全防护措施、任务转移和会话。如果你想自行管理这一循环，请直接使用 Responses API。

## 后续指南 {#choose-the-next-guide}

本页是定义智能体的入口。请根据接下来要做的决定，查阅相应的指南。

| 如果你想…… | 请阅读 |
| --- | --- |
| 选择模型或配置模型提供商 | [模型](models/index.md) |
| 为智能体添加能力 | [工具](tools.md) |
| 让智能体使用真实的代码仓库、文档集合或隔离工作区 | [沙盒智能体快速入门](sandbox_agents.md) |
| 在管理器式编排和任务转移之间做出选择 | [智能体编排](multi_agent.md) |
| 配置任务转移行为 | [任务转移](handoffs.md) |
| 运行对话轮次、流式传输事件或管理对话状态 | [运行智能体](running_agents.md) |
| 查看最终输出、运行条目或可恢复状态 | [结果](results.md) |
| 共享本地依赖项和运行时状态 | [上下文管理](context.md) |

## 基本配置 {#basic-configuration}

智能体最常用的属性如下：

| 属性 | 是否必填 | 说明 |
| --- | --- | --- |
| `name` | 是 | 便于阅读的智能体名称。 |
| `instructions` | 否 | 系统提示词或动态指令回调。强烈建议设置。请参阅[动态指令](#dynamic-instructions)。 |
| `handoff_description` | 否 | 将此智能体列为任务转移目标时提供的简短说明。 |
| `handoffs` | 否 | 将对话委派给专门的智能体。请参阅[任务转移](handoffs.md)。 |
| `model` | 否 | 要使用的LLM。请参阅[模型](models/index.md)。 |
| `model_settings` | 否 | 模型调节参数，例如 `temperature`、`top_p` 和 `tool_choice`。 |
| `tools` | 否 | 智能体可调用的工具。请参阅[工具](tools.md)。 |
| `mcp_servers` | 否 | 为智能体提供基于MCP的工具的MCP服务器。请参阅[MCP指南](mcp.md)。 |
| `mcp_config` | 否 | 细化MCP工具的准备方式，例如将工具的模式转换为严格模式，以及设置MCP错误的格式。请参阅[MCP指南](mcp.md#agent-level-mcp-configuration)。 |
| `input_guardrails` | 否 | 在此智能体启动运行时检查输入。如果还要在其他智能体将任务转移给此智能体时检查输入，请启用[任务转移后的输入安全防护措施](guardrails.md#input-guardrails-after-a-handoff)。 |
| `output_guardrails` | 否 | 对此智能体的最终输出执行的安全防护措施。请参阅[安全防护措施](guardrails.md)。 |
| `output_type` | 否 | 用于替代纯文本的结构化输出类型。请参阅[输出类型](#output-types)。 |
| `hooks` | 否 | 智能体级生命周期回调。请参阅[生命周期事件（钩子）](#lifecycle-events-hooks)。 |
| `tool_use_behavior` | 否 | 控制是将工具结果传回模型，还是结束运行。请参阅[工具使用行为](#tool-use-behavior)。 |
| `reset_tool_choice` | 否 | 在调用工具后重置 `tool_choice`（默认值：`True`），以避免循环调用工具。请参阅[强制使用工具](#forcing-tool-use)。 |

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

本节的全部内容均适用于 `Agent`。`SandboxAgent` 在相同概念的基础上添加了 `default_manifest`、`base_instructions`、`capabilities` 和 `run_as`，用于在工作区范围内运行。请参阅[沙盒智能体概念](sandbox/guide.md)。

## 已保存提示词的迁移 {#prompt-templates}

OpenAI于 2026 年 11 月 30 日停止支持已保存的提示词对象。请从智能体配置中移除 `prompt`，并改为在应用代码中构建指令和输入。

- 使用 `Agent.instructions` 设置受信任的指令。可提供字符串或[返回指令的函数](#dynamic-instructions)。
- 将输入传递给 `Runner.run()`。将用户提供的值保留在用户消息中。如果已保存的提示词包含多条消息，请在输入列表中保留这些消息的角色和顺序。
- 如果已保存的提示词指定了模型、模型设置或工具，请使用 `Agent.model`、`Agent.model_settings` 和 `Agent.tools` 在智能体上进行配置。

请参阅[OpenAI迁移指南](https://developers.openai.com/api/docs/guides/prompting/migrate-from-prompt-object)，了解如何重新创建并测试每个版本的提示词。

## 上下文 {#context}

智能体以 `context` 类型为泛型参数。上下文是一种依赖注入机制：你创建一个对象并将其传递给 `Runner.run()`，该对象随后会传递给每个智能体、工具和任务转移等，用于集中存放本次运行的依赖项和状态。任何 Python 对象都可以用作上下文。

请参阅[上下文指南](context.md)，了解 `RunContextWrapper` 的完整接口、共享用量跟踪、嵌套的 `tool_input` 以及序列化注意事项。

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

默认情况下，智能体输出纯文本（即 `str`）。如果你希望智能体生成特定类型的输出，可以使用 `output_type` 参数。常见的选择是使用 [Pydantic](https://docs.pydantic.dev/) 对象，但我们也支持可由 Pydantic [TypeAdapter](https://docs.pydantic.dev/latest/api/type_adapter/) 包装的任何类型，例如数据类、列表和 TypedDict。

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

    传入 `output_type` 会让模型使用[structured outputs](https://platform.openai.com/docs/guides/structured-outputs)，而不是返回普通的纯文本响应。

## 多智能体系统设计模式 {#multi-agent-system-design-patterns}

多智能体系统有多种设计方式，其中以下两种模式适用范围较广：

1. 管理器（Agents as tools）：由中央管理器或编排器将专门的子智能体作为工具调用，并保留对话控制权。
2. 任务转移：对等的智能体将控制权交给专门的智能体，由后者接管对话。这是一种去中心化模式。

详情请参阅[智能体构建实用指南](https://cdn.openai.com/business-guides-and-resources/a-practical-guide-to-building-agents.pdf)。

### 管理器（Agents as tools） {#manager-agents-as-tools}

`customer_facing_agent` 负责所有用户交互，并调用以工具形式提供的专门子智能体。详情请参阅[工具](tools.md#agents-as-tools)文档。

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

配置的任务转移目标是当前智能体可委派任务的子智能体。发生任务转移时，接受委派的智能体会收到对话历史并接管对话。这种模式可以将系统划分为专精于单项任务的智能体模块。详情请参阅[任务转移](handoffs.md)文档。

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

要为不同的运行提供不同的指令，请将 `Agent.instructions` 设置为普通函数或 `async` 函数。SDK 按顺序将运行上下文包装器和智能体传给该函数。该函数返回指令文本。

[动态指令代码示例](https://github.com/openai/openai-agents-python/blob/main/examples/basic/dynamic_system_prompt.py)使用运行上下文选择回复风格，并将用户消息单独传给 `Runner.run()`。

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

有时你需要观察智能体的生命周期。例如，可以在特定事件发生时记录日志、预取数据或记录用量。

钩子有两种作用范围：

- [`RunHooks`][agents.lifecycle.RunHooks] 观察整个 `Runner.run(...)` 调用过程，包括转移给其他智能体的任务。
- [`AgentHooks`][agents.lifecycle.AgentHooks] 通过 `agent.hooks` 绑定到特定的智能体实例。

回调接收的上下文也因事件而异：

- 智能体启动和结束钩子会收到 [`AgentHookContext`][agents.run_context.AgentHookContext]，它包装了你提供的原始上下文，并携带共享的运行用量状态。
- LLM、工具和任务转移钩子会收到 [`RunContextWrapper`][agents.run_context.RunContextWrapper]。

典型的钩子触发时机：

- `on_agent_start`：特定智能体开始运行时；`on_agent_end`：该智能体生成最终输出后。
- `on_llm_start` / `on_llm_end`：每次模型调用的紧前和紧后。
- `on_tool_start` / `on_tool_end`：每次本地工具调用的前后。对于函数工具，钩子的 `context` 通常是 `ToolContext`，因此你可以检查工具调用的元数据，例如 `tool_call_id`。
- `on_handoff`：控制权从一个智能体转移到另一个智能体时。

`AgentHooks.on_handoff` 在移交控制权的智能体上运行。其 `agent` 参数是接收方智能体，`source` 是拥有钩子的发送方智能体。例如，当 Triage 将任务转移给 Billing 时，SDK 会调用 Triage 的钩子，并传入 `agent=Billing` 和 `source=Triage`。

如果你希望通过一个观察器监控整个工作流，请使用 `RunHooks`；如果你希望将生命周期回调限定在特定智能体上，请使用 `AgentHooks`。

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

借助安全防护措施，你可以在智能体运行的同时检查或验证用户输入，并在智能体生成输出后检查或验证输出。例如，你可以检查用户输入和智能体输出是否与任务相关。详情请参阅[安全防护措施](guardrails.md)文档。

## 智能体的克隆与复制 {#cloningcopying-agents}

使用智能体的 `clone()` 方法，可以复制该智能体，并根据需要更改任意属性。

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

`clone()` 使用 `dataclasses.replace`，因此执行的是浅复制。如果不覆盖某个列表属性，例如 `tools`、`handoffs`、`mcp_servers`、`input_guardrails` 或 `output_guardrails`，克隆体将与原智能体共享同一个列表。因此，通过任一智能体修改该列表都会影响两者。要让克隆体拥有独立的列表容器，请传入一个新列表，例如 `pirate_agent.clone(tools=[*pirate_agent.tools, extra_tool])`。除非也替换列表中的元素，否则复制到新列表中的元素仍是原来的工具或任务转移对象。

## 强制使用工具 {#forcing-tool-use}

提供工具列表并不意味着LLM一定会使用工具。你可以通过设置 [`ModelSettings.tool_choice`][agents.model_settings.ModelSettings.tool_choice] 强制使用工具。有效值如下：

1. `auto`：允许LLM自行决定是否使用工具。
2. `required`：要求LLM使用工具，并允许它从可用工具中选择。
3. `none`：要求LLM_不_使用工具。
4. 指定具体字符串，例如 `my_tool`：要求LLM使用指定的工具。

对于只读请求，只应提供只读工具。例如，如果用户想查询工单状态，而可用工具只能添加评论或关闭工单，`required` 可能导致首次工具调用就修改工单。`Agent.reset_tool_choice` 仅在智能体使用过工具后才会生效。如果模型也应能在不调用工具的情况下回答，请使用 `auto`。

使用 OpenAI Responses 工具搜索时，按名称指定工具的限制更多：不能使用 `tool_choice` 指定单独的命名空间名称或仅支持延迟加载的工具，且 `tool_choice="tool_search"` 无法指定 [`ToolSearchTool`][agents.tool.ToolSearchTool]。在这些情况下，请优先使用 `auto` 或 `required`。有关 Responses 特有的限制，请参阅[托管工具搜索](tools.md#hosted-tool-search)。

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

- `"run_llm_again"`：默认行为。运行工具后，由LLM处理工具结果并生成最终响应。
- `"stop_on_first_tool"`：直接使用第一次工具调用的输出作为最终响应，不再交由LLM处理。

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

- `StopAtTools(stop_at_tool_names=[...])`：如果调用了任一指定工具，则结束运行，并将该工具的输出用作最终响应。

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

- `ToolsToFinalOutputFunction`：使用自定义函数处理工具结果，决定是生成最终输出并结束运行，还是交由LLM继续处理。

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

    为防止无限循环，框架会在工具调用后自动将 `tool_choice` 重置为“auto”。可通过 [`agent.reset_tool_choice`][agents.agent.Agent.reset_tool_choice] 配置此行为。无限循环的成因是：工具结果被传回LLM，而 `tool_choice` 又促使LLM发起下一次工具调用，如此反复。