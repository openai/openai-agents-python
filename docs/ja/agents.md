---
search:
  exclude: true
---
# エージェント

エージェントは、アプリの基本構成要素です。エージェントとは、指示やツールに加え、必要に応じてハンドオフ、ガードレール、構造化出力などの実行時の動作を設定した大規模言語モデル（LLM）です。

`SandboxAgent` ではなく、単一の基本 `Agent` を定義またはカスタマイズする場合は、このページを参照してください。複数のエージェントをどのように連携させるかを決める場合は、[エージェントオーケストレーション](multi_agent.md)を参照してください。マニフェストで定義されたファイルとサンドボックス固有の機能を備えた隔離ワークスペース内でエージェントを実行する場合は、[サンドボックスエージェントの概念](sandbox/guide.md)を参照してください。

SDK は、OpenAIのモデルにデフォルトで Responses API を使用します。ただし、ここでの違いはオーケストレーションにあります。`Agent` と `Runner` を組み合わせると、SDK がターン、ツール、ガードレール、ハンドオフ、セッションを管理します。このループを自分で管理したい場合は、代わりに Responses API を直接使用してください。

## 目的別のガイド {#choose-the-next-guide}

このページは、エージェントの定義に関する各ガイドの起点です。次に検討する内容に応じて、関連するガイドに進んでください。

| 目的 | 次に読むガイド |
| --- | --- |
| モデルやプロバイダーの構成を選ぶ | [モデル](models/index.md) |
| エージェントに機能を追加する | [ツール](tools.md) |
| 実際のリポジトリ、文書のまとまり、または隔離ワークスペースを対象にエージェントを実行する | [サンドボックスエージェントのクイックスタート](sandbox_agents.md) |
| マネージャー型のオーケストレーションとハンドオフのどちらを使うか決める | [エージェントオーケストレーション](multi_agent.md) |
| ハンドオフの動作を設定する | [ハンドオフ](handoffs.md) |
| ターンを実行する、イベントをストリーミングする、または会話の状態を管理する | [エージェントの実行](running_agents.md) |
| 最終出力、実行項目、または再開可能な状態を確認する | [実行結果](results.md) |
| ローカルの依存関係と実行時の状態を共有する | [コンテキスト管理](context.md) |

## 基本設定 {#basic-configuration}

エージェントでよく使用するプロパティは次のとおりです。

