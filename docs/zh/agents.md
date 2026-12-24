---
search:
  exclude: true
---
# 智能体

智能体是应用的核心组件。智能体是配置了指令、工具以及可选运行时行为（如任务转移、安全防护措施和结构化输出）的大语言模型（LLM）。

如果你要定义或自定义单个基础 `Agent`，而不是 `SandboxAgent`，请参阅本页。如果你在考虑多个智能体应如何协作，请阅读[智能体编排](multi_agent.md)。如果智能体需要在隔离工作区中运行，并使用清单中定义的文件和沙盒原生能力，请阅读[沙盒智能体概念](sandbox/guide.md)。

对于OpenAI模型，SDK默认使用Responses API，但这里的区别在于由谁负责编排：将 `Agent` 与 `Runner` 搭配使用，可由SDK管理轮次、工具、安全防护措施、任务转移和会话。如果你希望自行管理这个循环，请直接使用Responses API。

## 后续指南 {#choose-the-next-guide}

本页是定义智能体的入口。请根据接下来要做的决定，查阅相应指南。

| 如果你想…… | 请参阅 |
| --- | --- |
| 选择模型或提供商配置 | [模型](models/index.md) |
| 为智能体添加能力 | [工具](tools.md) |
| 让智能体使用实际代码仓库、文档包或隔离工作区运行 | [沙盒智能体快速入门](sandbox_agents.md) |
| 在管理器式编排和任务转移之间做出选择 | [智能体编排](multi_agent.md) |
| 配置任务转移行为 | [任务转移](handoffs.md) |
| 执行轮次、流式传输事件或管理对话状态 | [运行智能体](running_agents.md) |
| 查看最终输出、运行条目或可恢复状态 | [结果](results.md) |
| 共享本地依赖和运行时状态 | [上下文管理](context.md) |

## 基本配置 {#basic-configuration}

智能体最常用的属性如下：

