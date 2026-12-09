---
search:
  exclude: true
---
# Model context protocol (MCP)

[Model context protocol](https://modelcontextprotocol.io/introduction) (MCP) 规范对应用程序向语言模型公开工具和上下文的方式进行了标准化。官方文档中的说明如下：

> MCP是一种开放协议，对应用程序向LLM提供上下文的方式进行了标准化。可以将MCP视为AI
> 应用程序的USB-C端口。正如USB-C提供了一种标准化方式，用于将设备连接到各种外设和配件一样，MCP
> 也提供了一种标准化方式，用于将AI模型连接到不同的数据源和工具。

Agents Python SDK支持多种MCP传输方式。因此，你可以复用现有的MCP服务器，也可以自行构建服务器，向智能体公开由文件系统、HTTP或连接器支持的工具。

!!! warning "连接前信任MCP服务器"

    MCP工具可以公开模型上下文中的数据，并使用你提供的凭证执行操作。请仅连接你信任的服务器，使用最小权限凭证，将访问令牌放在授权字段或请求头中而不是URL中，并要求对敏感操作进行审批。请参阅[OpenAI MCP安全指南](https://developers.openai.com/api/docs/guides/tools-connectors-mcp#risks-and-safety)。

## MCP集成方案的选择 {#choosing-an-mcp-integration}

将MCP服务器接入智能体之前，需要确定工具调用应在哪里执行，以及你可以访问哪些传输方式。下表概述了Python SDK支持的选项。

| 你的需求                                                                        | 推荐选项                                    |
| ------------------------------------------------------------------------------------ | ----------------------------------------------------- |
| 让OpenAI的Responses API代表模型调用可公开访问的MCP服务器| 通过[`HostedMCPTool`][agents.tool.HostedMCPTool]使用**托管式MCP服务器工具** |
| 连接你在本地或远程运行的Streamable HTTP服务器                  | 通过[`MCPServerStreamableHttp`][agents.mcp.server.MCPServerStreamableHttp]使用**Streamable HTTP MCP服务器** |
| 与实现了基于Server-Sent Events的HTTP协议的服务器通信                          | 通过[`MCPServerSse`][agents.mcp.server.MCPServerSse]使用**基于SSE的HTTP MCP服务器** |
| 启动本地进程并通过stdin/stdout通信                             | 通过[`MCPServerStdio`][agents.mcp.server.MCPServerStdio]使用**stdio MCP服务器** |

以下各节将逐一介绍每个选项、配置方式，以及在什么情况下应优先选择某种传输方式。

对于远程MCP服务器，请从服务器提供商的文档中获取端点URL和身份验证要求。你也可以在[官方MCP Registry](https://registry.modelcontextprotocol.io/)中查找已发布的服务器。请使用提供商的MCP端点URL配置SDK；该URL可能不同于提供商的网站URL。

## MCP Python SDK v1与v2 {#mcp-python-sdk-v1-and-v2}

Agents SDK通过依赖版本范围`mcp>=1.19.0,<3`支持`mcp` Python软件包的两个主要版本。已安装的`mcp`软件包版本独立于与服务器协商的MCP协议版本。Agents SDK会检测已安装软件包的主版本，并自动适配stdio、SSE和Streamable HTTP连接，因此常规服务器配置无需设置版本开关。

安装MCP Python SDK v2后，Agents SDK会围绕配置的本地传输方式，使用`mode="auto"`创建v2的`mcp.Client`。客户端首先使用已安装MCP SDK支持的最新协议版本发送`server/discover`探测。现代服务器会响应此探测，客户端随后采用该结果。如果旧版服务器不支持`server/discover`，客户端会回退到旧式`initialize`握手，并使用该过程中协商出的协议版本。因此，安装MCP Python SDK v2并不会强制每个连接都使用最新的MCP协议版本。请参阅MCP Python SDK的[协议版本协商指南](https://py.sdk.modelcontextprotocol.io/protocol-versions/)。

大多数应用程序应让其依赖解析器选择兼容版本。如果应用程序必须保持使用某一个主版本，请在`openai-agents`旁添加显式约束：

```bash
# MCP Python SDK v1
pip install "mcp>=1.19.0,<2"

# MCP Python SDK v2
pip install "mcp>=2,<3"
```

HTTP传输自定义必须使用已安装MCP软件包所拥有的HTTP栈：

| 自定义项 | MCP Python SDK v1 | MCP Python SDK v2 |
| --- | --- | --- |
| `params["auth"]` | `httpx.Auth` | `httpx2.Auth` |
| `params["httpx_client_factory"]`返回值 | `httpx.AsyncClient` | `httpx2.AsyncClient` |
| `MCPServerStreamableHttp` `params["ignore_initialized_notification_failure"] = True` | 支持 | 不支持；连接前会被拒绝 |

应尽可能使用`Authorization`请求头，如下方的Streamable HTTP示例所示；`Authorization`请求头在两个软件包版本中均可保持不变。当应用程序提供`params["auth"]`或`params["httpx_client_factory"]`时，这些值必须使用已安装`mcp`软件包主版本对应的HTTP类型。当应用程序设置`MCPServerStreamableHttp`的`params["ignore_initialized_notification_failure"] = True`时，应用程序必须保留`mcp<2`，或在升级前禁用该选项。

这些本地`mcp`依赖要求不适用于[`HostedMCPTool`][agents.tool.HostedMCPTool]，因为远程MCP连接由OpenAI Responses API管理。

## 智能体级MCP配置 {#agent-level-mcp-configuration}

除了选择传输方式之外，还可以通过设置`Agent.mcp_config`调整MCP工具的准备方式。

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

注意事项：

- `convert_schemas_to_strict`会尽力执行。如果无法转换某个模式，则使用原始模式。
- `failure_error_function`控制如何向模型呈现MCP工具调用失败。
- 未设置`failure_error_function`时，SDK会使用默认的工具错误格式化程序。
- 服务器级`failure_error_function`会覆盖该服务器的`Agent.mcp_config["failure_error_function"]`。
- `include_server_in_tool_names`需要显式启用。启用后，每个本地MCP工具都会以带有确定性服务器前缀的名称向模型公开，这有助于避免多个MCP服务器发布同名工具时发生冲突。生成的名称兼容ASCII，并保持在`FunctionTool`实例的名称长度限制内，而且不会与同一智能体中本地`FunctionTool`实例已配置的名称或已启用的任务转移发生冲突。SDK仍会在原始服务器上调用原始的MCP工具名称。

## 各传输方式的通用模式 {#shared-patterns-across-transports}

选择传输方式后，大多数集成还需要做出相同的后续决策：

- 如何仅公开一部分工具（[工具筛选](#tool-filtering)）。
- 服务器是否还提供可复用的提示词（[提示词](#prompts)）。
- 是否应缓存`list_tools()`（[缓存](#caching)）。
- 如何在追踪中呈现MCP活动（[追踪](#tracing)）。

对于本地MCP服务器（`MCPServerStdio`、`MCPServerSse`、`MCPServerStreamableHttp`），审批策略和每次调用的`_meta`载荷也是通用概念。Streamable HTTP一节提供了最完整的示例，同样的模式也适用于其他本地传输方式。

## 1. 托管式MCP服务器工具 {#1-hosted-mcp-server-tools}

托管式工具会将完整的工具往返过程移至OpenAI的基础设施中。你的代码无需列出和调用工具，[`HostedMCPTool`][agents.tool.HostedMCPTool]会将服务器标签（以及可选的连接器元数据）转发到Responses API。模型会列出远程服务器的工具并调用它们，无需额外回调你的Python进程。托管式工具目前可用于支持Responses API托管式MCP集成的OpenAI模型。

### 基础托管式MCP工具 {#basic-hosted-mcp-tool}

将[`HostedMCPTool`][agents.tool.HostedMCPTool]添加到智能体的`tools`列表，即可创建托管式工具。`tool_config`
字典与发送到REST API的JSON相对应：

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

托管式服务器会自动公开其工具；无需将其添加到`mcp_servers`。

如果希望通过托管式工具搜索延迟加载托管式MCP服务器，请设置`tool_config["defer_loading"] = True`并将[`ToolSearchTool`][agents.tool.ToolSearchTool]添加到智能体中。此功能仅受OpenAI Responses模型支持。有关完整的工具搜索设置和约束，请参阅[工具](tools.md#hosted-tool-search)。

### 托管式MCP结果的流式传输 {#streaming-hosted-mcp-results}

托管式工具对流式结果的支持方式与函数工具完全相同。使用`Runner.run_streamed`
可在模型仍在工作时使用增量MCP输出：

```python
result = Runner.run_streamed(agent, "Summarise this repository's top languages")
async for event in result.stream_events():
    if event.type == "run_item_stream_event":
        print(f"Received: {event.item}")
print(result.final_output)
```

### 可选审批流程 {#optional-approval-flows}

如果服务器能够执行敏感操作，可以要求在每次执行工具前进行人工或程序化审批。在`tool_config`中配置`require_approval`，其值可以是单一策略（`"always"`、`"never"`），也可以是将工具名称映射到策略的字典。若要在Python中做出决定，请提供`on_approval_request`回调。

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

该回调可以是同步或异步的，并会在模型需要审批数据才能继续运行时调用。

### 连接器支持的托管式服务器 {#connector-backed-hosted-servers}

托管式MCP还支持OpenAI连接器。无需指定`server_url`，只需提供`connector_id`和访问令牌。Responses API会处理身份验证，托管式服务器则会公开连接器的工具。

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

包含流式传输、审批和连接器在内的完整可运行托管式工具示例位于[`examples/hosted_mcp`](https://github.com/openai/openai-agents-python/tree/main/examples/hosted_mcp)。

## 2. Streamable HTTP MCP服务器 {#2-streamable-http-mcp-servers}

如果希望自行管理网络连接，请使用[`MCPServerStreamableHttp`][agents.mcp.server.MCPServerStreamableHttp]。当你需要控制传输方式，或希望在自己的基础设施中运行服务器并保持较低延迟时，Streamable HTTP服务器是理想选择。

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

- `client_session_timeout_seconds`控制MCP ClientSession读取超时，在`MCPServerStdio`、`MCPServerSse`和`MCPServerStreamableHttp`上的默认值为`5`秒。可由`datetime.timedelta`表示且至少为一微秒的正有限值会设置有限超时；`None`和`0`会禁用该超时。构造服务器时会拒绝其他值。
- `use_structured_content`控制是否优先使用`tool_result.structured_content`而不是文本输出。
- `max_retry_attempts`限制SDK在此服务器上重试`list_tools()`和`call_tool()`的次数。默认值（`0`）会禁用这些重试。`-1`会取消限制。

    如果某个工具发起退款但响应丢失，重试可能会再次发起退款。仅当你在服务器上调用的每个工具都可以安全地重复执行时，才应启用重试。例如，如果支付服务对每个幂等键只发起一次退款，退款工具就可以在每次尝试中复用同一个幂等键。否则，请保持禁用重试。再次尝试前，请确认服务已完成第一个请求的处理，且没有重复应用更改。

- `retry_backoff_seconds_base`设置指数退避的基础延迟秒数。
- `retry_backoff_seconds_max`设置重试之间的最大延迟秒数；`None`（默认值）表示不限制指数退避的上限。
- `max_list_pages`限制每次自动`list_tools()`或`list_prompts()`调用成功获取的页数。`None`（默认值）表示不限制页数。设置正整数限制后，如果在允许的最后一页完成，则操作成功；如需继续获取，系统将引发`UserError`，且不会返回或缓存不完整的列表。
- `tool_filter`允许仅公开一部分工具（请参阅[工具筛选](#tool-filtering)）。
- `require_approval`为本地MCP工具启用人在回路审批策略。
- `failure_error_function`自定义模型可见的MCP工具失败消息；将其设置为`None`可改为引发错误。
- `tool_meta_resolver`会在`call_tool()`之前注入每次调用的MCP `_meta`载荷。
- `custom_data_extractor`接收`MCPToolCustomDataContext`，并为发出的MCP工具输出项返回仅供SDK使用的自定义数据。

### 本地MCP服务器的审批策略 {#approval-policies-for-local-mcp-servers}

`MCPServerStdio`、`MCPServerSse`和`MCPServerStreamableHttp`均接受`require_approval`。

支持的形式：

- 对所有工具使用`"always"`或`"never"`。
- `True`要求审批所有工具，而`False`表示所有工具均不需要审批（分别等同于`"always"`和`"never"`）。
- 按工具设置的映射，例如`{"delete_file": "always", "read_file": "never"}`。
- 分组对象：`{"always": {"tool_names": [...]}, "never": {"tool_names": [...]}}`。
- 签名为`(run_context, agent, tool) -> bool | Awaitable[bool]`的同步或异步可调用对象。返回`True`表示需要审批，返回`False`表示允许调用且无需审批。

按工具设置的映射和分组对象都只匹配精确的MCP工具名称。未列出的工具可以不经审批直接运行，包括服务器之后新增的工具。`"*"`只匹配名为`*`的工具。

将`require_approval="always"`设置为要求审批所有工具。如需设置例外，请使用可调用对象。以下示例要求审批除`list_files`以外的所有工具。

```python
from agents.mcp import MCPServerStreamableHttp

server = MCPServerStreamableHttp(
    name="Filesystem MCP",
    params={"url": "http://localhost:8000/mcp"},
    require_approval=lambda run_context, agent, tool: tool.name not in {"list_files"},
)
```

该可调用对象会接收当前的`RunContextWrapper`、智能体以及原始MCP SDK `Tool`，其中包括`tool.annotations`。该可调用对象可以使用应用程序上下文或工具元数据，决定是否需要审批。服务器提供的注解仅作为提示；只有当应用程序信任服务器的分类时，才可依据这些注解跳过审批。

与`FunctionTool.needs_approval`可调用对象不同，本地MCP `require_approval`可调用对象不会接收具体调用的参数或调用ID。

如果直接调用`MCPUtil.to_function_tool()`而未提供`agent`，则不会调用可调用策略，转换后的工具将要求审批。这种失败时默认拒绝的回退行为适用于旧式直接转换调用。

有关完整的暂停/恢复流程，请参阅[人在回路](human_in_the_loop.md)和`examples/mcp/get_all_mcp_tools_example/main.py`。

### 使用`tool_meta_resolver`设置每次调用的元数据 {#per-call-metadata-with-tool_meta_resolver}

当MCP服务器要求在`_meta`中提供请求元数据（例如租户ID或追踪上下文）时，请使用`tool_meta_resolver`。以下示例假设你将`dict`作为`context`传递给`Runner.run(...)`。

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

如果运行上下文是Pydantic模型、数据类或自定义类，请改用属性访问方式读取租户ID。

### 任务转移期间的凭证 {#credentials-across-handoffs}

如果两个智能体共享一个`MCPServerStreamableHttp`实例，且该实例在`params["headers"]`中具有固定的`Authorization`请求头，则MCP服务器在任务转移前后收到的凭证相同。

如果服务器需要区分这些智能体，请为每个智能体创建单独的`MCPServerStreamableHttp`实例。这两个实例可以使用相同的URL。为每个实例提供服务器可验证为属于对应智能体的凭证。将每个实例传入相应智能体的`mcp_servers`列表。

对于每次工具调用，MCP服务器都必须验证凭证，并检查调用方能否对所请求的资源使用该工具。客户端可以通过`tool_meta_resolver`在`_meta`中提供任意智能体名称。该标签未经签名，只能用于日志记录，绝不能依据该标签授予访问权限。

### MCP工具输出：文本、图像及其他内容 {#mcp-tool-outputs-text-images-and-other-content}

当MCP结果使用其内容块时，SDK会将文本内容作为文本输出转发，并将图像内容映射为工具输出中的图像类型条目。对于其他MCP内容块类型，包括音频块和资源块，SDK会转发文本输出，其值为该内容块的有效JSON序列化结果。包含多个内容块的响应会作为输出项列表转发。如果`use_structured_content=True`选择了非空且非错误的`structuredContent`载荷，该结构化载荷优先于这些内容块。结构化内容缺失或为空时，则回退到内容块。

## 3. 基于SSE的HTTP MCP服务器 {#3-http-with-sse-mcp-servers}

!!! warning

    MCP项目已弃用Server-Sent Events传输方式。对于新的集成，请优先使用Streamable HTTP或stdio；SSE应仅用于旧版服务器。

如果MCP服务器实现了基于SSE的HTTP传输，请实例化[`MCPServerSse`][agents.mcp.server.MCPServerSse]。除传输方式外，其API与Streamable HTTP服务器完全相同。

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

对于作为本地子进程运行的MCP服务器，请使用[`MCPServerStdio`][agents.mcp.server.MCPServerStdio]。SDK会生成该进程、保持管道打开，并在上下文管理器退出时自动关闭它们。此选项适合用于快速概念验证，或服务器仅公开命令行入口点的情况。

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

!!! tip "软件包运行器的冷启动"

    `npx -y`和`uvx`等软件包运行器可能会在MCP服务器启动前下载软件包。请在连接前安装软件包，避免将连接设置时间耗费在这些下载上。

    示例增大了`client_session_timeout_seconds`，以便为初始化及后续会话请求提供更多时间。使用MCP Python SDK v1时，这也可以为初始化期间的软件包下载预留时间。使用MCP Python SDK v2时，初始`server/discover`请求拥有单独的超时，此设置不会更改该超时。对于速度较慢的v2冷启动，请预先安装软件包；仅增大会话超时并不能控制连接设置的所有阶段。

## 5. MCP服务器管理器 {#5-mcp-server-manager}

如果有多个MCP服务器，请使用`MCPServerManager`预先连接它们，并将其中成功连接的服务器子集公开给智能体。有关构造函数选项和重新连接行为，请参阅[MCPServerManager API参考](ref/mcp/manager.md)。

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

关键行为：

- 当`drop_failed_servers=True`为默认值时，`active_servers`仅包含成功连接的服务器。
- 如果输入可迭代对象重复包含同一个服务器对象，管理器只拥有该服务器一次：`all_servers`和`active_servers`各自仅包含一个条目，并且该服务器的连接和清理操作只会运行一次。
- 失败会记录在`failed_servers`和`errors`中。
- 设置`strict=True`可在第一次连接失败时引发异常。
- 调用`reconnect(failed_only=True)`可重试失败的服务器，调用`reconnect(failed_only=False)`可重启所有服务器。
- 对`connect_all()`、`reconnect()`和`cleanup_all()`的调用会被串行执行。如果已有一个生命周期操作正在运行，另一个生命周期操作将等待其完成，而不会并发连接或清理相同的服务器。
- 设置`connect_timeout_seconds`、`cleanup_timeout_seconds`和`connect_in_parallel`可调整生命周期行为。两个生命周期超时的默认值均为10秒。它们接受有限的正秒数，也可以设置为`None`以禁用超时，并且在构造和赋值时都会进行验证；零会被拒绝，因为它会导致截止时间立即到达。

## 通用服务器能力 {#common-server-capabilities}

以下各节适用于各种MCP服务器传输方式（具体API取决于服务器类）。

## 工具筛选 {#tool-filtering}

每个MCP服务器都支持工具筛选器，因此你可以仅公开智能体需要的函数。筛选可以在构造时进行，也可以在每次运行时动态进行。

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

同时提供`allowed_tool_names`和`blocked_tool_names`时，SDK会先应用允许列表，然后从剩余集合中移除所有被阻止的工具。

### 动态工具筛选 {#dynamic-tool-filtering}

如需实现更复杂的逻辑，请传入一个接收[`ToolFilterContext`][agents.mcp.ToolFilterContext]的可调用对象。该可调用对象可以是同步或异步的，并在应公开工具时返回`True`。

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

筛选器上下文会公开当前的`run_context`、请求工具的`agent`以及`server_name`。

## 工具安全防护措施 {#tool-guardrails}

本地MCP服务器类接受`tool_input_guardrails`和`tool_output_guardrails`。SDK会将这些服务器级安全防护措施附加到筛选后保留的每个MCP工具上。输入安全防护措施可以阻止MCP服务器调用并提供替代内容，而输出安全防护措施会在SDK将转换后的MCP结果发回模型前检查该结果。这些安全防护措施使用与[工具安全防护措施](guardrails.md#tool-guardrails)中所述相同的函数工具执行管线、审批顺序、结果追踪和触发线异常。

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

此配置仅适用于由本地MCP服务器对象公开的工具，例如`MCPServerStdio`、`MCPServerSse`和`MCPServerStreamableHttp`。它不会向[`HostedMCPTool`][agents.tool.HostedMCPTool]添加客户端工具安全防护措施，因为Responses API会将其作为托管式工具执行。

## 提示词 {#prompts}

MCP服务器还可以提供用于动态生成智能体指令的提示词。支持提示词的服务器会公开两个
方法：

- `list_prompts()`列举可用的提示词模板。
- `get_prompt(name, arguments)`获取具体提示词，并可选择传入参数。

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

内置本地MCP服务器类会在列出工具和提示词时自动跟随`nextCursor`。`list_tools()`会先收集完整的工具列表，然后再应用筛选器或填充缓存；`list_prompts()`会返回一个合并结果，其中`nextCursor=None`。如果后续页面失败或服务器重复返回某个游标，操作会引发错误，而不会公开或缓存不完整的结果。

资源仍需显式分页。将`list_resources()`或`list_resource_templates()`中的`nextCursor`作为`cursor`参数传回，以获取下一页。

## 缓存 {#caching}

每次智能体运行都会在每个MCP服务器上调用`list_tools()`。远程服务器可能带来明显延迟，因此所有MCP服务器类都提供`cache_tools_list`选项。仅当你确信工具定义不会频繁变化时，才应将其设置为`True`。若要之后强制获取最新列表，请在服务器实例上调用`invalidate_tools_cache()`。

启用`cache_tools_list=False`后，`call_tool()`仍可使用上一次的工具列表检查必需参数。如果重新连接同一个服务器实例，请先运行`await server.list_tools()`，再直接调用`server.call_tool()`。如果使用动态工具筛选器，请将`run_context`和`agent`传递给`list_tools()`。

启用缓存后，每个`list_tools()`结果都包含缓存工具定义的独立副本，其中包括嵌套的输入模式。动态工具筛选器回调检查的也是独立副本。因此，更改返回的工具或筛选器接收的工具，不会改变服务器缓存的模式或之后的`list_tools()`结果。

## 追踪 {#tracing}

[追踪](./tracing.md)会自动捕获MCP活动，包括：

1. 为列出工具而对MCP服务器进行的调用。
2. 工具调用中与MCP相关的信息。

![MCP追踪截图](../assets/images/mcp-tracing.jpg)

## 延伸阅读 {#further-reading}

- [Model Context Protocol](https://modelcontextprotocol.io/)——规范和设计指南。
- [examples/mcp](https://github.com/openai/openai-agents-python/tree/main/examples/mcp)——可运行的stdio、SSE和Streamable HTTP示例。
- [examples/hosted_mcp](https://github.com/openai/openai-agents-python/tree/main/examples/hosted_mcp)——包含审批和连接器的完整托管式MCP演示。