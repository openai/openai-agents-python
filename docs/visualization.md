# Agent visualization

Agent visualization allows you to generate a structured graphical representation of agents and their connections to other agents, tools, and MCP servers using **Graphviz**. This is useful for understanding how agents, tools, and handoffs interact within an application.

## Installation

Install the SDK with the `viz` extra to get the Python `graphviz` package.

```bash
pip install "openai-agents[viz]"
```

To render an image, [install Graphviz](https://graphviz.readthedocs.io/en/stable/manual.html#installation) on the machine that runs Python. Run `dot -V` in a terminal to check the installation. If the command prints the Graphviz version, the `dot` executable is on your `PATH`.

## Generating a graph

You can generate an agent visualization using the `draw_graph` function. This function creates a directed graph where:

- **Agents** are represented as yellow boxes.
- **MCP servers** are represented as grey boxes.
- **Tools** are represented as green ellipses.
- **Handoffs** are directed edges from one agent to another.

For agents with [skills and plugins](skills.md), the graph includes the generated tools, such as `read_skill`, and MCP clients bound through plugins. Individual Markdown files don't appear as nodes.

### Example usage

This script saves `agent_graph.png` in the working directory. It builds the graph without running the agents or starting the MCP server.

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

![Agent Graph](./assets/images/graph.png)

`draw_graph()` recursively expands target agents supplied directly in `handoffs` or registered through `handoff(agent)`. In both forms, the graph includes each target's tools, MCP servers, and downstream handoffs. A custom `Handoff` without an available target `Agent` is rendered as a named destination only, so the graph cannot expand resources behind that destination.

Graph nodes are identified by the underlying agent, tool, MCP server, or custom handoff object rather than by the displayed name. Distinct objects that share the same name remain separate nodes with the same visible label, and each edge connects to the corresponding object.

## Understanding the visualization

The generated graph includes:

- A **start node** (`__start__`) indicating the entry point.
- Agents represented as **rectangles** with yellow fill.
- Tools represented as **ellipses** with green fill.
- MCP servers represented as **rectangles** with grey fill.
- Directed edges indicating interactions:
  - **Solid arrows** for agent-to-agent handoffs.
  - **Dotted arrows** for tool invocations.
  - **Dashed arrows** for MCP server invocations.
- An **end node** (`__end__`) indicating where execution terminates.

**Note:** MCP servers are rendered in recent versions of the `agents` package, including **v0.2.8**, where this behavior was verified. If you don’t see MCP boxes in your visualization, upgrade to the latest release.

## Customizing the graph

### Showing the graph

Without a filename, `draw_graph` returns a `graphviz.Source` object. A Python script won't display it automatically. In a Jupyter notebook, put `draw_graph(triage_agent)` on the last line of a cell to display the graph inline.

To open the graph in your system's default viewer, call `.view()` on the returned object.

```python
draw_graph(triage_agent).view()
```

### Saving the graph

To save a PNG, pass a filename without the `.png` extension.

```python
draw_graph(triage_agent, filename="agent_graph")
```

Graphviz writes `agent_graph.png` to the working directory.
