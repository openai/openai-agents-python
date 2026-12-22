---
search:
  exclude: true
---
# エージェント

エージェントは、アプリの中核となる構成要素です。エージェントとは、指示やツールに加え、ハンドオフ、ガードレール、structured outputs などのオプションの実行時動作を設定した大規模言語モデル（LLM）です。

このページは、`SandboxAgent` ではなく、単一のベース `Agent` を定義またはカスタマイズする場合に参照してください。複数のエージェントをどう連携させるかを検討している場合は、[エージェントオーケストレーション](multi_agent.md)を参照してください。マニフェストで定義されたファイルとサンドボックス固有の機能を備えた隔離ワークスペース内でエージェントを実行する場合は、[サンドボックスエージェントの概念](sandbox/guide.md)を参照してください。

SDK は OpenAI モデルに対してデフォルトで Responses API を使用しますが、ここでの違いはオーケストレーションにあります。`Agent` と `Runner` を組み合わせると、SDK がターン、ツール、ガードレール、ハンドオフ、セッションを管理します。このループを自分で管理する場合は、代わりに Responses API を直接使用してください。

## 次に参照するガイド {#choose-the-next-guide}

このページは、エージェントの定義に関する起点です。次に決めたいことに応じて、関連ガイドを参照してください。

| 目的 | 次に参照するガイド |
| --- | --- |
| モデルやプロバイダーの構成を選ぶ | [モデル](models/index.md) |
| エージェントに機能を追加する | [ツール](tools.md) |
| 実際のリポジトリ、ドキュメント一式、または隔離ワークスペースを対象にエージェントを実行する | [サンドボックスエージェントのクイックスタート](sandbox_agents.md) |
| マネージャー方式のオーケストレーションとハンドオフのどちらを使うか決める | [エージェントオーケストレーション](multi_agent.md) |
| ハンドオフの動作を設定する | [ハンドオフ](handoffs.md) |
| ターンを実行する、イベントをストリーミングする、または会話状態を管理する | [エージェントの実行](running_agents.md) |
| 最終出力、実行項目、または再開可能な状態を確認する | [実行結果](results.md) |
| ローカルの依存関係と実行時の状態を共有する | [コンテキスト管理](context.md) |

## 基本設定 {#basic-configuration}

エージェントでよく使われるプロパティは次のとおりです。

