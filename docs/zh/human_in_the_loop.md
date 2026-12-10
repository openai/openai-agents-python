---
search:
  exclude: true
---
# 人在回路

使用人在回路（HITL）流程暂停智能体执行，直到有人批准或拒绝敏感的工具调用。工具会声明何时需要批准，运行结果会将待处理的批准呈现为中断，而 `RunState` 可让你序列化已暂停的运行，并在作出决定后恢复运行。

该批准机制适用于整个运行，并不限于当前的顶层智能体。无论工具属于当前智能体、通过任务转移到达的智能体，还是嵌套的 [`Agent.as_tool()`][agents.agent.Agent.as_tool] 执行，都使用相同的模式。在嵌套的 `Agent.as_tool()` 场景中，中断仍会呈现在外层运行上，因此你需要在外层 `RunState` 上批准或拒绝，并恢复原始顶层运行。

使用 `Agent.as_tool()` 时，批准可能发生在两个不同层级：智能体工具本身可以通过 `Agent.as_tool(..., needs_approval=...)` 要求批准，而嵌套智能体中的工具可以在嵌套运行开始后提出自己的批准请求。两者都通过相同的外层运行中断流程处理。

本页重点介绍通过 `interruptions` 进行的手动批准流程。如果你的应用能够通过代码作出决定，某些工具类型也支持程序化批准回调，使运行无需暂停即可继续。

## 需要批准的工具标记 {#marking-tools-that-need-approval}

将 `needs_approval` 设置为 `True` 可始终要求批准，也可以提供一个异步函数，针对每次调用作出决定。该可调用对象会接收运行上下文、解析后的工具参数和工具调用 ID。

当 SDK 无法安全检查参数时，可调用的批准规则会采用故障关闭策略。如果参数缺失、为空、仅包含空白字符、属于格式错误的 JSON、是有效 JSON 但不是对象（例如 `null` 或列表），或者包含 `NaN`、`Infinity` 或 `-Infinity` 等非标准常量，则不会调用该可调用对象，并且该调用需要手动批准。此行为对 Runner 和 Realtime 工具调用均相同。

```python
from agents import Agent
from agents.decorators import tool


@tool(needs_approval=True)
async def cancel_order(order_id: int) -> str:
    return f"Cancelled order {order_id}"


async def requires_review(_ctx, params, _call_id) -> bool:
    return "refund" in params.get("subject", "").lower()


@tool(needs_approval=requires_review)
async def send_email(subject: str, body: str) -> str:
    return f"Sent '{subject}'"


agent = Agent(
    name="Support agent",
    instructions="Handle tickets and ask for approval when needed.",
    tools=[cancel_order, send_email],
)
```

`needs_approval` 可用于 [`function_tool`][agents.tool.function_tool]、[`Agent.as_tool`][agents.agent.Agent.as_tool]、[`ShellTool`][agents.tool.ShellTool] 和 [`ApplyPatchTool`][agents.tool.ApplyPatchTool]。本地 MCP服务器还通过 [`MCPServerStdio`][agents.mcp.server.MCPServerStdio]、[`MCPServerSse`][agents.mcp.server.MCPServerSse] 和 [`MCPServerStreamableHttp`][agents.mcp.server.MCPServerStreamableHttp] 上的 `require_approval` 支持批准。托管式 MCP服务器通过 [`HostedMCPTool`][agents.tool.HostedMCPTool] 支持批准，其中使用 `tool_config={"require_approval": "always"}`，还可选择提供 `on_approval_request` 回调。如果你希望自动批准或自动拒绝，而不呈现中断，Shell 和 apply_patch 工具可接受 `on_approval` 回调。

