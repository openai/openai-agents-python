---
search:
  exclude: true
---
# 工具

工具让智能体能够执行操作，例如获取数据、运行代码、调用外部 API，甚至操作计算机。SDK 支持五类工具：

-   OpenAI托管工具：在OpenAI服务器上为模型执行。
-   本地／运行时执行工具：`ComputerTool` 和 `ApplyPatchTool` 始终在你的环境中运行，而 `ShellTool` 可以在本地或托管容器中运行。
-   `FunctionTool` 实例：将任意 Python 函数封装为工具。
-   Agents as tools：将智能体作为可调用工具公开，无需完全转移任务。
-   实验性功能：Codex 工具：通过工具调用运行限定在工作区内的 Codex 任务。

## 工具类型的选择 {#choosing-a-tool-type}

你可以将此页面用作目录，然后跳转到与你所控制的运行环境相匹配的章节。

| 如果你想…… | 从这里开始 |
| --- | --- |
| 使用由OpenAI管理的工具（网络检索、文件检索、Code Interpreter、托管MCP、图像生成） | [托管工具](#hosted-tools) |
| 使用工具搜索，将大量工具的加载推迟到运行时 | [托管工具搜索](#hosted-tool-search) |
| 通过生成的 JavaScript 协调多次工具调用 | [程序化工具调用](#programmatic-tool-calling) |
| 在自己的进程或环境中运行工具 | [本地运行时工具](#local-runtime-tools) |
| 将 Python 函数封装为工具 | [函数工具](#function-tools) |
| 让一个智能体调用另一个智能体，而无需转移任务 | [Agents as tools](#agents-as-tools) |
| 通过智能体运行限定在工作区内的 Codex 任务 | [实验性功能：Codex 工具](#experimental-codex-tool) |

## 托管工具 {#hosted-tools}

使用 [`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] 时，OpenAI提供以下内置工具：

-   [`WebSearchTool`][agents.tool.WebSearchTool] 让智能体能够进行网络检索。
-   [`FileSearchTool`][agents.tool.FileSearchTool] 可从你的OpenAI向量存储中检索信息。
-   [`CodeInterpreterTool`][agents.tool.CodeInterpreterTool] 让LLM能够在沙箱环境中执行代码。
-   [`HostedMCPTool`][agents.tool.HostedMCPTool] 将远程MCP服务器上的工具提供给模型。
-   [`ImageGenerationTool`][agents.tool.ImageGenerationTool] 根据提示词生成图像。
-   [`ToolSearchTool`][agents.tool.ToolSearchTool] 让模型按需加载延迟加载的工具、命名空间或托管MCP服务器。
-   [`ProgrammaticToolCallingTool`][agents.tool.ProgrammaticToolCallingTool] 让模型通过生成的 JavaScript 协调符合条件的工具。

高级托管搜索选项：

-   除了 `vector_store_ids` 和 `max_num_results`，`FileSearchTool` 还支持 `filters`、`ranking_options` 和 `include_search_results`。将 `max_num_results` 设为 1 到 50 之间的整数；设为 `None` 或 0 则使用提供方的默认值。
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

如果希望网络检索返回图像，请设置 `search_content_types`，使其包含 `"image"`；如果模型还需要辅助性的文本结果，则同时包含 `"text"`。`image_settings.max_results` 用于请求数量为正数的图像结果，`image_settings.caption` 则在有简短描述时请求这些描述。如果包含 `"image"`，SDK 会自动请求 `web_search_call.results`。这些原始结果存储在 [`RunResult.raw_responses`](results.md#raw-responses) 的 `web_search_call` 条目中，与助手消息分开存放，并且可以包含 `image_url`、`source_website_url`、`thumbnail_url` 和 `caption`。请参阅OpenAI的[图像搜索结果指南](https://developers.openai.com/api/docs/guides/tools-web-search#image-search-results)。

### 托管工具搜索 {#hosted-tool-search}

工具搜索允许OpenAI Responses 模型将大量工具的加载推迟到运行时，因此模型只需加载当前轮次所需的工具子集。如果你有许多函数工具、命名空间组或托管MCP服务器，希望减少工具架构所占用的 token，又不想一开始就公开所有工具，此功能就很有用。

如果在构建智能体时就已确定候选工具，请优先使用托管工具搜索。如果应用程序需要动态决定加载哪些工具，Responses API 也支持由客户端执行的工具搜索，但标准的 `Runner` 不会自动执行该模式下的搜索。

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
-   为智能体配置延迟加载的工具范围时，只添加一个 `ToolSearchTool()`。
-   可搜索的范围包括 `@function_tool(defer_loading=True)`、`tool_namespace(name=..., description=..., tools=[...])` 和 `HostedMCPTool(tool_config={..., "defer_loading": True})`。
-   延迟加载的函数工具必须与 `ToolSearchTool()` 搭配使用。仅使用命名空间的配置也可以使用 `ToolSearchTool()`，以便模型按需加载合适的工具组。
-   `tool_namespace()` 将多个 `FunctionTool` 实例归入同一个命名空间，共享名称和描述。如果你有许多相关工具，例如 `crm`、`billing` 或 `shipping`，通常最适合采用这种方式。
-   OpenAI官方的最佳实践建议是[尽可能使用命名空间](https://developers.openai.com/api/docs/guides/tools-tool-search#use-namespaces-where-possible)。
-   尽可能使用命名空间或托管MCP服务器，而不是逐个配置大量延迟加载的函数。前者通常能为模型提供更清晰的高层搜索范围，也能节省更多 token。
-   同一个命名空间可以同时包含可立即调用的工具和延迟加载的工具。未设置 `defer_loading=True` 的工具仍可立即调用，而同一命名空间中的延迟加载工具则通过工具搜索加载。
-   一般来说，每个命名空间不宜过大，最好包含少于 10 个函数。
-   按名称指定的 `tool_choice` 不能以命名空间名称本身或只能延迟加载的工具为目标。请优先使用 `auto`、`required` 或实际可调用的顶层工具名称。
-   `ToolSearchTool(execution="client")` 用于手动编排 Responses 调用。如果模型发出需要由客户端执行的 `tool_search_call`，标准的 `Runner` 会抛出异常，而不会执行它。
-   工具搜索活动会以专用的条目和事件类型出现在 [`RunResult.new_items`](results.md#new-items) 和 [`RunItemStreamEvent`](streaming.md#run-item-event-names) 中。
-   请参阅 `examples/tools/tool_search.py`，其中提供了完整、可运行的代码示例，涵盖通过命名空间加载工具和使用顶层延迟加载工具两种方式。
-   官方平台指南：[工具搜索](https://developers.openai.com/api/docs/guides/tools-tool-search)。

### 程序化工具调用 {#programmatic-tool-calling}

程序化工具调用允许受支持的OpenAI Responses 模型生成 JavaScript，用于调用符合条件的工具、合并工具输出，并向模型返回一个结果。它适合范围明确、可受益于循环、分支、并行调用或中间计算的工作流，不必在每次工具调用后都与模型往返一次。

生成的程序在全新的托管 V8 环境中运行。该环境不提供 Node.js API，不允许访问文件系统或网络，也没有持久运行的进程。程序只能与明确获准使用的工具交互。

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

-   程序化工具调用仅适用于受支持的OpenAI Responses 模型。Chat Completions模型和非 Responses 后端会拒绝 `ProgrammaticToolCallingTool()` 和 `tool_choice="programmatic_tool_calling"`。
-   每个智能体最多可添加一个 `ProgrammaticToolCallingTool()`。智能体还必须提供至少一个可通过程序调用的工具，或提供一个由命名空间、延迟加载的函数或延迟加载的托管MCP服务器支持的 `ToolSearchTool()`。没有可搜索范围的独立 `ToolSearchTool()` 会被拒绝。
-   `allowed_callers` 控制工具的调用方式。省略此项时，只允许模型直接调用。使用 `["programmatic"]` 可仅允许程序调用，使用 `["direct", "programmatic"]` 则可允许两种方式。
-   可启用程序化调用的 SDK 工具类型包括 `FunctionTool`、`CustomTool`、`ShellTool`、`ApplyPatchTool`、`HostedMCPTool` 和 `CodeInterpreterTool`。函数工具、自定义工具、shell 工具和补丁应用工具直接提供 `allowed_callers`。对于托管MCP和Code Interpreter，请在 `tool_config` 中设置 `allowed_callers`。
-   对于 `@function_tool(allowed_callers=[...])`，Pydantic 模型、TypedDict 或数据类等结构化的返回类型注解会自动转换为严格的对象输出架构。返回值会先按照该架构进行验证，再传回程序。如果函数没有可用的注解，请使用 `output_type=...`；如果已有严格的对象架构，也可使用更底层的 `output_json_schema={...}` 作为替代方案。`output_type` 和 `output_json_schema` 互斥。`str`、`Any` 或 `None` 类型的返回注解不会生成输出架构。对于由程序发起且配置了输出架构的调用，默认的错误格式化器会被禁用，因为它生成的自由格式文本不符合输出架构。因此，处理函数抛出的异常会向上层传播，除非你提供自定义的 `failure_error_function` 并使其返回符合架构的 JSON。
-   由程序调用的 SDK 工具仍遵循正常的 Runner 生命周期。工具输入和输出的安全防护措施、钩子、超时、并发限制、审批、会话，以及 `RunState` 的暂停和恢复机制均继续适用。SDK 也会保留每个子调用与发起该调用的程序之间的关系。
-   只要请求中包含 `ProgrammaticToolCallingTool()`，即使程序尚未执行，模型请求的重试也会遵循更严格的安全重放限制。SDK 会对此类请求禁用由提供方管理的重试和 WebSocket 在收到事件前的重试。只有当提供方明确指出可以安全重放时，Runner 的重试策略才会发起重试；仅凭 `retry_policies.network_error()` 不会绕过此限制。
-   对于审批敏感或影响较大的工具，通常最好保留直接调用方式，以便人工在各项操作纳入更大的程序之前逐一审核。如果由程序发起的调用因等待审批而暂停，请通过 `RunState` 处理中断，然后照常恢复原来的运行。
-   程序化工具调用可以与[托管工具搜索](#hosted-tool-search)结合使用。模型必须先加载延迟加载的工具，生成的程序才能调用它们。
-   `program` 条目及其由程序发起的普通工具子调用，会以 [`ToolCallItem`][agents.items.ToolCallItem] 条目的形式出现。与之对应的 `program_output` 会以 [`ToolCallOutputItem`][agents.items.ToolCallOutputItem] 的形式出现。托管MCP的审批请求和工具目录则使用专用的MCP条目和流式事件。有关如何查看这些信息，请参阅[结果](results.md#new-items)和[流式传输](streaming.md#run-item-event-names)。
-   请参阅 `examples/tools/programmatic_tool_calling.py`，其中提供了一个完整的并发库存规划代码示例。
-   官方平台指南：[程序化工具调用](https://developers.openai.com/api/docs/guides/tools-programmatic-tool-calling)。

### 托管容器中的 shell 和技能 {#hosted-container-shell-skills}

`ShellTool` 也支持在OpenAI托管的容器中执行命令。如果你希望模型在托管容器而非本地运行环境中运行 shell 命令，请使用此模式。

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

若要在后续运行中复用现有容器，请设置 `environment={"type": "container_reference", "container_id": "cntr_..."}`。

注意事项：

-   可通过 Responses API 的 shell 工具使用托管 shell。
-   `container_auto` 为请求创建一个容器；`container_reference` 则复用现有容器。
-   `container_auto` 还可以包含 `file_ids` 和 `memory_limit`。
-   `environment.skills` 接受技能引用和内联技能包。
-   使用托管环境时，请勿在 `ShellTool` 上设置 `executor`、`needs_approval` 或 `on_approval`。
-   `network_policy` 支持 `disabled` 和 `allowlist` 两种模式。
-   在允许列表模式下，`network_policy.domain_secrets` 可以按名称注入仅限指定域名使用的密钥。
-   请参阅 `examples/tools/container_shell_skill_reference.py` 和 `examples/tools/container_shell_inline_skill.py`，其中提供了完整的代码示例。
-   OpenAI平台指南：[Shell](https://platform.openai.com/docs/guides/tools-shell)和[技能](https://platform.openai.com/docs/guides/tools-skills)。

## 本地运行时工具 {#local-runtime-tools}

本地运行时工具在模型响应之外执行。模型仍负责决定何时调用这些工具，但实际工作由你的应用程序或配置的执行环境完成。

`ComputerTool` 和 `ApplyPatchTool` 始终需要你提供本地实现。`ShellTool` 同时支持两种模式：如果你需要托管执行，请使用上文的托管容器配置；如果你希望命令在自己的进程中运行，请使用下文的本地运行时配置。

使用本地运行时工具时，你需要提供相应的实现：

-   [`ComputerTool`][agents.tool.ComputerTool]：实现 [`Computer`][agents.computer.Computer] 或 [`AsyncComputer`][agents.computer.AsyncComputer] 接口，以支持图形界面或浏览器自动化。
-   [`ShellTool`][agents.tool.ShellTool]：最新版 shell 工具，同时支持本地执行和托管容器执行。
-   [`LocalShellTool`][agents.tool.LocalShellTool]：旧版的本地 shell 集成。
-   [`ApplyPatchTool`][agents.tool.ApplyPatchTool]：实现 [`ApplyPatchEditor`][agents.editor.ApplyPatchEditor]，以便在本地应用差异补丁。如果 `ApplyPatchOperation.call_id` 可用，请用它将编辑器操作与发起该操作的工具调用关联起来。
-   可通过 `ShellTool(environment={"type": "local", "skills": [...]})` 使用本地 shell 技能。

如需为 shell 操作设置有限的超时时间，请使用以毫秒为单位的正整数。由于零在不同执行器实现中没有统一含义，SDK 在调用本地 `ShellTool` 执行器之前，会将 `0` 和 `None` 都视为未显式设置超时时间；其他不受支持的值会在调用执行器之前被拒绝。这一规则仅适用于超时字段：仍可使用 `max_output_length=0` 请求返回空的捕获输出。

### 本地 Shell 执行和文件编辑的审批 {#approval-for-local-shell-and-file-edits}

本地 `ShellTool` 和 `ApplyPatchTool` 默认为 `needs_approval=False`。采用此设置时，SDK 无需请求审批即可调用你的执行器或编辑器。命令在哪里运行、文件在哪里修改，均由你的实现决定；你的实现也必须强制落实预期的资源访问权限和隔离措施。SDK 的审批机制不提供沙箱。

对于需要审核的命令或文件编辑，请在工具上设置 `needs_approval=True`，或提供一个可调用的策略函数，对需要审批的调用返回 `True`。如果未设置 `on_approval` 回调，本次运行会在调用执行器或编辑器之前暂停，并在 `result.interruptions` 中返回待审批请求。通过 `RunState` 批准或拒绝这些请求，然后按照[人工介入指南](human_in_the_loop.md)恢复运行。

如需在应用代码中立即作出决定，请同时设置 `needs_approval` 和 `on_approval`。只有在调用需要审批且尚无审批决定时，SDK 才会调用 `on_approval`；仅设置回调并不会启用审批。有关命令行提示，请参阅 `examples/tools/shell.py`；有关手动处理中断，请参阅 `examples/tools/shell_human_in_the_loop.py`。`examples/tools/apply_patch.py` 代码示例则在编辑器内部提示确认，再修改文件。

本地 `ShellTool` 和 `ApplyPatchTool` 的持久化审批决定，可能在任务转移后沿用到另一智能体中类型和名称均相同的工具，也可能在复用同一个 `RunContextWrapper` 的不同运行之间沿用。如果执行器或编辑器的权限不同，请逐次作出审批决定；如果新一轮运行使用不同的执行权限，请使用新的包装器。详情请参阅[审批作用域警告](human_in_the_loop.md#how-the-approval-flow-works)，其中也解释了为什么逐次审批和恢复运行时覆盖上下文都不会清除已保存的审批决定。

如果应用有意授权自动执行，例如通过强制落实沙箱策略的执行器来运行命令，请保留 `needs_approval=False`。托管 Shell 环境不支持 SDK 的本地 `needs_approval` 或 `on_approval` 设置。

### 使用 `apply_diff` 预览文件编辑 {#preview-file-edits-with-apply_diff}

如果你的 `ApplyPatchEditor` 使用 [`apply_diff`][agents.apply_diff.apply_diff]，请先将返回的文本与原始文件对比，再保存更改。`apply_diff` 使用 `@@` 标头查找文本。如果同一标头匹配文件中的多行，即使补丁应用成功，也可能改错函数。

请在同一个补丁块中加入足够多的连续行，使其在原始文件中仅匹配一处。例如，如果多个函数都包含 `return 5`，请在 `@@` 下方将目标函数的声明以及中间的所有行作为未更改的文本一并纳入。在每个未更改行的开头加一个空格，并原样复制包括缩进在内的原始文本。

```diff
@@
 def read_timeout():
-    return 5
+    return 10
```

### ComputerTool 与 Responses API 的计算机工具 {#computertool-and-the-responses-computer-tool}

`ComputerTool` 仍是本地运行框架：你需要提供 [`Computer`][agents.computer.Computer] 或 [`AsyncComputer`][agents.computer.AsyncComputer] 的实现，SDK 会将该框架接入 OpenAI Responses API 的计算机工具接口。

下面的示例使用 [`gpt-6.1-terra`](https://developers.openai.com/api/docs/models/gpt-6.1-terra) 解读屏幕截图并选择浏览器操作。你也可以省略 `model`，使用[已配置的默认模型或内置默认模型](models/index.md#computertool-model-selection)。请确保所选模型支持计算机操作。

对于支持正式版 (GA) 计算机工具的模型，SDK 会发送 `{"type": "computer"}`。对于发往较早的 `computer-use-preview` 模型的请求，SDK 则继续发送预览版载荷 `{"type": "computer_use_preview", "environment": ..., "display_width": ..., "display_height": ...}`。这与平台[从 `computer-use-preview` 迁移](https://developers.openai.com/api/docs/guides/tools-computer-use-integration#migration-from-computer-use-preview)的方式一致：

-   模型：`computer-use-preview` -> `gpt-6.1-terra`
-   工具选择器：`computer_use_preview` -> `computer`
-   计算机调用格式：每个 `computer_call` 包含一个 `action` -> 在 `computer_call` 上批量提供 `actions[]`
-   截断：预览版路径要求 `ModelSettings(truncation="auto")` -> 正式版路径不再要求

SDK 根据 Responses 请求指定的模型选择计算机工具载荷。

如果存在 [`ComputerTool`][agents.tool.ComputerTool]，则 `tool_choice="computer"`、`"computer_use"` 和 `"computer_use_preview"` 均可使用，并会统一转换为与请求实际使用的模型相匹配的内置选择器。如果没有 `ComputerTool`，这些字符串仍按普通函数名称处理。

当 `ComputerTool` 由 [`ComputerProvider`][agents.tool.ComputerProvider] 工厂提供支持时，这一区别很重要。正式版 `computer` 载荷在序列化时不需要 `environment` 或屏幕尺寸，因此可以在工厂创建 `Computer` 或 `AsyncComputer` 实例之前完成序列化。兼容预览版的序列化仍需要已解析的 `Computer` 或 `AsyncComputer` 实例，以便 SDK 发送 `environment`、`display_width` 和 `display_height`。

运行时，两条路径仍使用同一个本地运行框架。预览版响应会生成 `computer_call` 项，每项包含一个 `action`；正式版响应可以批量提供 `actions[]`，SDK 会按顺序执行这些操作，再生成一个 `computer_call_output` 屏幕截图项。有关可运行的 Playwright 框架，请参阅 `examples/tools/computer_use.py`。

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
    model="gpt-6.1-terra",
)
```

#### 待审核的计算机安全检查 {#pending-computer-safety-checks}

Responses API 可以在 `computer_call` 中附带 `pending_safety_checks`，标记需要应用审核的安全问题。每项检查都有一个 `id`，还可包含 `code` 和 `message` 字段，用于说明问题类型和详细信息。这些检查由 API 提供，Agents SDK 会将其传给你的回调。有关 `pending_safety_checks` 和 `acknowledged_safety_checks`，请参阅 [Responses API 参考文档](https://developers.openai.com/api/reference/resources/responses/methods/create)；有关应用层的预防措施，请参阅[计算机操作安全指南](https://developers.openai.com/api/docs/guides/tools-computer-use#run-safely)。

配置 [`ComputerTool.on_safety_check`][agents.tool.ComputerTool.on_safety_check]，以决定是否继续执行被标记的计算机调用。只有当调用包含待审核的安全检查时，SDK 才会在执行该调用的操作前调用此回调。

每次调用回调时，都会传入一项 [`ComputerToolSafetyCheckData`][agents.tool.ComputerToolSafetyCheckData]。返回 `True` 表示确认该项检查。返回 `False` 会在执行该调用的操作或截取屏幕截图之前引发 [`UserError`][agents.exceptions.UserError]。配置回调后，SDK 要求确认所有报告的检查项。回调可以是同步的，也可以是异步的。

如果省略 `on_safety_check`，SDK 会继续执行，检查项则保持未确认状态。SDK 不会自动提示人工审核。如果你的应用要求审核被标记的调用，请显式配置该回调。例如，以下保守策略会拒绝所有被标记的调用：

```python
from agents import AsyncComputer, Computer, ComputerTool
from agents.tool import ComputerToolSafetyCheckData


def reject_flagged_call(data: ComputerToolSafetyCheckData) -> bool:
    return False


def computer_tool_with_safety_checks(computer: Computer | AsyncComputer) -> ComputerTool:
    return ComputerTool(computer=computer, on_safety_check=reject_flagged_call)
```

若要允许审核通过的调用，请将 `reject_flagged_call` 替换为一个回调，由它向应用的审核人员展示 `data.safety_check` 和拟执行的 `data.tool_call`，等待审核决定并返回该决定。遇到未知的检查代码时，也应要求审核。

不含待审核检查的计算机调用不会触发此回调。任何必须适用于每项计算机操作的策略，都应由你的计算机运行框架强制执行。如需获取人工决定，回调必须自行安排交互并返回决定；SDK 不会填充 `RunResult.interruptions`，也不会使用[人工介入](human_in_the_loop.md)中所述的暂停和恢复流程。

## 函数工具 {#function-tools}

你可以将任何 Python 函数用作工具。Agents SDK 会自动完成工具配置：

- 工具名称取自 Python 函数名（也可以自行指定）
- 工具描述取自函数的文档字符串（也可以自行指定）
- 工具输入的模式根据函数参数自动生成
- 除非禁用此功能，否则各输入的描述均取自文档字符串

使用 `@tool` 创建的工具通过只读属性 `__wrapped__` 暴露原始 Python 可调用对象。这便于检查和测试，但直接调用该对象会绕过工具的运行流程，包括模式验证、上下文注入、安全防护措施、超时、失败处理和追踪。手动创建的 `FunctionTool` 实例不提供 `__wrapped__`。

我们使用 Python 的 `inspect` 模块提取函数签名，使用 [`griffe`](https://mkdocstrings.github.io/griffe/) 解析文档字符串，并使用 `pydantic` 创建模式。

使用 OpenAI Responses 模型时，`@function_tool(defer_loading=True)` 会隐藏函数工具，直到 `ToolSearchTool()` 加载它。你也可以使用 [`tool_namespace()`][agents.tool.tool_namespace] 对相关函数工具进行分组。有关完整的配置方法和限制，请参阅[托管工具搜索](#hosted-tool-search)。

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

1. 函数参数可以使用任意 Python 类型，函数可以是同步的，也可以是异步的。
2. 如果提供了文档字符串，SDK 会从中提取函数说明和参数说明。
3. 函数可以选择将运行上下文作为第一个参数。你也可以覆盖工具名称、描述、文档字符串风格等设置。
4. 你可以将装饰后的函数传入工具列表。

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

### 异步函数工具的装饰器 {#decorating-an-async-function-tool}

如果模型收到类似 `<coroutine object ...>` 的工具结果，请检查你的装饰器。`functools.wraps` 会保留 SDK 用于生成输入模式的签名。如果普通同步包装函数返回一个协程，SDK 不会等待该协程。模型可能会收到协程的字符串表示，而工具函数体并未执行。

请将 `@tool`（或 `@function_tool`）放在最外层。用 `async def` 定义包装函数，并等待工具函数执行完毕。这个装饰器会检查调用方是否提供了非空白的城市名称。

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

对于 `city="Tokyo"`，模型会收到 `sunny in Tokyo`。如果包装函数开启了事务，请在事务内等待工具函数执行完毕，确保工具运行期间事务保持打开。

异步包装函数在事件循环上运行。如果阻塞操作可以安全地在线程中运行，请使用 `asyncio.to_thread` 将其移至工作线程，以免阻塞事件循环。

### 预订记录的后台保存 {#save-a-booking-in-the-background}

[智能体循环](running_agents.md#the-agent-loop)会等待异步函数工具执行完毕。如果需要在数据库写入完成前确认会议预订，请将写入操作交给后台工作程序。工具等待日历系统确认预订后，将保存任务提交到持久化队列。

在[后台保存预订的代码示例](https://github.com/openai/openai-agents-python/blob/main/examples/agent_patterns/background_booking.py)中，队列已接受任务，但工具在等待回复时超时。工具仍会报告已确认的预订。应用会保留原始日历事件的待保存状态，仅重试保存任务。后台工作程序将日历 ID 和事件 ID 共同用作数据库唯一键。两次投递都会更新同一行。

数据库唯一键无法防止创建第二个日历事件。调用日历系统之前，请保存一个请求 ID 以及已获批准的预订详情。同一次预订重试时应复用该 ID。如果日历系统无法保证每个请求 ID 最多对应一个事件，请[核实实际结果后再重试](human_in_the_loop.md#recovering-after-a-crash)。

### 函数工具的图像或文件输出 {#returning-images-or-files-from-function-tools}

除了文本，函数工具还可以返回一个或多个图像或文件。可以返回以下任意类型：

- 图像：[`ToolOutputImage`][agents.tool.ToolOutputImage]（或其 TypedDict 版本 [`ToolOutputImageDict`][agents.tool.ToolOutputImageDict]）
- 文件：[`ToolOutputFileContent`][agents.tool.ToolOutputFileContent]（或其 TypedDict 版本 [`ToolOutputFileContentDict`][agents.tool.ToolOutputFileContentDict]）
- 文本：字符串、可转换为字符串的对象、[`ToolOutputText`][agents.tool.ToolOutputText]（或其 TypedDict 版本 [`ToolOutputTextDict`][agents.tool.ToolOutputTextDict]）

### 自定义函数工具 {#custom-function-tools}

如果不想将 Python 函数用作工具，也可以直接创建 [`FunctionTool`][agents.tool.FunctionTool]。你需要提供：

- `name`
- `description`
- `params_json_schema`，即参数的 JSON 模式
- `on_invoke_tool`，即一个异步函数，接收 [`ToolContext`][agents.tool_context.ToolContext] 和以 JSON 字符串传入的参数，并返回工具输出（例如文本、结构化工具输出对象或输出列表）。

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

如前所述，我们会自动解析函数签名以提取工具的架构，并解析文档字符串以提取工具及各个参数的描述。以下是几点说明：

1. 函数签名由 `inspect` 模块解析。我们根据类型注解确定各参数的类型，并动态构建一个 Pydantic 模型来表示整个架构。它支持大多数类型，包括 Python 基本类型、Pydantic 模型、TypedDict 等。
2. 我们使用 `griffe` 解析文档字符串。支持的文档字符串格式有 `google`、`sphinx` 和 `numpy`。我们会尽力自动检测文档字符串的格式，但不保证检测准确。你也可以在调用 `function_tool` 时显式指定格式，或将 `use_docstring_info` 设为 `False`，以禁用文档字符串解析。对于 Google 风格的文档字符串，解析器也允许 `Args:`、`Arguments:`、`Params:` 或 `Parameters:` 小节紧接在摘要文本之后，中间无需空行。

架构提取代码位于 [`agents.function_schema`][]。

### 使用 Pydantic Field 添加参数约束和描述 {#constraining-and-describing-arguments-with-pydantic-field}

你可以使用 Pydantic 的 [`Field`](https://docs.pydantic.dev/latest/concepts/fields/) 为工具参数添加约束（例如数值的最小值和最大值、字符串的长度或匹配模式）和描述。与 Pydantic 一样，两种写法都受支持：基于默认值的写法（`arg: int = Field(..., ge=1)`）和 `Annotated`（`arg: Annotated[int, Field(..., ge=1)]`）。生成的 JSON Schema 和验证逻辑都会包含这些约束。

对于可变参数，类型注解描述的是收集到的每个值。因此，SDK 会将 `Annotated[..., Field(...)]` 约束应用于通过 `*args` 或 `**kwargs` 传入的每个值，而未传入值的可变参数仍是有效的空集合。

SDK 会忽略可变参数（`*args` 或 `**kwargs`）注解中的 `Field(description=...)`。要描述收集后的整个参数，可以在函数文档字符串中添加对应的参数条目，或在 `Annotated` 中使用字符串，例如 `*scores: Annotated[int, "Exam scores", Field(ge=0, le=100)]`。启用文档字符串解析后，如果两处都提供了描述，则以文档字符串中的描述为准。

对于 `**kwargs`，请使用 `@tool(strict_mode=False)`，并将关键字参数值放在以该参数命名的嵌套对象中。例如，带有 `**scores: int` 的工具会收到 `{"scores": {"exam": 90}}`。

请将标量位置参数值注解为 `*args: T`。如果每个位置参数值本身都是元素类型相同的元组，请使用 `*args: tuple[T, ...]`。SDK 不接受 `*args: tuple[int, str]` 等定长元组注解，因为单一的固定元组结构无法描述数量可变的一系列位置参数值。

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

### 函数工具的超时设置 {#function-tool-timeouts}

你可以使用 `@function_tool(timeout=...)` 为异步函数工具设置每次调用的超时时间。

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

达到超时时间时，默认行为是 `timeout_behavior="error_as_result"`，即向模型发送一条可见的超时消息（例如 `Tool 'slow_lookup' timed out after 2 seconds.`）。

你可以控制超时处理方式：

- `timeout_behavior="error_as_result"`（默认）：向模型返回超时消息，以便模型恢复处理。
- `timeout_behavior="raise_exception"`：抛出 [`ToolTimeoutError`][agents.exceptions.ToolTimeoutError]，使本次运行失败。
- `timeout_error_function=...`：在使用 `error_as_result` 时自定义超时消息。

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

    仅异步 `@function_tool` 处理函数支持超时配置。

### 函数工具的错误处理 {#handling-errors-in-function-tools}

使用 `@function_tool` 创建函数工具时，可以传入 `failure_error_function`。这是一个在工具调用失败时向LLM提供错误响应的函数。

- 默认情况下（即未传入该参数时），会调用 `default_tool_error_function`，告知LLM发生了错误。
- 如果传入自定义错误处理函数，则会改为调用该函数，并将其响应发送给LLM。
- 如果显式传入 `None`，工具调用中的任何错误都会被重新抛出，由你自行处理。例如，模型生成无效 JSON 时可能抛出 `ModelBehaviorError`，你的代码崩溃时可能抛出 `UserError`，等等。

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

### LangChain Runnable 引用的保留 {#preserve-citations-from-a-langchain-runnable}

将生成答案和引用的 LangChain Runnable 封装在一个函数工具中。[LangChain 引用代码示例](https://github.com/openai/openai-agents-python/blob/main/examples/agent_patterns/langchain_citations.py)通过[本地上下文](context.md#local-context)传递原始问题。智能体必须调用检索工具。[`tool_use_behavior="stop_on_first_tool"`](agents.md#tool-use-behavior) 会直接返回结果，无需再次调用模型。

要使用你的链，请调用 `await ask(Search(question, rag_chain.astream, on_text), model)`。工具会将 [`astream`](https://reference.langchain.com/python/langchain-core/runnables/base/Runnable/astream) 产生的每段新增答案文本转发给 `on_text` 预览回调。如果 Runnable 一次性返回完整结果，回调就会一次性收到整个答案。[`Runner.run_streamed()`](streaming.md#choose-what-to-show-users) 不会以流式方式传输函数工具内部生成的文本。

该工具设置了 `failure_error_function=None`，使检索错误在应用程序解析结果之前就传递给应用程序。只有在运行成功且响应符合你的引用架构后，才显示最终答案。如果任一步骤失败，请丢弃预览内容。架构检查无法判断被引用的页面是否支持答案中的说法。

如果 Runnable 需要对话历史，请将历史记录随输入一并传给它。SDK 的[会话](sessions/index.md)负责管理智能体的对话历史。此代码示例只将当前问题传给 Runnable。

## Agents as tools {#agents-as-tools}

在某些工作流中，你可能希望由一个中心智能体协调多个专业智能体，而不是转移控制权。为此，可以将智能体封装为工具。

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

### 智能体工具的自定义配置 {#customizing-tool-agents}

`agent.as_tool` 是将智能体转换为工具的便捷方法。它支持常见的运行时选项，例如 `max_turns`、`run_config`、`hooks`、`previous_response_id`、`conversation_id`、`session` 和 `needs_approval`。它还支持通过 `parameters`、`input_builder` 和 `include_input_schema` 使用结构化输入。

状态选项用于配置由工具调用启动的嵌套智能体运行；嵌套运行不会自动继承父运行的对话状态。要在父运行和嵌套运行之间共享客户端管理的历史记录，请显式向两者传入同一个 `session`。与 `Runner.run` 一样，请为嵌套运行选择一种状态管理方式：使用由客户端管理的 `session`，或通过 `previous_response_id` 或 `conversation_id` 由服务器管理续接状态。

```python
from agents.decorators import tool


@tool
async def run_my_agent() -> str:
    """A tool that runs the agent with custom configs"""

    agent = Agent(name="My agent", instructions="...")

    result = await Runner.run(agent, input="...", max_turns=5, run_config=...)

    return str(result.final_output)
```

### 智能体工具的结构化输入 {#structured-input-for-tool-agents}

默认情况下，`Agent.as_tool()` 接受一个仅包含一个字符串字段 `input`（`{"input": "..."}`）的对象，但你可以通过传入 `parameters`（Pydantic 模型类型或 dataclass 类型）来定义对外公开的结构化架构。

其他选项：

- `include_input_schema=True` 会在生成的嵌套运行输入中包含完整的 JSON Schema。
- `input_builder=...` 让你完全自定义如何将结构化工具参数转换为嵌套智能体的输入。
- `RunContextWrapper.tool_input` 在嵌套运行上下文中保存解析后的结构化数据。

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

有关完整可运行的代码示例，请参阅 `examples/agent_patterns/agents_as_tools_structured.py`。

### 智能体工具的审批机制 {#approval-gates-for-tool-agents}

`Agent.as_tool(..., needs_approval=...)` 使用与 `function_tool` 相同的审批流程。如果需要审批，运行会暂停，待审批项会显示在 `result.interruptions` 中；随后使用 `result.to_state()`，并在调用 `state.approve(...)` 或 `state.reject(...)` 后恢复运行。有关完整的暂停和恢复流程，请参阅[人在回路指南](human_in_the_loop.md)。

### 自定义输出提取 {#custom-output-extraction}

向 `Agent.as_tool()` 传入 `custom_output_extractor`，即可决定管理智能体接收哪些内容。你的异步函数接收嵌套运行结果，并返回一个字符串作为工具输出。

下面的天气智能体调用了一个返回字典的工具。[`ToolCallOutputItem.output`][agents.items.ToolCallOutputItem] 保存工具返回的原始值。

提取函数按从新到旧的顺序检查工具结果，返回找到的第一个 JSON 对象，无论工具返回的是字典还是 JSON 文本。它会跳过格式不正确的文本、列表以及无法编码为 JSON 的值。如果找不到符合条件的对象，则返回 `"{}"`。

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

将 `json_tool` 添加到管理智能体的 `tools` 列表中。这里，`get_forecast` 是嵌套运行中唯一的工具。如果有多个工具返回对象，请使用 `call_id` 将各个结果与对应的 [`ToolCallItem`][agents.items.ToolCallItem] 匹配。共享数据之前，请检查 `tool_name`，并验证应用程序所需的字段。

要获取外层工具的名称、调用 ID 或原始参数，请读取嵌套运行结果上的 [`agent_tool_invocation`][agents.result.RunResultBase.agent_tool_invocation]。请参阅[结果指南](results.md#agent-as-tool-metadata)。

### 嵌套智能体运行的流式传输 {#streaming-nested-agent-runs}

向 `as_tool` 传入 `on_stream` 回调，即可监听嵌套智能体发出的流式事件，同时仍能在流结束后获得其最终输出。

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

相关行为：

- 事件类型与 `StreamEvent["type"]` 一致：`raw_response_event`、`run_item_stream_event`、`agent_updated_stream_event`。
- 提供 `on_stream` 后，嵌套智能体会自动以流式模式运行，并在处理完流中的所有事件后返回最终输出。
- 处理函数可以是同步的，也可以是异步的；事件会按到达顺序逐个传递。
- 通过模型发出的工具调用来调用该工具时，会提供 `tool_call`；直接调用时，该值可能为 `None`。
- 有关完整可运行的代码示例，请参阅 `examples/agent_patterns/agents_as_tools_streaming.py`。

### 工具的条件启用 {#conditional-tool-enabling}

你可以使用 `is_enabled` 参数在运行时按条件启用或禁用智能体工具。这样，你可以根据上下文、用户偏好或运行时条件，动态筛选LLM可用的工具。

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

- **布尔值**: `True`（始终启用）或 `False`（始终禁用）
- **可调用函数**: 接收 `(context, agent)` 并返回布尔值的函数
- **异步函数**: 用于处理复杂条件逻辑的异步函数

禁用的工具在运行时对LLM完全不可见，因此此功能适用于：

- 按请求控制能力的可见性
- 按环境控制工具的可用性（开发环境与生产环境）
- 对不同的工具配置进行 A/B 测试
- 根据运行时状态动态筛选工具

对于在本地配置的函数工具，运行器还会在调用前重新评估 `is_enabled`。不过，`is_enabled` 只控制工具的可见性和调用分发，不能替代基于工具参数或所访问资源的授权检查。请在工具实现内部执行这些检查，或在适当时使用[工具输入安全防护措施](guardrails.md#tool-guardrails)和[审批机制](human_in_the_loop.md)。MCP服务器必须自行对其受保护的操作进行授权。

请参阅[上下文管理](context.md#use-local-context-for-capability-visibility)，了解如何将同一套应用策略应用于函数工具、MCP工具和任务转移。

## 实验性功能：Codex 工具 {#experimental-codex-tool}

`codex_tool` 封装了 Codex CLI，使智能体能够在一次工具调用中执行工作区范围内的任务（运行 shell 命令、编辑文件、调用MCP工具）。此接口仍处于实验阶段，可能会发生变化。

如果你希望主智能体在不退出当前运行的情况下，将一项范围明确的工作区任务委托给 Codex，可以使用此工具。默认工具名称为 `codex`。如果设置自定义名称，该名称必须为 `codex`，或以 `codex_` 开头。如果一个智能体包含多个 Codex 工具，每个工具都必须使用唯一的名称。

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

建议先了解以下几组选项：

- 执行范围：`sandbox_mode` 和 `working_directory` 定义 Codex 可以在哪些位置执行操作。请搭配使用这两个选项；如果工作目录不在 Git 仓库中，请设置 `skip_git_repo_check=True`。
- 线程默认设置：`default_thread_options=ThreadOptions(...)` 用于配置模型、推理强度、审批策略、额外目录、网络访问权限和网络检索模式。建议使用 `web_search_mode`，而不是旧版的 `web_search_enabled`。
- 轮次默认设置：`default_turn_options=TurnOptions(...)` 用于配置每轮的行为，例如 `idle_timeout_seconds`，以及用于取消操作的可选项 `signal`。
- 工具输入和输出：每次工具调用都必须包含至少一个带有 `{ "type": "text", "text": ... }` 或 `{ "type": "local_image", "path": ... }` 的 `inputs` 项。通过 `output_schema` 可以要求 Codex 返回结构化响应。

线程复用和持久化是两项独立的设置：

- `persist_session=True` 让同一工具实例的多次调用复用同一个 Codex 线程。
- `use_run_context_thread_id=True` 将线程 ID 保存在运行上下文中，使共享同一个可变上下文对象的多次运行能够复用该 ID。
- 线程 ID 的优先级从高到低依次为：单次调用指定的 `thread_id`、运行上下文中的线程 ID（如果已启用此功能）、通过 `thread_id` 选项配置的线程 ID。
- 对于 `name="codex"`，默认的运行上下文键是 `codex_thread_id`；对于 `name="codex_<suffix>"`，则是 `codex_thread_id_<suffix>`。可通过 `run_context_thread_id_key` 覆盖默认键。

运行时配置：

- 身份验证：设置 `CODEX_API_KEY`（推荐）或 `OPENAI_API_KEY`，也可以传入 `codex_options={"api_key": "..."}`。
- 运行时：`codex_options.base_url` 可覆盖 CLI 的基准 URL。
- 可执行文件查找：设置 `codex_options.codex_path_override`（或 `CODEX_PATH`）以指定固定的 CLI 路径。否则，SDK 会从 `PATH` 中查找 `codex`，找不到时则使用随附的供应商二进制文件。
- 环境：`codex_options.env` 完全控制子进程的环境。提供此设置后，子进程不会继承 `os.environ`。
- 流读取限制：`codex_options.codex_subprocess_stream_limit_bytes`（或 `OPENAI_AGENTS_CODEX_SUBPROCESS_STREAM_LIMIT_BYTES`）控制标准输出和标准错误流的读取上限。有效范围为 `65536` 至 `67108864`，默认为 `8388608`。
- 流式传输：`on_stream` 接收线程和轮次的生命周期事件，以及条目事件（`reasoning`、`command_execution`、`mcp_tool_call`、`file_change`、`web_search`、`todo_list` 和 `error` 条目更新）。
- 输出：结果包含 `response`、`usage` 和 `thread_id`；用量会计入 `RunContextWrapper.usage`。

参考资料：

- [Codex 工具 API 参考](ref/extensions/experimental/codex/codex_tool.md)
- [ThreadOptions 参考](ref/extensions/experimental/codex/thread_options.md)
- [TurnOptions 参考](ref/extensions/experimental/codex/turn_options.md)
- 完整的可运行代码示例请参阅 `examples/tools/codex.py` 和 `examples/tools/codex_same_thread.py`。