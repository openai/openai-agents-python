---
search:
  exclude: true
---
# 安全防护措施

安全防护措施可用于检查和验证用户输入及智能体输出。例如，假设你有一个智能体，使用能力很强（因而速度较慢、成本较高）的模型来处理客户请求。你不希望恶意用户让该模型帮他们做数学作业，因此可以使用速度快、成本低的模型来执行安全防护措施。如果检测到恶意使用，安全防护措施可以立即抛出错误，从而节省时间和成本。阻塞执行可确保高成本模型不会启动；并行执行时，高成本模型可能在安全防护措施完成检查前就已启动。详情请参阅下文的“执行模式”。

安全防护措施分为两类：

1. 输入安全防护措施检查用户的初始输入，也可以检查任务转移后的输入。
2. 输出安全防护措施检查智能体的最终输出。

## 工作流边界 {#workflow-boundaries}

安全防护措施可以附加到智能体和工具，但它们在工作流中的执行时机各不相同：

-   **输入安全防护措施**默认只对第一个智能体运行。你也可以[在每次任务转移后检查目标智能体的输入](#input-guardrails-after-a-handoff)。
-   **输出安全防护措施**只对生成最终输出的智能体运行。
-   **工具安全防护措施**在每次调用受保护的函数工具时运行；如果本地MCP服务器配置了安全防护措施，其工具也适用。输入安全防护措施在工具执行前运行，输出安全防护措施在工具执行后运行。

如果工作流包含管理智能体、任务转移或受委派的专用智能体，而你需要在每次调用自定义函数工具之前和/或之后进行检查，请使用工具安全防护措施，而不要仅依赖智能体级输入和输出安全防护措施。

## 输入安全防护措施 {#input-guardrails}

安全防护措施可以直接调用外部分类器，无须运行另一个智能体。有关直接使用OpenAI Decisions客户端的示例，请参阅 [Decisions API](models/index.md#decisions-api)。

输入安全防护措施分 3 步运行：

1. 首先，安全防护措施接收与传给智能体相同的输入。
2. 然后，安全防护措施函数运行并生成 [`GuardrailFunctionOutput`][agents.guardrail.GuardrailFunctionOutput]，随后将其封装在 [`InputGuardrailResult`][agents.guardrail.InputGuardrailResult] 中。
3. 最后，检查 [`.tripwire_triggered`][agents.guardrail.GuardrailFunctionOutput.tripwire_triggered] 是否为 true。如果为 true，则抛出 [`InputGuardrailTripwireTriggered`][agents.exceptions.InputGuardrailTripwireTriggered] 异常，以便你适当地回复用户或处理该异常。

### 执行模式 {#execution-modes}

对于初始输入，安全防护措施支持两种执行模式：

- **并行执行**（默认，`run_in_parallel=True`）：安全防护措施与智能体并发运行。由于两者同时启动，延迟最低。但如果安全防护措施触发了中止条件，智能体在被取消前可能已经消耗了 token 并执行了工具。

- **阻塞执行**（`run_in_parallel=False`）：安全防护措施在智能体启动*之前*运行完毕。如果安全防护措施触发了中止条件，智能体不会执行，因此不会消耗 token 或执行工具。这种模式适合用来降低成本，或避免工具调用可能产生的副作用。

输入安全防护措施可能在返回判定结果之前就失败。例如，它调用的服务可能返回 HTTP 500。运行器可能会将客户端异常向上传播。只捕获 `InputGuardrailTripwireTriggered` 能处理拒绝，但捕获不到这类错误。

对于[流式传输运行](streaming.md#choose-what-to-show-users)，请在使用 `async for` 遍历 `result.stream_events()` 的循环外围处理错误。使用并行安全防护措施时，检查失败前可能已经收到文本。对于必须在主智能体启动前通过的检查，请设置 `run_in_parallel=False`。检查本身仍可能失败。

如果向运行器传入[会话](sessions/index.md)，即使输入安全防护措施拒绝了用户输入，默认也会保存该输入。无论采用哪种执行模式，也无论是否使用流式传输，均是如此。后续使用同一会话运行时，被拒绝的输入可能会发送给模型。要避免此类输入进入会话历史记录，请在应用中先进行检查，仅在检查通过后调用运行器。

### 任务转移后的输入安全防护措施 {#input-guardrails-after-a-handoff}

要检查每个目标智能体收到的输入，请为这些智能体附加 `input_guardrails`，并将 `RunConfig(run_handoff_input_guardrails=True)` 传给运行器。每次任务转移后，运行器都会等待目标智能体的检查通过，再发起该智能体的首次模型调用，即使安全防护措施配置了 `run_in_parallel=True` 也是如此。运行器不会重复执行 `RunConfig.input_guardrails`。

触发中止条件会阻止目标智能体调用模型。但源智能体上的工具、任务转移回调和目标智能体的初始化步骤可能已经执行。

使用本地历史记录时，检查会收到经过任务转移过滤器和模型输入过滤器处理后的输入项。使用新建的 `auto_previous_response_id=True` 链时，检查还会收到同一次运行中更早的条目，例如已发送到服务器的工具结果。运行器无法检查自定义模型提供的额外上下文。

运行器不会获取服务器端历史记录。如果使用 `conversation_id`、提供初始 `previous_response_id`，或从服务器管理的历史记录恢复运行，启用了安全防护措施的任务转移会抛出 `UserError`。如果将此选项与服务器管理的历史记录及 `call_model_input_filter` 一起使用，则会在运行开始前抛出 `UserError`。有关输入和历史记录的其他限制，请参阅 [`RunConfig.run_handoff_input_guardrails`][agents.run.RunConfig.run_handoff_input_guardrails]。

对于因等待审批而暂停的运行，请使用本地历史记录，并从运行开始时启用该选项，在每次恢复时也保持启用。如果恢复时未启用该选项，运行器会抛出 `UserError`。请启用该选项，然后使用同一个 `RunState` 重试。如果在受安全防护措施保护的任务转移期间、目标智能体首次成功收到模型响应之前创建了检查点，则无法从该检查点恢复。

## 输出安全防护措施 {#output-guardrails}

输出安全防护措施分 3 步运行：

1. 首先，安全防护措施接收智能体生成的输出。
2. 然后，安全防护措施函数运行并生成 [`GuardrailFunctionOutput`][agents.guardrail.GuardrailFunctionOutput]，随后将其封装在 [`OutputGuardrailResult`][agents.guardrail.OutputGuardrailResult] 中。
3. 最后，检查 [`.tripwire_triggered`][agents.guardrail.GuardrailFunctionOutput.tripwire_triggered] 是否为 true。如果为 true，则抛出 [`OutputGuardrailTripwireTriggered`][agents.exceptions.OutputGuardrailTripwireTriggered] 异常，以便你适当地回复用户或处理该异常。

!!! Note

    输出安全防护措施用于检查智能体的最终输出，因此只有当该智能体是*最后一个*智能体时，其输出安全防护措施才会运行。与输入安全防护措施类似，这样设计是因为安全防护措施通常与具体智能体相关：不同的智能体会运行不同的安全防护措施，因此将相关代码放在一起更便于阅读。

    输出安全防护措施始终在智能体执行完毕后运行，因此不支持 `run_in_parallel` 参数。

输出安全防护措施触发中止条件与安全防护措施函数抛出异常时，会话的行为不同。触发中止条件会拒绝候选最终输出。触发时，运行器会要求配置的会话持久化已完成的工具调用项和工具输出项，以及重放这些调用所需的推理上下文，但不保存被拒绝的候选最终输出。流式传输运行和非流式传输运行均适用此规则。如果安全防护措施函数没有返回触发中止的结果，而是抛出异常，运行器会将判定视为未知，并在向上传播该异常之前，要求配置的会话持久化最后一轮中已完成的条目。如果会话写入也失败，则优先抛出会话写入错误。流式传输运行与非流式传输运行的持久化顺序相同，并从 `stream_events()` 抛出最终异常。如果在输出安全防护措施运行期间调用 [`RunResultStreaming.cancel()`][agents.result.RunResultStreaming.cancel] 立即取消，则会取消正在执行的安全防护措施，且不会开始将最后一轮写入会话。

作为最终输出的函数工具结果需要额外处理，因为在智能体级输出安全防护措施检查该值之前，工具已经执行完毕。当 [`Agent.tool_use_behavior`][agents.agent.Agent.tool_use_behavior] 将该工具结果作为最终输出，而输出安全防护措施触发中止条件并拒绝该输出时，SDK 仅在可以使用已验证字段重建函数调用及其输出时，才会保留这对可重放的条目。保留的 `function_call_output` 负载会被替换为默认文本 `"Output withheld by an output guardrail."`；原始工具输出负载不会保留在会话、`RunState`、流式传输结果状态或沙盒内存输入中。SDK 仍会保留重放所需的、经过验证的函数调用元数据，包括函数参数，因此这些元数据可能包含也曾出现在被拒绝输出中的数据。当前响应中的 [`OutputGuardrailResult`][agents.guardrail.OutputGuardrailResult] 对象也会用确定后的占位文本替换 `agent_output`，并清空 `output_info`。当前响应中的 [`ToolOutputGuardrailResult`][agents.tool_guardrails.ToolOutputGuardrailResult] 对象会保留允许或拒绝的行为类型，但会用相同的占位文本替换承载数据的 `output_info` 和拒绝消息。先前已接受的轮次和安全防护措施结果保持不变。如果响应包含推理内容或采用 SDK 无法安全清理的其他结构，SDK 会丢弃当前响应的整个后缀，而不会保留被拒绝的输出负载。安全防护措施函数抛出异常时，并未返回拒绝判定，因此，以工具结果作为最终输出的完整轮次会遵循上文所述的异常持久化规则。

如果应用需要使用其他不含数据的占位文本，请将 [`RunConfig.output_guardrail_blocked_message`][agents.run.RunConfig.output_guardrail_blocked_message] 设置为非空字符串或同步格式化函数。格式化函数会收到 [`OutputGuardrailBlockedMessageArgs`][agents.run.OutputGuardrailBlockedMessageArgs]，其中包含 SDK 的默认文本、安全防护措施名称、智能体和当前运行上下文。它不会收到被拒绝的工具输出或安全防护措施的 `output_info`。凡是 SDK 保留经清理的、以工具结果作为最终输出的轮次，返回的文本都会随之持久化和重放。因此，请确保文本不含敏感数据，也不要从运行上下文中复制秘密信息。如果格式化函数抛出异常、返回 `None`、返回空值或非字符串值，或者返回可等待对象，SDK 会使用默认占位文本。构造 `RunConfig` 时，不接受异步格式化函数。

```python
from agents import OutputGuardrailBlockedMessageArgs, RunConfig


def blocked_message(args: OutputGuardrailBlockedMessageArgs[dict[str, str]]) -> str:
    return f"Output blocked by policy: {args.guardrail_name}."


run_config = RunConfig(output_guardrail_blocked_message=blocked_message)
```

## 工具安全防护措施 {#tool-guardrails}

工具安全防护措施封装 **`FunctionTool` 实例**，让你可以在工具执行前后验证或阻止相关调用。它们配置在工具本身上，每次调用该工具时都会运行。

- 工具输入安全防护措施在工具执行前运行，可以跳过调用、用消息替换输出，或触发中止条件。
- 工具输出安全防护措施在工具执行后运行，可以替换输出或触发中止条件。
- 如果函数工具需要审批，工具输入安全防护措施通常会在审批通过后、工具执行前立即运行。如果希望在发出等待审批的中断信号之前运行这些输入检查，请将 [`RunConfig.tool_execution`][agents.run.RunConfig.tool_execution] 设置为 [`ToolExecutionConfig(pre_approval_tool_input_guardrails=True)`][agents.run.ToolExecutionConfig]。通过审批前检查的调用，仍会在审批通过之后、工具执行之前再次接受检查。
- 工具安全防护措施使用 `FunctionTool` 执行管道。你可以将其直接附加到使用 `tool` 或 [`function_tool`][agents.tool.function_tool] 创建的自定义工具上。你也可以在本地MCP服务器上设置 `tool_input_guardrails` 和 `tool_output_guardrails`，SDK 会将这两个列表附加到该服务器公开的每个工具上。任务转移通过 SDK 的任务转移管道运行，而不经过函数工具管道，因此工具安全防护措施不适用于任务转移调用本身。托管工具（`WebSearchTool`、`FileSearchTool`、`HostedMCPTool`、`CodeInterpreterTool`、`ImageGenerationTool`）和内置执行工具（`ComputerTool`、`ShellTool`、`ApplyPatchTool`、`LocalShellTool`）不使用此安全防护管道，而 [`Agent.as_tool()`][agents.agent.Agent.as_tool] 目前也未直接提供工具安全防护措施的配置选项。有关本地MCP配置，请参阅 [MCP服务器工具安全防护措施](mcp.md#tool-guardrails)。

详情请参阅下面的代码片段。

## 中止条件 {#tripwires}

如果智能体的输入或输出未通过安全防护检查，安全防护措施可以通过触发中止条件来发出信号。运行器会立即抛出 `InputGuardrailTripwireTriggered` 或 `OutputGuardrailTripwireTriggered` 异常，并停止智能体执行。工具安全防护措施使用对应的 `ToolInputGuardrailTripwireTriggered` 和 `ToolOutputGuardrailTripwireTriggered` 异常。

对于智能体级中止条件，异常的 `guardrail_result` 标识触发中止的安全防护措施。对于运行器因输入检查触发中止条件而抛出的异常，`exception.run_data.input_guardrail_results` 包含运行停止前所有已完成的输入安全防护措施结果，包括触发中止的结果。输出检查触发中止条件时，可以通过 `exception.run_data.output_guardrail_results` 获取相应的累积结果。

工具安全防护措施触发中止条件时，相应的异常会直接公开触发中止的 `guardrail` 和 `output`。这些异常的 `run_data.tool_input_guardrail_results` 和 `run_data.tool_output_guardrail_results` 列表保留了从失败前已完成的轮次中累积的结果；触发中止的结果可通过异常的 `output` 获取。对于由运行器管理的其他失败，例如 `MaxTurnsExceeded`，这些列表也会保留已完成的工具安全防护措施结果。`stream_events()` 抛出异常后，流式传输结果会公开相同的智能体和工具安全防护措施累积结果列表。如果异常是在运行器管理的执行路径之外抛出的，`run_data` 可能为 `None`。

## 安全防护措施的实现 {#implementing-a-guardrail}

你需要提供一个函数，用于接收输入并返回 [`GuardrailFunctionOutput`][agents.guardrail.GuardrailFunctionOutput]。在本示例中，我们将在该函数内部运行一个智能体来完成检查。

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

1. 我们将在安全防护措施函数中使用这个智能体。
2. 这是接收智能体输入和上下文并返回结果的安全防护措施函数。
3. 我们可以在安全防护措施结果中附加额外信息。
4. 这是定义工作流的实际智能体。

输出安全防护措施的实现方式类似。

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

1. 这是实际智能体的输出类型。
2. 这是安全防护措施的输出类型。
3. 这是接收智能体输出并返回结果的安全防护措施函数。
4. 这是定义工作流的实际智能体。

最后，下面是工具安全防护措施的代码示例。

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