对于本地 `ShellTool` 和 `ApplyPatchTool`，批准是选择性启用的：`needs_approval` 默认为 `False`。仅提供 `on_approval` 回调并不会启用批准。还需设置 `needs_approval=True` 或可调用的批准策略；SDK 只会针对需要批准且尚无既有批准决定的调用来调用该回调。有关执行责任和配置示例，请参阅[本地 Shell 和文件编辑的批准](tools.md#approval-for-local-shell-and-file-edits)。

对于 `ComputerTool`，使用 `on_safety_check` 接受或拒绝 Responses API 返回的安全检查。该回调仅针对存在待处理检查的计算机调用运行，并且不使用本页所述的暂停与恢复批准流程。有关详细信息和示例，请参阅[计算机安全检查](tools.md#pending-computer-safety-checks)。

## 批准流程机制 {#how-the-approval-flow-works}

1. 当模型发出工具调用时，运行器会评估其批准规则（`needs_approval`、`require_approval` 或托管式 MCP 的对应规则）。
2. 如果该工具调用的批准决定已存储在 [`RunContextWrapper`][agents.run_context.RunContextWrapper] 中，运行器会继续执行而不提示。单次调用批准的作用域限定为特定调用 ID；传入 `always_approve=True` 或 `always_reject=True`，可让同一决定对之后调用相同工具标识的操作继续有效。
3. 如果批准规则要求批准，而该工具调用尚未存储任何决定，执行将暂停，并且 `RunResult.interruptions`（或 `RunResultStreaming.interruptions`）会包含 [`ToolApprovalItem`][agents.items.ToolApprovalItem] 条目，其中具有 `agent.name`、`tool_name` 和 `arguments` 等详细信息。这包括任务转移后或嵌套 `Agent.as_tool()` 执行中提出的批准请求。
4. 使用 `result.to_state()` 将结果转换为 `RunState`，调用 `state.approve(...)` 或 `state.reject(...)`，然后使用 `Runner.run(agent, state)` 或 `Runner.run_streamed(agent, state)` 恢复运行，其中 `agent` 是该运行的原始顶层智能体。
5. 恢复后的运行会从暂停处继续，并在需要新的批准时重新进入此流程。

有关使用 `ScriptedModel` 测试两种决定的可运行测试，请参阅[测试工具批准与拒绝](testing.md#test-tool-approval-and-rejection)。

通过 `always_approve=True` 或 `always_reject=True` 创建的持续生效决定，在承载批准信息的 `RunContextWrapper` 被复用期间会保持有效，包括跨不同的 `Runner.run(...)` 或 `Runner.run_streamed(...)` 调用。向新运行传递普通应用上下文对象会创建一个新的包装器；仅复用该对象并不会延续批准决定。`RunState` 也会存储持续生效的决定，因此之后恢复已暂停的运行时，这些决定可在 `state.to_string()` / `RunState.from_string(...)` 和 `state.to_json()` / `RunState.from_json(...)` 之后继续保留。

针对调用 ID 的显式决定优先于工具的默认决定。例如，如果你拒绝调用 A，然后使用 `always_approve=True` 批准同一工具的调用 B，调用 A 仍会保持被拒绝。再次更改默认决定也会保留这两个决定。

对于函数工具，持续生效决定的作用域限定为请求批准的智能体。另一个智能体的函数工具不会仅因为工具同名就继承该决定。

!!! warning "持久化的 Shell 和文件编辑决定不限定于智能体"

    对于本地 [`ShellTool`][agents.tool.ShellTool] 和 [`ApplyPatchTool`][agents.tool.ApplyPatchTool]，持续生效的决定根据工具类型和名称匹配，而不是根据所属智能体、执行器或编辑器匹配。当智能体共享批准状态时，任务转移后，`always_approve=True` 决定可能会应用于另一个智能体中类型和名称相同的工具，即使执行器或编辑器具有不同权限。两者的默认名称分别为 `shell` 和 `apply_patch`。应用该持续生效的批准时，SDK 不会再次提示，也不会重新评估目标工具的 `needs_approval` 策略或 `on_approval` 回调。`always_reject=True` 决定也会以相同方式共享。

    当执行器或编辑器具有不同权限时，请使用单次调用决定：调用 `state.approve(interruption)` 或 `state.reject(interruption)`，并让 `always_approve` 和 `always_reject` 保持其默认值 `False`。若要为每次新的 Shell 或文件编辑调用都要求人工决定，还应设置 `needs_approval=True` 并省略 `on_approval`。单次调用决定不会清除已有的持续生效决定。

    使用不同执行权限开始新运行时，请使用新的 `RunContextWrapper`，而不要复用保存有批准决定的包装器。恢复现有 `RunState` 会保留其批准决定，即使你传入新的上下文对象或包装器也是如此；覆盖上下文不会重置批准状态。

对于来自 [`HostedMCPTool`][agents.tool.HostedMCPTool] 的批准请求，Agents SDK 通过 `server_label` 与工具名称的组合来标识持续生效的工具决定。在一个托管式 MCP服务器上对 `lookup_account` 作出的始终批准决定，不会批准另一台服务器上的同名工具。只有当托管式 MCP 批准请求同时包含两个非空标识字段时，Agents SDK 才会持久化始终批准或始终拒绝的决定。

你不必在同一次处理中解决所有待处理的批准。`interruptions` 可以混合包含常规函数工具、托管式 MCP 批准和嵌套 `Agent.as_tool()` 批准。如果你仅批准或拒绝部分条目后重新运行，已解决的调用可以继续，而未解决的调用仍会保留在 `interruptions` 中，并再次暂停运行。

## 自定义拒绝消息 {#custom-rejection-messages}

默认情况下，被拒绝的工具调用会将 SDK 的标准拒绝文本返回到运行中。你可以在两个层级自定义该消息：

-   **运行级后备设置**：设置 [`RunConfig.tool_error_formatter`][agents.run.RunConfig.tool_error_formatter]，以控制整个运行中批准被拒绝时模型可见的默认消息。
-   **单次调用覆盖设置**：当你希望某个被拒绝的特定工具调用呈现不同消息时，向 `state.reject(...)` 传递 `rejection_message=...`。

如果两者均已提供，单次调用的 `rejection_message` 优先于运行级格式化器。

```python
from agents import RunConfig, ToolErrorFormatterArgs


def format_rejection(args: ToolErrorFormatterArgs[None]) -> str | None:
    if args.kind != "approval_rejected":
        return None
    return "Publish action was canceled because approval was rejected."


run_config = RunConfig(tool_error_formatter=format_rejection)

# Later, while resolving a specific interruption:
state.reject(
    interruption,
    rejection_message="Publish action was canceled because the reviewer denied approval.",
)
```

有关同时展示这两个层级的完整示例，请参阅 [`examples/agent_patterns/human_in_the_loop_custom_rejection.py`](https://github.com/openai/openai-agents-python/tree/main/examples/agent_patterns/human_in_the_loop_custom_rejection.py)。

## 自动批准决定 {#automatic-approval-decisions}

手动 `interruptions` 是最通用的模式，但并非唯一模式：

-   本地 [`ShellTool`][agents.tool.ShellTool] 和 [`ApplyPatchTool`][agents.tool.ApplyPatchTool] 可以使用 `on_approval`，在代码中立即批准或拒绝。
-   [`HostedMCPTool`][agents.tool.HostedMCPTool] 可以将 `tool_config={"require_approval": "always"}` 与 `on_approval_request` 配合使用，以作出同类程序化决定。
-   普通 [`function_tool`][agents.tool.function_tool] 工具和 [`Agent.as_tool()`][agents.agent.Agent.as_tool] 使用本页介绍的手动中断流程。

当这些回调返回决定时，运行会继续，而不暂停等待人工响应。对于 Realtime 和语音会话 API，请参阅 [Realtime 指南](realtime/guide.md)中的批准流程。

## 流式传输与会话 {#streaming-and-sessions}

相同的中断流程也适用于流式运行。流式运行暂停后，继续使用 [`RunResultStreaming.stream_events()`][agents.result.RunResultStreaming.stream_events]，直到迭代器结束，然后检查 [`RunResultStreaming.interruptions`][agents.result.RunResultStreaming.interruptions]、解决这些中断；如果希望恢复后的输出继续进行流式传输，请使用 [`Runner.run_streamed(...)`][agents.run.Runner.run_streamed] 恢复。有关此模式的流式版本，请参阅[流式传输](streaming.md)。

如果你还在使用会话，从 `RunState` 恢复时，请继续传递同一个会话实例，或者传递为相同会话 ID 和后端存储配置的另一个会话对象。恢复后的轮次随后会追加到相同的已存储对话历史记录中。有关会话生命周期的详细信息，请参阅[会话](sessions/index.md)。

## 示例：暂停、批准与恢复 {#example-pause-approve-resume}

以下代码片段与 JavaScript HITL 指南中的流程一致：当工具需要批准时暂停，将状态持久化到磁盘，再重新加载状态，并在收集到决定后恢复运行。

```python
import asyncio
import json
from pathlib import Path

from agents import Agent, Runner, RunState
from agents.decorators import tool


async def needs_oakland_approval(_ctx, params, _call_id) -> bool:
    return "Oakland" in params.get("city", "")


@tool(needs_approval=needs_oakland_approval)
async def get_temperature(city: str) -> str:
    return f"The temperature in {city} is 20° Celsius"


agent = Agent(
    name="Weather assistant",
    instructions="Answer weather questions with the provided tools.",
    tools=[get_temperature],
)

STATE_PATH = Path(".cache/hitl_state.json")


def prompt_approval(tool_name: str, arguments: str | None) -> bool:
    answer = input(f"Approve {tool_name} with {arguments}? [y/N]: ").strip().lower()
    return answer in {"y", "yes"}


async def main() -> None:
    result = await Runner.run(agent, "What is the temperature in Oakland?")

    while result.interruptions:
        # Persist the paused state.
        state = result.to_state()
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        STATE_PATH.write_text(state.to_string())

        # Load the state later (could be a different process).
        stored = json.loads(STATE_PATH.read_text())
        state = await RunState.from_json(agent, stored)

        for interruption in result.interruptions:
            approved = await asyncio.get_running_loop().run_in_executor(
                None, prompt_approval, interruption.name or "unknown_tool", interruption.arguments
            )
            if approved:
                state.approve(interruption, always_approve=False)
            else:
                state.reject(interruption)

        result = await Runner.run(agent, state)

    print(result.final_output)


if __name__ == "__main__":
    asyncio.run(main())
```

在此示例中，`prompt_approval` 是同步的，因为它使用 `input()`，并通过 `run_in_executor(...)` 执行。如果你的批准来源本身已是异步的（例如 HTTP 请求或异步数据库查询），则可以使用 `async def` 函数，并直接对其执行 `await`。

若要在可能因批准而暂停的运行中使用流式传输，请调用 `Runner.run_streamed`，使用 `result.stream_events()` 直到完成，然后按照上面展示的相同 `result.to_state()` 和恢复步骤操作。

## 代码库模式与示例 {#repository-patterns-and-examples}

- **流式批准**：`examples/agent_patterns/human_in_the_loop_stream.py` 展示了如何耗尽 `stream_events()`，然后批准待处理的工具调用，再使用 `Runner.run_streamed(agent, state)` 恢复运行。
- **自定义拒绝文本**：`examples/agent_patterns/human_in_the_loop_custom_rejection.py` 展示了批准被拒绝时，如何将运行级 `tool_error_formatter` 与单次调用 `rejection_message` 覆盖设置结合使用。
- **智能体作为工具的批准**：当委派的智能体任务需要审核时，`Agent.as_tool(..., needs_approval=...)` 会应用相同的中断流程。嵌套中断仍会呈现在外层运行上，因此应恢复原始顶层智能体，而不是嵌套智能体。
- **本地 Shell 和 apply_patch 工具**：`ShellTool` 和 `ApplyPatchTool` 也支持 `needs_approval`。使用 `state.approve(interruption)` 或 `state.reject(interruption)` 作出单次调用决定。`always_approve=True` 和 `always_reject=True` 选项会将决定持久化到 `RunContextWrapper` 和 `RunState` 中；使用这些选项前，请查看[批准作用域警告](#how-the-approval-flow-works)。若要在回调中解决批准，请提供 `on_approval`；`examples/tools/shell.py` 演示了一个默认提示操作员的交互式回调。若要自动拒绝尚无既有批准决定的 Shell 调用，请在 `ShellTool` 上设置 `needs_approval=True` 和 `on_approval=lambda _context, _item: {"approve": False, "reason": "Disabled by policy"}`。若要改由应用审核已暂停的运行，请处理中断（参阅 `examples/tools/shell_human_in_the_loop.py`）。托管式 Shell 环境不支持 `needs_approval` 或 `on_approval`；请参阅[工具指南](tools.md)。
- **本地 MCP服务器**：在 `MCPServerStdio` / `MCPServerSse` / `MCPServerStreamableHttp` 上使用 `require_approval`，对 MCP 工具调用设置门控（参阅 `examples/mcp/get_all_mcp_tools_example/main.py` 和 `examples/mcp/tool_filter_example/main.py`）。
- **托管式 MCP服务器**：在 `HostedMCPTool` 上设置 `tool_config={"require_approval": "always"}` 以强制使用 HITL，还可选择提供 `on_approval_request` 进行自动批准或拒绝（参阅 `examples/hosted_mcp/human_in_the_loop.py` 和 `examples/hosted_mcp/on_approval.py`）。对于可信服务器，请使用 `"never"`（`examples/hosted_mcp/simple.py`）。
- **会话与内存**：向 `Runner.run` 传递会话，以跨轮次保留对话历史记录；恢复已暂停的运行时，使用 `RunState` 保留批准决定。SQLite 和 OpenAI Conversations 会话变体位于 `examples/memory/memory_session_hitl_example.py` 和 `examples/memory/openai_session_hitl_example.py` 中。
- **Realtime 智能体**：Realtime 演示公开了 WebSocket 消息，这些消息通过 `RealtimeSession` 上的 `approve_tool_call` / `reject_tool_call` 批准或拒绝工具调用（有关服务器端处理程序，请参阅 `examples/realtime/app/server.py`；有关 API 接口，请参阅 [Realtime 指南](realtime/guide.md#tool-approvals)）。

## 长时间运行的批准 {#long-running-approvals}

`RunState` 采用了持久化设计。使用 `state.to_json()` 或 `state.to_string()` 将待处理工作存储在数据库或队列中，之后再使用 `RunState.from_json(...)` 或 `RunState.from_string(...)` 重新创建。

### 服务器端批准状态 {#keep-approval-state-on-the-server}

序列化后的 `RunState` 包含执行状态，其中包括批准决定、待处理的工具调用和工具参数。SDK 会恢复此状态；`RunState.from_json()` 和 `RunState.from_string()` 不会验证快照或提交快照者的身份。只能反序列化来自可信存储的快照，或完整性和所有权均已由应用验证的快照。架构检查或工具调用指纹并不能验证快照的真实性。

对于浏览器或移动端批准界面，应将完整快照保存在由应用控制的服务器存储中。仅向审核者发送其有权查看的工具详细信息，以及待处理决定的不透明标识符。将工具名称和参数视为不可信的显示内容，并在渲染 HTML 时对其进行转义。

收到决定后，服务器必须：

1. 使用应用的会话或身份验证中间件验证审核者的身份。不要从批准请求正文中获取审核者身份。
2. 授权该审核者对已存储的运行和选定的待处理调用执行操作。拥有运行 ID 或决定 ID 并不等同于获得授权。
3. 对照服务器上存储的待处理请求，验证提交的决定标识符和布尔决定。加载服务器所有的快照，并使用 `state.get_interruptions()` 获取待处理条目；不要接受客户端提供的替代工具调用、参数、批准记录或序列化状态。
4. 对这些由服务器所有的条目应用 `state.approve(...)` 或 `state.reject(...)`，然后恢复运行。将每个待处理请求的消费与存储进行协调，确保并发或重放的提交无法使同一快照恢复两次。在共享存储中，应在启动恢复后的执行前，使用检查所有者的原子状态转换。

[服务器端批准示例](https://github.com/openai/openai-agents-python/blob/main/examples/agent_patterns/human_in_the_loop_server.py)通过 CLI 客户端模拟，以及仅限于单一进程中单一事件循环的存储，演示了此模式。它要求对一批待处理调用中的每个调用都作出决定。该示例会在反序列化和恢复执行之前消费请求，因此失败和取消也会消费请求。生产应用必须提供身份验证、请求保护、存储保留和恢复机制，并在重试前核对工具副作用；此示例并非可部署的 HTTP 服务。

将 `context` 替换为 `context_override`、设置 `strict_context=True`，或仅移除序列化的批准记录，都无法使不可信快照变得安全。其他字段仍会控制恢复后的执行。如果应用通过客户端传输完整快照，则必须在反序列化之前验证其完整性，将其绑定到已授权的用户和运行，并防止重放。此类验证不会加密快照，也不会对客户端隐藏其内容。

### 崩溃后的恢复 {#recovering-after-a-crash}

批准允许执行工具调用，但不能保证恰好执行一次。如果工具执行了外部操作，而进程在应用存储更新后的运行状态前停止，那么从较早的已批准快照恢复可能会再次执行该工具。例如，即使保存的快照中没有付款结果记录，付款也可能已经完成。

对于具有重大副作用的工具，应用应为每个逻辑操作分配稳定的幂等键，并将该键传递给能够以原子方式防止重复效果的目标系统。重试时应复用相同的键和操作参数，并遵守目标系统的键保留期限和重试规则。仅靠批准决定或本地完成标志，无法使外部操作与保存运行状态成为一个原子操作。

如果目标系统强制实施的幂等机制不可用或已失效，请在重试前与目标系统核对结果。普通查询中缺少结果并不能证明重试是安全的：读取可能存在延迟，较早的请求也可能仍会完成。只有在权威核对确认此前没有任何尝试执行该操作，且此前的尝试也不可能继续执行该操作之后，才能重试。如果结果仍不确定，应用应将其记录为未知，并避免自动重放。

### 序列化选项 {#serialization-options}

实用的序列化选项：

-   `context_serializer`：自定义非映射上下文对象的序列化方式。
-   `context_deserializer`：使用 `RunState.from_json(...)` 或 `RunState.from_string(...)` 加载状态时，重新构建非映射上下文对象。
- `strict_context=True`：除非上下文本身已是映射，或你提供了 `context_serializer`，否则序列化失败；除非上下文本身已是映射，或你提供了 `context_deserializer`，否则反序列化失败。
- `context_override`：加载状态时替换序列化的上下文。当你不希望恢复原始上下文对象时，此选项很有用，但它不会从已经序列化的载荷中移除该上下文。
- `include_tracing_api_key=True`：在序列化的追踪载荷中包含追踪 API 密钥，以便恢复后的工作继续使用相同凭据导出追踪数据。

序列化的运行状态包括应用上下文，以及由 SDK 管理的运行时元数据，例如批准、用量、序列化的 `tool_input`、嵌套的智能体作为工具的恢复信息、追踪元数据和服务器管理的对话设置。如果你计划存储或传输序列化状态，请将 `RunContextWrapper.context` 视为持久化数据，并避免在其中放置密钥，除非你明确希望这些密钥随状态一起传输。

## 待处理任务的版本控制 {#versioning-pending-tasks}

如果批准可能会搁置一段时间，请将智能体定义或 SDK 的版本标记与序列化状态一同存储。之后可以将反序列化路由到匹配的代码路径，从而避免模型、提示词或工具定义变更时出现不兼容问题。

滚动升级期间，应先更新读取检查点的工作进程，再启用新的写入进程；或者将检查点路由到兼容的工作进程。例如，SDK `0.26.2` 可以从 `0.26.1` 读取架构 `1.22`，但使用 `0.26.2` 的每次保存都会写入架构 `1.26`，即使你加载并保存较旧的检查点，且未更改任何批准决定也是如此。如果回滚到 `0.26.1`，这些工作进程将无法恢复新保存的检查点。