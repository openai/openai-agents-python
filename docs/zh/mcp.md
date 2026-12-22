---
search:
  exclude: true
---
# Model context protocol (MCP)

[Model context protocol](https://modelcontextprotocol.io/introduction)（MCP）规范了应用程序向语言模型公开工具和上下文的方式。官方文档这样介绍：

> MCP是一种开放协议，规范了应用程序向LLM提供上下文的方式。可以把MCP想象成 AI 应用的 USB-C 端口。正如 USB-C 为设备连接各种外设和配件提供了统一的方式，MCP也为 AI 模型连接不同的数据源和工具提供了统一的方式。

Agents Python SDK 支持多种MCP传输方式。你可以复用现有的MCP服务器，也可以自行构建服务器，向智能体提供由文件系统、HTTP 或连接器支持的工具。

!!! warning "仅连接受信任的MCP服务器"

    MCP工具可以访问并公开模型上下文中的数据，也可以使用你提供的凭据执行操作。请仅连接受信任的服务器，使用权限最小化的凭据，将访问令牌放在授权字段或请求头中而不是 URL 中，并要求对敏感操作进行审批。请参阅[OpenAI MCP安全指南](https://developers.openai.com/api/docs/guides/tools-connectors-mcp#risks-and-safety)。

## MCP集成方式的选择 {#choosing-an-mcp-integration}

将MCP服务器接入智能体之前，请先确定工具调用应在哪里执行，以及哪些传输方式可用。下表概述了 Python SDK 支持的选项。

| 需求 | 推荐选项 |
| ------------------------------------------------------------------------------------ | ----------------------------------------------------- |
| 让OpenAI的 Responses API 代表模型调用可公开访问的MCP服务器 | 通过[`HostedMCPTool`][agents.tool.HostedMCPTool]使用**托管式MCP服务器工具** |
| 连接你在本地或远程运行的 Streamable HTTP 服务器 | 通过[`MCPServerStreamableHttp`][agents.mcp.server.MCPServerStreamableHttp]使用**Streamable HTTP MCP服务器** |
| 与实现基于 HTTP 的服务器发送事件（SSE）的服务器通信 | 通过[`MCPServerSse`][agents.mcp.server.MCPServerSse]使用**基于 HTTP 的 SSE MCP服务器** |
| 启动本地进程并通过 stdin/stdout 通信 | 通过[`MCPServerStdio`][agents.mcp.server.MCPServerStdio]使用**stdio MCP服务器** |

以下各节介绍每种选项、配置方式以及适用场景。

对于远程MCP服务器，请从服务器提供方的文档中获取端点 URL 和身份验证要求。你也可以在[官方MCP注册表](https://registry.modelcontextprotocol.io/)中查找已发布的服务器。请将 SDK 配置为使用提供方的MCP端点 URL；该地址可能与提供方的网站 URL 不同。

## MCP Python SDK v1 和 v2 {#mcp-python-sdk-v1-and-v2}

Agents SDK 通过依赖版本范围`mcp>=1.19.0,<3`支持`mcp` Python 包的两个主版本。已安装的`mcp`包版本与客户端和服务器协商出的MCP协议版本是两回事。Agents SDK 会检测已安装包的主版本，并自动适配 stdio、SSE 和 Streamable HTTP 连接，因此常规服务器配置无需指定版本。

如果安装了MCP Python SDK v2，Agents SDK 会使用`mode="auto"`，基于已配置的本地传输创建 v2 的`mcp.Client`。客户端先按已安装的MCP SDK 所支持的最新协议版本发送`server/discover`探测请求。较新的服务器会响应该探测，客户端采用返回的协商结果。如果旧版服务器不支持`server/discover`，客户端会回退到旧版`initialize`握手，并使用握手协商出的协议版本。因此，安装MCP Python SDK v2 并不会强制所有连接使用最新的MCP协议版本。请参阅MCP Python SDK 的[协议版本协商指南](https://py.sdk.modelcontextprotocol.io/protocol-versions/)。

大多数应用应让依赖解析器选择兼容的版本。如果应用必须固定在某个主版本，请在`openai-agents`之外添加显式的版本约束：

```bash
# MCP Python SDK v1
pip install "mcp>=1.19.0,<2"

# MCP Python SDK v2
pip install "mcp>=2,<3"
```

自定义 HTTP 传输时，必须使用已安装的MCP包所使用的 HTTP 技术栈：

| 自定义项 | MCP Python SDK v1 | MCP Python SDK v2 |
| --- | --- | --- |
| `params["auth"]` | `httpx.Auth` | `httpx2.Auth` |
| `params["httpx_client_factory"]`的返回值 | `httpx.AsyncClient` | `httpx2.AsyncClient` |
| `MCPServerStreamableHttp`的`params["ignore_initialized_notification_failure"] = True` | 支持 | 不支持；会在连接前被拒绝 |

尽可能使用`Authorization`请求头，如下面的 Streamable HTTP 示例所示；`Authorization`请求头在两个包版本中都可以原样使用。当应用提供`params["auth"]`或`params["httpx_client_factory"]`时，这些值必须使用与已安装的`mcp`包主版本相匹配的 HTTP 类型。如果应用设置了`MCPServerStreamableHttp`的`params["ignore_initialized_notification_failure"] = True`，则必须继续使用`mcp<2`，或在升级前禁用该选项。

这些本地`mcp`依赖要求不适用于[`HostedMCPTool`][agents.tool.HostedMCPTool]，因为远程MCP连接由OpenAI的 Responses API 管理。

## 智能体级别的MCP配置 {#agent-level-mcp-configuration}

除了选择传输方式，还可以通过设置`Agent.mcp_config`来调整MCP工具的准备方式。

```python
from agents import Agent

agent = Agent(
    name="Assistant",
    mcp_servers=[server],
    mcp_config={
        # Try to convert MCP tool schemas to strict JSON schema.
        "convert_schemas_to_strict": True,
        # If None, MCP tool failures are raised as exceptions instead of
        # returning model-visible error text.
        "failure_error_function": None,
        # Prefix local MCP tool names with their server name.
        "include_server_in_tool_names": True,
    },
)
```

说明：

- `convert_schemas_to_strict`会尽力转换模式。如果无法转换，则使用原始模式。
- `failure_error_function`控制如何向模型呈现MCP工具调用失败。
- 未设置`failure_error_function`时，SDK 使用默认的工具错误格式化器。
- 服务器级别的`failure_error_function`会覆盖该服务器的`Agent.mcp_config["failure_error_function"]`。
- `include_server_in_tool_names`默认不启用。启用后，每个本地MCP工具都会以一个确定性的、带服务器前缀的名称公开给模型，有助于避免多个MCP服务器发布同名工具时发生冲突。生成的名称仅使用安全的 ASCII 字符，不超过`FunctionTool`实例的名称长度限制，也不会与同一智能体上本地`FunctionTool`实例或已启用的任务转移的配置名称冲突。SDK 仍会在原MCP服务器上使用原工具名称进行调用。

## 各传输方式的通用用法 {#shared-patterns-across-transports}

选定传输方式后，大多数集成还需要考虑以下事项：

- 如何只公开部分工具（[工具筛选](#tool-filtering)）。
- 服务器是否也提供可复用的提示词（[提示词](#prompts)）。
- 是否应缓存`list_tools()`（[缓存](#caching)）。
- 如何在追踪中查看MCP活动（[追踪](#tracing)）。

对于本地MCP服务器（`MCPServerStdio`、`MCPServerSse`、`MCPServerStreamableHttp`），审批策略和逐次调用的`_meta`载荷也是通用概念。Streamable HTTP 一节提供了最完整的示例，同样的做法也适用于其他本地传输方式。

## 1. 托管式MCP服务器工具 {#1-hosted-mcp-server-tools}

托管工具的整个调用往返过程都在OpenAI的基础设施中执行。你的代码无需列出和调用工具；[`HostedMCPTool`][agents.tool.HostedMCPTool]会将服务器标签（以及可选的连接器元数据）转发给 Responses API。模型可以列出远程服务器的工具并调用它们，无需再回调你的 Python 进程。目前，托管工具适用于支持 Responses API 托管式MCP集成的OpenAI模型。

### 基本托管式MCP工具 {#basic-hosted-mcp-tool}

要创建托管工具，请将[`HostedMCPTool`][agents.tool.HostedMCPTool]添加到智能体的`tools`列表中。`tool_config`
字典的结构与发送给 REST API 的 JSON 相同：

```python
import asyncio

from agents import Agent, HostedMCPTool, Runner


async def main() -> None:
    agent = Agent(
        name="Assistant",
        instructions="Use the DeepWiki hosted MCP server to inspect openai/openai-agents-python.",
        tools=[
            HostedMCPTool(
                tool_config={
                    "type": "mcp",
                    "server_label": "deepwiki",
                    "server_url": "https://mcp.deepwiki.com/mcp",
                    "require_approval": "never",
                }
            )
        ],
    )

    result = await Runner.run(
        agent,
        "Which language is the repository openai/openai-agents-python written in?",
    )
    print(result.final_output)


asyncio.run(main())
```

托管服务器会自动公开其工具，无需将服务器添加到`mcp_servers`。

如果希望托管工具搜索按需加载托管式MCP服务器，请设置`tool_config["defer_loading"] = True`，并将[`ToolSearchTool`][agents.tool.ToolSearchTool]添加到智能体。这仅适用于OpenAI的 Responses 模型。完整的工具搜索配置和限制请参阅[工具](tools.md#hosted-tool-search)。

### 托管式MCP结果的流式传输 {#streaming-hosted-mcp-results}

托管工具与函数工具支持结果流式传输的方式完全相同。使用`Runner.run_streamed`，
可以在模型仍在运行时逐步接收MCP输出：

```python
result = Runner.run_streamed(agent, "Summarise this repository's top languages")
async for event in result.stream_events():
    if event.type == "run_item_stream_event":
        print(f"Received: {event.item}")
print(result.final_output)
```

### 可选的审批流程 {#optional-approval-flows}

如果服务器可以执行敏感操作，可以要求每次执行工具前先进行人工审批或程序化审批。在`tool_config`中配置`require_approval`，可指定一项统一策略（`"always"`、`"never"`），也可提供一个将工具名称映射到策略的字典。要在 Python 中作出审批决定，请提供`on_approval_request`回调。

```python
from agents import MCPToolApprovalFunctionResult, MCPToolApprovalRequest

SAFE_TOOLS = {"read_wiki_structure", "read_wiki_contents", "ask_wiki_question"}


def approve_tool(request: MCPToolApprovalRequest) -> MCPToolApprovalFunctionResult:
    if request.data.name in SAFE_TOOLS:
        return {"approve": True}
    return {"approve": False, "reason": "Escalate to a human reviewer"}


agent = Agent(
    name="Assistant",
    tools=[
        HostedMCPTool(
            tool_config={
                "type": "mcp",
                "server_label": "deepwiki",
                "server_url": "https://mcp.deepwiki.com/mcp",
                "require_approval": "always",
            },
            on_approval_request=approve_tool,
        )
    ],
)
```

回调可以是同步的，也可以是异步的。每当模型需要审批信息才能继续运行时，都会调用该回调。

### 由连接器支持的托管服务器 {#connector-backed-hosted-servers}

托管式MCP也支持OpenAI连接器。无需指定`server_url`，改为提供`connector_id`和访问令牌即可。Responses API 负责身份验证，托管服务器负责公开连接器的工具。

```python
import os

HostedMCPTool(
    tool_config={
        "type": "mcp",
        "server_label": "google_calendar",
        "connector_id": "connector_googlecalendar",
        "authorization": os.environ["GOOGLE_CALENDAR_AUTHORIZATION"],
        "require_approval": "never",
    }
)
```

完整可运行的托管工具代码示例（包括流式传输、审批和连接器）位于[`examples/hosted_mcp`](https://github.com/openai/openai-agents-python/tree/main/examples/hosted_mcp)。

## 2. Streamable HTTP MCP服务器 {#2-streamable-http-mcp-servers}

如果你希望自行管理网络连接，请使用[`MCPServerStreamableHttp`][agents.mcp.server.MCPServerStreamableHttp]。如果需要掌控传输过程，或希望在自己的基础设施内运行服务器并保持较低延迟，Streamable HTTP 服务器很合适。

如果不想启动本地服务器也想试用 Streamable HTTP，可以连接受信任的远程服务器。下面的示例不会发送MCP令牌，因此请确认服务器允许匿名请求。该脚本只打印工具名称，不会调用任何工具或模型。

```python
import asyncio

from agents.mcp import MCPServerStreamableHttp


async def main() -> None:
    async with MCPServerStreamableHttp(
        name="DeepWiki",
        params={"url": "https://mcp.deepwiki.com/mcp", "timeout": 15},
        client_session_timeout_seconds=15,
    ) as server:
        print([tool.name for tool in await server.list_tools()])


asyncio.run(main())
```

调用`await server.list_tools()`无需OpenAI API 密钥。[完整的 DeepWiki 代码示例](https://github.com/openai/openai-agents-python/tree/main/examples/mcp/streamable_http_remote_example)会运行智能体，因此需要`OPENAI_API_KEY`。

要让智能体使用要求提供 Bearer 令牌的本地服务器，请同时设置`OPENAI_API_KEY`和`MCP_SERVER_TOKEN`。请通过`Authorization`请求头传递MCP令牌。

```python
import asyncio
import os

from agents import Agent, Runner
from agents.mcp import MCPServerStreamableHttp
from agents.model_settings import ModelSettings


async def main() -> None:
    token = os.environ["MCP_SERVER_TOKEN"]
    async with MCPServerStreamableHttp(
        name="Streamable HTTP Python Server",
        params={
            "url": "http://localhost:8000/mcp",
            "headers": {"Authorization": f"Bearer {token}"},
            "timeout": 10,
        },
        cache_tools_list=True,
    ) as server:
        agent = Agent(
            name="Assistant",
            instructions="Use the MCP tools to answer the questions.",
            mcp_servers=[server],
            model_settings=ModelSettings(tool_choice="required"),
        )

        result = await Runner.run(agent, "Add 7 and 22.")
        print(result.final_output)


asyncio.run(main())
```

构造函数还接受以下选项：

- `client_session_timeout_seconds`控制MCP ClientSession 的读取超时，在`MCPServerStdio`、`MCPServerSse`和`MCPServerStreamableHttp`上默认为`5`秒。能用`datetime.timedelta`表示且至少为一微秒的有限正值会设置有限超时；`None`和`0`会禁用超时。其他值会在构造服务器对象时被拒绝。
- `use_structured_content`控制是否优先使用`tool_result.structured_content`而不是文本输出。
- `max_retry_attempts`限制 SDK 在此服务器上重试`list_tools()`和`call_tool()`的次数。默认值（`0`）禁用这些重试。`-1`会取消次数限制。

    如果某个工具发起了退款，但响应丢失，重试可能导致重复退款。只有当你在该服务器上调用的所有工具都可以安全地重复执行时，才应启用重试。例如，如果支付服务确保每个幂等键只对应一次退款，退款工具就可以在每次尝试时复用同一幂等键。否则，请保持重试关闭。再次尝试前，请确认服务已处理完第一次请求，且未实际应用该变更。

- `retry_backoff_seconds_base`设置指数退避的基础延迟（以秒为单位）。
- `retry_backoff_seconds_max`设置两次尝试之间重试延迟的上限（以秒为单位）；`None`（默认值）不限制指数退避的延迟。
- `max_list_pages`限制每次自动调用`list_tools()`或`list_prompts()`时可以成功获取的页数。`None`（默认值）不设页数上限。如果设置了正整数上限，恰好在最后一个允许的页面完成仍视为成功；如需继续获取，则会引发`UserError`，不会返回或缓存不完整的列表。
- `tool_filter`允许只公开部分工具（参见[工具筛选](#tool-filtering)）。
- `require_approval`为本地MCP工具启用人工参与的审批策略。
- `failure_error_function`自定义模型可见的MCP工具失败消息；将其设为`None`则会直接抛出错误。
- `tool_meta_resolver`在`call_tool()`之前为每次调用注入MCP `_meta`载荷。
- `custom_data_extractor`接收`MCPToolCustomDataContext`，并返回仅供 SDK 使用的自定义数据，用于生成的MCP工具输出项。

### 本地MCP服务器的审批策略 {#approval-policies-for-local-mcp-servers}

`MCPServerStdio`、`MCPServerSse`和`MCPServerStreamableHttp`均接受`require_approval`。

支持的形式：

- 适用于所有工具的`"always"`或`"never"`。
- `True`要求审批所有工具，`False`则不要求审批任何工具（分别等同于`"always"`和`"never"`）。
- 逐工具映射，例如`{"delete_file": "always", "read_file": "never"}`。
- 分组对象：`{"always": {"tool_names": [...]}, "never": {"tool_names": [...]}}`。
- 签名为`(run_context, agent, tool) -> bool | Awaitable[bool]`的同步或异步可调用对象。返回`True`表示需要审批，返回`False`表示允许未经审批直接调用。

逐工具映射和分组对象都按MCP工具名称精确匹配。未列出的工具无需审批即可运行，包括服务器之后新增的工具。`"*"`只匹配名为`*`的工具。

设置`require_approval="always"`即可要求审批所有工具。要设置例外，请使用可调用对象。此示例要求审批除`list_files`之外的所有工具。

```python
from agents.mcp import MCPServerStreamableHttp

server = MCPServerStreamableHttp(
    name="Filesystem MCP",
    params={"url": "http://localhost:8000/mcp"},
    require_approval=lambda run_context, agent, tool: tool.name not in {"list_files"},
)
```

该可调用对象会收到当前的`RunContextWrapper`、智能体以及原始的MCP SDK `Tool`，其中包含`tool.annotations`。它可以根据应用上下文或工具元数据判断是否需要审批。服务器提供的注解仅供参考；只有当应用信任服务器对工具的分类时，才应依据这些注解跳过审批。

与`FunctionTool.needs_approval`可调用对象不同，本地MCP的`require_approval`可调用对象不会收到具体调用的参数或调用 ID。

如果直接调用`MCPUtil.to_function_tool()`而未提供`agent`，则不会执行可调用策略，转换后的工具将需要审批。这种默认要求审批的回退机制适用于旧式直接转换调用。

完整的暂停和恢复流程请参阅[人工参与](human_in_the_loop.md)和`examples/mcp/get_all_mcp_tools_example/main.py`。

### 使用`tool_meta_resolver`设置逐次调用的元数据 {#per-call-metadata-with-tool_meta_resolver}

如果MCP服务器要求在`_meta`中提供请求元数据（例如租户 ID 或追踪上下文），请使用`tool_meta_resolver`。下面的示例假定你调用`Runner.run(...)`时，将`dict`作为`context`传入。

```python
from agents.mcp import MCPServerStreamableHttp, MCPToolMetaContext


def resolve_meta(context: MCPToolMetaContext) -> dict[str, str] | None:
    run_context_data = context.run_context.context or {}
    tenant_id = run_context_data.get("tenant_id")
    if tenant_id is None:
        return None
    return {"tenant_id": str(tenant_id), "source": "agents-sdk"}


server = MCPServerStreamableHttp(
    name="Metadata-aware MCP",
    params={"url": "http://localhost:8000/mcp"},
    tool_meta_resolver=resolve_meta,
)
```

如果运行上下文是 Pydantic 模型、数据类或自定义类，请改用属性访问来读取租户 ID。

### 任务转移中的凭据 {#credentials-across-handoffs}

如果两个智能体共用一个`MCPServerStreamableHttp`实例，且该实例在`params["headers"]`中配置了固定的`Authorization`请求头，那么MCP服务器在任务转移前后收到的是同一凭据。

如果服务器需要区分这两个智能体，请为每个智能体创建单独的`MCPServerStreamableHttp`实例。两个实例可以使用同一个 URL。为每个实例提供一份凭据，使服务器能够验证它属于相应的智能体。将每个实例添加到相应智能体的`mcp_servers`列表中。

对于每次工具调用，MCP服务器都必须验证凭据，并检查调用方是否有权对所请求的资源使用该工具。客户端可通过`tool_meta_resolver`在`_meta`中提供任意智能体名称。这个未经签名的标签只能用于日志记录，切勿用它授予访问权限。

### MCP工具输出：文本、图像及其他内容 {#mcp-tool-outputs-text-images-and-other-content}

当MCP结果使用内容块时，SDK 会将文本内容作为文本输出转发，并将图像内容映射为工具输出中的图像类型条目。对于其他MCP内容块类型，包括音频块和资源块，SDK 会将该内容块序列化为有效的 JSON，并作为文本输出转发。包含多个内容块的响应会作为输出项列表转发。如果`use_structured_content=True`选中了非空且不表示错误的`structuredContent`载荷，则该结构化载荷优先于内容块。结构化内容缺失或为空时，则回退到内容块。

在`custom_data_extractor`回调中，使用`context.tool_output`查看 SDK 选中的结果。例如，如果 SDK 选中了数组`["sale", "clearance"]`，此字段包含该数组的 JSON 字符串。如果 SDK 改用内容块，此字段则包含转换后的内容块。

`context.structured_content`保存 JSON 对象的只读副本。对于数组、标量或缺失值，该字段为`None`。

## 3. 基于 HTTP 的 SSE MCP服务器 {#3-http-with-sse-mcp-servers}

!!! warning

    MCP项目已弃用服务器发送事件（SSE）传输方式。新集成请优先使用 Streamable HTTP 或 stdio，仅为旧版服务器保留 SSE。

如果MCP服务器实现了基于 HTTP 的 SSE 传输，请实例化[`MCPServerSse`][agents.mcp.server.MCPServerSse]。除传输方式外，其 API 与 Streamable HTTP 服务器完全相同。

```python
from agents import Agent, Runner
from agents.model_settings import ModelSettings
from agents.mcp import MCPServerSse

workspace_id = "demo-workspace"

async with MCPServerSse(
    name="SSE Python Server",
    params={
        "url": "http://localhost:8000/sse",
        "headers": {"X-Workspace": workspace_id},
    },
    cache_tools_list=True,
) as server:
    agent = Agent(
        name="Assistant",
        mcp_servers=[server],
        model_settings=ModelSettings(tool_choice="required"),
    )
    result = await Runner.run(agent, "What's the weather in Tokyo?")
    print(result.final_output)
```

## 4. stdio MCP服务器 {#4-stdio-mcp-servers}

对于作为本地子进程运行的MCP服务器，请使用[`MCPServerStdio`][agents.mcp.server.MCPServerStdio]。SDK 会启动该进程，保持管道打开，并在退出上下文管理器时自动关闭管道。这种方式适合快速验证概念，也适用于仅提供命令行入口的服务器。

```python
from pathlib import Path
from agents import Agent, Runner
from agents.mcp import MCPServerStdio

current_dir = Path(__file__).parent
samples_dir = current_dir / "sample_files"

async with MCPServerStdio(
    name="Filesystem Server via npx",
    params={
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-filesystem", str(samples_dir)],
    },
    client_session_timeout_seconds=30,
) as server:
    agent = Agent(
        name="Assistant",
        instructions="Use the files in the sample directory to answer questions.",
        mcp_servers=[server],
    )
    result = await Runner.run(agent, "List the files available to you.")
    print(result.final_output)
```

!!! tip "包运行器的冷启动"

    `npx -y`和`uvx`等包运行器可能会在MCP服务器启动前下载软件包。请在连接前预先安装软件包，避免下载占用连接建立时间。

    此示例调大了`client_session_timeout_seconds`，为初始化和后续会话请求留出更多时间。在MCP Python SDK v1 中，这也能为初始化期间下载软件包留出时间。在MCP Python SDK v2 中，首次`server/discover`请求有独立的超时设置，不受此选项影响。如果 v2 冷启动较慢，请预先安装软件包；仅延长会话超时无法控制连接建立的所有阶段。

## 5. MCP服务器管理器 {#5-mcp-server-manager}

如果有多个MCP服务器，请使用`MCPServerManager`提前建立连接，并将成功连接的服务器提供给智能体。有关构造函数选项和重连行为，请参阅[MCPServerManager API 参考](ref/mcp/manager.md)。

```python
from agents import Agent, Runner
from agents.mcp import MCPServerManager, MCPServerStreamableHttp

servers = [
    MCPServerStreamableHttp(name="calendar", params={"url": "http://localhost:8000/mcp"}),
    MCPServerStreamableHttp(name="docs", params={"url": "http://localhost:8001/mcp"}),
]

async with MCPServerManager(servers) as manager:
    agent = Agent(
        name="Assistant",
        instructions="Use MCP tools when they help.",
        mcp_servers=manager.active_servers,
    )
    result = await Runner.run(agent, "Which MCP tools are available?")
    print(result.final_output)
```

主要行为：

- 当`drop_failed_servers=True`（默认设置）时，`active_servers`仅包含成功连接的服务器。
- 如果输入的可迭代对象中多次出现同一个服务器对象，管理器仅管理该服务器一次：`all_servers`和`active_servers`中各只有一条对应记录，连接和清理也各执行一次。
- 失败记录保存在`failed_servers`和`errors`中。
- 设置`strict=True`可在首次连接失败时抛出异常。
- 调用`reconnect(failed_only=True)`可重试连接失败的服务器，调用`reconnect(failed_only=False)`可重启所有服务器。
- 对`connect_all()`、`reconnect()`和`cleanup_all()`的调用会串行执行。如果已有生命周期操作在运行，后续生命周期操作会等待其完成，而不会并发连接或清理同一批服务器。
- 设置`connect_timeout_seconds`、`cleanup_timeout_seconds`和`connect_in_parallel`可调整生命周期行为。两个生命周期超时均默认为 10 秒。它们接受以秒为单位的有限正值，也可以设为`None`来禁用超时；在构造和赋值时都会进行校验。零会导致立即超时，因此不被接受。

## 服务器的通用功能 {#common-server-capabilities}

以下各节适用于各类MCP服务器传输方式，具体的 API 接口取决于服务器类。

## 工具筛选 {#tool-filtering}

每种MCP服务器都支持工具筛选，因此你可以只公开智能体需要的工具。你可以在构造时配置筛选，也可以在每次运行时动态筛选。

### 静态工具筛选 {#static-tool-filtering}

使用[`create_static_tool_filter`][agents.mcp.create_static_tool_filter]配置简单的允许列表和阻止列表：

```python
from pathlib import Path

from agents.mcp import MCPServerStdio, create_static_tool_filter

samples_dir = Path("/path/to/files")

filesystem_server = MCPServerStdio(
    params={
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-filesystem", str(samples_dir)],
    },
    tool_filter=create_static_tool_filter(allowed_tool_names=["read_file", "write_file"]),
)
```

如果同时提供`allowed_tool_names`和`blocked_tool_names`，SDK 会先应用允许列表，再从筛选结果中移除被阻止的工具。

### 动态工具筛选 {#dynamic-tool-filtering}

如需更复杂的逻辑，请传入一个接收[`ToolFilterContext`][agents.mcp.ToolFilterContext]的可调用对象。该对象可以是同步的，也可以是异步的；应公开某个工具时，返回`True`。

```python
from pathlib import Path

from agents.mcp import MCPServerStdio, ToolFilterContext

samples_dir = Path("/path/to/files")


async def context_aware_filter(context: ToolFilterContext, tool) -> bool:
    if context.agent.name == "Code Reviewer" and tool.name.startswith("danger_"):
        return False
    return True


async with MCPServerStdio(
    params={
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-filesystem", str(samples_dir)],
    },
    tool_filter=context_aware_filter,
) as server:
    ...
```

筛选上下文提供当前的`run_context`、请求工具的`agent`以及`server_name`。

## 工具安全防护措施 {#tool-guardrails}

本地MCP服务器类接受`tool_input_guardrails`和`tool_output_guardrails`。SDK 会将这些服务器级安全防护措施应用于筛选后保留的每个MCP工具。输入安全防护措施可以阻止调用MCP服务器并提供替代内容，输出安全防护措施则会在 SDK 将转换后的MCP结果发回模型之前检查该结果。这些安全防护措施沿用[工具安全防护措施](guardrails.md#tool-guardrails)中所述的函数工具执行流程、审批顺序、结果跟踪和触发时抛出的异常。

```python
import json

from agents import ToolGuardrailFunctionOutput
from agents.decorators import tool_input_guardrail
from agents.mcp import MCPServerStdio


@tool_input_guardrail
def block_secret_arguments(data):
    arguments = json.loads(data.context.tool_arguments or "{}")
    if "secret" in arguments:
        return ToolGuardrailFunctionOutput.reject_content(
            "Remove secrets before calling this MCP tool."
        )
    return ToolGuardrailFunctionOutput.allow()


filesystem_server = MCPServerStdio(
    params={
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-filesystem", "."],
    },
    tool_input_guardrails=[block_secret_arguments],
)
```

此配置仅适用于由本地MCP服务器对象（例如`MCPServerStdio`、`MCPServerSse`和`MCPServerStreamableHttp`）公开的工具。它不会为[`HostedMCPTool`][agents.tool.HostedMCPTool]添加客户端工具安全防护措施，因为该工具由 Responses API 托管执行。

## 提示词 {#prompts}

MCP服务器还可以提供提示词，用于动态生成智能体指令。支持提示词的服务器提供两种
方法：

- `list_prompts()`列出可用的提示词模板。
- `get_prompt(name, arguments)`获取具体的提示词，可选择传入参数。

```python
from agents import Agent

prompt_result = await server.get_prompt(
    "generate_code_review_instructions",
    {"focus": "security vulnerabilities", "language": "python"},
)
instructions = prompt_result.messages[0].content.text

agent = Agent(
    name="Code Reviewer",
    instructions=instructions,
    mcp_servers=[server],
)
```

## 分页 {#pagination}

内置的本地MCP服务器类在列出工具和提示词时会自动跟随`nextCursor`。`list_tools()`会先收集完整的工具列表，再应用筛选条件或填充缓存；`list_prompts()`则返回一个带有`nextCursor=None`的合并结果。如果后续页面获取失败，或者服务器返回重复的游标，该操作会抛出错误，不会公开或缓存部分结果。

资源仍需显式分页。将`list_resources()`或`list_resource_templates()`返回的`nextCursor`作为`cursor`参数传回，即可获取下一页。

## 缓存 {#caching}

每次运行智能体时，都会对每个MCP服务器调用`list_tools()`。远程服务器可能带来明显的延迟，因此所有MCP服务器类都提供`cache_tools_list`选项。只有在确定工具定义不会频繁变化时，才将其设为`True`。如需强制刷新列表，请在服务器实例上调用`invalidate_tools_cache()`。

使用`cache_tools_list=False`时，`call_tool()`仍可使用上一次的工具列表来检查必需参数。如果重新连接同一个服务器实例，请先运行`await server.list_tools()`，再直接调用`server.call_tool()`。如果使用动态工具筛选，请将`run_context`和`agent`传给`list_tools()`。

启用缓存时，`list_tools()`的每次返回结果都包含缓存工具定义的独立副本，其中包括嵌套的输入模式。动态工具筛选回调检查的也是独立副本。因此，修改返回的工具或传入筛选回调的工具，不会改变服务器缓存的模式，也不会影响后续`list_tools()`的结果。

## 追踪 {#tracing}

[追踪](./tracing.md)会自动记录MCP活动，包括：

1. 向MCP服务器发起的工具列表查询。
2. 工具调用中的MCP相关信息。

![MCP追踪截图](../assets/images/mcp-tracing.jpg)

## 延伸阅读 {#further-reading}

- [Model Context Protocol](https://modelcontextprotocol.io/) – 协议规范和设计指南。
- [examples/mcp](https://github.com/openai/openai-agents-python/tree/main/examples/mcp) – 可运行的 stdio、SSE 和 Streamable HTTP 代码示例。
- [examples/hosted_mcp](https://github.com/openai/openai-agents-python/tree/main/examples/hosted_mcp) – 完整的托管式MCP代码示例，包括审批和连接器。