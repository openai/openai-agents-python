---
search:
  exclude: true
---
# OpenAI Agents SDK

[OpenAI Agents SDK](https://github.com/openai/openai-agents-python) 让你能够使用一个轻量、易用且抽象极少的软件包构建智能体式 AI 应用。它是我们此前智能体实验项目 [Swarm](https://github.com/openai/swarm/tree/main) 面向生产环境的升级版本。Agents SDK 仅包含一组非常精简的基础组件：

-   **智能体**：配备指令和工具的 LLM
-   **Agents as tools / 任务转移**：允许智能体将特定任务委派给其他智能体
-   **安全防护措施**：用于验证智能体的输入和输出

这些基础组件与 Python 结合后，足以表达工具与智能体之间的复杂关系，让你无须经历陡峭的学习曲线即可构建实际应用。使用内置的[追踪](tracing.md)功能调试单次运行，并将失败转化为可重复执行的[工作流评估](https://developers.openai.com/api/docs/guides/agent-evals)。

## 选择 Agents SDK 的理由 {#why-use-the-agents-sdk}

SDK 的设计遵循两项核心原则：

1. 功能足以体现使用价值，同时将基础组件精简到易于快速掌握。
2. 开箱即用，同时支持精确自定义运行行为。

SDK 的主要功能如下：

-   **智能体**：使用指令、工具、安全防护措施和任务转移来构建智能体，并通过内置循环持续运行，直至任务完成。
-   **沙盒智能体**：在真正隔离的工作区中运行专业智能体。沙盒智能体支持由清单定义的文件、沙盒客户端选择以及可恢复的沙盒会话。
-   **实时智能体**：使用 `gpt-realtime-2.1`、自动中断检测、上下文管理、安全防护措施等功能构建强大的语音智能体。
-   **语音智能体**：构建由语音转文本、智能体工作流和文本转语音组成的语音管道。
-   **Python 优先**：使用内置语言特性编排和串联智能体，无须学习新的抽象概念。
-   **Agents as tools / 任务转移**：用于在多个智能体之间协调和委派工作的强大机制。
-   **安全防护措施**：与智能体执行并行运行输入验证和安全检查，并在检查未通过时快速失败。
-   **函数工具**：将任意 Python 函数转换为工具，并自动生成架构以及使用 Pydantic 进行验证。
-   **MCP 服务器工具调用**：通过内置集成，将远程 MCP 工具与函数工具一同提供给智能体。
-   **会话**：用于在智能体循环中维护工作上下文的持久化记忆层。
-   **人在回路**：在智能体运行期间引入人工参与的内置机制。
-   **追踪**：检查工作流中的模型调用、工具调用、安全防护措施和任务转移。

## Agents SDK 与 Responses API 的选择 {#agents-sdk-or-responses-api}

对于 OpenAI 模型，SDK 默认使用 Responses API，但会通过更高级别的运行时封装模型调用。

以下情况适合直接使用 Responses API：

-   你希望自行掌控循环、工具分派和状态处理
-   你的工作流生命周期较短，主要用于返回模型响应

以下情况适合使用 Agents SDK：

-   你希望由运行时管理交互轮次、工具执行、安全防护措施、任务转移或会话
-   你的智能体需要生成工件，或执行多个相互协调的步骤
-   你需要通过[沙盒智能体](sandbox_agents.md)获得真实工作区或可恢复的执行能力

你无须在整个应用中只选择一种方式。许多应用会使用 SDK 管理工作流，同时在需要更底层控制的路径中直接调用 Responses API。

## 安装 {#installation}

```bash
pip install openai-agents
```

## Hello world 示例 {#hello-world-example}

```python
from agents import Agent, Runner

agent = Agent(name="Assistant", instructions="You are a helpful assistant")

result = Runner.run_sync(agent, "Write a haiku about recursion in programming.")
print(result.final_output)

# Code within the code,
# Functions calling themselves,
# Infinite loop's dance.
```

（_运行此示例时，请确保已设置 `OPENAI_API_KEY` 环境变量_）

```bash
export OPENAI_API_KEY=sk-...
```

## 入门 {#start-here}

-   通过[快速入门](quickstart.md)构建你的第一个文本智能体。
-   然后在[运行智能体](running_agents.md#choose-a-memory-strategy)中选择如何在多个交互轮次之间传递状态。
-   如果任务依赖实际文件、代码仓库或各智能体相互隔离的工作区状态，请阅读[沙盒智能体快速入门](sandbox_agents.md)。
-   如果你正在任务转移与管理器式编排之间进行选择，请阅读[智能体编排](multi_agent.md)。

## 路径选择 {#choose-your-path}

当你明确了要完成的任务，但不知道应查阅哪个页面时，请使用此表。

| 目标 | 入门页面 |
| --- | --- |
| 构建第一个文本智能体并查看一次完整运行 | [快速入门](quickstart.md) |
| 添加函数工具、托管工具或 Agents as tools | [工具](tools.md) |
| 在真正隔离的工作区内运行编码、审查或文档智能体 | [沙盒智能体快速入门](sandbox_agents.md)和[沙盒客户端](sandbox/clients.md) |
| 在任务转移与管理器式编排之间进行选择 | [智能体编排](multi_agent.md) |
| 在多个交互轮次之间保留记忆 | [运行智能体](running_agents.md#choose-a-memory-strategy)和[会话](sessions/index.md) |
| 使用 OpenAI 模型、websocket 传输或非 OpenAI 提供商 | [模型](models/index.md) |
| 检查输出、运行项、中断和恢复状态 | [结果](results.md) |
| 使用 `gpt-realtime-2.1` 构建低延迟语音智能体 | [实时智能体快速入门](realtime/quickstart.md)和[实时传输](realtime/transport.md) |
| 构建语音转文本 / 智能体 / 文本转语音管道 | [语音管道快速入门](voice/quickstart.md) |