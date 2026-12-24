---
search:
  exclude: true
---
# 人工介入

使用人工介入（HITL）流程，可以暂停智能体的执行，直到有人批准或拒绝敏感的工具调用。工具声明何时需要审批，运行结果以中断的形式呈现待审批项，而 `RunState` 可将暂停的运行序列化，并在作出决定后恢复运行。

审批覆盖整个运行，不限于当前的顶层智能体。无论工具属于当前智能体、通过任务转移到达的智能体，还是属于嵌套的 [`Agent.as_tool()`][agents.agent.Agent.as_tool] 执行，均适用同一流程。在嵌套 `Agent.as_tool()` 的情况下，中断仍会出现在外层运行中，因此应在外层 `RunState` 上批准或拒绝，并恢复原始的顶层运行。

使用 `Agent.as_tool()` 时，审批可能发生在两个层级：智能体工具本身可以通过 `Agent.as_tool(..., needs_approval=...)` 要求审批；嵌套运行启动后，其中的工具也可以提出自己的审批请求。两者均通过同一套外层运行中断流程处理。

本页重点介绍通过 `interruptions` 进行的手动审批流程。如果应用可以通过代码作出决定，某些工具类型也支持程序化审批回调，让运行无需暂停即可继续。

## 需审批工具的标记 {#marking-tools-that-need-approval}

将 `needs_approval` 设置为 `True`，可要求每次调用都经过审批；也可以提供一个异步函数，逐次判断是否需要审批。该可调用对象接收运行上下文、解析后的工具参数以及工具调用 ID。

当 SDK 无法安全检查实参时，可调用的审批规则会采用默认拒绝放行的策略。如果实参缺失、为空、只包含空白字符、不是格式正确的 JSON，或者虽是有效的 JSON 但并非对象（例如 `null` 或列表），又或者包含 `NaN`、`Infinity` 或 `-Infinity` 等非标准常量，则不会调用该可调用对象，且该调用需要手动审批。Runner 和 Realtime 工具调用的行为一致。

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

`needs_approval` 适用于 [`function_tool`][agents.tool.function_tool]、[`Agent.as_tool`][agents.agent.Agent.as_tool]、[`ShellTool`][agents.tool.ShellTool] 和 [`ApplyPatchTool`][agents.tool.ApplyPatchTool]。本地 MCP 服务器也支持审批，可在 [`MCPServerStdio`][agents.mcp.server.MCPServerStdio]、[`MCPServerSse`][agents.mcp.server.MCPServerSse] 和 [`MCPServerStreamableHttp`][agents.mcp.server.MCPServerStreamableHttp] 上使用 `require_approval`。托管 MCP 服务器可通过 [`HostedMCPTool`][agents.tool.HostedMCPTool] 支持审批，使用 `tool_config={"require_approval": "always"}` 和可选的 `on_approval_request` 回调。Shell 和 apply_patch 工具接受 `on_approval` 回调，可在不产生中断的情况下自动批准或拒绝调用。

