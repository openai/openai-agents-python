---
search:
  exclude: true
---
# 任务转移

任务转移允许一个智能体将任务委派给另一个智能体。这在不同智能体各有所长的场景中尤为有用。例如，客服应用可以让不同的智能体分别处理订单状态查询、退款、常见问题等。

任务转移以工具的形式呈现给LLM。例如，如果可以将任务转移给名为 `Refund Agent` 的智能体，对应的工具就叫 `transfer_to_refund_agent`。

## 任务转移的创建 {#creating-a-handoff}

所有智能体都有一个 [`handoffs`][agents.agent.Agent.handoffs] 参数，可以直接接受 `Agent`，也可以接受用于自定义任务转移的 `Handoff` 对象。

如果直接传入 `Agent` 实例，则其 [`handoff_description`][agents.agent.Agent.handoff_description]（如果已设置）会附加到默认工具描述末尾。这样，无需编写完整的 `handoff()` 对象，就能提示模型何时选择这项任务转移。

可以使用Agents SDK提供的 [`handoff()`][agents.handoffs.handoff] 函数创建任务转移。该函数允许你指定接收任务的智能体，还可以选择设置覆盖项和输入过滤器。

### 基本用法 {#basic-usage}

以下是创建简单任务转移的方法：

```python
from agents import Agent, handoff

billing_agent = Agent(name="Billing agent")
refund_agent = Agent(name="Refund agent")

# (1)!
triage_agent = Agent(name="Triage agent", handoffs=[billing_agent, handoff(refund_agent)])
```

1. 可以直接使用智能体（如 `billing_agent` 所示），也可以使用 `handoff()` 函数。

### 使用 `handoff()` 函数自定义任务转移 {#customizing-handoffs-via-the-handoff-function}

[`handoff()`][agents.handoffs.handoff] 函数支持以下自定义选项。

-   `agent`：接收任务的智能体。
-   `tool_name_override`：默认使用 `Handoff.default_tool_name()` 函数，生成的名称为 `transfer_to_<agent_name>`。可以覆盖此名称。
-   `tool_description_override`：覆盖 `Handoff.default_tool_description()` 提供的默认工具描述。
-   `on_handoff`：调用任务转移时执行的回调函数。例如，在得知任务转移被调用时，可以立即开始获取数据。该函数接收智能体上下文，也可以接收LLM生成的输入。输入数据由 `input_type` 参数控制。
-   `input_type`：任务转移工具调用的参数架构。设置后，解析得到的数据会传给 `on_handoff`。
-   `input_filter`：用于过滤接收方智能体收到的输入。详见下文。
-   `is_enabled`：是否启用任务转移。可以是布尔值，也可以是返回布尔值的函数，以便在运行时动态启用或禁用任务转移。
-   `nest_handoff_history`：可选，用于针对单项任务转移覆盖 RunConfig 级别的 `nest_handoff_history` 设置。如果为 `None`，则使用当前运行配置中定义的值。

[`handoff()`][agents.handoffs.handoff] 辅助函数始终将控制权移交给你传入的特定 `agent`。如果有多个可能的接收方，请为每个接收方分别注册一项任务转移，由模型从中选择。只有在你自己的任务转移代码必须在调用时决定返回哪个智能体的情况下，才使用自定义的 [`Handoff`][agents.handoffs.Handoff]。

```python
from agents import Agent, handoff, RunContextWrapper


def on_handoff(ctx: RunContextWrapper[None]):
    print("Handoff called")


agent = Agent(name="My agent")

handoff_obj = handoff(
    agent=agent,
    on_handoff=on_handoff,
    tool_name_override="custom_handoff_tool",
    tool_description_override="Custom description",
)
```

## 任务转移输入 {#handoff-inputs}

在某些情况下，你希望LLM在调用任务转移时提供一些数据。例如，向"升级处理智能体"移交任务时，你可能希望模型提供升级原因，以便记录。

```python
from pydantic import BaseModel

from agents import Agent, handoff, RunContextWrapper


class EscalationData(BaseModel):
    reason: str


async def on_handoff(ctx: RunContextWrapper[None], input_data: EscalationData):
    print(f"Escalation agent called with reason: {input_data.reason}")


agent = Agent(name="Escalation agent")

handoff_obj = handoff(
    agent=agent,
    on_handoff=on_handoff,
    input_type=EscalationData,
)
```

`input_type` 描述任务转移工具调用本身的参数。SDK 将该架构作为任务转移工具的 `parameters` 提供给模型，在本地验证返回的 JSON，并将解析后的值传给 `on_handoff`。

SDK 在准备可用的任务转移时就会求值 `is_enabled`，此时模型还没有返回任务转移参数，因此无法用它对带参数的任务转移中的参数值进行授权检查。如果授权取决于解析后的字段，请在 `on_handoff` 开始时进行检查，确保此时应用尚未产生任何副作用。如果授权失败，请抛出异常，不要正常返回；`on_handoff` 正常返回后，SDK 会继续移交。工具输入安全防护措施适用于函数工具，不适用于任务转移。