| 属性 | 是否必需 | 说明 |
| --- | --- | --- |
| `name` | 是 | 便于人类识别的智能体名称。 |
| `instructions` | 否 | 系统提示词或动态指令回调。强烈建议设置。参见[动态指令](#dynamic-instructions)。 |
| `handoff_description` | 否 | 将此智能体列为任务转移目标时展示的简短说明。 |
| `handoffs` | 否 | 将对话转交给专业智能体。参见[任务转移](handoffs.md)。 |
| `model` | 否 | 要使用的LLM。参见[模型](models/index.md)。 |
| `model_settings` | 否 | 模型调节参数，例如 `temperature`、`top_p` 和 `tool_choice`。 |
| `tools` | 否 | 智能体可以调用的工具。参见[工具](tools.md)。 |
| `mcp_servers` | 否 | 为智能体提供MCP工具的MCP服务器。参见[MCP指南](mcp.md)。 |
| `mcp_config` | 否 | 细化MCP工具的准备方式，例如将其架构转换为严格模式、设置MCP失败信息的格式。参见[MCP指南](mcp.md#agent-level-mcp-configuration)。 |
| `input_guardrails` | 否 | 如果由此智能体启动运行，则检查初始请求；此智能体收到新输入时也会进行检查。若要检查接收方智能体的完整输入，请启用[任务转移后的输入安全防护措施](guardrails.md#input-guardrails-after-a-handoff)。 |
| `output_guardrails` | 否 | 检查此智能体提出的每个答案。参见[安全防护措施](guardrails.md)。 |
| `output_type` | 否 | 使用结构化输出类型，而不是纯文本。参见[输出类型](#output-types)。 |
| `hooks` | 否 | 作用于单个智能体的生命周期回调。参见[生命周期事件（钩子）](#lifecycle-events-hooks)。 |
| `tool_use_behavior` | 否 | 控制是将工具结果传回模型，还是结束运行。参见[工具使用行为](#tool-use-behavior)。 |
| `reset_tool_choice` | 否 | 在工具调用后重置 `tool_choice`（默认值：`True`），以避免反复调用工具。参见[强制使用工具](#forcing-tool-use)。 |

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

本节的所有内容均适用于 `Agent`。`SandboxAgent` 沿用相同的设计，并新增 `default_manifest`、`base_instructions`、`capabilities` 和 `run_as`，以支持在工作区范围内运行。参见[沙盒智能体概念](sandbox/guide.md)。

## 从已保存提示词迁移 {#prompt-templates}

OpenAI已于2026年11月30日停止支持已保存的提示词对象。请从智能体配置中移除 `prompt`，并在应用代码中构建指令和输入。

- 使用 `Agent.instructions` 设置可信指令。可以提供字符串或[返回指令的函数](#dynamic-instructions)。
- 将输入传给 `Runner.run()`。将用户提供的值保留在用户消息中。如果已保存的提示词包含多条消息，请在输入列表中保留这些消息的角色和顺序。
- 如果已保存的提示词指定了模型、模型设置或工具，请分别通过 `Agent.model`、`Agent.model_settings` 和 `Agent.tools` 在智能体上配置。

有关重新创建和测试每个提示词版本的步骤，请参阅[OpenAI迁移指南](https://developers.openai.com/api/docs/guides/prompting/migrate-from-prompt-object)。

## 上下文 {#context}

智能体以 `context` 类型为泛型参数。上下文是一种依赖注入机制：你创建一个对象并将其传给 `Runner.run()`，该对象会传递给每个智能体、工具及任务转移等，用于集中保存运行所需的依赖和状态。任何Python对象都可以用作上下文。

有关 `RunContextWrapper` 的完整接口、共享用量跟踪、嵌套的 `tool_input` 以及序列化注意事项，请参阅[上下文指南](context.md)。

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

默认情况下，智能体输出纯文本（即 `str`）。如果希望智能体生成特定类型的输出，可以使用 `output_type` 参数。常见做法是使用[Pydantic](https://docs.pydantic.dev/)对象，但SDK支持任何可由Pydantic的[TypeAdapter](https://docs.pydantic.dev/latest/api/type_adapter/)包装的类型，例如数据类、列表和TypedDict。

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

    传入 `output_type` 后，模型会使用[structured outputs](https://platform.openai.com/docs/guides/structured-outputs)，而不是返回普通的纯文本响应。

## 多智能体系统设计模式 {#multi-agent-system-design-patterns}

多智能体系统有多种设计方式，其中以下两种模式较为常见，也适用于多种场景：

1. 管理器（agents as tools）：由中央管理器或编排器将专业子智能体作为工具调用，并保留对话的控制权。
2. 任务转移：同级智能体将控制权交给专业智能体，由其接管对话。这是一种去中心化模式。

更多详情，请参阅[智能体构建实用指南](https://cdn.openai.com/business-guides-and-resources/a-practical-guide-to-building-agents.pdf)。

### 管理器（agents as tools） {#manager-agents-as-tools}

`customer_facing_agent` 负责所有用户交互，并调用作为工具提供的专业子智能体。更多详情，请参阅[工具](tools.md#agents-as-tools)文档。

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

配置的任务转移目标是可接收委派的子智能体。发生任务转移时，接收方智能体会获得对话历史并接管对话。这种模式便于构建模块化的专业智能体，让每个智能体专注于一项任务。更多详情，请参阅[任务转移](handoffs.md)文档。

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

要按运行动态调整指令，请将 `Agent.instructions` 设为普通函数或 `async` 函数。SDK会按顺序将运行上下文包装器和智能体传给该函数。该函数返回指令文本。

[动态指令示例](https://github.com/openai/openai-agents-python/blob/main/examples/basic/dynamic_system_prompt.py)使用运行上下文选择回复风格，并将用户消息单独传给 `Runner.run()`。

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

钩子有两种作用域：

-   [`RunHooks`][agents.lifecycle.RunHooks] 观察整个 `Runner.run(...)` 调用过程，包括转移给其他智能体的任务。
-   [`AgentHooks`][agents.lifecycle.AgentHooks] 通过 `agent.hooks` 绑定到特定智能体实例。

回调收到的上下文也因事件而异：

-   智能体启动和结束钩子接收 [`AgentHookContext`][agents.run_context.AgentHookContext]，它包装了原始上下文，并携带共享的运行用量状态。
-   LLM、工具和任务转移钩子接收 [`RunContextWrapper`][agents.run_context.RunContextWrapper]。

常见的钩子触发时机：

-   `on_agent_start` 在智能体启动时运行。
-   `on_agent_end` 在智能体提出答案时运行。使用[实时输入](running_agents.md#send-input-to-an-active-run)时，此钩子可能运行多次。请等到收到[最终输出](results.md#final-output)后再发布答案。
-   `on_llm_start` / `on_llm_end`：紧接在每次模型调用之前和之后运行。
-   `on_tool_start` 和 `on_tool_end` 跟踪本地工具的调用尝试。对于函数工具，钩子的 `context` 通常是 `ToolContext`，因此可以按 `tool_call_id` 匹配事件。参见[函数执行次数统计](#count-function-executions)。
-   `on_handoff`：在控制权从一个智能体转移给另一个智能体时运行。

`AgentHooks.on_handoff` 在移交控制权的智能体上运行。其 `agent` 参数是接收方智能体，`source` 则是拥有这些钩子的发送方智能体。例如，当Triage将任务转移给Billing时，SDK会调用Triage的钩子，并传入 `agent=Billing` 和 `source=Triage`。

如果希望用同一个观察器监控整个工作流，请使用 `RunHooks`；如果希望将生命周期回调限定在特定智能体内，请使用 `AgentHooks`。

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

有关完整的回调接口，请参阅[生命周期API参考](ref/lifecycle.md)。

### 函数执行次数统计 {#count-function-executions}

对于使用 `@tool` 装饰的函数，SDK可能会在验证参数之前调用 `on_tool_start`。如果验证失败，函数不会开始执行，但默认错误处理程序仍会向 `on_tool_end` 返回结果。错误消息与函数抛出异常时的消息相同。

要统计函数开始执行的次数，请在函数的第一行记录 `ctx.tool_call_id`。此示例传入一个新建的列表作为[运行上下文](context.md)，并使用[脚本化模型](testing.md#test-a-tool-workflow)在不使用API密钥的情况下发起三次调用。

```python
from agents import Agent, RunConfig, Runner
from agents.decorators import tool
from agents.testing import ScriptedModel, assistant_message, function_call
from agents.tool_context import ToolContext


@tool
async def divide(ctx: ToolContext[list[str]], divisor: int) -> float:
    ctx.context.append(ctx.tool_call_id)
    return 10 / divisor


calls = [
    function_call("divide", {"divisor": 2}, call_id="valid"),
    function_call("divide", {"divisor": "abc"}, call_id="invalid"),
    function_call("divide", {"divisor": 0}, call_id="zero"),
]
model = ScriptedModel([calls, [assistant_message("Done.")]])
agent = Agent[list[str]](name="Calculator", model=model, tools=[divide])
started: list[str] = []
Runner.run_sync(
    agent,
    "Divide 10 by each value.",
    context=started,
    run_config=RunConfig(tracing_disabled=True),
)
model.assert_complete()
print(len(started))  # 2
```

如果同时挂载两个工具钩子，每个钩子都会运行三次，而函数只会开始执行两次。SDK在调用 `divide` 之前就会拒绝 `"abc"`。使用 `0` 的调用仍计入统计，因为 `divide` 在抛出 `ZeroDivisionError` 之前已记录调用ID。

你可以[自定义函数工具的错误处理方式](tools.md#handling-errors-in-function-tools)。使用 `@tool(failure_error_function=None)` 时，此示例中的两种失败都会使运行器抛出错误，并跳过失败调用的 `on_tool_end`。

## 安全防护措施 {#guardrails}

输入安全防护措施可以在智能体运行期间检查初始请求。输出安全防护措施会检查智能体提出的答案。例如，你可以检查用户输入和智能体输出是否切题。更多详情，请参阅[安全防护措施](guardrails.md)文档。

## 智能体的克隆与复制 {#cloningcopying-agents}

使用智能体的 `clone()` 方法可以复制该智能体，并按需更改任意属性。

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

`clone()` 使用 `dataclasses.replace`，因此执行的是浅拷贝。未覆盖的列表属性（例如 `tools`、`handoffs`、`mcp_servers`、`input_guardrails` 或 `output_guardrails`）仍指向原智能体持有的同一个列表。因此，通过任一智能体修改该列表都会影响两者。要让克隆体拥有独立的列表容器，请传入一个新列表，例如 `pirate_agent.clone(tools=[*pirate_agent.tools, extra_tool])`。复制到新列表中的条目仍指向原来的工具或任务转移对象，除非你也替换这些条目。

## 强制使用工具 {#forcing-tool-use}

提供工具列表并不意味着LLM一定会使用工具。可以设置 [`ModelSettings.tool_choice`][agents.model_settings.ModelSettings.tool_choice] 来强制使用工具。有效值如下：

1. `auto`：允许LLM自行决定是否使用工具。
2. `required`：要求LLM使用工具，并允许它从可用工具中自行选择。
3. `none`：要求LLM*不*使用工具。
4. 指定一个具体的字符串，例如 `my_tool`，要求LLM使用该特定工具。

对于只读请求，只应提供只读工具。例如，如果用户询问工单状态，而可用工具只能添加评论或关闭工单，`required` 可能导致首次工具调用就更改工单。`Agent.reset_tool_choice` 仅在智能体使用工具后生效。如果模型也应当能够在不调用工具的情况下回答，请使用 `auto`。

使用OpenAI Responses API的工具搜索功能时，按名称指定工具受到更多限制：不能通过 `tool_choice` 指定不带工具名的命名空间或仅延迟加载的工具，而且 `tool_choice="tool_search"` 不会选中 [`ToolSearchTool`][agents.tool.ToolSearchTool]。在这些情况下，建议使用 `auto` 或 `required`。有关Responses API特有的限制，请参阅[托管工具搜索](tools.md#hosted-tool-search)。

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

`Agent` 配置中的 `tool_use_behavior` 参数控制工具输出的处理方式：

- `"run_llm_again"`：默认行为。运行工具后，由LLM处理结果并生成最终响应。
- `"stop_on_first_tool"`：运行器使用第一个函数工具的输出作为最终响应。如果同一条模型响应还请求了[任务转移](handoffs.md)，运行器会在工具运行后先处理任务转移，再决定是否结束运行。任务转移成功后，接收方智能体可以继续运行，即使此前曾因等待[工具审批](results.md#add-input-before-resuming)而暂停。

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

- `StopAtTools(stop_at_tool_names=[...])`：调用任一指定工具时停止运行，并将该工具的输出作为最终响应。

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

- `ToolsToFinalOutputFunction`：使用自定义函数处理工具结果，并决定是返回最终输出以结束运行，还是交由LLM继续处理。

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

    为防止无限循环，框架会在工具调用后自动将 `tool_choice` 重置为 "auto"。可以通过 [`agent.reset_tool_choice`][agents.agent.Agent.reset_tool_choice] 配置此行为。无限循环的成因是：工具结果会传回LLM，而 `tool_choice` 会使LLM再次发起工具调用，如此反复。