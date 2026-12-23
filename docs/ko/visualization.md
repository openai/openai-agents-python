---
search:
  exclude: true
---
# 에이전트 시각화

에이전트 시각화 기능을 사용하면 **Graphviz**로 에이전트와 다른 에이전트, 도구, MCP 서버 간의 연결을 구조화된 그래프로 표현할 수 있습니다. 이 그래프는 애플리케이션에서 에이전트, 도구, 핸드오프가 어떻게 상호작용하는지 이해하는 데 도움이 됩니다.

## 설치 {#installation}

SDK를 설치할 때 `viz` extra를 지정하면 Python 패키지 `graphviz`도 함께 설치됩니다.

```bash
pip install "openai-agents[viz]"
```

이미지를 렌더링하려면 Python을 실행하는 머신에 [Graphviz를 설치하세요](https://graphviz.readthedocs.io/en/stable/manual.html#installation). 설치를 확인하려면 터미널에서 `dot -V`를 실행하세요. 명령이 Graphviz 버전을 출력하면 `dot` 실행 파일이 `PATH`에 등록되어 있는 것입니다.

## 그래프 생성 {#generating-a-graph}

`draw_graph` 함수로 에이전트를 시각화할 수 있습니다. 이 함수는 다음과 같은 방향 그래프를 생성합니다.

- **에이전트**는 노란색 사각형으로 표시됩니다.
- **MCP 서버**는 회색 사각형으로 표시됩니다.
- **도구**는 초록색 타원으로 표시됩니다.
- **핸드오프**는 한 에이전트에서 다른 에이전트로 향하는 방향 간선으로 표시됩니다.

### 사용 예제 {#example-usage}

이 스크립트는 작업 디렉터리에 `agent_graph.png`을 저장합니다. 에이전트를 실행하거나 MCP 서버를 시작하지 않고 그래프를 생성합니다.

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

![에이전트 그래프](../assets/images/graph.png)

`draw_graph()`은 `handoffs`에 직접 지정하거나 `handoff(agent)`를 통해 등록한 대상 에이전트를 재귀적으로 확장합니다. 두 방식 모두 각 대상의 도구, MCP 서버, 이후에 이어지는 핸드오프가 그래프에 포함됩니다. 참조할 수 있는 대상 `Agent`이 없는 사용자 지정 `Handoff`은 이름이 붙은 목적지로만 표시되므로, 해당 목적지에 연결된 리소스까지 그래프에 표시할 수 없습니다.

그래프의 노드는 표시 이름이 아니라 각 에이전트, 도구, MCP 서버 또는 사용자 지정 핸드오프 객체를 기준으로 식별됩니다. 이름이 같더라도 서로 다른 객체는 같은 라벨을 가진 별개의 노드로 표시되며, 각 간선은 해당 객체에 연결됩니다.

## 시각화 구성 요소 {#understanding-the-visualization}

생성된 그래프에는 다음 요소가 포함됩니다.

- 진입점을 나타내는 **시작 노드**(`__start__`)
- 노란색으로 채워진 **직사각형**으로 표시되는 에이전트
- 초록색으로 채워진 **타원**으로 표시되는 도구
- 회색으로 채워진 **직사각형**으로 표시되는 MCP 서버
- 상호작용을 나타내는 방향 간선:
  - 에이전트 간 핸드오프를 나타내는 **실선 화살표**
  - 도구 호출을 나타내는 **점선 화살표**
  - MCP 서버 호출을 나타내는 **파선 화살표**
- 실행이 끝나는 지점을 나타내는 **종료 노드**(`__end__`)

**참고:** MCP 서버는 `agents` 패키지의 최신 버전에서 표시되며, **v0.2.8**에서도 이 동작을 확인했습니다. 그래프에 MCP 서버를 나타내는 사각형이 보이지 않으면 최신 릴리스로 업그레이드하세요.

## 그래프 사용자 지정 {#customizing-the-graph}

### 그래프 표시 {#showing-the-graph}

파일 이름을 지정하지 않으면 `draw_graph`는 `graphviz.Source` 객체를 반환합니다. Python 스크립트에서는 그래프가 자동으로 표시되지 않습니다. Jupyter 노트북에서 셀의 마지막 줄에 `draw_graph(triage_agent)`을 넣으면 그래프가 셀 안에 표시됩니다.

시스템의 기본 뷰어에서 그래프를 열려면 반환된 객체에서 `.view()`을 호출하세요.

```python
draw_graph(triage_agent).view()
```

### 그래프 저장 {#saving-the-graph}

PNG로 저장하려면 `.png` 확장자를 제외한 파일 이름을 전달하세요.

```python
draw_graph(triage_agent, filename="agent_graph")
```

Graphviz는 작업 디렉터리에 `agent_graph.png`을 저장합니다.