| プロパティ | 必須 | 説明 |
| --- | --- | --- |
| `name` | はい | 人が読んで識別できるエージェント名です。 |
| `instructions` | いいえ | システムプロンプト、または動的な指示を返すコールバックです。設定を強く推奨します。[動的な指示](#dynamic-instructions)を参照してください。 |
| `handoff_description` | いいえ | このエージェントがハンドオフ先の候補として提示されるときに表示される短い説明です。 |
| `handoffs` | いいえ | 会話を専門のエージェントに引き継ぎます。[ハンドオフ](handoffs.md)を参照してください。 |
| `model` | いいえ | 使用するLLMです。[モデル](models/index.md)を参照してください。 |
| `model_settings` | いいえ | `temperature`、`top_p`、`tool_choice` など、モデルの動作を調整するパラメーターです。 |
| `tools` | いいえ | エージェントが呼び出せるツールです。[ツール](tools.md)を参照してください。 |
| `mcp_servers` | いいえ | エージェントにMCP経由のツールを提供するMCPサーバーです。[MCPガイド](mcp.md)を参照してください。 |
| `mcp_config` | いいえ | スキーマの厳格モードへの変換や、MCPで発生したエラーの整形など、MCPツールの準備方法を細かく調整します。[MCPガイド](mcp.md#agent-level-mcp-configuration)を参照してください。 |
| `input_guardrails` | いいえ | このエージェントが実行を開始する場合に、最初のリクエストをチェックします。また、このエージェントが新しい入力を受け取ったときにもチェックします。引き継ぎ先のエージェントへの入力全体をチェックするには、[ハンドオフ後の入力ガードレール](guardrails.md#input-guardrails-after-a-handoff)を有効にしてください。 |
| `output_guardrails` | いいえ | このエージェントが提示する回答をその都度チェックします。[ガードレール](guardrails.md)を参照してください。 |
| `output_type` | いいえ | プレーンテキストの代わりに使用する構造化出力の型です。[出力型](#output-types)を参照してください。 |
| `hooks` | いいえ | エージェント単位のライフサイクルコールバックです。[ライフサイクルイベント（フック）](#lifecycle-events-hooks)を参照してください。 |
| `tool_use_behavior` | いいえ | ツールの結果をモデルに戻すか、その時点で実行を終了するかを制御します。[ツール使用時の動作](#tool-use-behavior)を参照してください。 |
| `reset_tool_choice` | いいえ | ツール呼び出しのループを防ぐため、ツールの呼び出し後に `tool_choice` をリセットします（デフォルト: `True`）。[ツール使用の強制](#forcing-tool-use)を参照してください。 |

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

このセクションの内容はすべて `Agent` に適用されます。`SandboxAgent` は同じ考え方をベースに、ワークスペース内での実行に用いる `default_manifest`、`base_instructions`、`capabilities`、`run_as` を追加したものです。[サンドボックスエージェントの概念](sandbox/guide.md)を参照してください。

## 保存済みプロンプトからの移行 {#prompt-templates}

OpenAIは 2026 年 11 月 30 日に、保存済みプロンプトオブジェクトのサポートを終了しました。エージェントの設定から `prompt` を削除し、アプリケーションコードで指示と入力を組み立ててください。

- 信頼できる指示には `Agent.instructions` を使用します。文字列または[指示を返す関数](#dynamic-instructions)を指定してください。
- 入力は `Runner.run()` に渡します。ユーザーが指定した値は、ユーザーメッセージに含めてください。保存済みプロンプトに複数のメッセージが含まれていた場合は、入力リストで各メッセージのロールと順序を維持してください。
- 保存済みプロンプトでモデル、モデル設定、ツールを指定していた場合は、それぞれ `Agent.model`、`Agent.model_settings`、`Agent.tools` を使用してエージェントに設定してください。

各プロンプトバージョンを再作成してテストする手順は、[OpenAIの移行ガイド](https://developers.openai.com/api/docs/guides/prompting/migrate-from-prompt-object)を参照してください。

## コンテキスト {#context}

エージェントは `context` を型パラメーターとするジェネリック型です。コンテキストは依存性注入の仕組みです。作成したオブジェクトを `Runner.run()` に渡すと、各エージェント、ツール、ハンドオフなどに渡され、実行に必要な依存関係や状態をまとめて保持できます。コンテキストには任意の Python オブジェクトを指定できます。

`RunContextWrapper` のインターフェース全体、使用量の共有トラッキング、ネストされた `tool_input`、シリアル化に関する注意事項については、[コンテキストガイド](context.md)を参照してください。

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

デフォルトでは、エージェントはプレーンテキスト（つまり `str`）を出力します。特定の型で出力させたい場合は、`output_type` パラメーターを使用できます。よく使われるのは [Pydantic](https://docs.pydantic.dev/) のオブジェクトですが、データクラス、リスト、TypedDict など、Pydantic の [TypeAdapter](https://docs.pydantic.dev/latest/api/type_adapter/) でラップできる型なら何でも使用できます。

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

    `output_type` を渡すと、モデルは通常のプレーンテキスト応答ではなく [structured outputs](https://platform.openai.com/docs/guides/structured-outputs) を使用します。

## マルチエージェントシステムの設計パターン {#multi-agent-system-design-patterns}

マルチエージェントシステムの設計方法はさまざまですが、幅広い用途でよく使われるパターンは次の 2 つです。

1. マネージャー（agents as tools）: 中央のマネージャー（オーケストレーター）が専門のサブエージェントをツールとして呼び出し、会話の制御を維持します。
2. ハンドオフ: 対等な関係にあるエージェント同士で、専門のエージェントに会話の制御を引き継ぎます。こちらは分散型です。

詳細は、[エージェント構築の実践ガイド](https://cdn.openai.com/business-guides-and-resources/a-practical-guide-to-building-agents.pdf)を参照してください。

### マネージャー（agents as tools） {#manager-agents-as-tools}

`customer_facing_agent` はユーザーとのやり取りをすべて担当し、ツールとして公開された専門のサブエージェントを呼び出します。詳細は[ツール](tools.md#agents-as-tools)のドキュメントを参照してください。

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

ハンドオフ先として設定するのは、エージェントが処理を委譲できるサブエージェントです。ハンドオフが発生すると、引き継ぎ先のエージェントが会話履歴を受け取り、その後の会話を担当します。このパターンでは、特定のタスクに特化したエージェントをモジュールとして組み合わせられます。詳細は[ハンドオフ](handoffs.md)のドキュメントを参照してください。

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

実行ごとに指示を変えるには、`Agent.instructions` に通常の関数または `async` 関数を設定します。SDK は、実行コンテキストのラッパーとエージェントを、この順序で関数に渡します。関数は指示のテキストを返します。

[動的な指示の例](https://github.com/openai/openai-agents-python/blob/main/examples/basic/dynamic_system_prompt.py)では、実行コンテキストに基づいて応答スタイルを選び、ユーザーのメッセージは別途 `Runner.run()` に渡しています。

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

エージェントのライフサイクルを監視したい場合があります。たとえば、特定のイベントに合わせて、イベントをログに記録したり、データを事前に取得したり、使用量を記録したりできます。

フックには 2 つの適用範囲があります。

- [`RunHooks`][agents.lifecycle.RunHooks] は、他のエージェントへのハンドオフも含め、`Runner.run(...)` の呼び出し全体を監視します。
- [`AgentHooks`][agents.lifecycle.AgentHooks] は、`agent.hooks` を使って特定のエージェントインスタンスに設定します。

コールバックが受け取るコンテキストも、イベントによって異なります。

- エージェントの開始時と終了時のフックは、[`AgentHookContext`][agents.run_context.AgentHookContext] を受け取ります。これは元のコンテキストをラップし、実行全体で共有される使用量の状態を保持します。
- LLM、ツール、ハンドオフの各フックは、[`RunContextWrapper`][agents.run_context.RunContextWrapper] を受け取ります。

主なフックの実行タイミングは次のとおりです。

- `on_agent_start` は、エージェントの開始時に実行されます。
- `on_agent_end` は、エージェントが回答を提示したときに実行されます。[ライブ入力](running_agents.md#send-input-to-an-active-run)を使用する場合、このフックは複数回実行されることがあります。回答を公開する前に、[最終出力](results.md#final-output)を待ってください。
- `on_llm_start` / `on_llm_end`: 各モデル呼び出しの直前と直後に実行されます。
- `on_tool_start` と `on_tool_end` は、ローカルツールの呼び出し試行を追跡します。関数ツールの場合、フックの `context` は通常 `ToolContext` なので、`tool_call_id` でイベントを照合できます。[関数の実行回数の計測](#count-function-executions)を参照してください。
- `on_handoff`: あるエージェントから別のエージェントに制御が移るときに実行されます。

`AgentHooks.on_handoff` は、制御を引き渡す側のエージェントで実行されます。`agent` パラメーターは引き継ぎ先のエージェント、`source` はフックを所有する引き渡し元のエージェントです。たとえば、Triage から Billing にハンドオフする場合、SDK は `agent=Billing` と `source=Triage` を渡して Triage のフックを呼び出します。

ワークフロー全体を単一のオブザーバーで監視するには `RunHooks` を使用し、特定のエージェントに限定してライフサイクルコールバックを実行するには `AgentHooks` を使用します。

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

すべてのコールバックについては、[ライフサイクル API リファレンス](ref/lifecycle.md)を参照してください。

### 関数の実行回数の計測 {#count-function-executions}

`@tool` でデコレートされた関数の場合、SDK は引数を検証する前に `on_tool_start` を呼び出すことがあります。検証に失敗すると関数は実行されませんが、デフォルトのエラーハンドラーは `on_tool_end` に結果を返します。エラーメッセージは、関数が例外を送出した場合と同じです。

関数の実行が実際に始まった回数を数えるには、関数の最初の行で `ctx.tool_call_id` を記録します。この例では、新しいリストを[実行コンテキスト](context.md)として渡し、[スクリプトで応答を定義したモデル](testing.md#test-a-tool-workflow)を使って、API キーなしで 3 回の呼び出しを行います。

```python
from agents import Agent, RunConfig, Runner
from agents.decorators import tool
from agents.testing import ScriptedModel, assistant_message, function_call
from agents.tool_context import ToolContext


@tool
async def divide(ctx: ToolContext[list[str]], divisor: int) -> float:
    ctx.context.append(ctx.tool_call_id)
    return 10 / divisor


calls = [
    function_call("divide", {"divisor": 2}, call_id="valid"),
    function_call("divide", {"divisor": "abc"}, call_id="invalid"),
    function_call("divide", {"divisor": 0}, call_id="zero"),
]
model = ScriptedModel([calls, [assistant_message("Done.")]])
agent = Agent[list[str]](name="Calculator", model=model, tools=[divide])
started: list[str] = []
Runner.run_sync(
    agent,
    "Divide 10 by each value.",
    context=started,
    run_config=RunConfig(tracing_disabled=True),
)
model.assert_complete()
print(len(started))  # 2
```

両方のツールフックを設定すると、それぞれ 3 回実行されます。一方、関数の実行が始まるのは 2 回です。SDK は `divide` を呼び出す前に `"abc"` を拒否します。`0` を指定した呼び出しは、`divide` が `ZeroDivisionError` を送出する前に呼び出し ID を記録するため、回数に含まれます。

[関数ツールのエラー処理をカスタマイズ](tools.md#handling-errors-in-function-tools)できます。`@tool(failure_error_function=None)` を指定すると、この例のどちらの失敗でもランナーがエラーを送出し、失敗した呼び出しの `on_tool_end` をスキップします。

## ガードレール {#guardrails}

入力ガードレールは、エージェントの実行中に最初のリクエストをチェックできます。出力ガードレールは、エージェントが提示する回答をチェックします。たとえば、ユーザーの入力やエージェントの出力が対象の話題に沿っているかを確認できます。詳細は[ガードレール](guardrails.md)のドキュメントを参照してください。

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

`clone()` は `dataclasses.replace` を使用するため、シャローコピーを作成します。`tools`、`handoffs`、`mcp_servers`、`input_guardrails`、`output_guardrails` など、上書きしなかったリスト属性は、元のエージェントと同じリストを参照します。そのため、どちらかのエージェントを通じてそのリストを変更すると、両方に影響します。複製したエージェントに独立したリストを持たせるには、たとえば `pirate_agent.clone(tools=[*pirate_agent.tools, extra_tool])` のように新しいリストを渡してください。その新しいリストにコピーされた要素は、個別に置き換えない限り、元と同じツールオブジェクトまたはハンドオフオブジェクトを参照します。

## ツール使用の強制 {#forcing-tool-use}

ツールのリストを指定しても、LLMが必ずツールを使うとは限りません。[`ModelSettings.tool_choice`][agents.model_settings.ModelSettings.tool_choice] を設定すると、ツールの使用を強制できます。有効な値は次のとおりです。

1. `auto`: ツールを使用するかどうかをLLMが判断します。
2. `required`: LLMにツールの使用を必須とし、利用可能なツールの中から選ばせます。
3. `none`: LLMにツールを使用させません。
4. `my_tool` などの特定の文字列: LLMに指定したツールの使用を必須とします。

読み取り専用のリクエストでは、読み取り専用のツールだけを公開してください。たとえば、ユーザーがチケットのステータスを尋ねたとき、利用可能なツールがコメントの追加やチケットのクローズしかできない場合、`required` を指定すると、最初のツール呼び出しでチケットが変更されるおそれがあります。`Agent.reset_tool_choice` が有効になるのは、エージェントがツールを使用した後です。モデルがツールを呼び出さずに回答できるようにする場合は、`auto` を使用してください。

OpenAI Responsesのツール検索を使用する場合、ツール名による指定には追加の制約があります。`tool_choice` では、名前空間名だけを指定したり、遅延ロード専用のツールを指定したりすることはできません。また、`tool_choice="tool_search"` では [`ToolSearchTool`][agents.tool.ToolSearchTool] を対象にできません。このような場合は、`auto` または `required` を使用してください。Responses 固有の制約については、[ホスト型ツール検索](tools.md#hosted-tool-search)を参照してください。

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

`Agent` の設定にある `tool_use_behavior` パラメーターは、ツールの出力の処理方法を制御します。

- `"run_llm_again"`: デフォルトの動作です。ツールが実行され、LLMが結果を処理して最終応答を生成します。
- `"stop_on_first_tool"`: ランナーは、最初の関数ツールの出力を最終応答として使用します。同じモデル応答で[ハンドオフ](handoffs.md)もリクエストされた場合、ランナーはツールの実行後、実行を終了するかどうかを決める前にハンドオフを処理します。[ツールの承認](results.md#add-input-before-resuming)のために一時停止した場合でも、ハンドオフが成功すれば、引き継ぎ先のエージェントが実行を継続できます。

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

- `StopAtTools(stop_at_tool_names=[...])`: 指定したツールのいずれかが呼び出されると実行を終了し、その出力を最終応答として使用します。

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

- `ToolsToFinalOutputFunction`: ツールの結果を処理し、最終出力を返して終了するか、LLMでの処理を続けるかを決めるカスタム関数です。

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

    無限ループを防ぐため、フレームワークはツールを呼び出した後に `tool_choice` を自動的に「auto」に戻します。この動作は [`agent.reset_tool_choice`][agents.agent.Agent.reset_tool_choice] で設定できます。ツールの結果がLLMに渡されるたびに、`tool_choice` によってLLMが再びツール呼び出しを生成するため、この繰り返しを止めないと無限ループになります。