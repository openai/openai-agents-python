---
search:
  exclude: true
---
# 上下文管理

“上下文”一词有多种含义。你可能需要关注两类上下文：

1. 代码可在本地访问的上下文：包括运行工具函数、执行 `on_handoff` 等回调或调用生命周期钩子时可能需要的数据和依赖项。
2. LLM 可访问的上下文：即 LLM 生成响应时能看到的数据。

## 本地上下文 {#local-context}

本地上下文通过 [`RunContextWrapper`][agents.run_context.RunContextWrapper] 类及其 [`context`][agents.run_context.RunContextWrapper.context] 属性表示。使用方式如下：

1. 创建任意 Python 对象。常见做法是使用数据类或 Pydantic 对象。
2. 将该对象传给运行方法（例如 `Runner.run(..., context=whatever)`）。
3. 所有工具调用、生命周期钩子等都会收到一个包装对象 `RunContextWrapper[T]`，其中 `T` 表示上下文对象的类型，对象本身可通过 `wrapper.context` 访问。

对于某些特定于运行时的回调，SDK 可能会传入 `RunContextWrapper[T]` 的更专用的子类。例如，`FunctionTool` 实例的生命周期钩子通常会收到 `ToolContext`，它还提供 `tool_call_id`、`tool_name` 和 `tool_arguments` 等工具调用元数据。

**最重要**的是，在一次智能体运行中，所有智能体、工具函数、生命周期钩子等都必须使用相同的上下文_类型_。

上下文可用于存放：

-   运行所需的上下文数据（例如用户名、用户 ID 或其他用户信息）
-   依赖项（例如日志记录器、数据获取器等）
-   辅助函数

!!! danger "注意"

    上下文对象**不会**发送给 LLM。它只是一个本地对象，你可以读取或写入它的数据，也可以调用它的方法。

在同一次运行中，派生的包装对象共享底层应用上下文、审批状态和用量跟踪数据。嵌套的 [`Agent.as_tool()`][agents.agent.Agent.as_tool] 运行可以附带不同的 `tool_input`，但默认不会获得独立的应用状态副本。

### 使用本地上下文控制能力的可见性 {#use-local-context-for-capability-visibility}

当函数工具、MCP 工具和任务转移都依赖同一请求策略时，请将策略所需的输入或辅助函数保存在应用上下文中。SDK 的各个接口通过各自的回调提供当前运行上下文：

