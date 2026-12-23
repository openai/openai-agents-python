---
search:
  exclude: true
---
# コンテキスト管理

「コンテキスト」という用語には複数の意味があります。ここで扱うコンテキストは、主に次の 2 種類です。

1. コードがローカルで利用できるコンテキスト: ツール関数の実行時や、`on_handoff` などのコールバックやライフサイクルフックの実行時に必要となるデータや依存関係です。
2. LLM が利用できるコンテキスト: LLM が応答を生成する際に参照できるデータです。

## ローカルコンテキスト {#local-context}

ローカルコンテキストは、[`RunContextWrapper`][agents.run_context.RunContextWrapper] クラスと、その [`context`][agents.run_context.RunContextWrapper.context] プロパティで表されます。仕組みは次のとおりです。

1. 任意の Python オブジェクトを作成します。データクラスや Pydantic オブジェクトを使うのが一般的です。
2. そのオブジェクトを、`Runner.run(..., context=whatever)` などの実行メソッドに渡します。
3. すべてのツール呼び出しやライフサイクルフックなどに、ラッパーオブジェクト `RunContextWrapper[T]` が渡されます。`T` はコンテキストオブジェクトの型を表し、オブジェクト自体には `wrapper.context` からアクセスできます。

ランタイム固有の一部のコールバックには、SDK が `RunContextWrapper[T]` の特殊化されたサブクラスを渡すことがあります。たとえば、`FunctionTool` インスタンスのライフサイクルフックは通常、`ToolContext` を受け取ります。これを通じて、`tool_call_id`、`tool_name`、`tool_arguments` などのツール呼び出しのメタデータにもアクセスできます。

**最も重要な点** は、1 回のエージェント実行に関わるすべてのエージェント、ツール関数、ライフサイクルフックなどで、同じコンテキスト _型_ を使う必要があることです。

コンテキストは、たとえば次の用途に使えます。

- 実行時に必要なデータ (ユーザー名や UID、その他のユーザー情報など)
- 依存関係 (ロガーオブジェクトやデータ取得用オブジェクトなど)
- ヘルパー関数

!!! danger "注意"

    コンテキストオブジェクトがLLMに送信されることは **ありません**。ローカルにのみ存在するオブジェクトであり、読み取りや書き込み、メソッドの呼び出しが可能です。

1 回の実行内では、派生したラッパーは、基になるアプリケーションコンテキスト、承認状態、使用量の追跡情報を共有します。ネストされた [`Agent.as_tool()`][agents.agent.Agent.as_tool] の実行には別の `tool_input` が付与されることがありますが、デフォルトではアプリケーション状態の独立したコピーは作成されません。

### ローカルコンテキストによる機能公開の制御 {#use-local-context-for-capability-visibility}

関数ツール、MCPツール、ハンドオフが同じリクエストポリシーに従う場合は、ポリシーの判定に必要な入力やヘルパーをアプリケーションコンテキストに保持してください。SDK の各機能では、それぞれのコールバックを通じて現在の実行コンテキストにアクセスできます。

