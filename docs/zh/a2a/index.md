---
search:
  exclude: true
---
# Agent2Agent (A2A)

[Agent2Agent (A2A)](https://a2a-protocol.org/v1.0.0/topics/what-is-a2a/) 让独立部署的智能体能够交换消息、跟踪工作进度并交付结果。例如，采购智能体可以请仓库智能体清点库存，而无需了解仓库使用的模型、工具或框架。

| 目标 | 入门指南 |
| --- | --- |
| 从 Python 或工具中调用现有的 A2A 服务 | [客户端](client.md) |
| 让 A2A 客户端能够调用 Agents SDK 智能体 | [执行器](executor.md) |

你可以单独使用任意一端。要一起试用两端，请启动[仓库服务](executor.md#quickstart)，再运行[客户端查询](client.md#quickstart)。该示例使用按脚本运行的模型，无需 OpenAI API 密钥。

## A2A 的适用场景 {#when-to-use-a2a}

根据由谁掌控工作来选择组件之间的集成方式。

| 目标 | 集成方式 |
| --- | --- |
| 将一次运行的控制权交给同一应用中的另一个智能体 | [任务转移](../handoffs.md) |
| 让管理智能体调用专家智能体，并在自己的回复中使用调用结果 | [Agents as tools](../multi_agent.md) |
| 让智能体访问服务器上的工具和资源 | [Model Context Protocol (MCP)](../mcp.md) |
| 将工作委托给独立服务，由该服务决定如何完成任务 | A2A |

这些方式可以结合使用。采购智能体可以调用函数工具来发送 A2A 消息。仓库智能体可以使用 MCP 工具查询自己的库存数据库。参见 [A2A 与 MCP](https://a2a-protocol.org/v1.0.0/topics/a2a-and-mcp/)。

## 扩展安装 {#install-the-extension}

```bash
pip install 'openai-agents[a2a]'
```

该扩展包含[官方 A2A Python SDK](https://github.com/a2aproject/a2a-python)。从 `agents.extensions.a2a` 导入 Agents SDK 集成，并从 `a2a.types` 导入 `Message` 和 `Task` 等协议类型。

## 请求处理流程 {#how-a-request-works}

```text
Purchasing application                     Warehouse service
A2AClient                                  A2A request handler
    |----- Fetch Agent Card --------------------->|
    |<---- Skills and supported interfaces -------|
    |----- SendMessage("blue mugs") ------------->|-- A2AExecutor
    |                                             |       |
    |                                             |   Runner.run()
    |<---- Completed task with stock report ------|<------+
```

仓库服务返回一个包含结构化结果的任务。其他服务可能会立即返回一条消息，也可能会请求更多输入。[A2A 核心概念](https://a2a-protocol.org/v1.0.0/topics/key-concepts/)介绍了各个步骤中交换的对象。

| 协议概念 | 在仓库查询中的含义 |
| --- | --- |
| 智能体卡片 | 描述仓库智能体的技能、端点和支持的格式。由应用决定信任哪个端点。 |
| 消息和消息部分 | 一条消息包含一个或多个部分。请求包含一个文本部分，回复可以包含结构化数据。 |
| 任务 | 带有 ID 和状态的工作单元。调用方收到 ID 时，复盘库存的任务可能仍在进行中。 |
| 产物 | 任务生成的结果。库存报告包含一个 JSON 数据部分，其中记录了商品和可用数量。 |
| 上下文 | 将相关交互归为一组。两次库存查询可以共用同一个 `context_id`，但各自拥有独立的任务 ID。 |

要确定下一步操作，请查看[任务生命周期](https://a2a-protocol.org/v1.0.0/topics/life-of-a-task/)。例如，你可以在同一个任务中[响应输入请求](client.md#respond-to-an-input-request)，也可以在第一个任务完成后[在同一对话中启动另一个任务](client.md#continue-a-conversation)。

## 支持的协议功能 {#supported-protocol-features}

[客户端](../ref/extensions/a2a/client.md)使用**基于 JSON-RPC 的 A2A 1.0**。它会验证智能体卡片，并支持 `SendMessage`、`GetTask` 和 `CancelTask`。它可以通过轮询获取更新。如需使用流式传输订阅、推送通知、必需扩展、租户专用接口或其他绑定，请直接使用官方 A2A Python SDK。

[执行器](../ref/extensions/a2a/executor.md)将单个智能体接入官方 SDK 的请求处理器。请求处理器负责处理协议请求并管理公开任务。执行器运行智能体，并可向请求处理器的事件流[发布进度和产物](executor.md#publish-progress-and-artifacts)。身份验证、授权和私有运行状态由你的应用控制。

有关完整的操作列表和传输格式，请参阅 [A2A 1.0 规范](https://a2a-protocol.org/v1.0.0/specification/)。