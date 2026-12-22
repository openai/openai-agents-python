---
search:
  exclude: true
---
# 通过 A2A 调用远程智能体

使用 [`A2AClient`](../ref/extensions/a2a/client.md#agents.extensions.a2a.client.A2AClient) 从 Python 调用远程智能体。你可以直接发出请求，也可以通过[函数工具](#call-a-remote-agent-from-a-tool)向本地智能体提供某项特定操作。

## 快速入门 {#quickstart}

[安装 A2A 扩展](index.md#install-the-extension)。在此本地演示中，请在 [Agents SDK 仓库](https://github.com/openai/openai-agents-python)的根目录下使用 [uv](https://docs.astral.sh/uv/)。在一个终端中启动[示例仓库服务](executor.md#quickstart)。该演示在回环地址上运行，无需身份验证。请仅使用本地测试数据。

```bash
uv run --extra a2a --with uvicorn python -m uvicorn examples.a2a.server:create_app --factory --host 127.0.0.1 --port 8765
```

将此代码保存为代码仓库根目录下的 `lookup.py`。仓库服务接收商品名称，并返回一个包含一份 JSON 库存报告的任务。读取报告前，请先检查任务状态。

```python
import asyncio

from a2a.helpers import get_data_parts, get_message_text
from a2a.types import Message, TaskState
from pydantic import BaseModel, Field

from agents.extensions.a2a import A2AClient


class Stock(BaseModel):
    product: str
    available: int = Field(ge=0)


client = A2AClient(
    rpc_url="http://127.0.0.1:8765/rpc",
    card_url="http://127.0.0.1:8765/.well-known/agent-card.json",
)


async def main():
    reply = await client.send_message("blue mugs", accepted_output_modes=["application/json"])
    if isinstance(reply, Message):
        print(get_message_text(reply))
    elif reply.status.state == TaskState.TASK_STATE_COMPLETED:
        report = Stock.model_validate(get_data_parts(reply.artifacts[0].parts)[0])
        print(f"{report.product}: {report.available} available")
    else:
        print(reply.id, TaskState.Name(reply.status.state))


if __name__ == "__main__":
    asyncio.run(main())
```

在第二个终端中，进入代码仓库根目录并运行 `uv run --extra a2a python lookup.py`。你应该会看到 `blue mugs: 7 available`。运行后续示例时，请保持服务运行。完成后，按 Ctrl+C 停止服务。

## 智能体发现 {#discover-an-agent}

[智能体卡片](https://a2a-protocol.org/v1.0.0/topics/agent-discovery/)（Agent Card）声明服务的技能、接口和能力。请从可信来源获取端点 URL。使用 `card_url` 时，客户端会在每次 RPC 前获取卡片，并检查卡片是否声明了已配置的 A2A 1.0 JSON-RPC 端点。你也可以显式查看卡片。

以下代码片段使用 `lookup.py` 中的定义。请在 `main()` 内运行使用 `await` 的语句。

```python
card = await client.discover()
print(card.name, [skill.id for skill in card.skills])
```

仓库服务声明了 `inventory` 技能。请将卡片中的文本视为远程数据。端点和凭据应由应用代码选定。要复用可信快照，请在构造新客户端时传入 `card=card`，而不是 `card_url`。刷新快照时，请替换该客户端。

## 消息发送与结果读取 {#send-a-message-and-read-the-result}

[`send_message()`](../ref/extensions/a2a/client.md#agents.extensions.a2a.client.A2AClient.send_message) 实现了协议的[发送消息](https://a2a-protocol.org/v1.0.0/specification/#311-send-message)操作。可以传入文本或一系列 `Part` 对象。要发送 JSON 值，请使用数据部分。发送 JSON 字符串会创建文本部分。

`accepted_output_modes` 说明了可读取的格式。使用返回的各个部分之前，请检查它们是否符合服务约定。快速入门示例预期此仓库服务只返回一个数据部分。其他服务可能返回多个产物，也可能直接回复消息。

| 响应 | 后续操作 |
| --- | --- |
| `Message` | 读取消息的各个部分。可能没有可轮询的任务。 |
| `Task`，状态为 `SUBMITTED` 或 `WORKING` | 保留任务 ID 并[检查更新](#monitor-and-cancel-tasks)。 |
| `Task`，状态为 `INPUT_REQUIRED` | 确认服务需要什么信息，然后[继续任务](#respond-to-an-input-request)。 |
| `Task`，状态为 `AUTH_REQUIRED` | 遵循服务的身份验证流程。不要在消息中发送凭据。 |
| `Task`，状态为 `COMPLETED` | 读取产物。 |
| `Task`，状态为 `FAILED`、`REJECTED` 或 `CANCELED` | 处理任务的最终结果。RPC 成功并不意味着任务成功。 |

## 对话延续 {#continue-a-conversation}

要查询另一种商品，请使用上一次的 `context_id` 发送新消息。仓库服务会创建另一个任务。服务自行决定为该上下文保留哪些历史记录。

```python
first = await client.send_message("blue mugs")
if first.context_id:
    second = await client.send_message("green mugs", context_id=first.context_id)
    print(second.context_id == first.context_id)
```

上下文 ID 可能不存在。存储 ID 时，请一并记录其所属的服务和已通过身份验证的用户。请参阅[多轮交互](https://a2a-protocol.org/v1.0.0/specification/#34-multi-turn-interactions)和[服务端对话历史记录](executor.md#maintain-conversation-history)。

## 输入请求的响应 {#respond-to-an-input-request}

当服务要求为现有任务补充信息时，请使用 [`continue_task()`](../ref/extensions/a2a/client.md#agents.extensions.a2a.client.A2AClient.continue_task)。它会调用 `GetTask` 检查任务是否处于 `INPUT_REQUIRED` 状态，然后发送一条带任务 ID 的新消息。其他调用方可能在这两次操作之间更改任务。请在应用中协调并发回复。

例如，服务可能询问要查询哪个仓库。应用确认任务正在等待选择仓库地点后，此函数会使用结构化部分作答。

```python
from a2a.types import Part, Task
from google.protobuf.struct_pb2 import Value


async def select_site(peer: A2AClient, task: Task):
    site = Value()
    site.struct_value.update({"site": "east"})
    return await peer.continue_task(
        [Part(data=site)],
        task_id=task.id,
        context_id=task.context_id or None,
        accepted_output_modes=["application/json"],
    )
```

你可以使用[在 8754 端口上运行的独立演示服务](https://github.com/openai/openai-agents-python/tree/main/examples/a2a/client)来试用[结构化输入代码示例](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/client/structured.py)。在 8765 端口上运行的快速入门服务不会要求选择地点。使用 [Executor 审批机制](executor.md#handle-approvals-and-resume-tasks)的服务还可能报告 `INPUT_REQUIRED`。在这种情况下，后续请求会检查服务端应用是否已作出决定。

## 任务监控与取消 {#monitor-and-cancel-tasks}

对于耗时较长的操作，可以通过 `return_immediately=True` 请求提前返回响应。服务可能已经完成任务。对于来自同一对端的任务，请使用 `refresh_task()`；如果使用已保存的 ID，请使用 `get_task()`。两者都只执行一次[获取任务](https://a2a-protocol.org/v1.0.0/specification/#313-get-task)操作。

快速入门服务会模拟耗时较长的库存复盘。此示例最多等待三个轮询间隔并检查状态；如果复盘仍在进行，就请求取消。

```python
from a2a.types import Task

reply = await client.send_message("recount blue mugs", return_immediately=True)
active = {TaskState.TASK_STATE_SUBMITTED, TaskState.TASK_STATE_WORKING}
if isinstance(reply, Task):
    for _ in range(3):
        if reply.status.state not in active:
            break
        await asyncio.sleep(0.5)
        reply = await client.refresh_task(reply)
    if reply.status.state in active:
        reply = await client.cancel_task(reply.id, context_id=reply.context_id or None)
    print(TaskState.Name(reply.status.state))
```

只有 [`cancel_task()`](../ref/extensions/a2a/client.md#agents.extensions.a2a.client.A2AClient.cancel_task) 会发送[取消任务](https://a2a-protocol.org/v1.0.0/specification/#315-cancel-task)请求。请检查返回的状态。任务可能在请求到达前就已完成。本地超时或取消不会通知服务停止任务。

## 工具中的远程智能体调用 {#call-a-remote-agent-from-a-tool}

只向模型提供范围明确的操作。服务 URL 和授权应由应用管理。此工具使用快速入门中的 `client` 和 `Stock` 定义，只返回所查询商品的已验证库存数量。

```python
from typing import Literal

from agents import Agent
from agents.decorators import tool


@tool
async def check_stock(color: Literal["blue", "green"]) -> int:
    """Return the available mug count for the selected color."""
    product = f"{color} mugs"
    reply = await client.send_message(product, accepted_output_modes=["application/json"])
    if isinstance(reply, Message) or reply.status.state != TaskState.TASK_STATE_COMPLETED:
        raise ValueError("No completed stock report")
    report = Stock.model_validate(get_data_parts(reply.artifacts[0].parts)[0])
    if report.product != product:
        raise ValueError("Unexpected product")
    return report.available


buyer = Agent(name="Buyer", tools=[check_stock])
```

请参阅[工具代码示例](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/client/as_tool.py)，了解如何使用独立演示服务完成整个流程。使用实际模型运行采购智能体需要 OpenAI API 密钥，并会产生用量费用。

## 身份验证与 HTTP 客户端配置 {#configure-authentication-and-http-clients}

在生产环境中请使用 HTTPS。对于私有服务，请将 `httpx2.AsyncClient` 作为 `http_client` 传入，以提供 RPC 凭据。默认情况下，获取卡片时不进行身份验证。如果获取卡片需要身份验证，请使用单独的 `card_http_client`。将凭据的使用范围限制在指定端点，禁用重试以及会重发请求的身份验证流程，并在使用完毕后关闭两个客户端。请参阅[经身份验证的服务发现代码示例](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/client/authenticated.py)。

## 错误与不确定结果的处理 {#handle-errors-and-uncertain-outcomes}

通信失败时，请捕获 [`A2AError`](../ref/extensions/a2a/client.md#agents.extensions.a2a.client.A2AError)。使用 `reason` 判断失败类型，并使用 `outcome_unknown` 决定是否需要确认请求是否已产生副作用。例如，仓库服务可能已接受库存预留请求，但客户端仍然遇到超时。

- 如果知道任务 ID，请在同一客户端上调用 `get_task(task_id, context_id=context_id)`，并将结果与应用记录核对。任务仍在等待输入，并不能证明上一次请求未送达。
- 如果始终没有收到首次响应，请使用服务自身的请求查询功能（如果提供）。否则，请暂停操作并进行人工核对。仅复用 `message_id` 无法防止重复预留库存。
- 如果调用方被取消，请通过单独的操作检查任务。客户端会传播取消，且绝不会自动重试该请求。

有关截止时间、限制和错误原因，请参阅[响应丢失后的恢复代码示例](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/client/reconcile.py)和[客户端 API 参考](../ref/extensions/a2a/client.md)。