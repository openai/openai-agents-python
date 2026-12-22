---
search:
  exclude: true
---
# 智能体可视化

智能体可视化功能使用 **Graphviz** 生成结构化图形，展示智能体以及它们与其他智能体、工具和MCP服务器之间的连接。这有助于理解应用中的智能体、工具和任务转移如何相互配合。

## 安装 {#installation}

安装 SDK 时，请指定 `viz` extra，以安装 Python 的 `graphviz` 包。

```bash
pip install "openai-agents[viz]"
```

要渲染图像，请在运行 Python 的机器上[安装 Graphviz](https://graphviz.readthedocs.io/en/stable/manual.html#installation)。在终端中运行 `dot -V` 检查是否安装成功。如果命令输出 Graphviz 的版本号，则说明可执行文件 `dot` 已在 `PATH` 中。

## 图的生成 {#generating-a-graph}

可以使用 `draw_graph` 函数生成智能体可视化图。该函数会创建一个有向图，其中：

- **智能体**用黄色矩形表示。
- **MCP服务器**用灰色矩形表示。
- **工具**用绿色椭圆表示。
- **任务转移**用从一个智能体指向另一个智能体的有向边表示。

### 使用示例 {#example-usage}

此脚本会在工作目录中保存 `agent_graph.png`。生成图时不会运行智能体，也不会启动MCP服务器。

```python
from agents import Agent, handoff
from agents.decorators import tool
from agents.mcp.server import MCPServerStdio
from agents.extensions.visualization import draw_graph


@tool
def get_weather(city: str) -> str:
    return f"The weather in {city} is sunny."


spanish_agent = Agent(
    name="Spanish agent",
    instructions="You only speak Spanish.",
)

english_agent = Agent(
    name="English agent",
    instructions="You only speak English",
)

mcp_server = MCPServerStdio(
    name="Filesystem Server, via npx",
    params={
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-filesystem", "sample_files"],
    },
)

triage_agent = Agent(
    name="Triage agent",
    instructions="Handoff to the appropriate agent based on the language of the request.",
    handoffs=[handoff(spanish_agent), handoff(english_agent)],
    tools=[get_weather],
    mcp_servers=[mcp_server],
)

draw_graph(triage_agent, filename="agent_graph")
```

![智能体关系图](../assets/images/graph.png)

`draw_graph()` 会递归展开直接在 `handoffs` 中指定或通过 `handoff(agent)` 注册的目标智能体。无论采用哪种方式，图中都会包含每个目标智能体的工具、MCP服务器和下游任务转移。如果自定义 `Handoff` 没有可用的目标 `Agent`，则只会显示为一个带名称的目标节点，无法展开该目标背后的资源。

图中的节点按对应的智能体、工具、MCP服务器或自定义任务转移对象区分，而不是按显示名称区分。名称相同的不同对象仍会显示为标签相同的独立节点，每条边都连接到相应的对象。

## 图示解读 {#understanding-the-visualization}

生成的图包含：

- **起始节点**（`__start__`），表示执行入口。
- 智能体，用黄色填充的**矩形**表示。
- 工具，用绿色填充的**椭圆**表示。
- MCP服务器，用灰色填充的**矩形**表示。
- 表示交互的有向边：
  - **实线箭头**表示智能体之间的任务转移。
  - **点线箭头**表示工具调用。
  - **虚线箭头**表示对MCP服务器的调用。
- **结束节点**（`__end__`），表示执行结束的位置。

**注意：**较新版本的 `agents` 包支持渲染MCP服务器，该行为已在 **v0.2.8** 中得到验证。如果图中没有显示MCP服务器对应的矩形，请升级到最新版本。

## 图的自定义设置 {#customizing-the-graph}

### 显示图 {#showing-the-graph}

如果不指定文件名，`draw_graph` 会返回一个 `graphviz.Source` 对象。Python 脚本不会自动显示该对象。在 Jupyter Notebook 中，将 `draw_graph(triage_agent)` 放在单元格的最后一行，即可在单元格内显示图。

若要在系统的默认查看器中打开图，请在返回的对象上调用 `.view()`。

```python
draw_graph(triage_agent).view()
```

### 保存图 {#saving-the-graph}

要保存为 PNG，请传入不带 `.png` 扩展名的文件名。

```python
draw_graph(triage_agent, filename="agent_graph")
```

Graphviz 会将 `agent_graph.png` 写入工作目录。