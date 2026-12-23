---
search:
  exclude: true
---
# エージェントの可視化

エージェントの可視化機能では、 **Graphviz** を使って、エージェントと、他のエージェント、ツール、MCP サーバーとの接続関係を構造化したグラフを生成できます。アプリケーション内でエージェント、ツール、ハンドオフがどのように連携するかを把握するのに役立ちます。

## インストール {#installation}

Python の `graphviz` パッケージを利用するには、 `viz` extra を指定して SDK をインストールします。

```bash
pip install "openai-agents[viz]"
```

画像をレンダリングするには、Python を実行するマシンに [Graphviz をインストール](https://graphviz.readthedocs.io/en/stable/manual.html#installation) します。インストールを確認するには、ターミナルで `dot -V` を実行します。Graphviz のバージョンが表示されれば、 `dot` 実行ファイルは `PATH` 上にあります。

## グラフの生成 {#generating-a-graph}

`draw_graph` 関数を使って、エージェントの可視化グラフを生成できます。この関数は、次のような有向グラフを作成します。

- **エージェント** は黄色のボックスで表示されます。
- **MCP サーバー** は灰色のボックスで表示されます。
- **ツール** は緑色の楕円で表示されます。
- **ハンドオフ** は、あるエージェントから別のエージェントに向かう有向エッジで表示されます。

### 使用例 {#example-usage}

このスクリプトは、作業ディレクトリに `agent_graph.png` を保存します。エージェントを実行したり、MCP サーバーを起動したりすることなく、グラフを作成します。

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

![エージェントのグラフ](../assets/images/graph.png)

`draw_graph()` は、 `handoffs` で直接指定された、または `handoff(agent)` を通じて登録されたハンドオフ先のエージェントを再帰的に展開します。どちらの場合も、各ハンドオフ先のツール、MCP サーバー、さらにその先へのハンドオフがグラフに含まれます。ハンドオフ先の `Agent` を参照できないカスタム `Handoff` は、名前付きの宛先としてのみ表示されるため、その先のリソースはグラフに展開されません。

グラフのノードは、表示名ではなく、対応するエージェント、ツール、MCP サーバー、またはカスタムハンドオフのオブジェクトによって識別されます。名前が同じでも、オブジェクトが異なれば、同じラベルを持つ別々のノードとして表示され、各エッジは対応するオブジェクトのノードに接続されます。

## グラフの見方 {#understanding-the-visualization}

生成されるグラフには、次の要素が含まれます。

- エントリーポイントを示す **開始ノード** （ `__start__` ）。
- 黄色で塗りつぶされた **長方形** で表示されるエージェント。
- 緑色で塗りつぶされた **楕円** で表示されるツール。
- 灰色で塗りつぶされた **長方形** で表示される MCP サーバー。
- やり取りを示す有向エッジ:
  - エージェント間のハンドオフを示す **実線の矢印** 。
  - ツールの呼び出しを示す **点線の矢印** 。
  - MCP サーバーの呼び出しを示す **破線の矢印** 。
- 実行の終了地点を示す **終了ノード** （ `__end__` ）。

**注:** `agents` パッケージの最近のバージョンでは MCP サーバーが表示されます。この動作は **v0.2.8** で確認済みです。グラフに MCP サーバーのボックスが表示されない場合は、最新リリースにアップグレードしてください。

## グラフのカスタマイズ {#customizing-the-graph}

### グラフの表示 {#showing-the-graph}

ファイル名を指定しない場合、 `draw_graph` は `graphviz.Source` オブジェクトを返します。Python スクリプトでは、グラフは自動的には表示されません。Jupyter ノートブックでは、セルの最後の行に `draw_graph(triage_agent)` を記述すると、グラフがインラインで表示されます。

システムの既定のビューアーでグラフを開くには、返されたオブジェクトの `.view()` を呼び出します。

```python
draw_graph(triage_agent).view()
```

### グラフの保存 {#saving-the-graph}

PNG 画像として保存するには、拡張子 `.png` を付けずにファイル名を渡します。

```python
draw_graph(triage_agent, filename="agent_graph")
```

Graphviz は `agent_graph.png` を作業ディレクトリに書き込みます。