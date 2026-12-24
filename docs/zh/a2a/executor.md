---
search:
  exclude: true
---
# 使用 A2A 提供智能体服务

使用 [`A2AExecutor`](../ref/extensions/a2a/executor.md#agents.extensions.a2a.executor.A2AExecutor)，可通过官方 A2A Python SDK 将现有的 `Agent` 作为服务提供。调用方无需访问智能体的工具或私有运行状态，即可提交任务、查询状态并读取结果。

## 快速入门 {#quickstart}

[安装扩展](index.md#install-the-extension)，然后在[Agents SDK 仓库](https://github.com/openai/openai-agents-python)的根目录下使用 [uv](https://docs.astral.sh/uv/) 运行[仓库库存服务](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/server.py)。该服务使用[脚本化模型](../testing.md)和固定的库存数据，无需OpenAI API 密钥。此演示不进行身份验证，请仅在回环接口上运行。

```bash
uv run --extra a2a --with uvicorn python -m uvicorn examples.a2a.server:create_app --factory --host 127.0.0.1 --port 8765
```

在另一个终端中运行[客户端查询代码](client.md#quickstart)，并确保只运行一个服务器实例。客户端发送 `blue mugs`。执行器返回一个已完成的任务，其中包含一个带有 `{"product": "blue mugs", "available": 7}` 的 JSON 产物。

如果想在不开放端口的情况下试用执行器，请运行 `uv run --extra a2a python -m examples.a2a.basic`。[进程内代码示例](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/basic.py)使用文本结果，并打印 `Seven blue mugs available.`

## 执行器的工作原理 {#how-the-executor-works}

| 组件 | 职责 |
| --- | --- |
| 应用 | 选择智能体、发布其智能体卡片、对请求进行授权，以及管理存储和共享资源。 |
| A2A 请求处理器 | 分派协议操作、存储公开任务，并向订阅者交付事件。 |
| `A2AExecutor` | 将新消息映射为智能体输入、准备运行，并发布状态和产物。 |
| [`Runner.run()`](../running_agents.md) | 运行智能体，并处理工具调用、安全防护措施和中断。 |

每个执行器使用一个固定的智能体。新任务从一条用户消息开始。收到针对已暂停任务的有效后续消息时，执行器会检查是否已有私下记录的审批决定。[任务生命周期](https://a2a-protocol.org/v1.0.0/topics/life-of-a-task/)介绍了调用方可观察到的情况。

## 智能体卡片发布与请求处理 {#publish-an-agent-card-and-serve-requests}

[智能体发现](https://a2a-protocol.org/v1.0.0/topics/agent-discovery/)从智能体卡片开始。请描述服务实际支持的技能、输入和输出格式以及功能。仓库库存服务声明支持 `inventory` 技能、文本输入、JSON 输出和流式传输。其 `supported_interfaces` 条目指向 `http://127.0.0.1:8765/rpc`，使用绑定 `JSONRPC` 和协议版本 `1.0`。

以下应用复用了[代码示例中的智能体卡片、输出类型和模型提供程序](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/server.py)。如需改用自己的应用，请替换这些定义，并确保对外公布的 URL 与实际部署的路由一致。

```python
from contextlib import asynccontextmanager

from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore
from starlette.applications import Starlette

from agents import Agent, RunConfig
from agents.extensions.a2a import A2AExecutor
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider
from examples.a2a.server import CARD, Stock, WarehouseModels

set_trace_provider(DefaultTraceProvider())
agent = Agent(name="Warehouse", output_type=Stock)
config = RunConfig(model_provider=WarehouseModels(), tracing_disabled=True)
executor = A2AExecutor(agent, run_config=config)
handler = DefaultRequestHandler(
    agent_executor=executor,
    task_store=InMemoryTaskStore(),
    agent_card=CARD,
)


@asynccontextmanager
async def lifespan(app):
    try:
        yield
    finally:
        await handler.aclose()


app = Starlette(
    routes=[*create_agent_card_routes(CARD), *create_jsonrpc_routes(handler, "/rpc")],
    lifespan=lifespan,
)
```

在仓库根目录下将应用保存为 `warehouse.py`。停止原服务器，然后运行 `uv run --extra a2a --with uvicorn python -m uvicorn warehouse:app --host 127.0.0.1 --port 8765`。使用 `curl http://127.0.0.1:8765/.well-known/agent-card.json` 查看智能体卡片。再次运行客户端查询，验证卡片中公布的接口是否可用。

## 消息到智能体输入的映射 {#map-messages-to-agent-input}

默认情况下，执行器会用换行符将文本部分和经 JSON 编码的数据部分拼接起来。例如，文本部分 `blue mugs` 会作为输入字符串传给 Runner。需要验证自定义格式、接受附件或生成模型输入项列表时，请使用 `input_mapper`。

此代码示例将新任务的输入限制为一个文本部分。请在创建处理器之前，将上文创建执行器的代码替换为以下代码。

```python
from a2a.types import Message


def product_name(message: Message) -> str:
    if len(message.parts) != 1 or not message.parts[0].HasField("text"):
        raise ValueError("Expected one product name")
    return message.parts[0].text.strip()


executor = A2AExecutor(agent, run_config=config, input_mapper=product_name)
```

如果返回空结果或引发 `ValueError`，执行器会在运行开始前拒绝输入。从审批暂停中恢复时，执行器会跳过此映射器。请参阅[附件映射](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/custom_input.py)。

## 以产物形式返回结果 {#return-results-as-artifacts}

默认映射器会将最终输出转换为一个产物。如果调用方同时接受两种格式，字符串会生成一个 `text/plain` 部分，结构化结果会生成一个 `application/json` 数据部分。如果调用方只接受文本，执行器可以将结构化结果编码为 JSON 文本。

使用 `output_mapper(result, request)` 可以选择要公开的字段，或返回多个产物。自定义映射器必须遵循调用方请求的输出模式。每个产物都必须具有在任务内唯一的 ID，并至少包含一个部分。[自定义输出代码示例](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/custom_output.py)会返回摘要和库存数量，但不会公开货架位置。

仅在运行成功完成后，执行器才会调用此映射器。只有任务已包含产物时，才可返回空列表。请参阅[输出模式选择](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/output_modes.py)。

## 上下文、会话与钩子的准备 {#prepare-context-sessions-and-hooks}

传入 `prepare(request)`，为每次有效尝试获取应用数据。该回调接收一个 A2A `RequestContext`，并返回一个 [`A2ARunOptions`](../ref/extensions/a2a/executor.md#agents.extensions.a2a.executor.A2ARunOptions) 字典。输入映射器、准备回调和输出映射器均可采用同步或异步方式实现。

| 选项 | 用途 |
| --- | --- |
| `context` | 为工具提供[本地数据](../context.md)，例如经授权可访问的门店位置或连接工厂。 |
| `session` | 使用 SDK 的 `Session` 提供对话历史。 |
| `hooks` | 提供运行级钩子，例如在工具开始执行时发布通知。 |

每次检查审批决定前，都会执行准备回调，即使仍在等待决定。请确保该回调可安全地重复执行。应用负责管理自己提供的资源。例如，[工具可以使用共享工厂打开和关闭自己的连接](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/tool_resources.py)。

### 对话历史维护 {#maintain-conversation-history}

当客户端[复用上下文 ID](client.md#continue-a-conversation)时，服务可以将新任务与之前的对话关联起来。要向智能体提供对话历史，请在 `prepare` 中根据已通过身份验证的所有者和上下文获取相应的 [Session](../sessions/index.md)。在使用调用方提供的 ID 访问已保存的数据之前，请验证其所有权。

运行 `uv run --extra a2a python -m examples.a2a.conversation`。[对话代码示例](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/conversation.py)会创建两个 ID 不同的任务。两者使用同一个 SQLite 会话，因此第二次运行可以记住第一次运行中提到的商品。

## 进度与产物的发布 {#publish-progress-and-artifacts}

执行器使用 `Runner.run()` 时，A2A 处理器可以[以流式传输方式发送任务事件](https://a2a-protocol.org/v1.0.0/topics/streaming-and-async/)。事件流包含公开的任务更新和完整的产物。执行器不会转发模型 token 或 `Runner.run_streamed()` 事件。

在 `prepare` 中使用 [`with_publisher()`](../ref/extensions/a2a/executor.md#agents.extensions.a2a.executor.with_publisher)，可以向钩子或工具上下文提供本次运行专用的 [`A2APublisher`](../ref/extensions/a2a/executor.md#agents.extensions.a2a.A2APublisher)。如果智能体会调用库存查询工具，请在创建处理器之前添加以下钩子。

```python
from agents import RunHooks
from agents.extensions.a2a import A2APublisher, with_publisher


class Progress(RunHooks):
    def __init__(self, publish: A2APublisher):
        self.publish = publish

    async def on_tool_start(self, context, agent, tool):
        await self.publish("Checking stock")


executor = A2AExecutor(
    agent,
    run_config=config,
    prepare=lambda request: {"hooks": with_publisher(Progress)},
)
```

快速入门中使用的模型会直接回答。要查看钩子在实际调用工具时如何运行，请运行 `uv run --extra a2a python -m examples.a2a.progress`。[进度代码示例](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/progress.py)会在给出最终答案之前发布一条状态消息和一份回执。

运行期间，请等待每次更新调用完成。调用成功表示事件已进入队列。存储和交付分别进行。不要将发布器写入保存的状态，并在恢复运行时绑定新的发布器。请参阅[从工具发布事件](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/publish_from_tool.py)。请使用支持流式传输的 A2A 客户端查看各个事件。

## 审批处理与任务恢复 {#handle-approvals-and-resume-tasks}

执行器可以在工具审批后恢复运行。如果模型因达到[推理时限](../running_agents.md#persistent-reasoning)或在其他检查点暂停，执行器会将任务标记为失败，不会将该检查点发送给审批处理器。

如果工具需要[人工审批](../human_in_the_loop.md)，请在创建执行器时提供 `approvals=...`。如果没有审批处理器，运行一旦中断就会失败。请实现 [`A2AApprovalHandler`](../ref/extensions/a2a/executor.md#agents.extensions.a2a.executor.A2AApprovalHandler) 的两个异步方法。

1. **保存暂停状态。** 在 `save(request, state)` 中，将 `RunState` 连同已通过身份验证的所有者、任务、上下文和审批轮次一起存入私有存储。保存成功后，执行器会报告 `INPUT_REQUIRED`。
2. **记录审批决定。** 通过可信的应用流程，批准或拒绝触发中断的操作。远程消息即使写着"Approved"，也不具备授权执行工具的效力。
3. **检查审批决定。** [客户端的后续消息](client.md#respond-to-an-input-request)会先触发 `prepare`，再触发 `claim(request)`。执行器会跳过输入映射器，不会将后续消息的文本发送给模型。在审批决定尚未作出时，让 `claim(request)` 返回 `None`。
4. **仅恢复一次。** 验证所有权，并确认任务仍可恢复。以原子方式领取当前的审批决定，然后返回已应用该决定的 `RunState` 恢复实例。运行可以完成，也可能再次暂停。

先试运行 `uv run --extra a2a python -m examples.a2a.approval`，然后用 `--reject` 再试一次。[预留库存代码示例](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/approval.py)会在任务暂停期间替换执行器。新执行器使用相同的应用存储。

如果应用能确定临时中断发生在使用审批决定之前，可以用 [`A2ARetryableResumeError`](../ref/extensions/a2a/executor.md#agents.extensions.a2a.executor.A2ARetryableResumeError) 让任务保持暂停。如果无法确定是否成功领取审批决定或执行工具调用，请在重试前核对已保存的决定和外部影响。请对照[临时中断](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/retryable_resume.py)和[审批后失败](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/after_approval.py)两种情况。

## 取消与失败处理 {#handle-cancellation-and-failures}

客户端可以[请求取消任务](client.md#monitor-and-cancel-tasks)。关闭订阅只会停止向该订阅者交付事件。Runner 采用协作式机制停止运行。客户端看到 `CANCELED` 时，工具可能仍在释放资源。取消或失败后，已完成的写入和已发布的产物仍可能保留。

运行 `uv run --extra a2a python -m examples.a2a.cancel`，即可在原事件流中看到[取消事件](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/cancel.py)。

## 部署前的注意事项 {#before-deploying}

- 对调用方进行身份验证，并对每个任务和上下文的访问进行授权。不要在公开事件中暴露凭据、私有检查点或内部工具输出。
- 如果任务需要在重启后保留，请替换内存任务存储。将私有审批状态保存在可信存储中，并在任务结束时使过期的审批决定失效。
- 每个任务 ID 命名空间只使用一个执行器。同一任务一次只处理一条后续消息。将针对运行中任务的取消请求路由到运行该任务的工作进程和事件循环。
- 为阻塞操作设置时限。在所有使用方结束之前，保持共享资源可用；关闭服务时关闭处理器，重启后核对并处理未完成的工作。

请参阅[执行器 API 参考](../ref/extensions/a2a/executor.md)和[所有执行器代码示例](https://github.com/openai/openai-agents-python/tree/main/examples/a2a)。