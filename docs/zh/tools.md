---
search:
  exclude: true
---
# 工具

工具让智能体能够执行操作，例如获取数据、运行代码、调用外部 API，甚至操作计算机。SDK 支持五类工具：

-   OpenAI托管工具：在OpenAI服务器上为模型执行。
-   本地/运行时执行工具：`ComputerTool` 和 `ApplyPatchTool` 始终在你的环境中运行，而 `ShellTool` 可以在本地或托管容器中运行。
-   `FunctionTool` 实例：将任意 Python 函数封装为工具。
-   Agents as tools：将智能体公开为可调用的工具，而无需完整转移任务。
-   实验性功能：Codex 工具：通过工具调用运行限定在工作区内的 Codex 任务。

## 工具类型的选择 {#choosing-a-tool-type}

可将本页用作工具目录，再前往与你控制的运行时相匹配的章节。

| 如果你想…… | 从这里开始 |
| --- | --- |
| 使用由OpenAI管理的工具（网络检索、文件检索、Code Interpreter、托管 MCP、图像生成） | [托管工具](#hosted-tools) |
| 通过工具搜索将大量工具接口延迟到运行时加载 | [托管工具搜索](#hosted-tool-search) |
| 通过生成的 JavaScript 协调多次工具调用 | [程序化工具调用](#programmatic-tool-calling) |
| 在自己的进程或环境中运行工具 | [本地运行时工具](#local-runtime-tools) |
| 将 Python 函数封装为工具 | [函数工具](#function-tools) |
| 让一个智能体调用另一个智能体，而不转移任务 | [Agents as tools](#agents-as-tools) |
| 从智能体运行限定在工作区内的 Codex 任务 | [实验性功能：Codex 工具](#experimental-codex-tool) |

## 托管工具 {#hosted-tools}

使用 [`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] 时，OpenAI提供以下内置工具：

-   [`WebSearchTool`][agents.tool.WebSearchTool] 让智能体能够进行网络检索。
-   [`FileSearchTool`][agents.tool.FileSearchTool] 支持从你的OpenAI向量存储中检索信息。
-   [`CodeInterpreterTool`][agents.tool.CodeInterpreterTool] 让 LLM 能够在沙箱环境中执行代码。
-   [`HostedMCPTool`][agents.tool.HostedMCPTool] 将远程 MCP 服务器的工具公开给模型。
-   [`ImageGenerationTool`][agents.tool.ImageGenerationTool] 根据提示词生成图像。
-   [`ToolSearchTool`][agents.tool.ToolSearchTool] 让模型按需加载延迟加载的工具、命名空间或托管 MCP 服务器。
-   [`ProgrammaticToolCallingTool`][agents.tool.ProgrammaticToolCallingTool] 让模型通过生成的 JavaScript 协调受支持的工具。

高级托管检索选项：

-   `FileSearchTool` 除支持 `vector_store_ids` 和 `max_num_results` 外，还支持 `filters`、`ranking_options` 和 `include_search_results`。将 `max_num_results` 设为 1 到 50 之间的整数；设为 `None` 或 0 时，使用提供商的默认值。
-   `WebSearchTool` 支持 `filters`、`user_location`、`search_context_size`、`external_web_access`、`search_content_types` 和 `image_settings`。

```python
from agents import Agent, FileSearchTool, Runner, WebSearchTool

agent = Agent(
    name="Assistant",
    tools=[
        WebSearchTool(
            search_content_types=["image", "text"],
            image_settings={"max_results": 3, "caption": True},
        ),
        FileSearchTool(
            max_num_results=3,
            vector_store_ids=["VECTOR_STORE_ID"],
        ),
    ],
)


async def main():
    result = await Runner.run(
        agent, "Find recent images and supporting text about the Golden Gate Bridge at sunset."
    )
    print(result.final_output)
```

需要让网络检索返回图像时，请设置 `search_content_types` 以包含 `"image"`；如果模型还需要作为依据的文本结果，也请包含 `"text"`。`image_settings.max_results` 用于请求指定数量的图像结果，数量必须为正数；`image_settings.caption` 用于请求简短描述（如有）。如果包含 `"image"`，SDK 会自动请求 `web_search_call.results`。这些原始结果存储在 [`RunResult.raw_responses`](results.md#raw-responses) 的 `web_search_call` 项上，与助手消息分开，可以包含 `image_url`、`source_website_url`、`thumbnail_url` 和 `caption`。请参阅OpenAI的[图像搜索结果指南](https://developers.openai.com/api/docs/guides/tools-web-search#image-search-results)。

### 托管工具搜索 {#hosted-tool-search}

工具搜索让OpenAI Responses 模型可以将大量工具接口的加载推迟到运行时，只加载当前轮次所需的子集。如果你有许多函数工具、命名空间组或托管 MCP 服务器，希望减少工具 schema 占用的 token，又不想预先公开所有工具，就可以使用此功能。

如果在构建智能体时就已知道有哪些候选工具，请优先使用托管工具搜索。如果应用需要动态决定加载哪些工具，Responses API 也支持由客户端执行的工具搜索，但标准的 `Runner` 不会自动执行这种模式。

```python
from typing import Annotated

from agents import Agent, Runner, ToolSearchTool, tool_namespace
from agents.decorators import tool


@tool(defer_loading=True)
def get_customer_profile(
    customer_id: Annotated[str, "The customer ID to look up."],
) -> str:
    """Fetch a CRM customer profile."""
    return f"profile for {customer_id}"


@tool(defer_loading=True)
def list_open_orders(
    customer_id: Annotated[str, "The customer ID to look up."],
) -> str:
    """List open orders for a customer."""
    return f"open orders for {customer_id}"


crm_tools = tool_namespace(
    name="crm",
    description="CRM tools for customer lookups.",
    tools=[get_customer_profile, list_open_orders],
)


agent = Agent(
    name="Operations assistant",
    model="gpt-6.2-sol",
    instructions="Load the crm namespace before using CRM tools.",
    tools=[*crm_tools, ToolSearchTool()],
)

result = await Runner.run(agent, "Look up customer_42 and list their open orders.")
print(result.final_output)
```

注意事项：

-   托管工具搜索仅适用于OpenAI Responses 模型。
-   为智能体配置延迟加载的工具接口时，必须添加且仅添加一个 `ToolSearchTool()`。
-   可搜索的接口包括 `@function_tool(defer_loading=True)`、`tool_namespace(name=..., description=..., tools=[...])` 和 `HostedMCPTool(tool_config={..., "defer_loading": True})`。
-   延迟加载的函数工具必须与 `ToolSearchTool()` 搭配使用。仅使用命名空间的配置还可以使用 `ToolSearchTool()`，让模型按需加载合适的组。
-   `tool_namespace()` 将 `FunctionTool` 实例归入共享名称和描述的命名空间。如果有许多相关工具，例如 `crm`、`billing` 或 `shipping`，通常最适合使用这种方式。
-   尽可能使用命名空间或托管 MCP 服务器，而不是分别延迟加载大量函数。这样通常能让模型从更高层次搜索工具，并节省更多 token。
-   OpenAI官方最佳实践建议：[尽可能使用命名空间](https://developers.openai.com/api/docs/guides/tools-tool-search#use-namespaces-where-possible)。
-   命名空间可以同时包含立即可用的工具和延迟加载的工具。未设置 `defer_loading=True` 的工具仍可立即调用，同一命名空间中的延迟加载工具则通过工具搜索加载。
-   一般建议每个命名空间保持较小规模，最好少于 10 个函数。
-   按名称指定的 `tool_choice` 不能直接指定命名空间名称，也不能指定只能延迟加载的工具。请优先使用 `auto`、`required` 或实际可调用的顶层工具名称。
-   `ToolSearchTool(execution="client")` 用于手动编排 Responses。如果模型发出由客户端执行的 `tool_search_call`，标准的 `Runner` 会抛出异常，而不会代你执行。
-   工具搜索活动会以专用的条目类型和事件类型出现在 [`RunResult.new_items`](results.md#new-items) 和 [`RunItemStreamEvent`](streaming.md#run-item-event-names) 中。
-   请参阅 `examples/tools/tool_search.py`，其中提供了涵盖命名空间加载和顶层工具延迟加载的完整可运行代码示例。
-   官方平台指南：[工具搜索](https://developers.openai.com/api/docs/guides/tools-tool-search)。

### 程序化工具调用 {#programmatic-tool-calling}

程序化工具调用让受支持的OpenAI Responses 模型生成 JavaScript，以调用受支持的工具、合并其输出，并向模型返回一个结果。这适用于范围明确的工作流：可以使用循环、分支、并行调用或中间计算，而无需在每次工具调用后都与模型往返交互。

生成的程序在全新的托管 V8 环境中运行。该环境没有 Node.js API，无法访问文件系统或网络，也没有持久运行的进程。程序只能与显式允许的工具交互。

```python
from pydantic import BaseModel

from agents import (
    Agent,
    ModelSettings,
    ProgrammaticToolCallingTool,
    Runner,
)
from agents.decorators import tool


class InventoryOutput(BaseModel):
    sku: str
    available_units: int


@tool(allowed_callers=["programmatic"])
def get_inventory(sku: str) -> InventoryOutput:
    return InventoryOutput(sku=sku, available_units=42)


agent = Agent(
    name="Inventory planner",
    model="gpt-6.2-sol",
    model_settings=ModelSettings(tool_choice="programmatic_tool_calling"),
    tools=[get_inventory, ProgrammaticToolCallingTool()],
)

result = Runner.run_sync(agent, "Check inventory for desk-lamp and summarize it.")
print(result.final_output)
```

注意事项：

-   程序化工具调用仅适用于受支持的OpenAI Responses 模型。Chat Completions 模型和非 Responses 后端会拒绝 `ProgrammaticToolCallingTool()` 和 `tool_choice="programmatic_tool_calling"`。
-   每个智能体最多添加一个 `ProgrammaticToolCallingTool()`。智能体还必须公开至少一个可由程序调用的工具，或公开一个由命名空间、延迟加载的函数或延迟加载的托管 MCP 服务器支持的 `ToolSearchTool()`。不带可搜索接口的 `ToolSearchTool()` 会被拒绝。
-   `allowed_callers` 控制工具的调用方式。省略时只允许模型直接调用。使用 `["programmatic"]` 可仅允许程序调用，使用 `["direct", "programmatic"]` 则可同时允许两种方式。
-   可选择启用程序调用的 SDK 工具类型包括 `FunctionTool`、`CustomTool`、`ShellTool`、`ApplyPatchTool`、`HostedMCPTool` 和 `CodeInterpreterTool`。函数、自定义、Shell 和补丁应用工具直接公开 `allowed_callers`。对于托管 MCP 和 Code Interpreter，请在 `tool_config` 中设置 `allowed_callers`。
-   对于 `@function_tool(allowed_callers=[...])`，Pydantic 模型、TypedDict 或数据类等结构化返回类型注解会自动转换为严格的对象输出 schema，返回值在交给程序前会按该 schema 验证。如果函数没有可用的注解，请使用 `output_type=...`；如果你已有严格的对象 schema，可以使用更底层的 `output_json_schema={...}` 直接提供它。`output_type` 和 `output_json_schema` 互斥。`str`、`Any` 或 `None` 返回类型注解不会生成输出 schema。对于由程序发起且使用 schema 的调用，默认的失败格式化器会被禁用，因为它生成的自由格式文本不符合输出 schema。因此，处理程序中的异常会向外传播，除非你提供自定义的 `failure_error_function` 来返回符合 schema 的 JSON。
-   由程序调用的 SDK 工具仍遵循正常的 Runner 生命周期。工具输入和输出的安全防护措施、钩子、超时、并发限制、审批、会话和 `RunState` 的暂停与恢复行为仍然适用。SDK 也会保留每个子调用与调用该工具的程序之间的关系。
-   只要存在 `ProgrammaticToolCallingTool()`，模型请求的重试就会遵循更严格的安全重放规则，即使程序还未执行。SDK 会禁用由提供商管理的重试，以及 WebSocket 在收到事件前的重试。只有当提供商的建议明确指出可以安全重放时，Runner 重试策略才会重试；仅设置 `retry_policies.network_error()` 无法覆盖这一限制。
-   对审批较为敏感或影响较大的工具通常应保留为直接调用，以便在每项操作成为更大程序的一部分之前由人工审核。如果程序发起的调用因等待审批而暂停，请通过 `RunState` 处理中断，然后照常恢复原运行。
-   程序化工具调用可与[托管工具搜索](#hosted-tool-search)结合使用。模型必须先加载延迟加载的工具，生成的程序才能调用它们。
-   `program` 项和由该程序发起的普通子工具调用均显示为 [`ToolCallItem`][agents.items.ToolCallItem] 条目。对应的 `program_output` 显示为 [`ToolCallOutputItem`][agents.items.ToolCallOutputItem]。托管 MCP 的审批请求和工具目录则使用专用的 MCP 条目和流式事件。有关如何检查这些内容，请参阅[结果](results.md#new-items)和[流式传输](streaming.md#run-item-event-names)。
-   请参阅 `examples/tools/programmatic_tool_calling.py`，其中提供了完整的并发库存规划代码示例。
-   官方平台指南：[程序化工具调用](https://developers.openai.com/api/docs/guides/tools-programmatic-tool-calling)。

### 托管容器 Shell 与技能 {#hosted-container-shell-skills}

`ShellTool` 也支持在OpenAI托管的容器中执行命令。希望模型在托管容器而非本地运行时中执行 Shell 命令时，请使用此模式。

```python
from agents import Agent, Runner, ShellTool, ShellToolSkillReference

csv_skill: ShellToolSkillReference = {
    "type": "skill_reference",
    "skill_id": "skill_698bbe879adc81918725cbc69dcae7960bc5613dadaed377",
    "version": "1",
}

agent = Agent(
    name="Container shell agent",
    model="gpt-6.2-sol",
    instructions="Use the mounted skill when helpful.",
    tools=[
        ShellTool(
            environment={
                "type": "container_auto",
                "network_policy": {"type": "disabled"},
                "skills": [csv_skill],
            }
        )
    ],
)

result = await Runner.run(
    agent,
    "Use the configured skill to analyze CSV files in /mnt/data and summarize totals by region.",
)
print(result.final_output)
```

要在后续运行中复用现有容器，请设置 `environment={"type": "container_reference", "container_id": "cntr_..."}`。

注意事项：

-   托管 Shell 通过 Responses API 的 Shell 工具提供。
-   `container_auto` 为请求创建容器；`container_reference` 则复用现有容器。
-   `container_auto` 还可以包含 `file_ids` 和 `memory_limit`。
-   `environment.skills` 接受技能引用和内联技能包。
-   在托管环境中，不要在 `ShellTool` 上设置 `executor`、`needs_approval` 或 `on_approval`。
-   `network_policy` 支持 `disabled` 和 `allowlist` 两种模式。
-   在允许列表模式下，`network_policy.domain_secrets` 可以按名称注入限定域名范围的密钥。
-   完整的代码示例请参阅 `examples/tools/container_shell_skill_reference.py` 和 `examples/tools/container_shell_inline_skill.py`。
-   OpenAI平台指南：[Shell](https://platform.openai.com/docs/guides/tools-shell)和[技能](https://platform.openai.com/docs/guides/tools-skills)。

## 本地运行时工具 {#local-runtime-tools}

本地运行时工具不在模型响应本身中执行。模型仍决定何时调用工具，但实际工作由你的应用或配置的执行环境完成。

`ComputerTool` 和 `ApplyPatchTool` 始终需要你提供本地实现。`ShellTool` 支持两种模式：需要托管执行时，使用上面的托管容器配置；需要在自己的进程中运行命令时，使用下面的本地运行时配置。

本地运行时工具需要你提供实现：

-   [`ComputerTool`][agents.tool.ComputerTool]：实现 [`Computer`][agents.computer.Computer] 或 [`AsyncComputer`][agents.computer.AsyncComputer] 接口，以实现 GUI 或浏览器自动化。
-   [`ShellTool`][agents.tool.ShellTool]：最新的 Shell 工具，同时支持本地执行和托管容器执行。
-   [`LocalShellTool`][agents.tool.LocalShellTool]：旧版本地 Shell 集成。
-   [`ApplyPatchTool`][agents.tool.ApplyPatchTool]：实现 [`ApplyPatchEditor`][agents.editor.ApplyPatchEditor]，以在本地应用差异补丁。若 `ApplyPatchOperation.call_id` 可用，可将编辑器操作与包含它的工具调用关联起来。
-   可通过 `ShellTool(environment={"type": "local", "skills": [...]})` 使用本地 Shell 技能。

Shell 操作的有限超时须用正整数毫秒表示。由于零没有跨平台一致的含义，SDK 在调用本地 `ShellTool` 执行器之前，会将 `0` 和 `None` 都视为未指定超时；其他不符合要求的值会在调用执行器之前被拒绝。这仅适用于超时字段：仍可使用 `max_output_length=0` 请求返回空的捕获输出。

### 本地 Shell 与文件编辑的审批 {#approval-for-local-shell-and-file-edits}

本地 `ShellTool` 和 `ApplyPatchTool` 的默认值为 `needs_approval=False`。在此设置下，SDK 无需请求审批即可调用你的执行器或编辑器。命令在何处运行、文件在何处修改，均由你的实现决定。你的实现必须强制执行预期的资源权限和隔离策略；SDK 审批机制不提供沙箱。

对于需要审核的命令或文件编辑，请在工具上设置 `needs_approval=True`，或提供一个可调用策略，使其对需要审批的调用返回 `True`。如果未设置 `on_approval` 回调，运行会在调用执行器或编辑器之前暂停，并在 `result.interruptions` 中返回待处理请求。通过 `RunState` 批准或拒绝这些请求后，按照[人工介入指南](human_in_the_loop.md)恢复运行。

要在应用代码中立即作出决定，请同时设置 `needs_approval` 和 `on_approval`。只有调用需要审批且尚无审批决定时，SDK 才会调用 `on_approval`；仅设置回调不会启用审批。CLI 提示的代码示例请参阅 `examples/tools/shell.py`，手动处理中断的代码示例请参阅 `examples/tools/shell_human_in_the_loop.py`。`examples/tools/apply_patch.py` 代码示例则是在更改文件前，由编辑器自身显示提示。

本地 `ShellTool` 和 `ApplyPatchTool` 的持久审批决定可以在任务转移后继续应用于另一个智能体中类型和名称相同的工具，也可以在复用同一个 `RunContextWrapper` 的不同运行之间生效。如果执行器或编辑器的权限不同，请按调用分别作出决定；如果新运行使用不同的执行权限，请新建封装器。有关详情，请参阅[审批范围警告](human_in_the_loop.md#how-the-approval-flow-works)，其中也解释了为什么按调用作出的决定和恢复运行时对上下文的覆盖不会清除已保存的审批决定。

如果应用有意授权自动执行，例如执行器会强制执行你的沙箱策略，请保留 `needs_approval=False`。托管 Shell 环境不支持 SDK 的本地 `needs_approval` 或 `on_approval` 设置。

### 使用 `apply_diff` 预览文件编辑 {#preview-file-edits-with-apply_diff}

如果你的 `ApplyPatchEditor` 使用 [`apply_diff`][agents.apply_diff.apply_diff]，请在保存更改前，将返回的文本与原文件对比。`apply_diff` 使用 `@@` 标头查找文本。如果同一个标头匹配文件中的多行，补丁即使应用成功，也可能修改了错误的函数。

在同一个补丁块中包含足够多的连续行，使其在原文件中只匹配一处。例如，如果多个函数都包含 `return 5`，请将目标函数的声明和中间的所有行作为未更改的文本，放在 `@@` 下方。每个未更改的行都应以一个空格开头，并逐字复制原文，包括缩进。

```diff
@@
 def read_timeout():
-    return 5
+    return 10
```

### ComputerTool 与 Responses 计算机工具 {#computertool-and-the-responses-computer-tool}

`ComputerTool` 仍是本地执行框架：你负责提供 [`Computer`][agents.computer.Computer] 或 [`AsyncComputer`][agents.computer.AsyncComputer] 的实现，SDK 则将该框架映射到OpenAI Responses API 的计算机工具接口。

如果 [`Agent`][agents.agent.Agent] 未设置 `model`，则遵循 SDK 通常的模型选择优先级。SDK 当前的内置默认模型 [`gpt-5.6-luna`](https://developers.openai.com/api/docs/models/gpt-5.6-luna) 支持计算机操作。如果 `OPENAI_DEFAULT_MODEL` 或 `RunConfig.model` 覆盖了该默认值，请选择支持计算机操作的模型。如果想为计算机操作任务选择能力和成本不同的模型，请在智能体上设置 `model`。下面的代码示例使用 [`gpt-6.2-sol`](https://developers.openai.com/api/docs/models/gpt-6.2-sol)；你也可以改用其他支持计算机操作的模型，例如 [GPT-5.6 Terra](https://developers.openai.com/api/docs/models/gpt-5.6-terra) 或 [GPT-5.6 Luna](https://developers.openai.com/api/docs/models/gpt-5.6-luna)。

对于显式指定支持正式版内置计算机工具的模型（如 `gpt-6.2-sol`）的请求，SDK 会发送 `{"type": "computer"}` 载荷。对于发给较旧的 `computer-use-preview` 模型的请求，SDK 会继续发送预览版载荷 `{"type": "computer_use_preview", "environment": ..., "display_width": ..., "display_height": ...}`。这与平台从 `computer-use-preview` 开始的[迁移方式](https://developers.openai.com/api/docs/guides/tools-computer-use-integration#migration-from-computer-use-preview)一致：

-   模型：`computer-use-preview` -> `gpt-6.2-sol`
-   工具选择器：`computer_use_preview` -> `computer`
-   计算机调用格式：每个 `computer_call` 包含一个 `action` -> `computer_call` 上批量包含 `actions[]`
-   截断：预览版路径要求设置 `ModelSettings(truncation="auto")` -> 正式版路径不要求设置

SDK 根据 Responses 请求中的模型选择计算机工具载荷。

如果存在 [`ComputerTool`][agents.tool.ComputerTool]，`tool_choice="computer"`、`"computer_use"` 和 `"computer_use_preview"` 均可使用，并会统一转换为与请求实际使用的模型相匹配的内置工具选择器。如果没有 `ComputerTool`，这些字符串仍会被视为普通函数名称。

当 `ComputerTool` 由 [`ComputerProvider`][agents.tool.ComputerProvider] 工厂支持时，这一区别很重要。正式版 `computer` 载荷在序列化时不需要 `environment` 或尺寸信息，因此无需等到工厂生成 `Computer` 或 `AsyncComputer` 实例即可进行序列化。与预览版兼容的序列化仍需要先取得 `Computer` 或 `AsyncComputer` 实例，以便 SDK 发送 `environment`、`display_width` 和 `display_height`。

运行时，两种路径仍使用同一个本地执行框架。预览版响应会发出 `computer_call` 项，每项包含一个 `action`；正式版响应可以发出批量的 `actions[]`，SDK 会按顺序执行，然后生成 `computer_call_output` 屏幕截图项。请参阅 `examples/tools/computer_use.py`，其中提供了基于 Playwright 的可运行执行框架。

```python
from agents import Agent, ApplyPatchTool, ComputerTool, ShellTool
from agents.computer import AsyncComputer
from agents.editor import ApplyPatchResult, ApplyPatchOperation, ApplyPatchEditor


class NoopComputer(AsyncComputer):
    environment = "browser"
    dimensions = (1024, 768)

    async def screenshot(self):
        return ""

    async def click(self, x, y, button): ...
    async def double_click(self, x, y): ...
    async def scroll(self, x, y, scroll_x, scroll_y): ...
    async def type(self, text): ...
    async def wait(self): ...
    async def move(self, x, y): ...
    async def keypress(self, keys): ...
    async def drag(self, path): ...


class NoopEditor(ApplyPatchEditor):
    async def create_file(self, op: ApplyPatchOperation):
        return ApplyPatchResult(status="completed")

    async def update_file(self, op: ApplyPatchOperation):
        return ApplyPatchResult(status="completed")

    async def delete_file(self, op: ApplyPatchOperation):
        return ApplyPatchResult(status="completed")


async def run_shell(request):
    return "shell output"


agent = Agent(
    name="Local tools agent",
    tools=[
        ShellTool(executor=run_shell),
        ApplyPatchTool(editor=NoopEditor()),
        ComputerTool(computer=NoopComputer()),
    ],
    # Optional: omit this argument to use the configured or built-in default model.
    model="gpt-6.2-sol",
)
```

#### 待处理的计算机安全检查 {#pending-computer-safety-checks}

Responses API 可以在 `computer_call` 中包含 `pending_safety_checks`，标示需要你的应用审核的问题。每项检查都有 `id`，以及可选的 `code` 和 `message` 字段，用于说明问题类型和详情。这些检查由 API 提供；Agents SDK 会将它们传递给你的回调。有关 `pending_safety_checks` 和 `acknowledged_safety_checks`，请参阅 [Responses API 参考](https://developers.openai.com/api/reference/resources/responses/methods/create)；有关应用层面的防护措施，请参阅[计算机操作安全指南](https://developers.openai.com/api/docs/guides/tools-computer-use#run-safely)。

配置 [`ComputerTool.on_safety_check`][agents.tool.ComputerTool.on_safety_check]，以决定是否继续执行被标记的计算机调用。仅当调用包含待处理的检查时，SDK 才会在执行调用中的操作之前调用此回调。

回调每次接收一个 [`ComputerToolSafetyCheckData`][agents.tool.ComputerToolSafetyCheckData]。返回 `True` 表示确认该检查；返回 `False` 则会在执行调用中的操作或截取屏幕截图之前抛出 [`UserError`][agents.exceptions.UserError]。配置回调后，SDK 要求确认所有报告的检查。回调可以是同步的，也可以是异步的。

如果省略 `on_safety_check`，SDK 会继续执行，不确认这些检查。SDK 不会自动提示人工处理。如果应用要求审核被标记的调用，请显式配置回调。例如，以下保守策略会拒绝所有被标记的调用：

```python
from agents import AsyncComputer, Computer, ComputerTool
from agents.tool import ComputerToolSafetyCheckData


def reject_flagged_call(data: ComputerToolSafetyCheckData) -> bool:
    return False


def computer_tool_with_safety_checks(computer: Computer | AsyncComputer) -> ComputerTool:
    return ComputerTool(computer=computer, on_safety_check=reject_flagged_call)
```

要允许通过审核的调用，请将 `reject_flagged_call` 替换为一个回调：向应用的审核人员展示 `data.safety_check` 和拟执行的 `data.tool_call`，等待其决定并返回该决定。遇到未知的检查代码时，也应要求审核。

不包含待处理检查的计算机调用不会触发此回调。任何必须应用于所有计算机操作的策略，都应在本地计算机执行框架中强制执行。要收集人工决定，回调必须自行安排交互并返回决定；SDK 不会填充 `RunResult.interruptions`，也不会使用[人工介入](human_in_the_loop.md)中描述的暂停与恢复流程。

## 函数工具 {#function-tools}

你可以将任意 Python 函数用作工具。Agents SDK 会自动完成以下配置：

-   工具名称取自 Python 函数名（也可以自行指定）
-   工具描述取自函数的文档字符串（也可以自行提供）
-   工具输入的 schema 根据函数参数自动生成
-   各输入项的描述取自文档字符串，除非禁用此行为

通过 `@tool` 创建的工具会通过只读属性 `__wrapped__` 公开原始 Python 可调用对象。这便于检查和测试，但直接调用它会绕过工具运行时流程，包括 schema 验证、上下文注入、安全防护措施、超时、失败处理和追踪。手动构建的 `FunctionTool` 实例不公开 `__wrapped__`。

我们使用 Python 的 `inspect` 模块提取函数签名，使用 [`griffe`](https://mkdocstrings.github.io/griffe/) 解析文档字符串，并使用 `pydantic` 创建 schema。

使用OpenAI Responses 模型时，`@function_tool(defer_loading=True)` 会隐藏函数工具，直到 `ToolSearchTool()` 将其加载。你还可以使用 [`tool_namespace()`][agents.tool.tool_namespace] 将相关函数工具分组。完整的配置方式和限制请参阅[托管工具搜索](#hosted-tool-search)。

```python
import json

from typing_extensions import TypedDict, Any

from agents import Agent, FunctionTool, RunContextWrapper
from agents.decorators import tool


class Location(TypedDict):
    lat: float
    long: float


@tool  # (1)!
async def fetch_weather(location: Location) -> str:
    # (2)!
    """Fetch the weather for a given location.

    Args:
        location: The location to fetch the weather for.
    """
    # In real life, we'd fetch the weather from a weather API
    return "sunny"


@tool(name_override="fetch_data")  # (3)!
def read_file(ctx: RunContextWrapper[Any], path: str, directory: str | None = None) -> str:
    """Read the contents of a file.

    Args:
        path: The path to the file to read.
        directory: The directory to read the file from.
    """
    # In real life, we'd read the file from the file system
    return "<file contents>"


agent = Agent(
    name="Assistant",
    tools=[fetch_weather, read_file],  # (4)!
)

for tool in agent.tools:
    if isinstance(tool, FunctionTool):
        print(tool.name)
        print(tool.description)
        print(json.dumps(tool.params_json_schema, indent=2))
        print()
```

1.  函数的参数可以使用任意 Python 类型，函数既可以是同步的，也可以是异步的。
2.  如果函数有文档字符串，SDK 会从中提取工具和参数的描述。
3.  函数可以选择将运行上下文作为第一个参数。你也可以覆盖默认设置，例如工具名称、描述以及要使用的文档字符串格式。
4.  可以将装饰后的函数加入工具列表。

??? note "展开查看输出"

    ```
    fetch_weather
    Fetch the weather for a given location.
    {
    "$defs": {
      "Location": {
        "properties": {
          "lat": {
            "title": "Lat",
            "type": "number"
          },
          "long": {
            "title": "Long",
            "type": "number"
          }
        },
        "required": [
          "lat",
          "long"
        ],
        "title": "Location",
        "type": "object"
      }
    },
    "properties": {
      "location": {
        "$ref": "#/$defs/Location",
        "description": "The location to fetch the weather for."
      }
    },
    "required": [
      "location"
    ],
    "title": "fetch_weather_args",
    "type": "object"
    }

    fetch_data
    Read the contents of a file.
    {
    "properties": {
      "path": {
        "description": "The path to the file to read.",
        "title": "Path",
        "type": "string"
      },
      "directory": {
        "anyOf": [
          {
            "type": "string"
          },
          {
            "type": "null"
          }
        ],
        "default": null,
        "description": "The directory to read the file from.",
        "title": "Directory"
      }
    },
    "required": [
      "path"
    ],
    "title": "fetch_data_args",
    "type": "object"
    }
    ```

### 异步函数工具的装饰 {#decorating-an-async-function-tool}

如果模型收到类似 `<coroutine object ...>` 的工具结果，请检查你的装饰器。`functools.wraps` 会保留 SDK 用来生成输入 schema 的签名。如果普通的同步包装函数返回协程，SDK 不会等待该协程。模型可能只会收到协程的字符串表示，而工具函数体并未运行。

将 `@tool`（或 `@function_tool`）放在最外层。使用 `async def` 定义包装函数，并在其中等待工具函数执行完毕。此装饰器检查调用方提供的城市名称是否非空白。

```python
import functools

from agents.decorators import tool


def require_city(func):
    @functools.wraps(func)
    async def wrapper(city: str):
        if not city.strip():
            raise ValueError("A city is required.")
        return await func(city)

    return wrapper


@tool
@require_city
async def weather_for_city(city: str) -> str:
    return f"sunny in {city}"
```

对于 `city="Tokyo"`，模型会收到 `sunny in Tokyo`。如果包装函数开启了事务，请在事务内等待函数执行完毕，确保工具运行期间事务保持开启。

异步包装函数在事件循环上运行。如果可以安全地在线程中执行阻塞操作，请使用 `asyncio.to_thread` 将其移出事件循环。

### 后台保存预订记录 {#save-a-booking-in-the-background}

[智能体循环](running_agents.md#the-agent-loop)会等待异步函数工具完成。如果需要在数据库写入完成前确认会议，请将写入任务交给工作进程。工具会等待日历系统确认预订，然后将保存任务提交到持久化队列。

在[后台预订代码示例](https://github.com/openai/openai-agents-python/blob/main/examples/agent_patterns/background_booking.py)中，队列已接收任务，但工具等待回复时超时。工具仍会报告预订已确认。应用会将原始事件保留为待处理状态，并且只重试保存任务。工作进程将日历 ID 和事件 ID 组合作为数据库唯一键。两次投递都会更新同一行。

数据库唯一键无法防止创建第二个日历事件。调用日历系统之前，请保存一个请求 ID 和已获批准的预订详情。重试同一预订时，请复用这个 ID。如果日历系统无法保证每个请求 ID 最多对应一个事件，请先[核对实际结果，再重试](human_in_the_loop.md#recovering-after-a-crash)。

### 函数工具的图像或文件返回值 {#returning-images-or-files-from-function-tools}

除了返回文本，函数工具也可以输出一个或多个图像或文件。可返回以下类型：

-   图像：[`ToolOutputImage`][agents.tool.ToolOutputImage]（或其 TypedDict 版本 [`ToolOutputImageDict`][agents.tool.ToolOutputImageDict]）
-   文件：[`ToolOutputFileContent`][agents.tool.ToolOutputFileContent]（或其 TypedDict 版本 [`ToolOutputFileContentDict`][agents.tool.ToolOutputFileContentDict]）
-   文本：字符串、可转换为字符串的对象，或 [`ToolOutputText`][agents.tool.ToolOutputText]（或其 TypedDict 版本 [`ToolOutputTextDict`][agents.tool.ToolOutputTextDict]）

### 自定义函数工具 {#custom-function-tools}

如果不想直接将 Python 函数用作工具，也可以自己创建 [`FunctionTool`][agents.tool.FunctionTool]。你需要提供：

-   `name`
-   `description`
-   `params_json_schema`，即参数的 JSON schema
-   `on_invoke_tool`，即一个异步函数，接收 [`ToolContext`][agents.tool_context.ToolContext] 和以 JSON 字符串表示的参数，并返回工具输出（例如文本、结构化工具输出对象或输出列表）。

```python
from typing import Any

from pydantic import BaseModel

from agents import RunContextWrapper, FunctionTool


def do_some_work(data: str) -> str:
    return "done"


class FunctionArgs(BaseModel):
    username: str
    age: int


async def run_function(ctx: RunContextWrapper[Any], args: str) -> str:
    parsed = FunctionArgs.model_validate_json(args)
    return do_some_work(data=f"{parsed.username} is {parsed.age} years old")


tool = FunctionTool(
    name="process_user",
    description="Processes extracted user data",
    params_json_schema=FunctionArgs.model_json_schema(),
    on_invoke_tool=run_function,
)
```

### 参数和文档字符串的自动解析 {#automatic-argument-and-docstring-parsing}

如前所述，我们会自动解析函数签名以提取工具的 schema，也会解析文档字符串以提取工具及各参数的描述。具体说明如下：

1. 签名由 `inspect` 模块解析。我们根据类型注解识别各参数的类型，并动态构建 Pydantic 模型来表示整体 schema。它支持大多数类型，包括 Python 基本类型、Pydantic 模型、TypedDict 等。
2. 我们使用 `griffe` 解析文档字符串。支持的文档字符串格式包括 `google`、`sphinx` 和 `numpy`。我们会尽力自动识别文档字符串格式，但不保证一定能识别；你可以在调用 `function_tool` 时显式指定格式。也可以将 `use_docstring_info` 设为 `False`，以禁用文档字符串解析。对于 Google 风格的文档字符串，解析器也接受紧跟在摘要文本之后、不以空行分隔的 `Args:`、`Arguments:`、`Params:` 或 `Parameters:` 小节。

提取 schema 的代码位于 [`agents.function_schema`][]。

### 使用 Pydantic Field 约束和描述参数 {#constraining-and-describing-arguments-with-pydantic-field}

你可以使用 Pydantic 的 [`Field`](https://docs.pydantic.dev/latest/concepts/fields/) 为工具参数添加约束（例如数值的最小值和最大值、字符串的长度或匹配模式）和描述。与 Pydantic 一样，这里支持两种形式：基于默认值的形式（`arg: int = Field(..., ge=1)`）和 `Annotated`（`arg: Annotated[int, Field(..., ge=1)]`）。生成的 JSON schema 和验证逻辑都会包含这些约束。

对于可变参数，类型注解描述的是收集到的每个值。因此，SDK 会对通过 `*args` 或 `**kwargs` 传入的每个值应用 `Annotated[..., Field(...)]` 约束。省略可变参数时，空集合仍然有效。

SDK 会忽略可变参数（`*args` 或 `**kwargs`）类型注解中的 `Field(description=...)`。要描述收集到的参数，请在函数的文档字符串中添加参数条目，或在 `Annotated` 中使用字符串，例如 `*scores: Annotated[int, "Exam scores", Field(ge=0, le=100)]`。如果启用了文档字符串解析，而且两处都提供了描述，则以文档字符串中的描述为准。

对于 `**kwargs`，请使用 `@tool(strict_mode=False)`，并在以该参数命名的嵌套对象中提供关键字参数值。例如，带有 `**scores: int` 的工具会收到 `{"scores": {"exam": 90}}`。

将标量位置参数值注解为 `*args: T`。如果每个位置参数值本身都是元素类型相同的元组，请使用 `*args: tuple[T, ...]`。SDK 会拒绝 `*args: tuple[int, str]` 等定长元组注解，因为单一的固定元组结构无法描述数量可变的位置参数序列。

```python
from typing import Annotated
from pydantic import Field
from agents.decorators import tool


# Default-based form
@tool
def score_a(score: int = Field(..., ge=0, le=100, description="Score from 0 to 100")) -> str:
    return f"Score recorded: {score}"


# Annotated form
@tool
def score_b(
    score: Annotated[int, Field(..., ge=0, le=100, description="Score from 0 to 100")],
) -> str:
    return f"Score recorded: {score}"
```

### 函数工具超时 {#function-tool-timeouts}

可以使用 `@function_tool(timeout=...)` 为异步函数工具设置单次调用的超时时间。

```python
import asyncio
from agents import Agent
from agents.decorators import tool


@tool(timeout=2.0)
async def slow_lookup(query: str) -> str:
    await asyncio.sleep(10)
    return f"Result for {query}"


agent = Agent(
    name="Timeout demo",
    instructions="Use tools when helpful.",
    tools=[slow_lookup],
)
```

达到超时时间后，默认行为为 `timeout_behavior="error_as_result"`，即向模型发送一条可见的超时消息（例如 `Tool 'slow_lookup' timed out after 2 seconds.`）。

你可以控制超时处理方式：

-   `timeout_behavior="error_as_result"`（默认）：向模型返回超时消息，以便模型恢复处理。
-   `timeout_behavior="raise_exception"`：抛出 [`ToolTimeoutError`][agents.exceptions.ToolTimeoutError]，使运行失败。
-   `timeout_error_function=...`：使用 `error_as_result` 时自定义超时消息。

```python
import asyncio
from agents import Agent, Runner, ToolTimeoutError
from agents.decorators import tool


@tool(timeout=1.5, timeout_behavior="raise_exception")
async def slow_tool() -> str:
    await asyncio.sleep(5)
    return "done"


agent = Agent(name="Timeout hard-fail", tools=[slow_tool])

try:
    await Runner.run(agent, "Run the tool")
except ToolTimeoutError as e:
    print(f"{e.tool_name} timed out in {e.timeout_seconds} seconds")
```

!!! note

    只有异步 `@function_tool` 处理程序支持配置超时。

### 函数工具的错误处理 {#handling-errors-in-function-tools}

通过 `@function_tool` 创建函数工具时，可以传入 `failure_error_function`。如果工具调用失败，此函数会向 LLM 提供错误响应。

-   默认情况下（即未传入任何值时），SDK 会运行 `default_tool_error_function`，告知 LLM 发生了错误。
-   如果传入自定义错误处理函数，SDK 会改为运行该函数，并将其响应发送给 LLM。
-   如果显式传入 `None`，工具调用中的错误会被重新抛出，由你自行处理。例如，模型生成的 JSON 无效时可能会出现 `ModelBehaviorError`，代码出错时可能会出现 `UserError`。

```python
from agents import RunContextWrapper
from agents.decorators import tool
from typing import Any


def my_custom_error_function(context: RunContextWrapper[Any], error: Exception) -> str:
    """A custom function to provide a user-friendly error message."""
    print(f"A tool call failed with the following error: {error}")
    return "An internal server error occurred. Please try again later."


@tool(failure_error_function=my_custom_error_function)
def get_user_profile(user_id: str) -> str:
    """Fetches a user profile from a mock API.
    This function demonstrates a 'flaky' or failing API call.
    """
    if user_id == "user_123":
        return "User profile for user_123 successfully retrieved."
    else:
        raise ValueError(
            f"Could not retrieve profile for user_id: {user_id}. API returned an error."
        )
```

如果手动创建 `FunctionTool` 对象，则必须在 `on_invoke_tool` 函数内部处理错误。

### LangChain Runnable 引文的保留 {#preserve-citations-from-a-langchain-runnable}

将生成答案和引文的 LangChain Runnable 封装在同一个函数工具中。[LangChain 引文代码示例](https://github.com/openai/openai-agents-python/blob/main/examples/agent_patterns/langchain_citations.py) 通过[本地上下文](context.md#local-context)传递原始问题。智能体必须调用检索工具。`tool_use_behavior="stop_on_first_tool"` 不再发起模型调用，直接返回工具结果。

要使用你的链，请调用 `await ask(Search(question, rag_chain.astream, on_text), model)`。工具将 [`astream`](https://reference.langchain.com/python/langchain-core/runnables/base/Runnable/astream) 产生的每个新答案片段转发给预览回调 `on_text`。如果 Runnable 一次返回完整结果，回调就会一次收到完整答案。[`Runner.run_streamed()`](streaming.md#choose-what-to-show-users) 不会从函数工具内部以流式方式传输文本。

工具设置了 `failure_error_function=None`，让应用在解析结果之前收到检索错误。只有运行成功且响应符合你的引文 schema 后，才应显示最终答案。任一步骤失败时，都应丢弃预览。schema 验证无法判断被引用的页面是否支持答案。

如果 Runnable 需要对话历史，请将历史纳入 Runnable 的输入。SDK 的[会话](sessions/index.md)为智能体管理历史记录。代码示例仅将当前问题传给 Runnable。

## Agents as tools {#agents-as-tools}

在某些工作流中，你可能希望由一个中央智能体协调多个专业智能体，而不是转移控制权。为此，可以将智能体建模为工具。

```python
import asyncio

from agents import Agent, Runner

spanish_agent = Agent(
    name="Spanish agent",
    instructions="You translate the user's message to Spanish",
)

french_agent = Agent(
    name="French agent",
    instructions="You translate the user's message to French",
)

orchestrator_agent = Agent(
    name="orchestrator_agent",
    instructions=(
        "You are a translation agent. You use the tools given to you to translate. "
        "If asked for multiple translations, you call the relevant tools."
    ),
    tools=[
        spanish_agent.as_tool(
            tool_name="translate_to_spanish",
            tool_description="Translate the user's message to Spanish",
        ),
        french_agent.as_tool(
            tool_name="translate_to_french",
            tool_description="Translate the user's message to French",
        ),
    ],
)


async def main():
    result = await Runner.run(orchestrator_agent, input="Say 'Hello, how are you?' in Spanish.")
    print(result.final_output)


if __name__ == "__main__":
    asyncio.run(main())
```

### 工具型智能体的自定义 {#customizing-tool-agents}

`agent.as_tool` 是将智能体转换为工具的便捷方法。它支持常见的运行时选项，例如 `max_turns`、`run_config`、`hooks`、`previous_response_id`、`conversation_id`、`session` 和 `needs_approval`。它还支持通过 `parameters`、`input_builder` 和 `include_input_schema` 提供结构化输入。

状态选项用于配置工具调用启动的嵌套智能体运行；父级运行的对话状态不会自动继承。要在父级运行和嵌套运行之间共享客户端管理的历史记录，请显式向两者传入同一个 `session`。与 `Runner.run` 一样，请为嵌套运行选择一种状态管理策略：使用客户端管理的 `session`，或通过 `previous_response_id` 或 `conversation_id` 由服务器管理对话续接。

```python
from agents.decorators import tool


@tool
async def run_my_agent() -> str:
    """A tool that runs the agent with custom configs"""

    agent = Agent(name="My agent", instructions="...")

    result = await Runner.run(agent, input="...", max_turns=5, run_config=...)

    return str(result.final_output)
```

### 工具型智能体的结构化输入 {#structured-input-for-tool-agents}

默认情况下，`Agent.as_tool()` 接受一个只有一个字符串字段 `input`（`{"input": "..."}`）的对象。也可以传入 `parameters`（Pydantic 模型类型或数据类类型）来公开结构化 schema。

其他选项：

- `include_input_schema=True` 会将完整的 JSON Schema 纳入生成的嵌套输入。
- `input_builder=...` 让你完全自定义如何将结构化工具参数转换为嵌套智能体的输入。
- `RunContextWrapper.tool_input` 包含嵌套运行上下文中已解析的结构化数据。

```python
from pydantic import BaseModel, Field


class TranslationInput(BaseModel):
    text: str = Field(description="Text to translate.")
    source: str = Field(description="Source language.")
    target: str = Field(description="Target language.")


translator_tool = translator_agent.as_tool(
    tool_name="translate_text",
    tool_description="Translate text between languages.",
    parameters=TranslationInput,
    include_input_schema=True,
)
```

请参阅 `examples/agent_patterns/agents_as_tools_structured.py`，其中提供了完整的可运行代码示例。

### 工具型智能体的审批机制 {#approval-gates-for-tool-agents}

`Agent.as_tool(..., needs_approval=...)` 使用与 `function_tool` 相同的审批流程。如果需要审批，运行会暂停，待处理项将出现在 `result.interruptions` 中；然后使用 `result.to_state()`，并在调用 `state.approve(...)` 或 `state.reject(...)` 后恢复运行。完整的暂停与恢复流程请参阅[人工介入指南](human_in_the_loop.md)。

### 自定义输出提取 {#custom-output-extraction}

将 `custom_output_extractor` 传给 `Agent.as_tool()`，即可选择管理智能体收到的内容。你的异步函数接收嵌套运行的结果，并返回字符串作为工具输出。

下面的天气智能体会调用一个返回字典的工具。[`ToolCallOutputItem.output`][agents.items.ToolCallOutputItem] 保存工具返回的原始值。

提取函数按从新到旧的顺序检查工具结果，并返回找到的第一个 JSON 对象，无论工具是以字典还是以 JSON 文本的形式提供的。它会跳过格式无效的文本、列表和无法编码为 JSON 的值。如果找不到符合条件的对象，则返回 `"{}"`。

```python
import json

from agents import Agent, RunResult, RunResultStreaming, ToolCallOutputItem
from agents.decorators import tool


@tool
def get_forecast(city: str) -> dict[str, str]:
    """Return a sample forecast for a city."""
    return {"city": city, "forecast": "sunny"}


async def extract_json_payload(run_result: RunResult | RunResultStreaming) -> str:
    for item in reversed(run_result.new_items):
        if not isinstance(item, ToolCallOutputItem):
            continue
        value = item.output
        try:
            if isinstance(value, str):
                value = json.loads(value)
            if isinstance(value, dict):
                return json.dumps(value, allow_nan=False)
        except (TypeError, ValueError):
            continue
    return "{}"


data_agent = Agent(
    name="Weather agent",
    instructions="Call get_forecast for the requested city.",
    tools=[get_forecast],
)
json_tool = data_agent.as_tool(
    tool_name="get_forecast_json",
    tool_description="Return the forecast for a city as a JSON object.",
    custom_output_extractor=extract_json_payload,
)
```

将 `json_tool` 添加到管理智能体的 `tools` 列表中。在这里，`get_forecast` 是嵌套运行中唯一的工具。如果多个工具都返回对象，请使用 `call_id` 将每个结果与对应的 [`ToolCallItem`][agents.items.ToolCallItem] 匹配。共享数据前，请检查 `tool_name` 并验证应用所需的字段。

要获取外层工具的名称、调用 ID 或原始参数，请读取嵌套运行结果中的 [`agent_tool_invocation`][agents.result.RunResultBase.agent_tool_invocation]。请参阅[结果指南](results.md#agent-as-tool-metadata)。

### 嵌套智能体运行的流式传输 {#streaming-nested-agent-runs}

将 `on_stream` 回调传给 `as_tool`，即可监听嵌套智能体发出的流式事件，并在事件流结束后照常返回最终输出。

```python
from agents import AgentToolStreamEvent


async def handle_stream(event: AgentToolStreamEvent) -> None:
    # Inspect the underlying StreamEvent along with agent metadata.
    print(f"[stream] {event['agent'].name} :: {event['event'].type}")


billing_agent_tool = billing_agent.as_tool(
    tool_name="billing_helper",
    tool_description="Answer billing questions.",
    on_stream=handle_stream,  # Can be sync or async.
)
```

行为说明：

- 事件类型与 `StreamEvent["type"]` 中的一致：`raw_response_event`、`run_item_stream_event`、`agent_updated_stream_event`。
- 提供 `on_stream` 会自动以流式模式执行嵌套运行，并在读取完事件流后返回最终输出。
- 处理程序可以是同步的，也可以是异步的；事件在到达时按顺序传递。
- 通过模型工具调用来调用该工具时，会提供 `tool_call`；直接调用时可能为 `None`。
- 请参阅 `examples/agent_patterns/agents_as_tools_streaming.py`，其中提供了完整的可运行代码示例。

### 工具的条件式启用 {#conditional-tool-enabling}

可以使用 `is_enabled` 参数，在运行时根据条件启用或禁用智能体工具。这样就能根据上下文、用户偏好或运行时条件动态调整 LLM 可用的工具。

```python
import asyncio
from agents import Agent, AgentBase, Runner, RunContextWrapper
from pydantic import BaseModel


class LanguageContext(BaseModel):
    language_preference: str = "french_spanish"


def french_enabled(ctx: RunContextWrapper[LanguageContext], agent: AgentBase) -> bool:
    """Enable French for French+Spanish preference."""
    return ctx.context.language_preference == "french_spanish"


# Create specialized agents
spanish_agent = Agent(
    name="spanish_agent",
    instructions="You respond in Spanish. Always reply to the user's question in Spanish.",
)

french_agent = Agent(
    name="french_agent",
    instructions="You respond in French. Always reply to the user's question in French.",
)

# Create orchestrator with conditional tools
orchestrator = Agent(
    name="orchestrator",
    instructions=(
        "You are a multilingual assistant. You use the tools given to you to respond to users. "
        "You must call ALL available tools to provide responses in different languages. "
        "You never respond in languages yourself, you always use the provided tools."
    ),
    tools=[
        spanish_agent.as_tool(
            tool_name="respond_spanish",
            tool_description="Respond to the user's question in Spanish",
            is_enabled=True,  # Always enabled
        ),
        french_agent.as_tool(
            tool_name="respond_french",
            tool_description="Respond to the user's question in French",
            is_enabled=french_enabled,
        ),
    ],
)


async def main():
    context = LanguageContext(language_preference="french_spanish")
    result = await Runner.run(orchestrator, "How are you?", context=context)
    print(result.final_output)


asyncio.run(main())
```

`is_enabled` 参数接受：

-   **布尔值**：`True`（始终启用）或 `False`（始终禁用）
-   **可调用函数**：接收 `(context, agent)` 并返回布尔值的函数
-   **异步函数**：用于复杂条件逻辑的异步函数

禁用的工具在运行时对 LLM 完全不可见。这适用于：

-   按请求控制能力的可见性
-   根据环境（开发或生产）决定工具的可用性
-   对不同的工具配置进行 A/B 测试
-   根据运行时状态动态筛选工具

对于在本地配置的函数工具，Runner 也会在调用前重新求值 `is_enabled`。不过，`is_enabled` 控制的是可见性和调用分派，不能替代基于工具参数或所访问资源的授权检查。请在工具实现内部强制执行这些检查，或在适当情况下使用[工具输入安全防护措施](guardrails.md#tool-guardrails)和[审批](human_in_the_loop.md)。MCP 服务器必须自行对其受保护的操作执行授权检查。

请参阅[上下文管理](context.md#use-local-context-for-capability-visibility)，了解如何将同一应用策略用于函数工具、MCP 工具和任务转移。

## 实验性功能：Codex 工具 {#experimental-codex-tool}

`codex_tool` 封装了 Codex CLI，使智能体能够在工具调用期间执行限定在工作区内的任务（Shell 命令、文件编辑、MCP 工具）。此接口仍处于实验阶段，可能会发生变化。

如果希望主智能体在不离开当前运行的情况下，将范围明确的工作区任务委托给 Codex，就可以使用此工具。默认工具名称为 `codex`。如果设置自定义名称，该名称必须为 `codex`，或以 `codex_` 开头。如果一个智能体包含多个 Codex 工具，每个工具的名称必须唯一。

```python
from agents import Agent
from agents.extensions.experimental.codex import ThreadOptions, TurnOptions, codex_tool

agent = Agent(
    name="Codex Agent",
    instructions="Use the codex tool to inspect the workspace and answer the question.",
    tools=[
        codex_tool(
            sandbox_mode="workspace-write",
            working_directory="/path/to/repo",
            default_thread_options=ThreadOptions(
                model="gpt-6.2-sol",
                model_reasoning_effort="low",
                network_access_enabled=True,
                web_search_mode="disabled",
                approval_policy="never",
            ),
            default_turn_options=TurnOptions(
                idle_timeout_seconds=60,
            ),
            persist_session=True,
        )
    ],
)
```

可从以下几组选项入手：

-   执行范围：`sandbox_mode` 和 `working_directory` 定义 Codex 可以在哪些位置执行操作。请搭配使用这两个选项；如果工作目录不在 Git 仓库内，请设置 `skip_git_repo_check=True`。
-   线程默认设置：`default_thread_options=ThreadOptions(...)` 用于配置模型、推理强度、审批策略、其他目录、网络访问和网络检索模式。请优先使用 `web_search_mode`，而不是旧版的 `web_search_enabled`。
-   轮次默认设置：`default_turn_options=TurnOptions(...)` 用于配置每轮行为，例如 `idle_timeout_seconds` 和用于取消的可选 `signal`。
-   工具输入和输出：工具调用必须包含至少一个带有 `{ "type": "text", "text": ... }` 或 `{ "type": "local_image", "path": ... }` 的 `inputs` 项。`output_schema` 允许要求 Codex 返回结构化响应。

线程复用与持久化是彼此独立的控制项：

-   `persist_session=True` 让对同一个工具实例的多次调用复用同一个 Codex 线程。
-   `use_run_context_thread_id=True` 在运行上下文中保存线程 ID，并在共享同一个可变上下文对象的多次运行之间复用该 ID。
-   线程 ID 的优先级依次为：单次调用指定的 `thread_id`、运行上下文中的线程 ID（如果已启用），最后是配置的 `thread_id` 选项。
-   对于 `name="codex"`，默认的运行上下文键为 `codex_thread_id`；对于 `name="codex_<suffix>"`，则为 `codex_thread_id_<suffix>`。可通过 `run_context_thread_id_key` 覆盖默认值。

运行时配置：

-   身份验证：设置 `CODEX_API_KEY`（推荐）或 `OPENAI_API_KEY`，或传入 `codex_options={"api_key": "..."}`。
-   运行时：`codex_options.base_url` 会覆盖 CLI 的基础 URL。
-   可执行文件查找：设置 `codex_options.codex_path_override`（或 `CODEX_PATH`）以固定 CLI 路径。否则，SDK 会从 `PATH` 中查找 `codex`，找不到时则回退到随附的供应商可执行文件。
-   环境：`codex_options.env` 完全控制子进程的环境。提供此选项时，子进程不会继承 `os.environ`。
-   流读取限制：`codex_options.codex_subprocess_stream_limit_bytes`（或 `OPENAI_AGENTS_CODEX_SUBPROCESS_STREAM_LIMIT_BYTES`）控制 stdout/stderr 的读取限制。有效范围为 `65536` 到 `67108864`，默认值为 `8388608`。
-   流式传输：`on_stream` 接收线程和轮次的生命周期事件及条目事件（`reasoning`、`command_execution`、`mcp_tool_call`、`file_change`、`web_search`、`todo_list` 和 `error` 条目更新）。
-   输出：结果包括 `response`、`usage` 和 `thread_id`；用量会添加到 `RunContextWrapper.usage`。

参考资料：

-   [Codex 工具 API 参考](ref/extensions/experimental/codex/codex_tool.md)
-   [ThreadOptions 参考](ref/extensions/experimental/codex/thread_options.md)
-   [TurnOptions 参考](ref/extensions/experimental/codex/turn_options.md)
-   完整的可运行代码示例请参阅 `examples/tools/codex.py` 和 `examples/tools/codex_same_thread.py`。