-   [`FunctionTool.is_enabled`][agents.tool.FunctionTool.is_enabled] 接收 `RunContextWrapper`。
-   [`Handoff.is_enabled`][agents.handoffs.Handoff.is_enabled] 接收 `RunContextWrapper`。
-   MCP 的 [`tool_filter`](mcp.md#dynamic-tool-filtering) 接收 [`ToolFilterContext`][agents.mcp.ToolFilterContext]，其 `run_context` 属性包含当前的 `RunContextWrapper`。

请在这些回调中复用应用的共享策略，而不是分别维护能力列表。这些回调只控制 SDK 在当前运行中公开哪些能力，不能对模型生成的参数或选择的资源进行授权。对于函数工具，请在工具实现中执行授权检查，或在适当情况下使用[工具输入安全防护措施](guardrails.md#tool-guardrails)和[审批](human_in_the_loop.md)。MCP 服务器必须自行对其受保护的操作进行授权。对于带有 `input_type` 的任务转移，请在 `on_handoff` 开始时检查解析后的输入，确保检查发生在应用产生任何副作用之前。授权失败时应抛出异常，而不是返回。工具输入安全防护措施不会在任务转移时运行。有关回调的执行时机，请参阅[任务转移输入](handoffs.md#handoff-inputs)。

### `RunContextWrapper` 提供的属性和方法 {#what-runcontextwrapper-exposes}

[`RunContextWrapper`][agents.run_context.RunContextWrapper] 封装了应用定义的上下文对象。实际使用中，最常用的是：

-   [`wrapper.context`][agents.run_context.RunContextWrapper.context]：用于访问应用自身的可变状态和依赖项。
-   [`wrapper.usage`][agents.run_context.RunContextWrapper.usage]：用于获取当前运行中汇总的请求用量和令牌用量。
-   [`wrapper.tool_input`][agents.run_context.RunContextWrapper.tool_input]：当前运行在 [`Agent.as_tool()`][agents.agent.Agent.as_tool] 内执行时，用于访问结构化输入。
-   [`wrapper.approve_tool(...)`][agents.run_context.RunContextWrapper.approve_tool] / [`wrapper.reject_tool(...)`][agents.run_context.RunContextWrapper.reject_tool]：用于以编程方式更新审批状态。

只有 `wrapper.context` 是应用定义的对象。其他字段都是由 SDK 管理的运行时元数据。

如果之后为了人工介入或持久化任务工作流而序列化 [`RunState`][agents.run_state.RunState]，这些运行时元数据会随状态一起保存。如果打算持久化存储或传输序列化后的状态，请避免将敏感信息放入 [`RunContextWrapper.context`][agents.run_context.RunContextWrapper.context]。

对话状态与本地上下文是两回事。根据你希望如何在多轮对话中延续状态，选择使用 `result.to_input_list()`、`session`、`conversation_id` 或 `previous_response_id`。有关如何选择，请参阅[运行结果](results.md)、[运行智能体](running_agents.md)和[会话](sessions/index.md)。

```python
import asyncio
from dataclasses import dataclass

from agents import Agent, RunContextWrapper, Runner
from agents.decorators import tool


@dataclass
class UserInfo:  # (1)!
    name: str
    uid: int


@tool
async def fetch_user_age(wrapper: RunContextWrapper[UserInfo]) -> str:  # (2)!
    """Fetch the age of the user. Call this function to get user's age information."""
    return f"The user {wrapper.context.name} is 47 years old"


async def main():
    user_info = UserInfo(name="John", uid=123)

    agent = Agent[UserInfo](  # (3)!
        name="Assistant",
        tools=[fetch_user_age],
    )

    result = await Runner.run(  # (4)!
        starting_agent=agent,
        input="What is the age of the user?",
        context=user_info,
    )

    print(result.final_output)  # (5)!
    # The user John is 47 years old.


if __name__ == "__main__":
    asyncio.run(main())
```

1. 这是上下文对象。这里使用了数据类，但你可以使用任何类型。
2. 这是一个工具。它接收 `RunContextWrapper[UserInfo]`，并在实现中读取上下文。
3. 我们用泛型 `UserInfo` 标注智能体，以便类型检查器发现错误（例如，传入的工具要求使用不同的上下文类型）。
4. 将上下文传给 `run` 函数。
5. 智能体正确调用工具并获取年龄。

---

### 进阶：`ToolContext` {#advanced-toolcontext}

有时，你可能需要获取当前正在执行的工具的更多元数据，例如工具名称、调用 ID 或原始参数字符串。  
这时可以使用 [`ToolContext`][agents.tool_context.ToolContext] 类，它继承自 `RunContextWrapper`。

```python
from typing import Annotated
from pydantic import BaseModel, Field
from agents import Agent
from agents.decorators import tool
from agents.tool_context import ToolContext


class WeatherContext(BaseModel):
    user_id: str


class Weather(BaseModel):
    city: str = Field(description="The city name")
    temperature_range: str = Field(description="The temperature range in Celsius")
    conditions: str = Field(description="The weather conditions")


@tool
def get_weather(
    ctx: ToolContext[WeatherContext], city: Annotated[str, "The city to get the weather for"]
) -> Weather:
    print(
        f"[debug] Tool context: (name: {ctx.tool_name}, call_id: {ctx.tool_call_id}, args: {ctx.tool_arguments})"
    )
    return Weather(city=city, temperature_range="14-20C", conditions="Sunny with wind.")


agent = Agent(
    name="Weather Agent",
    instructions="You are a helpful agent that can tell the weather of a given city.",
    tools=[get_weather],
)
```

`ToolContext` 提供与 `RunContextWrapper` 相同的 `.context` 属性，  
以及当前工具调用特有的字段：

- `tool_name` – 被调用的工具名称
- `tool_call_id` – 此次工具调用的唯一标识符
- `tool_arguments` – 传给工具的原始参数字符串
- `tool_namespace` – 通过 `tool_namespace()` 或其他支持命名空间的接口加载工具时，此次工具调用所属的 Responses 命名空间
- `qualified_tool_name` – 工具名称；如果有命名空间，则为包含命名空间的限定名称

如果需要在执行期间获取工具级元数据，请使用 `ToolContext`。  
如果只需在智能体和工具之间共享上下文，`RunContextWrapper` 就足够了。由于 `ToolContext` 继承自 `RunContextWrapper`，当嵌套的 `Agent.as_tool()` 运行提供了结构化输入时，它还可以通过 `.tool_input` 公开该输入。

---

## 智能体/LLM 的上下文 {#agentllm-context}

调用 LLM 时，它能看到的数据**仅**来自对话历史。因此，要让 LLM 获取新数据，就必须设法将这些数据纳入对话历史。有以下几种方式：

1. 将数据添加到智能体的 `instructions` 中。这也称为“系统提示词”或“开发者消息”。系统提示词可以是静态字符串，也可以是接收上下文并返回字符串的动态函数。这种方式常用于提供始终有用的信息（例如用户姓名或当前日期）。
2. 调用 `Runner.run` 函数时，将数据添加到 `input` 中。这与 `instructions` 的做法类似，但可以让消息处于[指令优先级](https://cdn.openai.com/spec/model-spec-2024-05-08.html#follow-the-chain-of-command)中较低的层级。
3. 让模型调用 `FunctionTool` 来_按需_获取数据。若要[返回本地图片](tools.md#returning-images-or-files-from-function-tools)而不公开托管该图片，请将 `ToolOutputImage.image_url` 设为 Base64 数据 URL。SDK 会将图片随工具结果一起发送给 Responses API。
4. 使用检索或网络检索。这些专用工具可以从文件或数据库（检索）或网络（网络检索）获取相关数据，让响应以相关的上下文数据为依据。