对于本地 `ShellTool` 和 `ApplyPatchTool`，审批需要显式启用：`needs_approval` 默认为 `False`。仅提供 `on_approval` 回调不会启用审批。还需设置 `needs_approval=True` 或提供可调用的审批策略；SDK 仅对需要审批且尚无审批决定的调用执行该回调。有关执行职责和配置示例，请参阅[本地 shell 和文件编辑的审批](tools.md#approval-for-local-shell-and-file-edits)。

对于 `ComputerTool`，可使用 `on_safety_check` 接受或拒绝 Responses API 返回的安全检查。该回调只在计算机操作调用存在待处理的安全检查时运行，不使用本页所述的暂停与恢复审批流程。有关详细信息和示例，请参阅[计算机操作安全检查](tools.md#pending-computer-safety-checks)。

## 审批流程 {#how-the-approval-flow-works}

1. 模型发出工具调用时，运行器会评估其审批规则（`needs_approval`、`require_approval` 或托管 MCP 的等效规则）。
2. 如果该工具调用的审批决定已存储在 [`RunContextWrapper`][agents.run_context.RunContextWrapper] 中，运行器会直接继续，不再询问。单次调用的审批仅适用于对应的调用 ID；传入 `always_approve=True` 或 `always_reject=True`，可将同一决定保留并应用于具有相同工具标识的后续调用。
3. 如果审批规则要求审批，且该工具调用尚无已存储的决定，执行就会暂停。`RunResult.interruptions`（或 `RunResultStreaming.interruptions`）会包含 [`ToolApprovalItem`][agents.items.ToolApprovalItem] 条目，其中记录了 `agent.name`、`tool_name` 和 `arguments` 等详细信息。任务转移后或在嵌套 `Agent.as_tool()` 执行中提出的审批也包括在内。
4. 使用 `result.to_state()` 将结果转换为 `RunState`，调用 `state.approve(...)` 或 `state.reject(...)`，然后用 `Runner.run(agent, state)` 或 `Runner.run_streamed(agent, state)` 恢复运行，其中 `agent` 是该运行原始的顶层智能体。
5. 恢复后的运行从暂停处继续；如果出现新的审批请求，则再次进入此流程。

如需使用 `ScriptedModel` 运行测试来验证批准和拒绝两种决定，请参阅[测试工具调用的批准与拒绝](testing.md#test-tool-approval-and-rejection)。

只要继续使用保存审批决定的 `RunContextWrapper`，通过 `always_approve=True` 或 `always_reject=True` 创建的持久决定就会保持有效，即使在不同的 `Runner.run(...)` 或 `Runner.run_streamed(...)` 调用之间也是如此。向新运行传入普通的应用上下文对象会创建新的包装器；仅复用该对象不会沿用审批决定。`RunState` 也会保存持久决定，因此，稍后恢复暂停的运行时，经过 `state.to_string()` / `RunState.from_string(...)` 和 `state.to_json()` / `RunState.from_json(...)` 后，这些决定仍然有效。

针对调用 ID 作出的显式决定优先于工具的默认决定。例如，如果先拒绝调用 A，再用 `always_approve=True` 批准同一工具的调用 B，调用 A 仍处于被拒绝状态。再次更改默认决定也不会改变这两个决定。

对于函数工具，持久决定仅适用于请求审批的智能体。即使工具同名，其他智能体的函数工具也不会继承该决定。

!!! warning "Shell 和文件编辑的持久决定不按智能体隔离"

    对于本地 [`ShellTool`][agents.tool.ShellTool] 和 [`ApplyPatchTool`][agents.tool.ApplyPatchTool]，持久决定按工具类型和名称匹配，不区分所属智能体、执行器或编辑器。当智能体共享审批状态时，任务转移后，`always_approve=True` 决定可以应用于另一个智能体中同类型、同名称的工具，即使两者的执行器或编辑器具有不同的权限。两类工具的默认名称分别为 `shell` 和 `apply_patch`。当持久批准适用时，SDK 不会再次询问，也不会重新评估目标工具的 `needs_approval` 策略或 `on_approval` 回调。`always_reject=True` 决定也以同样的方式共享。

    当执行器或编辑器具有不同的权限时，请使用单次调用决定：调用 `state.approve(interruption)` 或 `state.reject(interruption)`，将 `always_approve` 和 `always_reject` 保留为默认值 `False`。如果要为每个新的 shell 或文件编辑调用都要求人工决定，还需设置 `needs_approval=True`，并省略 `on_approval`。单次调用决定不会清除已有的持久决定。

    如果以不同的执行权限启动新运行，请使用新的 `RunContextWrapper`，而不是复用已保存审批决定的包装器。恢复现有的 `RunState` 时，即使传入新的上下文对象或包装器，也会保留原有的审批决定；覆盖上下文不会重置审批状态。

对于来自 [`HostedMCPTool`][agents.tool.HostedMCPTool] 的审批请求，Agents SDK 使用 `server_label` 和工具名称的组合来识别持久工具决定。在一个托管 MCP 服务器上对 `lookup_account` 作出的始终批准决定，不会批准另一个服务器上的同名工具。只有当托管 MCP 审批请求中的两个标识字段均非空时，Agents SDK 才会保存始终批准或始终拒绝的决定。

无需一次处理所有待审批项。`interruptions` 可以同时包含常规函数工具、托管 MCP 和嵌套 `Agent.as_tool()` 的审批请求。如果只批准或拒绝其中一部分就恢复运行，已处理的调用可以继续，而未处理的项仍会留在 `interruptions` 中，并使运行再次暂停。

## 自定义拒绝消息 {#custom-rejection-messages}

默认情况下，被拒绝的工具调用会将 SDK 的标准拒绝文本返回给运行。你可以在两个层级自定义此消息：

- 运行级后备消息：设置 [`RunConfig.tool_error_formatter`][agents.run.RunConfig.tool_error_formatter]，控制整个运行中审批被拒绝时默认向模型显示的消息。
- 单次调用覆盖：如果希望某个被拒绝的工具调用显示不同的消息，请将 `rejection_message=...` 传给 `state.reject(...)`。

如果同时提供两者，单次调用的 `rejection_message` 优先于运行级格式化函数。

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

如需查看同时使用这两个层级的完整示例，请参阅 [`examples/agent_patterns/human_in_the_loop_custom_rejection.py`](https://github.com/openai/openai-agents-python/tree/main/examples/agent_patterns/human_in_the_loop_custom_rejection.py)。

## 自动审批决定 {#automatic-approval-decisions}

手动 `interruptions` 是适用范围最广的方式，但并非唯一方式：

- 本地 [`ShellTool`][agents.tool.ShellTool] 和 [`ApplyPatchTool`][agents.tool.ApplyPatchTool] 可以使用 `on_approval`，直接通过代码批准或拒绝调用。
- [`HostedMCPTool`][agents.tool.HostedMCPTool] 可以结合使用 `tool_config={"require_approval": "always"}` 和 `on_approval_request`，以同样的方式通过代码作出决定。
- 普通的 [`function_tool`][agents.tool.function_tool] 工具和 [`Agent.as_tool()`][agents.agent.Agent.as_tool] 使用本页介绍的手动中断流程。

这些回调返回决定后，运行会直接继续，无需暂停等待人工响应。有关 Realtime 和语音会话 API，请参阅 [Realtime 指南](realtime/guide.md)中的审批流程。

## 流式传输与会话 {#streaming-and-sessions}

同一中断流程也适用于流式运行。流式运行暂停后，继续消费 [`RunResultStreaming.stream_events()`][agents.result.RunResultStreaming.stream_events]，直到迭代器结束，然后检查 [`RunResultStreaming.interruptions`][agents.result.RunResultStreaming.interruptions] 并处理这些中断。如果希望恢复后的输出继续以流式传输方式提供，请使用 [`Runner.run_streamed(...)`][agents.run.Runner.run_streamed] 恢复运行。有关此模式的流式传输版本，请参阅[流式传输](streaming.md)。

如果还使用了会话，从 `RunState` 恢复时，请继续传入同一个会话实例，或传入配置了相同会话 ID 和后端存储的另一个会话对象。恢复后的轮次会追加到同一份已存储的对话历史中。有关会话生命周期的详细信息，请参阅[会话](sessions/index.md)。

## 暂停、批准与恢复示例 {#example-pause-approve-resume}

以下代码片段与 JavaScript HITL 指南中的示例相对应：当工具需要审批时暂停运行，将状态持久化到磁盘，重新加载状态，并在收集到决定后恢复运行。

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

在此示例中，`prompt_approval` 是同步函数，因为它使用 `input()`，并通过 `run_in_executor(...)` 执行。如果审批来源本身是异步的（例如 HTTP 请求或异步数据库查询），则可以使用 `async def` 函数，并直接对其使用 `await`。

要在可能因审批而暂停的运行中使用流式传输，请调用 `Runner.run_streamed`，消费 `result.stream_events()` 直到结束，然后按上文所示执行相同的 `result.to_state()` 和恢复步骤。

## 仓库中的用法与代码示例 {#repository-patterns-and-examples}

- **流式传输审批**：`examples/agent_patterns/human_in_the_loop_stream.py` 展示了如何消费完 `stream_events()`，随后批准待处理的工具调用，再使用 `Runner.run_streamed(agent, state)` 恢复运行。
- **自定义拒绝文本**：`examples/agent_patterns/human_in_the_loop_custom_rejection.py` 展示了如何在拒绝审批请求时，将运行级的 `tool_error_formatter` 与单次调用的 `rejection_message` 覆盖消息结合使用。
- **智能体作为工具的审批**：`Agent.as_tool(..., needs_approval=...)` 将同一中断流程用于需要审核的委派任务。嵌套中断仍会出现在外层运行中，因此应恢复原始的顶层智能体，而不是嵌套智能体。
- **本地 shell 和 apply_patch 工具**：`ShellTool` 和 `ApplyPatchTool` 也支持 `needs_approval`。使用 `state.approve(interruption)` 或 `state.reject(interruption)` 作出单次调用决定。`always_approve=True` 和 `always_reject=True` 选项会将决定持久化到 `RunContextWrapper` 和 `RunState` 中；使用这些选项前，请查看[审批范围警告](#how-the-approval-flow-works)。若要在回调中完成审批，请提供 `on_approval`；`examples/tools/shell.py` 演示了默认提示操作人员作出决定的交互式回调。若要自动拒绝尚无审批决定的 shell 调用，请在 `ShellTool` 上设置 `needs_approval=True` 和 `on_approval=lambda _context, _item: {"approve": False, "reason": "Disabled by policy"}`。如果希望由应用审核已暂停的运行，则应处理中断（请参阅 `examples/tools/shell_human_in_the_loop.py`）。托管 shell 环境不支持 `needs_approval` 或 `on_approval`；请参阅[工具指南](tools.md)。
- **本地 MCP 服务器**：在 `MCPServerStdio` / `MCPServerSse` / `MCPServerStreamableHttp` 上使用 `require_approval`，通过审批控制 MCP 工具调用（请参阅 `examples/mcp/get_all_mcp_tools_example/main.py` 和 `examples/mcp/tool_filter_example/main.py`）。
- **托管 MCP 服务器**：在 `HostedMCPTool` 上设置 `tool_config={"require_approval": "always"}`，强制启用人工介入；也可以提供 `on_approval_request` 来自动批准或拒绝（请参阅 `examples/hosted_mcp/human_in_the_loop.py` 和 `examples/hosted_mcp/on_approval.py`）。对于受信任的服务器，请使用 `"never"`（`examples/hosted_mcp/simple.py`）。
- **会话与记忆**：向 `Runner.run` 传入会话，可跨轮次保留对话历史；使用 `RunState`，可在恢复暂停的运行时保留审批决定。SQLite 和 OpenAI Conversations 的会话实现变体分别见 `examples/memory/memory_session_hitl_example.py` 和 `examples/memory/openai_session_hitl_example.py`。
- **Realtime 智能体**：Realtime 演示提供了 WebSocket 消息，通过 `RealtimeSession` 上的 `approve_tool_call` / `reject_tool_call` 批准或拒绝工具调用（服务端处理程序见 `examples/realtime/app/server.py`，API 接口见 [Realtime 指南](realtime/guide.md#tool-approvals)）。

## 定时恢复运行 {#resume-a-run-on-a-timer}

对于提醒功能，应用可以利用工具审批暂停运行，直到提醒到期。应用等待期间，工作进程可以退出。此模式无需[持久化推理](running_agents.md#persistent-reasoning)。

从仓库根目录运行[定时等待示例](https://github.com/openai/openai-agents-python/blob/main/examples/agent_patterns/scheduled_wait.py)。它使用脚本控制的模型和模拟时钟，因此不需要 API 密钥。

```bash
uv run python examples/agent_patterns/scheduled_wait.py
```

智能体请求等待六小时。两小时后，另一个工作进程读取已保存的唤醒时间，并打印 `4 hours left.` 用户表示已经查看了报告，因此工作进程取消提醒。

请将 `wait_for` 保留为此智能体唯一的工具。它需要审批。运行暂停后，调用 `schedule_wait(result.to_state(), now=...)`。如果是[流式运行](streaming.md#streaming-and-approvals)，请先读完整个流。

该示例检查是否恰好有一个待处理的 `wait_for` 调用、等待时长是否介于 1 到 86,400 秒之间，以及是否还有可用的模型轮次。将返回的 `ScheduledWait` 保存在服务端。其中包含序列化状态、工具调用 ID 和以 Unix 秒为单位的 `wake_at`。为 `wake_at` 设置定时器。

| 到达的事件 | 工作进程的操作 |
| --- | --- |
| 定时器提前触发 | 保留记录，并将定时器设为原定唤醒时间。不调用模型。 |
| 用户消息在唤醒时间之前到达 | 领取记录，拒绝等待，并将消息添加到状态中。 |
| 定时器在唤醒时间或之后触发，或消息在此时到达 | 领取记录，批准等待，并将收到的消息（如有）添加到状态中。 |

该示例使用内存字典。在生产环境中，请在同一事务内检查所有权并领取记录，确保只有一个工作进程可以恢复运行。在保存结果之前，请保留该记录。

向 `claim_wait()` 和 `prepare_resume()` 传入相同的时间和消息。只有领取该记录的工作进程才应调用 `prepare_resume()`。将返回的 `RunState` 传给运行器，并沿用原有的安全防护措施、钩子和会话。

如果安全防护措施拦截了提前到达的消息，会话中可能已记录了对等待调用的拒绝。重试前请[检查已保存的结果](#recovering-after-a-crash)。切勿批准已有结果的调用。

## 长时间等待的审批 {#long-running-approvals}

`RunState` 支持持久化。使用 `state.to_json()` 或 `state.to_string()` 将待处理工作保存到数据库或队列中，稍后再使用 `RunState.from_json(...)` 或 `RunState.from_string(...)` 重建。

### 审批状态的服务端存储 {#keep-approval-state-on-the-server}

序列化的 `RunState` 包含执行状态，包括审批决定、待处理的工具调用和工具实参。SDK 会恢复这些状态；`RunState.from_json()` 和 `RunState.from_string()` 不会验证快照的真实性，也不会验证提交者的身份。只对来自受信任存储的快照，或应用已验证其完整性和归属的快照执行反序列化。架构校验或工具调用指纹无法验证快照的真实性。

对于浏览器或移动端审批界面，请将完整快照保存在由应用控制的服务端存储中。只向审批人发送其有权查看的工具详情，以及用于标识待审批项的不透明标识符。将工具名称和实参视为不可信的展示内容，并在渲染 HTML 时对其进行转义。

服务端收到决定后，必须：

1. 使用应用的会话或身份验证中间件验证审批人的身份。不要从审批请求正文中获取审批人的身份。
2. 确认审批人有权处理已存储的运行和所选的待审批调用。持有运行 ID 或决定 ID 并不意味着拥有相应权限。
3. 根据服务端存储的待审批请求，验证提交的决定标识符和布尔型决定。加载由服务端持有的快照，使用 `state.get_interruptions()` 获取待处理项；不要接受客户端提供的替代工具调用、实参、审批记录或序列化状态。
4. 将 `state.approve(...)` 或 `state.reject(...)` 应用于这些由服务端持有的条目，然后恢复运行。通过存储协调每个待审批请求的消费，确保并发提交或重放提交不会导致同一快照被恢复两次。使用共享存储时，应在开始恢复执行前，以原子方式完成带所有权检查的状态转换。

[服务端审批示例](https://github.com/openai/openai-agents-python/blob/main/examples/agent_patterns/human_in_the_loop_server.py)使用模拟的 CLI 客户端和限定在单进程、单事件循环内的存储来演示此模式。它要求对批次中的每个待审批调用都作出决定。示例在反序列化和恢复执行前就将请求标记为已消费，因此即使失败或取消，请求也会被消费。生产应用必须实现身份验证、请求防护、存储保留策略，以及在重试前核对工具副作用的恢复机制；本示例并非可直接部署的 HTTP 服务。

将 `context` 替换为 `context_override`、设置 `strict_context=True`，或仅移除序列化的审批记录，都无法使不可信的快照变得安全。其他字段仍会控制恢复后的执行。如果应用经由客户端传输完整快照，则必须在反序列化前验证快照的完整性、将其绑定到获授权的用户和相应运行，并防止重放。此类验证不会加密快照，也不会向客户端隐藏其内容。

### 崩溃后的恢复 {#recovering-after-a-crash}

审批允许工具调用执行，但不保证恰好执行一次。如果工具执行了外部操作，而进程在应用保存更新后的运行状态之前停止，那么从较早的已批准快照恢复时，工具可能再次执行。例如，付款可能已经完成，但保存的快照中没有付款结果的记录。

对于会产生重大副作用的工具，应用应为每个逻辑操作分配稳定的幂等键，并将该键传给能够以原子方式防止重复产生副作用的目标系统。重试时应复用同一个键和相同的操作参数，并遵守目标系统的键保留期限与重试规则。仅靠审批决定或本地完成标记，无法让外部操作和运行状态的保存成为一个原子操作。

如果目标系统不支持幂等性，或其幂等保障已失效，请在重试前与目标系统核对操作结果。普通查询未返回结果，并不能证明重试是安全的：读取可能有延迟，先前的请求也可能仍会完成。只有在权威核对确认先前的任何尝试均未执行且也不可能再执行该操作后，才可重试。如果结果仍不确定，应用应将其记录为未知，并避免自动重放。

### 序列化选项 {#serialization-options}

常用的序列化选项：

- `context_serializer`：自定义非映射类型的上下文对象的序列化方式。
- `context_deserializer`：使用 `RunState.from_json(...)` 或 `RunState.from_string(...)` 加载状态时，重建非映射类型的上下文对象。
- `strict_context=True`：除非上下文已是映射类型，或提供了 `context_serializer`，否则序列化失败；除非上下文已是映射类型，或提供了 `context_deserializer`，否则反序列化失败。
- `context_override`：加载状态时替换序列化的上下文。如果不想恢复原始上下文对象，可以使用此选项，但它不会从已经序列化的载荷中移除该上下文。
- `include_tracing_api_key=True`：如果需要恢复后的工作继续使用相同的凭据导出追踪记录，可将追踪 API 密钥包含在序列化的追踪载荷中。

序列化的运行状态包含应用上下文，以及由 SDK 管理的运行时元数据，例如审批决定、用量、已序列化的 `tool_input`、作为工具使用的嵌套智能体的恢复信息、追踪元数据和服务端管理的对话设置。如果计划存储或传输序列化状态，请将 `RunContextWrapper.context` 视为持久化数据。除非明确希望密钥等机密信息随状态一同保存或传输，否则不要将其放入其中。

## 待处理任务的版本管理 {#versioning-pending-tasks}

如果审批可能等待较长时间，请在保存序列化状态的同时记录智能体定义或 SDK 的版本标记。这样，当模型、提示词或工具定义发生变化时，就可以将反序列化交给匹配的代码路径处理，以避免不兼容。

包含模型检查点、轮次决定、提供商计时记录或已保存的推理强度更新的快照，需要由能够读取 `RunState` 架构 `1.29` 的工作进程处理。当嵌套运行需要该架构时，也同样适用。较旧的工作进程会拒绝该快照。

滚动升级期间，请先更新读取检查点的工作进程，再启用新的写入端；也可以将检查点路由到兼容的工作进程。例如，SDK `0.26.2` 可以从 `0.26.1` 读取架构 `1.22`，但每次使用 `0.26.2` 保存时，都会写入架构 `1.26`，即使只是加载并重新保存较旧的检查点，未更改任何审批决定。如果回滚到 `0.26.1`，这些工作进程将无法从新保存的检查点恢复运行。