- [`FunctionTool.is_enabled`][agents.tool.FunctionTool.is_enabled] は `RunContextWrapper` を受け取ります。
- [`Handoff.is_enabled`][agents.handoffs.Handoff.is_enabled] は `RunContextWrapper` を受け取ります。
- MCP の [`tool_filter`](mcp.md#dynamic-tool-filtering) は [`ToolFilterContext`][agents.mcp.ToolFilterContext] を受け取ります。その `run_context` プロパティには、現在の `RunContextWrapper` が格納されています。

機能ごとに別々の一覧を管理するのではなく、アプリケーションの共通ポリシーを各コールバックで使えるようにしてください。これらのコールバックは、現在の実行で SDK が公開する機能を制御しますが、モデルが生成した引数やリソースの選択を認可することはできません。関数ツールでは、ツールの実装内で認可を強制するか、必要に応じて [ツール入力ガードレール](guardrails.md#tool-guardrails) や [承認](human_in_the_loop.md) を使用してください。MCPサーバーは、自身の保護対象の操作を自ら認可する必要があります。`input_type` を持つハンドオフでは、アプリケーションに副作用が生じる前に、`on_handoff` の冒頭で解析済みの入力を確認し、認可に失敗した場合は処理を戻すのではなく例外を送出してください。ツール入力ガードレールはハンドオフでは実行されません。コールバックのライフサイクルについては、[ハンドオフの入力](handoffs.md#handoff-inputs) を参照してください。

### `RunContextWrapper` からアクセスできる情報 {#what-runcontextwrapper-exposes}

[`RunContextWrapper`][agents.run_context.RunContextWrapper] は、アプリケーションで定義したコンテキストオブジェクトを包むラッパーです。主に使用するのは次の項目です。

- [`wrapper.context`][agents.run_context.RunContextWrapper.context]: アプリケーション独自の変更可能な状態と依存関係にアクセスするために使います。
- [`wrapper.usage`][agents.run_context.RunContextWrapper.usage]: 現在の実行全体で集計されたリクエスト数とトークン使用量を確認するために使います。
- [`wrapper.tool_input`][agents.run_context.RunContextWrapper.tool_input]: 現在の実行が [`Agent.as_tool()`][agents.agent.Agent.as_tool] 内で行われている場合に、構造化された入力にアクセスするために使います。
- [`wrapper.approve_tool(...)`][agents.run_context.RunContextWrapper.approve_tool] / [`wrapper.reject_tool(...)`][agents.run_context.RunContextWrapper.reject_tool]: プログラムから承認状態を更新するために使います。

アプリケーションで定義するオブジェクトは `wrapper.context` だけです。他のフィールドは、SDK が管理するランタイムメタデータです。

後で人間の介入を伴うワークフローや永続ジョブのワークフローのために [`RunState`][agents.run_state.RunState] をシリアル化すると、このランタイムメタデータも状態とともに保存されます。シリアル化した状態を永続化または送信する予定がある場合は、[`RunContextWrapper.context`][agents.run_context.RunContextWrapper.context] にシークレットを格納しないでください。

会話の状態は、実行コンテキストとは別に扱います。ターンをどのように引き継ぐかに応じて、`result.to_input_list()`、`session`、`conversation_id`、または `previous_response_id` を使ってください。選び方については、[実行結果](results.md)、[エージェントの実行](running_agents.md)、[セッション](sessions/index.md) を参照してください。

```python
import asyncio
from dataclasses import dataclass

from agents import Agent, RunContextWrapper, Runner
from agents.decorators import tool


@dataclass
class UserInfo:  # (1)!
    name: str
    uid: int


@tool
async def fetch_user_age(wrapper: RunContextWrapper[UserInfo]) -> str:  # (2)!
    """Fetch the age of the user. Call this function to get user's age information."""
    return f"The user {wrapper.context.name} is 47 years old"


async def main():
    user_info = UserInfo(name="John", uid=123)

    agent = Agent[UserInfo](  # (3)!
        name="Assistant",
        tools=[fetch_user_age],
    )

    result = await Runner.run(  # (4)!
        starting_agent=agent,
        input="What is the age of the user?",
        context=user_info,
    )

    print(result.final_output)  # (5)!
    # The user John is 47 years old.


if __name__ == "__main__":
    asyncio.run(main())
```

1. これがコンテキストオブジェクトです。ここではデータクラスを使っていますが、どのような型でも使用できます。
2. これがツールです。`RunContextWrapper[UserInfo]` を引数として受け取り、ツールの実装はコンテキストからデータを読み取ります。
3. エージェントの型をジェネリック型 `UserInfo` で指定すると、型チェッカーがエラーを検出できます。たとえば、別のコンテキスト型を受け取るツールを渡そうとした場合に検出できます。
4. コンテキストを `run` 関数に渡します。
5. エージェントがツールを正しく呼び出し、年齢を取得します。

---

### 応用: `ToolContext` {#advanced-toolcontext}

実行中のツールについて、名前、呼び出し ID、引数の未加工文字列など、追加のメタデータが必要な場合があります。  
その場合は、`RunContextWrapper` を継承する [`ToolContext`][agents.tool_context.ToolContext] クラスを使用できます。

```python
from typing import Annotated
from pydantic import BaseModel, Field
from agents import Agent
from agents.decorators import tool
from agents.tool_context import ToolContext


class WeatherContext(BaseModel):
    user_id: str


class Weather(BaseModel):
    city: str = Field(description="The city name")
    temperature_range: str = Field(description="The temperature range in Celsius")
    conditions: str = Field(description="The weather conditions")


@tool
def get_weather(
    ctx: ToolContext[WeatherContext], city: Annotated[str, "The city to get the weather for"]
) -> Weather:
    print(
        f"[debug] Tool context: (name: {ctx.tool_name}, call_id: {ctx.tool_call_id}, args: {ctx.tool_arguments})"
    )
    return Weather(city=city, temperature_range="14-20C", conditions="Sunny with wind.")


agent = Agent(
    name="Weather Agent",
    instructions="You are a helpful agent that can tell the weather of a given city.",
    tools=[get_weather],
)
```

`ToolContext` には、`RunContextWrapper` と同じ `.context` プロパティがあります。  
さらに、現在のツール呼び出しに固有のフィールドもあります。

- `tool_name` – 呼び出されるツールの名前
- `tool_call_id` – このツール呼び出しの一意の識別子
- `tool_arguments` – ツールに渡された引数の未加工文字列
- `tool_namespace` – ツールが `tool_namespace()` や、名前空間を持つ別のインターフェース経由で読み込まれた場合の、そのツール呼び出しの Responses 名前空間
- `qualified_tool_name` – 名前空間がある場合に、その名前空間で修飾されたツール名

実行中にツール単位のメタデータが必要な場合は、`ToolContext` を使用してください。  
エージェントとツールの間で単にコンテキストを共有するだけなら、`RunContextWrapper` で十分です。`ToolContext` は `RunContextWrapper` を継承しているため、ネストされた `Agent.as_tool()` の実行で構造化された入力が渡された場合は、`.tool_input` にもアクセスできます。

---

## エージェント / LLMのコンテキスト {#agentllm-context}

LLMが呼び出されたときに参照できるデータは、会話履歴に含まれるもの **だけ** です。そのため、新しいデータをLLMに参照させるには、会話履歴に含める必要があります。方法はいくつかあります。

1. エージェントの `instructions` に追加します。これは「システムプロンプト」または「開発者メッセージ」とも呼ばれます。システムプロンプトには、固定の文字列か、コンテキストを受け取って文字列を返す関数を使用できます。ユーザー名や現在の日付など、常に役立つ情報に適した一般的な方法です。
2. `Runner.run` 関数を呼び出す際に、`input` に追加します。`instructions` を使う方法に似ていますが、[指示の優先順位](https://cdn.openai.com/spec/model-spec-2024-05-08.html#follow-the-chain-of-command) がより低いメッセージとして渡せます。
3. モデルが `FunctionTool` を呼び出して、_必要に応じて_ データを取得できるようにします。公開ホスティングせずに [ローカル画像を返す](tools.md#returning-images-or-files-from-function-tools) には、`ToolOutputImage.image_url` に Base64 データ URL を設定します。SDK は画像をツールの結果とともに Responses API に送信します。
4. 検索 (retrieval) やWeb 検索を使います。これらは、ファイルやデータベースから関連データを取得する検索ツール、またはウェブから関連データを取得するWeb 検索ツールです。応答を関連するコンテキストデータに根拠づけるのに役立ちます。