| プロパティ | 必須 | 説明 |
| --- | --- | --- |
| `name` | はい | 人が読みやすいエージェント名です。 |
| `instructions` | いいえ | システムプロンプト、または指示を動的に生成するコールバックです。設定を強く推奨します。[動的な指示](#dynamic-instructions)を参照してください。 |
| `handoff_description` | いいえ | このエージェントがハンドオフ先の候補として提示される際に表示される短い説明です。 |
| `handoffs` | いいえ | 会話を専門エージェントに委譲します。[ハンドオフ](handoffs.md)を参照してください。 |
| `model` | いいえ | 使用する LLM です。[モデル](models/index.md)を参照してください。 |
| `model_settings` | いいえ | `temperature`、`top_p`、`tool_choice` など、モデルを調整するためのパラメーターです。 |
| `tools` | いいえ | エージェントが呼び出せるツールです。[ツール](tools.md)を参照してください。 |
| `mcp_servers` | いいえ | エージェントに MCP 経由でツールを提供する MCP サーバーです。[MCP ガイド](mcp.md)を参照してください。 |
| `mcp_config` | いいえ | MCP ツールのスキーマを厳格モードに変換したり、MCP のエラーを整形したりするなど、ツールの準備方法を細かく調整します。[MCP ガイド](mcp.md#agent-level-mcp-configuration)を参照してください。 |
| `input_guardrails` | いいえ | このエージェントが実行を開始するときに入力をチェックします。別のエージェントからハンドオフされた場合にも入力をチェックするには、[ハンドオフ後の入力ガードレール](guardrails.md#input-guardrails-after-a-handoff)を有効にしてください。 |
| `output_guardrails` | いいえ | このエージェントの最終出力に対して実行されるガードレールです。[ガードレール](guardrails.md)を参照してください。 |
| `output_type` | いいえ | プレーンテキストの代わりに使う構造化された出力型です。[出力型](#output-types)を参照してください。 |
| `hooks` | いいえ | エージェント単位のライフサイクルコールバックです。[ライフサイクルイベント（フック）](#lifecycle-events-hooks)を参照してください。 |
| `tool_use_behavior` | いいえ | ツールの結果をモデルに戻すか、実行を終了するかを制御します。[ツール使用時の動作](#tool-use-behavior)を参照してください。 |
| `reset_tool_choice` | いいえ | ツール呼び出しのループを防ぐため、ツール呼び出し後に `tool_choice` をリセットします（デフォルト: `True`）。[ツール使用の強制](#forcing-tool-use)を参照してください。 |

```python
from agents import Agent
from agents.decorators import tool


@tool
def get_weather(city: str) -> str:
    """returns weather info for the specified city."""
    return f"The weather in {city} is sunny"


agent = Agent(
    name="Haiku agent",
    instructions="Always respond in haiku form",
    model="gpt-6.2-sol",
    tools=[get_weather],
)
```

このセクションの内容はすべて `Agent` に適用されます。`SandboxAgent` は同じ考え方をベースに、ワークスペース内での実行に必要な `default_manifest`、`base_instructions`、`capabilities`、`run_as` を追加します。[サンドボックスエージェントの概念](sandbox/guide.md)を参照してください。

## 保存済みプロンプトからの移行 {#prompt-templates}

OpenAI は 2026 年 11 月 30 日に保存済みプロンプトオブジェクトのサポートを終了しました。エージェント設定から `prompt` を削除し、指示と入力をアプリケーションコードで組み立ててください。

- 信頼できる指示には `Agent.instructions` を使用します。文字列または[指示を返す関数](#dynamic-instructions)を指定してください。
- 入力は `Runner.run()` に渡します。ユーザーが指定した値はユーザーメッセージに含めたままにしてください。保存済みプロンプトに複数のメッセージが含まれていた場合は、入力リストでそれぞれのロールと順序を維持してください。
- 保存済みプロンプトでモデル、モデル設定、ツールが指定されていた場合は、それぞれ `Agent.model`、`Agent.model_settings`、`Agent.tools` を使ってエージェントに設定してください。

プロンプトの各バージョンを再作成してテストする手順については、[OpenAI の移行ガイド](https://developers.openai.com/api/docs/guides/prompting/migrate-from-prompt-object)を参照してください。

## コンテキスト {#context}

エージェントは `context` 型を型パラメーターに取るジェネリック型です。コンテキストは依存性注入の仕組みです。作成したオブジェクトを `Runner.run()` に渡すと、各エージェント、ツール、ハンドオフなどに渡され、エージェントの実行に必要な依存関係や状態をまとめて保持できます。任意の Python オブジェクトをコンテキストとして指定できます。

`RunContextWrapper` の API 全体、使用量の共有追跡、ネストされた `tool_input`、シリアル化に関する注意事項については、[コンテキストガイド](context.md)を参照してください。

```python
from dataclasses import dataclass


@dataclass
class Purchase:
    id: str


@dataclass
class UserContext:
    name: str
    uid: str
    is_pro_user: bool

    async def fetch_purchases(self) -> list[Purchase]:
        # implement your logic here
        return []


agent = Agent[UserContext](
    ...,
)
```

## 出力型 {#output-types}

デフォルトでは、エージェントはプレーンテキスト（つまり `str`）を出力します。エージェントに特定の型で出力させたい場合は、`output_type` パラメーターを使用できます。一般的には [Pydantic](https://docs.pydantic.dev/) オブジェクトを使いますが、データクラス、リスト、TypedDict など、Pydantic の [TypeAdapter](https://docs.pydantic.dev/latest/api/type_adapter/) でラップできる型であれば、どれでも使用できます。

```python
from pydantic import BaseModel
from agents import Agent


class CalendarEvent(BaseModel):
    name: str
    date: str
    participants: list[str]


agent = Agent(
    name="Calendar extractor",
    instructions="Extract calendar events from text",
    output_type=CalendarEvent,
)
```

!!! note

    `output_type` を渡すと、モデルは通常のプレーンテキストの応答ではなく、[structured outputs](https://platform.openai.com/docs/guides/structured-outputs) を使用します。

## マルチエージェントシステムの設計パターン {#multi-agent-system-design-patterns}

マルチエージェントシステムにはさまざまな設計方法がありますが、幅広く適用できる代表的なパターンは次の 2 つです。

1. マネージャー（agents as tools）: 中央のマネージャー（オーケストレーター）が専門のサブエージェントをツールとして呼び出し、会話の制御を維持します。
2. ハンドオフ: 対等なエージェント間で、会話を引き継ぐ専門エージェントに制御を渡します。これは分散型のパターンです。

詳しくは、[エージェント構築の実践ガイド](https://cdn.openai.com/business-guides-and-resources/a-practical-guide-to-building-agents.pdf)を参照してください。

### マネージャー（agents as tools） {#manager-agents-as-tools}

`customer_facing_agent` はユーザーとのすべてのやり取りを担当し、ツールとして公開された専門のサブエージェントを呼び出します。詳しくは、[ツール](tools.md#agents-as-tools)のドキュメントを参照してください。

```python
from agents import Agent

booking_agent = Agent(...)
refund_agent = Agent(...)

customer_facing_agent = Agent(
    name="Customer-facing agent",
    instructions=(
        "Handle all direct user communication. "
        "Call the relevant tools when specialized expertise is needed."
    ),
    tools=[
        booking_agent.as_tool(
            tool_name="booking_expert",
            tool_description="Handles booking questions and requests.",
        ),
        refund_agent.as_tool(
            tool_name="refund_expert",
            tool_description="Handles refund questions and requests.",
        ),
    ],
)
```

### ハンドオフ {#handoffs}

ハンドオフ先として設定するのは、エージェントが処理を委譲できるサブエージェントです。ハンドオフが発生すると、委譲先のエージェントが会話履歴を受け取り、会話を引き継ぎます。このパターンにより、単一のタスクに特化したエージェントをモジュールとして組み合わせられます。詳しくは、[ハンドオフ](handoffs.md)のドキュメントを参照してください。

```python
from agents import Agent

booking_agent = Agent(...)
refund_agent = Agent(...)

triage_agent = Agent(
    name="Triage agent",
    instructions=(
        "Help the user with their questions. "
        "If they ask about booking, hand off to the booking agent. "
        "If they ask about refunds, hand off to the refund agent."
    ),
    handoffs=[booking_agent, refund_agent],
)
```

## 動的な指示 {#dynamic-instructions}

実行ごとに指示を変えるには、`Agent.instructions` に通常の関数または `async` 関数を設定します。SDK は実行コンテキストラッパーとエージェントをこの順序で関数に渡します。関数は指示のテキストを返します。

[動的な指示のコード例](https://github.com/openai/openai-agents-python/blob/main/examples/basic/dynamic_system_prompt.py)では、実行コンテキストに応じて応答スタイルを選び、ユーザーのメッセージを別途 `Runner.run()` に渡します。

```python
from agents import Agent, RunContextWrapper


def dynamic_instructions(context: RunContextWrapper[UserContext], agent: Agent[UserContext]) -> str:
    return f"The user's name is {context.context.name}. Help them with their questions."


agent = Agent[UserContext](
    name="Triage agent",
    instructions=dynamic_instructions,
)
```

## ライフサイクルイベント（フック） {#lifecycle-events-hooks}

エージェントのライフサイクルを監視したい場合があります。たとえば、特定のイベントが発生したときに、イベントをログに記録したり、データを事前に取得したり、使用量を記録したりできます。

フックの適用範囲は 2 種類です。

- [`RunHooks`][agents.lifecycle.RunHooks] は、他のエージェントへのハンドオフを含め、`Runner.run(...)` の呼び出し全体を監視します。
- [`AgentHooks`][agents.lifecycle.AgentHooks] は、`agent.hooks` を通じて特定のエージェントインスタンスにアタッチされます。

コールバックが受け取るコンテキストもイベントによって異なります。

- エージェントの開始時と終了時のフックは、元のコンテキストをラップし、実行全体で共有される使用量の状態を保持する [`AgentHookContext`][agents.run_context.AgentHookContext] を受け取ります。
- LLM、ツール、ハンドオフのフックは、[`RunContextWrapper`][agents.run_context.RunContextWrapper] を受け取ります。

主なフックの実行タイミングは次のとおりです。

- `on_agent_start`: 特定のエージェントが実行を開始したとき。`on_agent_end`: そのエージェントが最終出力を生成し終えたとき。
- `on_llm_start` / `on_llm_end`: 各モデル呼び出しの直前と直後。
- `on_tool_start` / `on_tool_end`: 各ローカルツール呼び出しの前後。関数ツールの場合、フックの `context` は通常 `ToolContext` なので、`tool_call_id` などのツール呼び出しメタデータを確認できます。
- `on_handoff`: あるエージェントから別のエージェントへ制御が移るとき。

`AgentHooks.on_handoff` は、制御を渡す側のエージェントで実行されます。`agent` パラメーターは受け取り側のエージェント、`source` はフックを所有する引き渡し側のエージェントです。たとえば、Triage から Billing にハンドオフする場合、SDK は `agent=Billing` と `source=Triage` を渡して Triage のフックを呼び出します。

ワークフロー全体を 1 つのオブザーバーで監視するには `RunHooks` を使用し、特定のエージェントに限定したライフサイクルコールバックには `AgentHooks` を使用します。

```python
from agents import Agent, RunHooks, Runner


class LoggingHooks(RunHooks):
    async def on_agent_start(self, context, agent):
        print(f"Starting {agent.name}")

    async def on_llm_end(self, context, agent, response):
        print(f"{agent.name} produced {len(response.output)} output items")

    async def on_agent_end(self, context, agent, output):
        print(f"{agent.name} finished with usage: {context.usage}")


agent = Agent(name="Assistant", instructions="Be concise.")
result = await Runner.run(agent, "Explain quines", hooks=LoggingHooks())
print(result.final_output)
```

コールバックの全体像については、[ライフサイクル API リファレンス](ref/lifecycle.md)を参照してください。

## ガードレール {#guardrails}

ガードレールを使うと、エージェントの実行と並行してユーザー入力をチェックまたは検証し、出力が生成された後はその出力もチェックまたは検証できます。たとえば、ユーザーの入力とエージェントの出力が用途に即しているかを確認できます。詳しくは、[ガードレール](guardrails.md)のドキュメントを参照してください。

## エージェントの複製とコピー {#cloningcopying-agents}

エージェントの `clone()` メソッドを使うと、エージェントを複製し、必要に応じて任意のプロパティを変更できます。

```python
pirate_agent = Agent(
    name="Pirate",
    instructions="Write like a pirate",
    model="gpt-6.2-sol",
)

robot_agent = pirate_agent.clone(
    name="Robot",
    instructions="Write like a robot",
)
```

`clone()` は `dataclasses.replace` を使用するため、浅いコピーを作成します。`tools`、`handoffs`、`mcp_servers`、`input_guardrails`、`output_guardrails` などのリスト属性を上書きしない場合、元のエージェントが保持しているものと同じリストが使われます。そのため、どちらのエージェントからそのリストを変更しても、両方に影響します。複製先に独立したリストを持たせるには、たとえば `pirate_agent.clone(tools=[*pirate_agent.tools, extra_tool])` のように、新しいリストを渡してください。新しいリストにコピーされた要素は、その要素自体も置き換えない限り、元と同じツールオブジェクトまたはハンドオフオブジェクトを参照します。

## ツール使用の強制 {#forcing-tool-use}

ツールのリストを渡しても、LLM が必ずツールを使用するわけではありません。[`ModelSettings.tool_choice`][agents.model_settings.ModelSettings.tool_choice] を設定すると、ツールの使用を強制できます。有効な値は次のとおりです。

1. `auto`: ツールを使用するかどうかを LLM が決定します。
2. `required`: LLM にツールの使用を必須とし、使用するツールは利用可能なものの中から LLM が選びます。
3. `none`: LLM にツールを使用_しない_よう求めます。
4. `my_tool` などの特定の文字列: LLM にそのツールの使用を必須とします。

読み取り専用のリクエストには、読み取り専用のツールだけを公開してください。たとえば、ユーザーがチケットのステータスを尋ねたとき、利用可能なツールがコメントの追加やチケットのクローズを行うものしかなければ、`required` によって最初のツール呼び出しでチケットが変更される可能性があります。`Agent.reset_tool_choice` が有効になるのは、エージェントがツールを使用した後です。モデルがツールを呼び出さずに回答できるようにするには、`auto` を使用してください。

OpenAI Responses のツール検索を使用する場合は、名前で指定できるツールにさらに制約があります。`tool_choice` では名前空間名だけを指定したり、遅延ロード専用のツールを指定したりすることはできません。また、`tool_choice="tool_search"` では [`ToolSearchTool`][agents.tool.ToolSearchTool] を指定できません。このような場合は、`auto` または `required` を使用してください。Responses 固有の制約については、[ホスト型ツール検索](tools.md#hosted-tool-search)を参照してください。

```python
from agents import Agent, ModelSettings
from agents.decorators import tool


@tool
def get_weather(city: str) -> str:
    """Returns weather info for the specified city."""
    return f"The weather in {city} is sunny"


agent = Agent(
    name="Weather Agent",
    instructions="Retrieve weather details.",
    tools=[get_weather],
    model_settings=ModelSettings(tool_choice="get_weather"),
)
```

## ツール使用時の動作 {#tool-use-behavior}

`Agent` 設定の `tool_use_behavior` パラメーターは、ツールの出力をどう扱うかを制御します。

- `"run_llm_again"`: デフォルトの動作です。ツールが実行され、LLM がその結果を処理して最終応答を生成します。
- `"stop_on_first_tool"`: LLM による追加処理は行わず、最初のツール呼び出しの出力をそのまま最終応答として使用します。

```python
from agents import Agent
from agents.decorators import tool


@tool
def get_weather(city: str) -> str:
    """Returns weather info for the specified city."""
    return f"The weather in {city} is sunny"


agent = Agent(
    name="Weather Agent",
    instructions="Retrieve weather details.",
    tools=[get_weather],
    tool_use_behavior="stop_on_first_tool",
)
```

- `StopAtTools(stop_at_tool_names=[...])`: 指定したツールのいずれかが呼び出された時点で実行を終了し、そのツールの出力を最終応答として使用します。

```python
from agents import Agent
from agents.agent import StopAtTools
from agents.decorators import tool


@tool
def get_weather(city: str) -> str:
    """Returns weather info for the specified city."""
    return f"The weather in {city} is sunny"


@tool
def sum_numbers(a: int, b: int) -> int:
    """Adds two numbers."""
    return a + b


agent = Agent(
    name="Stop At Stock Agent",
    instructions="Get weather or sum numbers.",
    tools=[get_weather, sum_numbers],
    tool_use_behavior=StopAtTools(stop_at_tool_names=["get_weather"]),
)
```

- `ToolsToFinalOutputFunction`: ツールの結果を処理し、最終出力を返して実行を終了するか、LLM による処理を続けるかを判断するカスタム関数です。

```python
from agents import Agent, FunctionToolResult, RunContextWrapper
from agents.agent import ToolsToFinalOutputResult
from agents.decorators import tool
from typing import List, Any


@tool
def get_weather(city: str) -> str:
    """Returns weather info for the specified city."""
    return f"The weather in {city} is sunny"


def custom_tool_handler(
    context: RunContextWrapper[Any], tool_results: List[FunctionToolResult]
) -> ToolsToFinalOutputResult:
    """Processes tool results to decide final output."""
    for result in tool_results:
        if result.output and "sunny" in result.output:
            return ToolsToFinalOutputResult(
                is_final_output=True, final_output=f"Final weather: {result.output}"
            )
    return ToolsToFinalOutputResult(is_final_output=False, final_output=None)


agent = Agent(
    name="Weather Agent",
    instructions="Retrieve weather details.",
    tools=[get_weather],
    tool_use_behavior=custom_tool_handler,
)
```

!!! note

    無限ループを防ぐため、フレームワークはツール呼び出し後に `tool_choice` を自動的に「auto」にリセットします。この動作は [`agent.reset_tool_choice`][agents.agent.Agent.reset_tool_choice] で設定できます。無限ループが発生するのは、ツールの結果が LLM に送られるたびに、`tool_choice` によって LLM が再びツールを呼び出し、この処理が延々と繰り返されるためです。