这些参数不会替代接收方智能体的主要输入，也不会改变接收方。[`handoff()`][agents.handoffs.handoff] 辅助函数仍会将任务转移给你包装的特定智能体；除非通过 [`input_filter`][agents.handoffs.Handoff.input_filter] 或嵌套任务转移历史记录设置进行调整，否则接收方智能体仍会看到对话历史记录。

`input_type` 也独立于 [`RunContextWrapper.context`][agents.run_context.RunContextWrapper.context]。使用 `input_type` 传递模型在任务转移时决定的元数据，而不是本地已有的应用状态或依赖项。

### `input_type` 的适用场景 {#when-to-use-input_type}

当任务转移需要少量由模型生成的元数据时，例如 `reason`、`language`、`priority` 或 `summary`，请使用 `input_type`。例如，分流智能体可以在向退款智能体移交任务时附带 `{ "reason": "duplicate_charge", "priority": "high" }`，而 `on_handoff` 可以在退款智能体接手之前记录或持久化这些元数据。

如果目标不同，请选择其他机制：

-   将现有应用状态和依赖项放入 [`RunContextWrapper.context`][agents.run_context.RunContextWrapper.context]。请参阅[上下文指南](context.md)。
-   如果要改变接收方智能体看到的历史记录，请使用 [`input_filter`][agents.handoffs.Handoff.input_filter]、[`RunConfig.nest_handoff_history`][agents.run.RunConfig.nest_handoff_history] 或 [`RunConfig.handoff_history_mapper`][agents.run.RunConfig.handoff_history_mapper]。
-   如果有多个可能接收任务的专业智能体，请为每个接收方分别注册一项任务转移。`input_type` 可以为选中的任务转移添加元数据，但不能决定将任务分派给哪个接收方。
-   如果要向嵌套调用的专业智能体提供结构化输入，但不想移交对话，请优先使用 [`Agent.as_tool(parameters=...)`][agents.agent.Agent.as_tool]。请参阅[工具](tools.md#structured-input-for-tool-agents)。

## 输入过滤器 {#input-filters}

发生任务转移时，相当于新的智能体接管对话，并能看到此前的全部对话历史记录。如果要改变这一行为，可以设置 [`input_filter`][agents.handoffs.Handoff.input_filter]。输入过滤器是一个函数，它通过 [`HandoffInputData`][agents.handoffs.HandoffInputData] 接收现有输入，并且必须返回一个新的 `HandoffInputData`。

[`HandoffInputData`][agents.handoffs.HandoffInputData] 包含：

-   `input_history`：`Runner.run(...)` 开始前的输入历史记录。
-   `pre_handoff_items`：调用任务转移的智能体轮次开始前生成的条目。
-   `new_items`：当前轮次中生成的条目，包括任务转移调用和任务转移输出条目。
-   `input_items`：可选，用这些条目代替 `new_items` 转发给接收方智能体，从而在过滤模型输入的同时，保留 `new_items` 原样供流式传输和会话历史记录使用。
-   `run_context`：调用任务转移时处于活动状态的 [`RunContextWrapper`][agents.run_context.RunContextWrapper]。

嵌套任务转移历史记录是一项需要主动启用的 Beta 功能，在功能稳定之前默认禁用。启用 [`RunConfig.nest_handoff_history`][agents.run.RunConfig.nest_handoff_history] 后，运行器会将可摘要的历史记录压缩为按顺序排列的助手摘要片段，同时将需要无损保留的消息条目留在原位。每个生成的摘要片段都使用 `<CONVERSATION HISTORY>` 包装，后续任务转移会先将此前生成的片段展平，再重建按顺序排列的对话记录。会话、`RunState` 和 `RunResult.to_input_list()` 会精确追踪每条消息被移入 SDK 默认历史记录的具体实例，以免同一实例被重复追加；内容相同但分别出现的消息仍会保留。你可以通过 [`RunConfig.handoff_history_mapper`][agents.run.RunConfig.handoff_history_mapper] 提供自己的映射函数，直接返回下一智能体应收到的输入条目列表，而不使用内置的分段逻辑。只有任务转移的 `input_filter` 和当前运行的 `RunConfig.handoff_input_filter` 均未设置时，主动启用此功能才会生效，因此已自定义传递内容的现有代码（包括本仓库中的代码示例）无需修改，行为也不会改变。要覆盖单项任务转移的嵌套行为，可以向 [`handoff(...)`][agents.handoffs.handoff] 传入 `nest_handoff_history=True` 或 `False`，以设置 [`Handoff.nest_handoff_history`][agents.handoffs.Handoff.nest_handoff_history]。如果只想更改生成的摘要片段的包装文本，请在运行智能体之前调用 [`set_conversation_history_wrappers`][agents.handoffs.set_conversation_history_wrappers]。如果后续运行需要恢复默认包装文本，请在运行前调用 [`reset_conversation_history_wrappers`][agents.handoffs.reset_conversation_history_wrappers]。

嵌套任务转移历史记录只改变对话记录的呈现方式，并不会遮盖敏感数据。即使对应的结构化工具条目不再单独转发，工具调用参数和工具输出也可能仍包含在生成的助手摘要中。请将接收方智能体及其模型提供商都视为所转发历史记录的接收方。

对于客户端管理的历史记录，请显式使用 [`input_filter`][agents.handoffs.Handoff.input_filter] 或 [`RunConfig.handoff_input_filter`][agents.run.RunConfig.handoff_input_filter] 来选择接收方智能体可以看到的内容，或遮盖其中的敏感信息。如果自定义过滤器也会调用 `nest_handoff_history`，请在调用前清理 `input_history`、`pre_handoff_items` 和 `new_items`。该辅助函数根据这三个字段构建嵌套历史记录，并忽略已有的 `input_items` 覆盖值。因此，仅过滤 `input_items` 仍可能使原本要排除的工具内容出现在生成的摘要中。

如果过滤器必须保留原始的 `new_items` 供会话历史记录使用，也可以调用 `nest_handoff_history`，并在返回嵌套结果之前清理返回的 `input_history`。嵌套后仅清空或替换 `input_items`，不会移除已包含在 `input_history` 中的内容。

服务端管理的对话（`conversation_id`、`previous_response_id` 或 `auto_previous_response_id`）不支持任务转移输入过滤器。如果接收方智能体不得继承服务端管理的历史记录，请显式选择输入并发起一次独立运行。不要在该独立运行中复用原来的 `conversation_id` 或 `previous_response_id`。

如果任务转移和当前生效的 [`RunConfig.handoff_input_filter`][agents.run.RunConfig.handoff_input_filter] 均定义了过滤器，则对该项任务转移优先使用其自身的 [`input_filter`][agents.handoffs.Handoff.input_filter]。

!!! note

    任务转移在同一次运行内完成。起始智能体的输入安全防护措施会检查初始请求。如果在运行过程中添加输入，则由当前智能体的输入安全防护措施进行检查。设置 `RunConfig(run_handoff_input_guardrails=True)`，可以在每个接收方智能体首次调用模型之前[检查其输入](guardrails.md#input-guardrails-after-a-handoff)。每个智能体的输出安全防护措施会检查该智能体拟给出的答案。使用工具安全防护措施检查每次自定义函数工具调用。

[`agents.extensions.handoff_filters`][] 已实现一些常用模式，例如从历史记录中移除所有工具调用。

```python
from agents import Agent, handoff
from agents.extensions import handoff_filters

agent = Agent(name="FAQ agent")

handoff_obj = handoff(
    agent=agent,
    input_filter=handoff_filters.remove_all_tools,  # (1)!
)
```

1. 调用 `FAQ agent` 时，这会自动从历史记录中移除所有与工具相关的条目。

`remove_all_tools` 会移除结构化工具条目，但不会遮盖已复制到普通消息或嵌套历史记录摘要中的工具参数或结果。需要时，请使用自定义输入过滤器移除或遮盖这些消息中的相关内容。

如果模型在同一响应中既调用函数又发起任务转移，`remove_all_tools` 可能会丢弃已完成的调用及其结果。如果运行随后暂停以等待审批，`RunState.from_json()` 可能无法恢复这些条目。

如果应用自行管理历史记录且能够保存这两个条目，请不要为任务转移设置过滤器，并保持嵌套历史记录关闭。向接收方智能体发送每个请求时都使用 [`call_model_input_filter`](running_agents.md#call-model-input-filter)，后续运行中的请求也不例外。省略与 `call_id` 匹配的调用及其结果，以及与该调用关联的所有推理条目。保存的运行记录、会话历史记录和流式传输事件中仍可能包含这些条目。

使用 `Runner.run_streamed` 时，运行器可能会在 `remove_all_tools` 执行之前发出 `tool_called` 和 `handoff_requested`。过滤器会从 `new_items` 中移除输出条目，因此你可能看到这些调用，却看不到对应的 `tool_output` 和 `handoff_occured` 事件。要追踪当前活跃的智能体，请读取 `agent_updated_stream_event` 上的 `new_agent`。

## 推荐提示词 {#recommended-prompts}

为确保LLM正确理解任务转移，我们建议在智能体的提示词中加入有关任务转移的信息。可以使用 [`agents.extensions.handoff_prompt.RECOMMENDED_PROMPT_PREFIX`][] 中建议的前缀，也可以调用 [`agents.extensions.handoff_prompt.prompt_with_handoff_instructions`][]，自动将推荐内容添加到提示词中。

```python
from agents import Agent
from agents.extensions.handoff_prompt import RECOMMENDED_PROMPT_PREFIX

billing_agent = Agent(
    name="Billing agent",
    instructions=f"""{RECOMMENDED_PROMPT_PREFIX}
    <Fill in the rest of your prompt here>.""",
)
```