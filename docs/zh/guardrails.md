---
search:
  exclude: true
---
# 安全防护措施

安全防护措施可用于检查和验证用户输入和智能体输出。例如，假设你有一个智能体，使用能力很强（因此速度较慢、成本较高）的模型来处理客户请求。你不会希望恶意用户要求模型帮他们做数学作业。因此，你可以使用速度快、成本低的模型运行安全防护措施。如果安全防护措施检测到恶意使用，就可以立即引发错误，节省时间和成本。阻塞执行可确保高成本模型不会启动；并行执行时，高成本模型可能在安全防护措施完成检查前就已启动。详情请参阅下文的"执行模式"。

安全防护措施有两种：

1. 输入安全防护措施检查初始输入，以及你在恢复运行前暂存的任何新输入。你也可以启用任务转移后的检查。
2. 输出安全防护措施在运行器接受智能体给出的候选答案前对其进行检查。

## 工作流边界 {#workflow-boundaries}

以下默认行为适用于仅包含一个用户请求的运行。[运行期间的后续消息](#input-guardrails-for-live-messages)可能触发其他智能体的检查。

- **输入安全防护措施**：起始智能体的输入安全防护措施检查初始输入。当前智能体的安全防护措施检查[恢复运行前添加的输入](results.md#add-input-before-resuming)。你也可以[在每次任务转移后检查目标智能体的输入](#input-guardrails-after-a-handoff)。
- **输出安全防护措施**：由生成候选答案的智能体检查该答案。
- **工具安全防护措施**：每次调用受保护的函数工具时都会运行，包括已在服务器上配置安全防护措施的本地MCP工具。输入安全防护措施在工具执行前运行，输出安全防护措施在工具执行后运行。

如果工作流涉及管理智能体、任务转移或受委派的专门智能体，且你需要在每次调用自定义函数工具之前和/或之后进行检查，请使用工具安全防护措施，而不要仅依赖智能体级的输入和输出安全防护措施。

## 输入安全防护措施 {#input-guardrails}

安全防护措施可以直接调用外部分类器，无需运行另一个智能体。有关使用原生OpenAI Decisions客户端的示例，请参阅[Decisions API](models/index.md#decisions-api)。

输入安全防护措施分 3 步运行：

1. 安全防护措施接收初始输入、一批新输入，或任务转移后目标智能体的输入。
2. 接着，安全防护函数运行并生成一个 [`GuardrailFunctionOutput`][agents.guardrail.GuardrailFunctionOutput]，随后将其包装在一个 [`InputGuardrailResult`][agents.guardrail.InputGuardrailResult] 中。
3. 最后，检查 [`.tripwire_triggered`][agents.guardrail.GuardrailFunctionOutput.tripwire_triggered] 是否为真。如果为真，则引发 [`InputGuardrailTripwireTriggered`][agents.exceptions.InputGuardrailTripwireTriggered] 异常，以便你适当地回应用户或处理该异常。

使用 `RunState.add_input()` 在恢复运行前暂存新输入。在下一次模型调用前，运行器会等待当前智能体和 `RunConfig` 上的输入安全防护措施完成检查。如果你只[延长推理截止时间](running_agents.md#resume-in-another-process)，这些安全防护措施会收到一个仅含一项 `configuration_update` 的列表。要求提供用户消息的安全防护措施会阻止这次延期。

### 执行模式 {#execution-modes}

对于初始输入，安全防护措施支持两种执行模式：

- **并行执行**（默认，`run_in_parallel=True`）：安全防护措施与智能体同时运行。由于两者同时启动，这种模式的延迟最低。不过，如果安全防护措施触发熔断，智能体在被取消前可能已经消耗了 token 并执行了工具。

- **阻塞执行**（`run_in_parallel=False`）：安全防护措施在智能体启动**之前**运行并完成检查。如果安全防护措施触发熔断，智能体便不会执行，从而避免消耗 token 或执行工具。这种模式适合优化成本，以及避免工具调用可能产生的副作用。

输入安全防护措施可能在返回判定结果前失败。例如，它调用的服务可能返回 HTTP 500。运行器可能会向上传播客户端的异常。仅捕获 `InputGuardrailTripwireTriggered` 可以处理输入被拒绝的情况，但无法捕获这类错误。

对于[流式传输运行](streaming.md#choose-what-to-show-users)，请在遍历 `result.stream_events()` 的 `async for` 循环外围处理错误。使用并行安全防护措施时，你可能会在检查失败前收到文本。如果某项检查必须在主智能体启动前通过，请为该检查设置 `run_in_parallel=False`。检查本身仍可能失败。

如果向运行器传入一个[会话](sessions/index.md)，即使输入安全防护措施拒绝了初始用户输入，运行器默认也会保存它。两种执行模式均如此，无论是否使用流式传输。后续使用同一会话运行时，仍可能将该输入发送给模型。若要避免将该输入写入会话历史记录，请在调用运行器前在应用中检查输入。

对于在 `RunState` 上暂存的输入，运行器会先检查这批新输入，再将其保存到会话中。如果这些检查失败，请在重试前[检查暂存的输入](results.md#add-input-before-resuming)。后续的任务转移检查可能在这批输入已保存到会话后阻止模型调用。

### 任务转移后的输入安全防护措施 {#input-guardrails-after-a-handoff}

若要检查每个目标智能体收到的内容，请为这些智能体添加 `input_guardrails`，并向运行器传入 `RunConfig(run_handoff_input_guardrails=True)`。每次任务转移后，运行器都会等待目标智能体通过检查，再发起该智能体的首次模型调用，即使安全防护措施配置了 `run_in_parallel=True` 也是如此。此任务转移检查不会重复执行 `RunConfig.input_guardrails`。

触发熔断会阻止目标智能体的模型调用。此时，源智能体上的工具、任务转移回调和目标智能体的初始化流程可能已经运行。

使用本地历史记录时，检查接收的是经过任务转移过滤器和模型输入过滤器处理后的输入项。使用新的 `auto_previous_response_id=True` 链时，检查还会涵盖同一次运行中较早的项目，例如已经发送到服务器的工具结果。运行器无法检查自定义模型提供的额外上下文。

运行器不会获取服务器历史记录。如果使用 `conversation_id`、提供初始 `previous_response_id`，或从服务器管理的历史记录恢复运行，启用检查的任务转移会引发 `UserError`。如果同时使用此选项、服务器管理的历史记录和 `call_model_input_filter`，则会在运行开始前引发 `UserError`。有关输入和历史记录的其他限制，请参阅 [`RunConfig.run_handoff_input_guardrails`][agents.run.RunConfig.run_handoff_input_guardrails]。

对于因等待审批而暂停的运行，请使用本地历史记录，并在运行开始时和每次恢复时都启用此选项。如果恢复时未启用该选项，运行器会引发 `UserError`。请启用该选项后，使用同一个 `RunState` 重试。如果在启用检查的任务转移期间，目标智能体的模型尚未成功返回首次响应，则此时创建的检查点无法用于恢复运行。

### 实时消息的输入安全防护措施 {#input-guardrails-for-live-messages}

当前智能体会检查[实时消息](running_agents.md#send-input-to-an-active-run)。任务转移后，接收智能体可能会对同一条消息检查两次。

1. 运行器使用当前智能体和 `RunConfig` 上的输入安全防护措施检查这批新消息。即使在 `run_handoff_input_guardrails=False` 的情况下，这些检查也会运行。如果这批消息被拒绝，实时消息会留在队列中。
2. 如果启用[任务转移检查](#input-guardrails-after-a-handoff)，接收智能体还会在首次调用模型前检查其完整输入。如果这项检查失败，队列可能已经清空，而会话中可能已有这些消息。

发送替代消息前，请先[确认消息所在的位置](results.md#add-input-before-resuming)。

## 输出安全防护措施 {#output-guardrails}

使用[实时输入](running_agents.md#send-input-to-an-active-run)时，后续消息可以在智能体给出答案后开启新的轮次。每个生成候选答案的智能体都会运行自己的输出安全防护措施。例如，如果后续消息引发任务转移，运行器可以先检查第一个智能体的答案，再检查接收智能体的答案。

输出安全防护措施分 3 步运行：

1. 首先，安全防护措施接收智能体生成的输出。
2. 接着，安全防护函数运行并生成一个 [`GuardrailFunctionOutput`][agents.guardrail.GuardrailFunctionOutput]，随后将其包装在一个 [`OutputGuardrailResult`][agents.guardrail.OutputGuardrailResult] 中。
3. 最后，检查 [`.tripwire_triggered`][agents.guardrail.GuardrailFunctionOutput.tripwire_triggered] 是否为真。如果为真，则引发 [`OutputGuardrailTripwireTriggered`][agents.exceptions.OutputGuardrailTripwireTriggered] 异常，以便你适当地回应用户或处理该异常。

!!! Note

    结束钩子和输出安全防护措施可能运行多次。请等待 `Runner.run()` 返回，或在消费完 `result.stream_events()` 后，再发布[最终输出](results.md#final-output)。

    输出安全防护措施始终在智能体执行完成后运行，因此不支持 `run_in_parallel` 参数。

输出安全防护措施触发熔断与安全防护函数引发异常时，会话的行为不同。熔断会拒绝候选最终输出。触发熔断时，运行器会要求已配置的会话持久化已完成的工具调用项和工具输出项，以及重放这些调用所需的所有推理上下文，但不会保存被拒绝的候选最终输出。无论是否使用流式传输，运行器都会应用此熔断规则。如果安全防护函数引发异常，而不是返回熔断结果，运行器会将判定视为未知，并在抛出安全防护措施的异常前，要求已配置的会话持久化最终轮次中已完成的项目。如果此次会话写入也失败，则优先抛出会话写入错误。流式传输运行与非流式传输运行采用相同的持久化顺序，并从 `stream_events()` 抛出最终异常。如果在输出安全防护措施运行期间立即调用 [`RunResultStreaming.cancel()`][agents.result.RunResultStreaming.cancel]，则会取消正在运行的安全防护措施，并且不会开始写入最终轮次的会话数据。

用作最终输出的函数工具结果需要额外处理，因为智能体级输出安全防护措施检查该值时，工具已经执行完毕。当 [`Agent.tool_use_behavior`][agents.agent.Agent.tool_use_behavior] 将该工具结果用作最终输出，且输出安全防护措施触发熔断并拒绝该结果时，SDK 只有在能根据已验证的字段重建函数调用和输出对的情况下，才会保留这对可重放的数据。保留的 `function_call_output` 载荷会替换为默认文本 `"Output withheld by an output guardrail."`；原始工具输出载荷不会保留在会话、`RunState`、流式传输结果状态或沙盒内存输入中。SDK 仍会保留重放所需且已验证的函数调用元数据，包括函数参数，因此这些元数据可能包含也曾出现在被拒绝输出中的数据。当前响应中的 [`OutputGuardrailResult`][agents.guardrail.OutputGuardrailResult] 对象也会使用最终确定的占位文本替换 `agent_output`，并清空 `output_info`。当前响应中的 [`ToolOutputGuardrailResult`][agents.tool_guardrails.ToolOutputGuardrailResult] 对象会保留允许或拒绝的行为类型，但会使用相同的占位文本替换包含载荷的 `output_info` 和拒绝消息。此前已接受的轮次和安全防护结果保持不变。如果响应包含推理内容，或采用 SDK 无法安全清理的其他结构，SDK 会丢弃当前响应对应的整个后缀，而不是保留被拒绝的输出载荷。安全防护函数引发异常时，并未返回拒绝判定，因此以工具结果作为最终输出的已完成轮次会遵循上述异常持久化行为。

如果应用需要其他不含数据的占位文本，请将 [`RunConfig.output_guardrail_blocked_message`][agents.run.RunConfig.output_guardrail_blocked_message] 设置为非空字符串或同步格式化函数。格式化函数接收 [`OutputGuardrailBlockedMessageArgs`][agents.run.OutputGuardrailBlockedMessageArgs]，其中包含 SDK 默认文本、安全防护措施的名称、智能体和当前运行上下文。它不会收到被拒绝的工具输出或安全防护措施的 `output_info`。凡是 SDK 保留清理后的最终工具轮次的地方，都会持久化并重放返回的文本，因此请勿在其中包含敏感数据，也不要从运行上下文复制机密信息。如果格式化函数引发异常、返回 `None`、返回空值或非字符串值，或者返回可等待对象，SDK 会使用默认占位文本。构造 `RunConfig` 时，异步格式化函数会被拒绝。

```python
from agents import OutputGuardrailBlockedMessageArgs, RunConfig


def blocked_message(args: OutputGuardrailBlockedMessageArgs[dict[str, str]]) -> str:
    return f"Output blocked by policy: {args.guardrail_name}."


run_config = RunConfig(output_guardrail_blocked_message=blocked_message)
```

## 工具安全防护措施 {#tool-guardrails}

工具安全防护措施封装 **`FunctionTool` 实例**，使你能够在执行前后验证或阻止对这些工具的调用。它们在工具本身上配置，并在每次调用该工具时运行。

- 工具输入安全防护措施在工具执行前运行，可以跳过调用、用消息替换输出，或触发熔断。
- 工具输出安全防护措施在工具执行后运行，可以替换输出或触发熔断。
- 如果函数工具需要审批，工具输入安全防护措施通常在获批后、即将执行前运行。如果希望在发出等待审批的中断之前运行这些输入检查，请将 [`RunConfig.tool_execution`][agents.run.RunConfig.tool_execution] 设置为 [`ToolExecutionConfig(pre_approval_tool_input_guardrails=True)`][agents.run.ToolExecutionConfig]。通过审批前检查的调用仍会在获批后、工具执行前再次接受检查。
- 工具安全防护措施使用 `FunctionTool` 执行管道。你可以将它们直接添加到使用 `tool` 或 [`function_tool`][agents.tool.function_tool] 创建的自定义工具上。也可以在本地MCP服务器上设置 `tool_input_guardrails` 和 `tool_output_guardrails`；SDK 会将这两个列表附加到该服务器提供的每个工具上。任务转移通过 SDK 的任务转移管道而非函数工具管道运行，因此工具安全防护措施不适用于任务转移调用本身。托管工具（`WebSearchTool`、`FileSearchTool`、`HostedMCPTool`、`CodeInterpreterTool`、`ImageGenerationTool`）和内置执行工具（`ComputerTool`、`ShellTool`、`ApplyPatchTool`、`LocalShellTool`）不使用此安全防护管道，[`Agent.as_tool()`][agents.agent.Agent.as_tool] 目前也不直接提供工具安全防护选项。有关本地MCP配置，请参阅[MCP服务器的工具安全防护措施](mcp.md#tool-guardrails)。

详情请参阅下方的代码片段。

## 熔断机制 {#tripwires}

如果智能体的输入或输出未通过安全防护检查，安全防护措施可通过触发熔断来发出信号。运行器会立即引发 `InputGuardrailTripwireTriggered` 或 `OutputGuardrailTripwireTriggered` 异常，并停止智能体的执行。工具安全防护措施使用对应的 `ToolInputGuardrailTripwireTriggered` 和 `ToolOutputGuardrailTripwireTriggered` 异常。

对于智能体级熔断，异常的 `guardrail_result` 标识触发熔断的安全防护措施。如果运行器因输入检查触发熔断而引发异常，`exception.run_data.input_guardrail_results` 会包含运行停止前已完成的所有输入安全防护检查结果，包括触发熔断的结果。输出熔断则通过 `exception.run_data.output_guardrail_results` 提供相应的累计结果。

工具熔断异常则直接公开触发熔断的 `guardrail` 和 `output`。异常的 `run_data.tool_input_guardrail_results` 和 `run_data.tool_output_guardrail_results` 列表会保留故障发生前已完成轮次的累计结果；触发熔断的结果可通过异常的 `output` 获取。其他由运行器管理的故障（例如 `MaxTurnsExceeded`）也会在这些列表中保留已完成的工具安全防护检查结果。`stream_events()` 引发异常后，流式传输结果会公开相同的智能体和工具安全防护检查累计结果列表。如果异常是在运行器管理的执行路径之外引发的，`run_data` 可能为 `None`。

## 安全防护措施的实现 {#implementing-a-guardrail}

你需要提供一个接收输入并返回 [`GuardrailFunctionOutput`][agents.guardrail.GuardrailFunctionOutput] 的函数。在此示例中，我们将通过在函数内部运行一个智能体来实现。

```python
from pydantic import BaseModel
from agents import (
    Agent,
    GuardrailFunctionOutput,
    InputGuardrailTripwireTriggered,
    RunContextWrapper,
    Runner,
    TResponseInputItem,
)
from agents.decorators import input_guardrail


class MathHomeworkOutput(BaseModel):
    is_math_homework: bool
    reasoning: str


guardrail_agent = Agent(  # (1)!
    name="Guardrail check",
    instructions="Check if the user is asking you to do their math homework.",
    output_type=MathHomeworkOutput,
)


@input_guardrail
async def math_guardrail(  # (2)!
    ctx: RunContextWrapper[None], agent: Agent, input: str | list[TResponseInputItem]
) -> GuardrailFunctionOutput:
    result = await Runner.run(guardrail_agent, input, context=ctx.context)

    return GuardrailFunctionOutput(
        output_info=result.final_output,  # (3)!
        tripwire_triggered=result.final_output.is_math_homework,
    )


agent = Agent(  # (4)!
    name="Customer support agent",
    instructions="You are a customer support agent. You help customers with their questions.",
    input_guardrails=[math_guardrail],
)


async def main():
    # This should trip the guardrail
    try:
        await Runner.run(agent, "Hello, can you help me solve for x: 2x + 3 = 11?")
        print("Guardrail didn't trip - this is unexpected")

    except InputGuardrailTripwireTriggered:
        print("Math homework guardrail tripped")
```

1. 我们会在安全防护函数中使用这个智能体。
2. 这是安全防护函数，负责接收智能体的输入和上下文，并返回结果。
3. 我们可以在安全防护检查结果中附加额外信息。
4. 这是实际定义工作流的智能体。

输出安全防护措施的实现方式与此类似。

```python
from pydantic import BaseModel
from agents import (
    Agent,
    GuardrailFunctionOutput,
    OutputGuardrailTripwireTriggered,
    RunContextWrapper,
    Runner,
)
from agents.decorators import output_guardrail


class MessageOutput(BaseModel):  # (1)!
    response: str


class MathOutput(BaseModel):  # (2)!
    reasoning: str
    is_math: bool


guardrail_agent = Agent(
    name="Guardrail check",
    instructions="Check if the output includes any math.",
    output_type=MathOutput,
)


@output_guardrail
async def math_guardrail(  # (3)!
    ctx: RunContextWrapper, agent: Agent, output: MessageOutput
) -> GuardrailFunctionOutput:
    result = await Runner.run(guardrail_agent, output.response, context=ctx.context)

    return GuardrailFunctionOutput(
        output_info=result.final_output,
        tripwire_triggered=result.final_output.is_math,
    )


agent = Agent(  # (4)!
    name="Customer support agent",
    instructions="You are a customer support agent. You help customers with their questions.",
    output_guardrails=[math_guardrail],
    output_type=MessageOutput,
)


async def main():
    # This should trip the guardrail
    try:
        await Runner.run(agent, "Hello, can you help me solve for x: 2x + 3 = 11?")
        print("Guardrail didn't trip - this is unexpected")

    except OutputGuardrailTripwireTriggered:
        print("Math output guardrail tripped")
```

1. 这是实际定义工作流的智能体的输出类型。
2. 这是安全防护措施的输出类型。
3. 这是安全防护函数，负责接收智能体的输出并返回结果。
4. 这是实际定义工作流的智能体。

最后，下面是工具安全防护措施的示例。

```python
import json
from agents import (
    Agent,
    Runner,
    ToolGuardrailFunctionOutput,
)
from agents.decorators import tool, tool_input_guardrail, tool_output_guardrail


@tool_input_guardrail
def block_secrets(data):
    args = json.loads(data.context.tool_arguments or "{}")
    if "sk-" in json.dumps(args):
        return ToolGuardrailFunctionOutput.reject_content(
            "Remove secrets before calling this tool."
        )
    return ToolGuardrailFunctionOutput.allow()


@tool_output_guardrail
def redact_output(data):
    text = str(data.output or "")
    if "sk-" in text:
        return ToolGuardrailFunctionOutput.reject_content("Output contained sensitive data.")
    return ToolGuardrailFunctionOutput.allow()


@tool(
    tool_input_guardrails=[block_secrets],
    tool_output_guardrails=[redact_output],
)
def classify_text(text: str) -> str:
    """Classify text for internal routing."""
    return f"length:{len(text)}"


agent = Agent(name="Classifier", tools=[classify_text])
result = Runner.run_sync(agent, "hello world")
print(result.final_output)
```