---
search:
  exclude: true
---
# 実行結果

`Runner.run` のメソッドを呼び出すと、次の 2 種類のいずれかの実行結果が返されます。

-   `Runner.run(...)` または `Runner.run_sync(...)` からは [`RunResult`][agents.result.RunResult]
-   `Runner.run_streamed(...)` からは [`RunResultStreaming`][agents.result.RunResultStreaming]

どちらも [`RunResultBase`][agents.result.RunResultBase] を継承しています。この基底クラスは、`final_output`、`new_items`、`last_agent`、`raw_responses`、`to_state()` など、実行結果を扱うための共通インターフェースを提供します。

`RunResultStreaming` には、[`stream_events()`][agents.result.RunResultStreaming.stream_events]、[`current_agent`][agents.result.RunResultStreaming.current_agent]、[`is_complete`][agents.result.RunResultStreaming.is_complete]、[`cancel(...)`][agents.result.RunResultStreaming.cancel] など、ストリーミング固有の機能が追加されています。

## 用途に応じた実行結果の参照方法 {#choose-the-right-result-surface}

ほとんどのアプリケーションでは、実行結果のプロパティやヘルパーをいくつか使うだけで十分です。

| 必要なもの | 使用するもの |
| --- | --- |
| 1 回の実行の最終出力 | `final_output` |
| ローカルの全履歴を含み、そのまま再送できる次のターンの入力リスト | `to_input_list()` |
| エージェント、ツール、ハンドオフ、承認のメタデータを含む実行項目 | `new_items` |
| 通常、次のユーザーターンを担当するエージェント | `last_agent` |
| `previous_response_id` を使った OpenAI Responses API のチェーン継続 | `last_response_id` |
| モデルが一時停止した理由と実行を再開する方法 | [`checkpoint_reason`][agents.result.RunResultBase.checkpoint_reason] と `to_state()` |
| 保留中の承認と再開可能なスナップショット | `interruptions` と `to_state()` |
| 現在のネストされた `Agent.as_tool()` 呼び出しのメタデータ | `agent_tool_invocation` |
| モデル呼び出しの生データやガードレールの診断情報 | `raw_responses` とガードレール結果の配列 |

## 最終出力 {#final-output}

[`final_output`][agents.result.RunResultBase.final_output] プロパティには、最後に実行されたエージェントの最終出力が入ります。値は次のいずれかです。

-   最後のエージェントに `output_type` が定義されていなければ、`str` です。
-   モデルが最終回答を生成し、最後のエージェントに出力型が定義されていれば、`last_agent.output_type` 型のオブジェクトです。
-   チェックポイントやツールの承認待ちなどで最終出力を生成する前に実行が停止した場合は、`None` です。

`stop_on_first_tool` などの[ツール使用時の動作](agents.md#tool-use-behavior)によってツールの結果を最終出力として実行が終了する場合、SDK は `output_type` を使って回答を解析するモデルステップをスキップします。カスタム `output_type` を使用する場合は、`final_output` をその型として扱う前に、ツールの結果を自分で検証してください。

出力ガードレールは、実行が終了する前に動作します。出力ガードレールが Pydantic モデルを想定している場合は、ツールから検証済みのモデルインスタンスを返してください。ツールエラーによって文字列が返されることがあるため、ガードレールではモデルのフィールドを読み取る前に出力の型を確認してください。`final_output_as()` は値の解析や変換を行いません。

!!! note

    `final_output` の型は `Any` です。ハンドオフによって実行を完了するエージェントが変わることがあるため、SDK は取り得る出力型のすべてを静的には特定できません。

ストリーミング実行では、まず [`stream_events()`](streaming.md#choose-what-to-show-users) を最後まで消費してください。回答を表示する前に、実行が停止した理由を確認します。

| 確認できた状態 | 対応 |
| --- | --- |
| `result.checkpoint_reason == "reasoning_deadline_exceeded"` | `result.to_state()` を保存します。モデルは一時停止しており、`interruptions` は空です。ターンが残っていてエージェントに処理を続けさせたい場合は、[期限を更新](running_agents.md#resume-in-another-process)します。 |
| `result.interruptions` にツール呼び出しが含まれる | [呼び出しを確認](#interruptions-and-run-state)し、保存された状態上でそれぞれを承認または拒否します。 |
| エージェントが回答を返して終了した | `result.final_output` を使います。それより前のメッセージには、作業途中の内容が含まれることがあります。 |

カスタムモデルは、ほかのチェックポイント理由を返すことがあります。再開するには、モデルの指示に従ってください。キャンセルした場合は、次のターンを始める前に[実行がどこで停止したかを確認](streaming.md#cancel-streaming-after-the-current-turn)してください。

## チャットに表示するメッセージの選択 {#choose-which-messages-to-show-in-chat}

1 つのユーザーの質問から、複数の実行が始まることがあります。たとえば、ルーターがチューターを選択するために `math` を返し、チューターが 2 回目の実行で質問に答えます。各実行にはそれぞれの `final_output` があります。`assistant` ロールやメッセージの `phase` だけでは、どの出力をチャットに表示すべきかは分かりません。

画面に表示するチャット履歴は、アプリで管理します。この例では、2 回の実行が同じ[サーバー管理の会話](running_agents.md#server-managed-conversations)を共有します。チューターの履歴には質問とルーティングの結果がすでに含まれているため、2 回目の実行では新しい指示だけを送信します。

```python
import asyncio

from openai import AsyncOpenAI

from agents import Agent, Runner

router = Agent(
    name="Router",
    instructions="Choose a tutor for the latest question. Reply with only 'math' or 'writing'.",
)
tutors = {
    "math": Agent(name="Math tutor", instructions="Explain the calculation."),
    "writing": Agent(name="Writing tutor", instructions="Help the user improve their prose."),
}


async def main():
    async with AsyncOpenAI() as client:
        conversation = await client.conversations.create()

    question = "How many minutes are in two hours?"
    route = await Runner.run(router, question, conversation_id=conversation.id)
    tutor = tutors.get(route.final_output)
    if tutor is None:
        raise ValueError("Expected a tutor name")

    answer = await Runner.run(
        tutor,
        [{"role": "developer", "content": "Answer the latest user question."}],
        conversation_id=conversation.id,
    )
    if not isinstance(answer.final_output, str):
        raise ValueError("Expected a text answer")

    visible_chat = [
        {"role": "user", "content": question},
        {"role": "assistant", "content": answer.final_output},
    ]
    print(visible_chat)


if __name__ == "__main__":
    asyncio.run(main())
```

質問と、`visible_chat` から取得したチューターの回答をアプリに保存します。ユーザーがチャットを開き直したときに、それらのメッセージを読み込みます。次のターンでは、会話 ID を再利用し、新しい質問だけを送信します。`to_input_list()` を送信すると、サーバーにすでにある項目が重複します。

## 入力、次のターンの履歴、新規項目 {#input-next-turn-history-and-new-items}

それぞれのプロパティやヘルパーは、異なる目的に対応します。

| プロパティまたはヘルパー | 含まれる内容 | 主な用途 |
| --- | --- | --- |
| [`input`][agents.result.RunResultBase.input] | この実行区間の基礎となる入力です。ハンドオフの入力フィルターが履歴を書き換えた場合は、実行の継続に使われたフィルター適用後の入力が反映されます。 | 実行で実際に使われた入力の監査 |
| [`to_input_list()`][agents.result.RunResultBase.to_input_list] | 実行を入力項目の形式で表したものです。デフォルトの `mode="preserve_all"` では `new_items` から変換された履歴を保持しますが、SDK のデフォルトのネストされたハンドオフ履歴にすでに移されたセッション項目は、その同一の出現分を再度追加しません。`mode="normalized"` では、ハンドオフ時のフィルタリングでモデル履歴が書き換えられた場合、継続用の正規入力が優先されます。 | 手動のチャットループ、クライアント管理の会話状態、プレーンな項目形式での履歴確認 |
| [`new_items`][agents.result.RunResultBase.new_items] | エージェント、ツール、ハンドオフ、承認のメタデータを含む [`RunItem`][agents.items.RunItem] ラッパーです。 | ログ、UI、監査、デバッグ |
| [`raw_responses`][agents.result.RunResultBase.raw_responses] | 実行中の各モデル呼び出しから得られた生の [`ModelResponse`][agents.items.ModelResponse] オブジェクトです。 | プロバイダー単位の診断や生のレスポンスの確認 |

具体的には、次のように使い分けます。

-   実行の内容をプレーンな入力項目として確認するには、`to_input_list()` を使います。
-   ハンドオフ時のフィルタリングやネストされたハンドオフ履歴の書き換え後に、次の `Runner.run(..., input=...)` 呼び出しに渡す正規のローカル入力が必要なら、`to_input_list(mode="normalized")` を使います。
-   SDK に履歴を読み込ませたり保存させたりするには、[`session=...`](sessions/index.md) を使います。
-   `conversation_id` または `previous_response_id` を使って OpenAI のサーバーで状態を管理する場合は、通常、`to_input_list()` を再送せず、新しいユーザー入力だけを渡して保存済みの ID を再利用します。
-   ログ、UI、監査用に変換済みの全履歴が必要な場合は、デフォルトの `to_input_list()` モードまたは `new_items` を使います。

SDK のデフォルトのネストされたハンドオフ履歴でメッセージ項目がそのまま保持される場合、セッション、`RunState`、`to_input_list()` は、内容で重複排除するのではなく、すでに取り込まれた項目の個々の出現を追跡します。同じ内容のメッセージでも、別々に現れたものは別項目のままです。再追加されないのは、すでに取り込まれたその出現分だけです。

モデル出力を再送可能な入力に変換する際、`to_input_list()`、[`ModelResponse.to_input_items()`][agents.items.ModelResponse.to_input_items]、および各 [`RunItemBase.to_input_item()`][agents.items.RunItemBase.to_input_item] 呼び出しは、プロバイダーの出力専用の `created_by` メタデータを削除します。これには、ネストされた `shell_call_output` チャンク内の `created_by` も含まれます。この変換では、該当するマッピングを作り直し、元の生の項目は変更しません。

JavaScript SDK とは異なり、Python には、実行中に新たに生成されたモデル形式の項目だけを含む `output` プロパティはありません。SDK のメタデータが必要な場合は `new_items` を使い、モデルの生のペイロードが必要な場合は `raw_responses` を確認します。

コンピュータ操作ツールの項目を会話入力として再送する際は、Responses の生のペイロード形式が使われます。プレビューモデルの `computer_call` 項目は単一の `action` を保持し、`gpt-5.5` のコンピュータ操作呼び出しでは、バッチ化された `actions[]` を保持できます。[`to_input_list()`][agents.result.RunResultBase.to_input_list] と [`RunState`][agents.run_state.RunState] は、モデルが生成した形式をそのまま保持します。そのため、プレビュー版と一般提供（GA）版のどちらのコンピュータ操作ツール呼び出しでも、会話入力への手動再送、一時停止と再開、保存済み履歴を引き続き利用できます。ローカルでの実行結果は、引き続き `new_items` に `computer_call_output` 項目として表示されます。

### 新規項目 {#new-items}

[`new_items`][agents.result.RunResultBase.new_items] では、実行中に起きたことを最も詳しく確認できます。主な項目型は次のとおりです。

-   [`InputItem`][agents.items.InputItem]：モデル呼び出し前にランナーが[ライブキュー](running_agents.md#send-input-to-an-active-run)または `RunState.pending_input` から受け入れた入力
-   [`MessageOutputItem`][agents.items.MessageOutputItem]：アシスタントのメッセージ
-   [`ProviderItem`][agents.items.ProviderItem]：推論期限やホスト型クロックの呼び出しなど、SDK が再送用に保持するプロバイダー出力
-   [`ReasoningItem`][agents.items.ReasoningItem]：推論項目
-   [`ToolSearchCallItem`][agents.items.ToolSearchCallItem] と [`ToolSearchOutputItem`][agents.items.ToolSearchOutputItem]：Responses のツール検索リクエストと、読み込まれたツール検索結果
-   [`ToolCallItem`][agents.items.ToolCallItem] と [`ToolCallOutputItem`][agents.items.ToolCallOutputItem]：ツール呼び出しとその結果
-   [`ToolApprovalItem`][agents.items.ToolApprovalItem]：承認待ちで一時停止したツール呼び出し
-   [`MCPApprovalRequestItem`][agents.items.MCPApprovalRequestItem]、[`MCPApprovalResponseItem`][agents.items.MCPApprovalResponseItem]、[`MCPListToolsItem`][agents.items.MCPListToolsItem]：ホスト型 MCP の承認とツールカタログ
-   [`HandoffCallItem`][agents.items.HandoffCallItem] と [`HandoffOutputItem`][agents.items.HandoffOutputItem]：ハンドオフ要求と完了した引き継ぎ

項目とエージェントの対応関係、ツール出力、ハンドオフや承認の区切りを確認する必要がある場合は、`to_input_list()` ではなく `new_items` を使います。

ホスト型ツール検索を使う場合、モデルが発行した検索リクエストは `ToolSearchCallItem.raw_item` で、そのターンに読み込まれた名前空間、関数、ホスト型 MCP サーバーは `ToolSearchOutputItem.raw_item` で確認できます。

Programmatic Tool Calling では、生成された `program` は `ToolCallItem` です。そのプログラムに属する通常の子ツール呼び出しも `ToolCallItem` の項目であり、対応する `program_output` は `ToolCallOutputItem` です。ただし、プログラムに属するホスト型 MCP の `mcp_approval_request` 項目と `mcp_list_tools` 項目は例外で、それぞれ `MCPApprovalRequestItem` と `MCPListToolsItem` の項目になります。

生の項目には、型付きの Responses オブジェクトとマッピングがあります。特に、プログラムに属するシェル呼び出しとパッチ適用呼び出しでは、マッピングが使われます。マッピングにも安全に対応できる確認方法を使ってください。

```python
from collections.abc import Mapping


def raw_field(item, name):
    raw_item = item.raw_item
    if isinstance(raw_item, Mapping):
        return raw_item.get(name)
    return getattr(raw_item, name, None)


raw_type = raw_field(item, "type")
caller = raw_field(item, "caller")
caller_id = (
    caller.get("caller_id") if isinstance(caller, Mapping) else getattr(caller, "caller_id", None)
)
```

プログラムに属する子呼び出しでは、`caller` の `type` フィールドは `program` で、`caller_id` が親のプログラム呼び出しを識別します。

## 会話の継続と再開 {#continue-or-resume-the-conversation}

### 次のターンのエージェント {#next-turn-agent}

[`last_agent`][agents.result.RunResultBase.last_agent] には、最後に実行されたエージェントが入ります。ハンドオフの後は、多くの場合、このエージェントを次のユーザーターンでも使うのが適切です。

ストリーミングモードでは、実行の進行に合わせて [`RunResultStreaming.current_agent`][agents.result.RunResultStreaming.current_agent] が更新されるため、ストリームの終了前にハンドオフを確認できます。

### 中断と実行状態 {#interruptions-and-run-state}

ツールに承認が必要な場合、保留中の承認は [`RunResult.interruptions`][agents.result.RunResult.interruptions] または [`RunResultStreaming.interruptions`][agents.result.RunResultStreaming.interruptions] で確認できます。これには、直接呼び出されたツール、ハンドオフ後に呼び出されたツール、ネストされた [`Agent.as_tool()`][agents.agent.Agent.as_tool] の実行が要求した承認が含まれます。

[`to_state()`][agents.result.RunResult.to_state] を呼び出して、再開可能な [`RunState`][agents.run_state.RunState] を取得します。保留中の項目を承認または拒否してから、`Runner.run(...)` または `Runner.run_streamed(...)` で再開します。

[`ToolCallOutputItem`][agents.items.ToolCallOutputItem] の出力が Pydantic モデルまたはデータクラスの場合、`RunState` はその出力を構造化データとしてシリアル化します。`RunState` は辞書、リスト、タプルの中もたどり、これらのコンテナー内で見つかった Pydantic モデルやデータクラスを変換します。タプルは JSON を経由して復元するとリストになります。JSON と互換性のないほかの値は、代わりに文字列表現に変換される場合があります。カスタム型を正確に保持する必要がある場合は、明示的に JSON 互換のデータを返してください。

```python
from agents import Agent, Runner

agent = Agent(name="Assistant", instructions="Use tools when needed.")
result = await Runner.run(agent, "Delete temp files that are no longer needed.")

if result.interruptions:
    state = result.to_state()
    for interruption in result.interruptions:
        state.approve(interruption)
    result = await Runner.run(agent, state)
```

#### 再開後に失敗したセッション書き込みの復旧 {#recover-a-failed-resumed-session-write}

再開した実行では、承認済みのツール処理が完了しても、さらにモデル呼び出しが必要になることがあります。同じモデルレスポンスにハンドオフが含まれる場合も、これに該当します。その後、完了済みのツール呼び出しとその出力をクライアント管理の [`Session`][agents.memory.session.Session] に書き込む際に失敗することがあります。同じ [`RunState`][agents.run_state.RunState] を保持するか、シリアル化して復元し、元のセッションバックエンドと `session_id` を使って `Runner.run(...)` または `Runner.run_streamed(...)` を再試行します。SDK は次のモデル呼び出しを行う前に、保留中のバッチとセッション履歴を照合します。セッションにバッチ全体がコミットされていて、書き込みの応答だけが失敗した場合、SDK は履歴の末尾が完全に一致することを認識し、バッチを再追加しません。書き込みがコミットされていなければ、追加を再試行します。SDK は、完了済みのツール、ツールガードレール、フック、ハンドオフを再実行しません。再開した実行は、完了済みのハンドオフで選ばれたエージェントで継続します。

セッション履歴が完全に一致しない場合は、安全のため復旧を中止します。元のセッションバックエンドと `session_id` を使用し、再開した実行だけがその履歴にアクセスできるようにしてください。別の書き込み元が履歴の末尾を変更した場合、保留中のバッチの一部しか存在しない場合、または履歴の状態を確実に判定できない場合、SDK は次のモデル呼び出しの前に [`UserError`][agents.exceptions.UserError] を送出します。再開前に元のセッション履歴を修復してください。完了済みの処理は再実行しないでください。保留中のバッチ、選択されたエージェント、蓄積されたツールガードレールの結果は、`RunState` を JSON や文字列に変換して復元しても保持されます。これは、復旧が完了する前に再度承認待ちで中断した場合も同様です。[`stream_events()`][agents.result.RunResultStreaming.stream_events] がセッション書き込みエラーを送出した後も、[`RunResultStreaming.to_state()`][agents.result.RunResultStreaming.to_state] は同じ復旧データを保持した独立の状態を返します。

実行が最終出力を受け入れ、出力ガードレールと終了時のフックをすべて実行した後で、最終ターンの永続化に失敗した場合、この復旧は適用されません。その状態を再実行すると終了時の処理による副作用が繰り返される可能性があるため、SDK は `RunState` を復旧不能としてマークします。その状態を使って以降に `Runner.run(...)` または `Runner.run_streamed(...)` を試みると、セッション履歴の照合、サンドボックスの準備、モデル呼び出し、ツール、ガードレール、フックのいずれよりも前に、必ず [`UserError`][agents.exceptions.UserError] が送出されます。このマーカーは `RunState` のシリアル化後も保持されます。その状態を再試行するのではなく、新しい実行を開始してください。この制約は、実行を終了させる関数ツールの出力と、履歴への追加が受け入れられた `max_turns` ハンドラーの出力にも適用されます。

#### 再開前の入力追加 {#add-input-before-resuming}

実行がまだ進行中であれば、[`RunInputQueue`](running_agents.md#send-input-to-an-active-run) を使います。[ガードレールが追加の入力をブロックした](guardrails.md#input-guardrails-for-live-messages)場合は、実行が停止するまで待ってください。再試行の前に、`updates.pending_input` と、保存済みの状態がある場合は `state.pending_input` を確認し、セッション履歴があればそれも確認します。

キューに残っているメッセージを置き換えるには、`updates.take_pending_input()` を呼び出します。置き換え後のメッセージと、残しておきたいほかのメッセージをキューに追加してください。`state.clear_pending_input()` が消去するのは、状態に保存されている入力だけです。

`previous_response_id` を使う実行を途中で調整する場合、`state.pending_input` に元のタスクが含まれることがあります。訂正メッセージを置き換えるときは、そのタスクを残してください。リクエストがタイムアウトした場合は、タスクを再送する前に、プロバイダーが受信したかどうかを確認します。SDK がホスト型ツールの承認を復元できない場合は、承認する前にその操作を再確認してください。

実行が一時停止した後、またはターンを完了して停止した後で、未完了の実行が次のモデル呼び出しに進む前に新しいユーザー入力が届いた場合は、[`RunState.add_input()`][agents.run_state.RunState.add_input] を使います。文字列はユーザーメッセージに変換され、複数回呼び出しても追加順は保持されます。保留入力はシリアル化された `RunState` に含まれるため、`to_json()` / `from_json()` および `to_string()` / `from_string()` で変換と復元を行っても保持されます。

ツール呼び出しに承認が必要な場合は、承認前に引数を確認してください。メッセージを保留入力として追加しても、ツール呼び出しの引数は変わりません。たとえば、ツールによるレポートの生成方法を変えずに、要約を短くするよう依頼できます。

```python
state = result.to_state()
state.add_input("Summarize the report in two sentences.")

for interruption in state.get_interruptions():
    state.approve(interruption)

result = await Runner.run(agent, state)
```

ランナーは、ツール呼び出しと[ハンドオフ](handoffs.md)があればその処理を終えた後、アクティブなエージェント向けにメッセージを準備します。ハンドオフが成功すると、受け取り側のエージェントが引き継ぎます。ハンドオフの `failure_error_function` が呼び出しエラーを処理した場合は、ハンドオフを要求したエージェントが引き続きアクティブです。どちらのエージェントにも共有できる入力だけを追加してください。

ランナーは、保留入力をアクティブなエージェントの入力に追加する前に、そのエージェントの入力ガードレールと [`RunConfig`][agents.run.RunConfig] の入力ガードレールに照らして検査します。その後も、[モデル入力フィルター](running_agents.md#call-model-input-filter)によってメッセージが変更または削除されることがあります。オプションの[ハンドオフ後の入力ガードレール](guardrails.md#input-guardrails-after-a-handoff)も、モデル呼び出しをブロックすることがあります。

同じモデルレスポンスが関数ツールの呼び出しとハンドオフの両方を要求した場合、ランナーは [`stop_on_first_tool`](agents.md#tool-use-behavior) を適用する前に、ハンドオフを試みます。v0.29.0 では、ハンドオフが後で成功する場合でも、ツールが承認待ちの間に `add_input()` が `UserError` を送出することがあります。

クライアント管理の [`Session`][agents.memory.session.Session] が設定されている場合、ランナーは受け入れた保留入力を永続的な [`InputItem`][agents.items.InputItem] に変換し、セッションへの書き込みが完了してからモデルにリクエストを送信します。クライアント管理のセッションもサーバー管理の会話もない場合、ランナーはモデルへのリクエストを送信する前に、受け入れた保留入力を `InputItem` に変換します。サーバー管理の会話では、サーバーがリクエストを受け付けるまで入力は保留されます。シリアル化、再開、安全に再送できる再試行を経ても、SDK は `InputItem` を永続的な項目として 1 件だけ保持します。この保証は SDK 内での項目の記録に関するもので、プロバイダーへの配信を保証するものではありません。リクエストがプロバイダーに到達した可能性がある状態で再試行ポリシーが `RetryDecision(approve_unsafe_replay=True)` を返すと、ランナーは保留入力を再送でき、その結果、プロバイダー側の処理が繰り返されることがあります。正常に受け入れられた入力は、`new_items` に `InputItem` として表示されます。[`RunState.pending_input`][agents.run_state.RunState.pending_input] を読み取ると保留入力の独立したコピーを取得できます。再開前にすべての保留入力を破棄するには、[`RunState.clear_pending_input()`][agents.run_state.RunState.clear_pending_input] を呼び出します。

`RunState.add_input()` は、すでに終了した状態、モデルの残りターンがない状態、受理済みのモデルレスポンスがローカル処理を待っている状態、または保留中のツール結果によって次のモデル呼び出しの前に実行が終了する可能性がある中断状態への入力追加を拒否します。これらの場合は、現在の実行を完了してから、新しいユーザーターンを開始してください。

ストリーミング実行では、まず [`stream_events()`][agents.result.RunResultStreaming.stream_events] を最後まで消費してください。`result.to_state()` から再開する前に、[実行が停止した理由を確認](#final-output)してください。承認フローの全体については、[ヒューマン・イン・ザ・ループ](human_in_the_loop.md)を参照してください。

### サーバー管理の会話の継続 {#server-managed-continuation}

[`last_response_id`][agents.result.RunResultBase.last_response_id] は、その実行の最新のモデルレスポンス ID です。OpenAI Responses API のチェーンを継続するには、次のターンで `previous_response_id` として渡します。

すでに `to_input_list()`、`session`、`conversation_id` のいずれかを使って会話を継続している場合、通常は `last_response_id` は必要ありません。複数ステップの実行ですべてのモデルレスポンスが必要な場合は、代わりに `raw_responses` を確認します。

## ツールとして使用するエージェントのメタデータ {#agent-as-tool-metadata}

実行結果がネストされた [`Agent.as_tool()`][agents.agent.Agent.as_tool] の実行から返された場合、[`agent_tool_invocation`][agents.result.RunResultBase.agent_tool_invocation] で、その実行を内包する `Agent.as_tool()` 呼び出しの変更不可のメタデータを参照できます。

-   `tool_name`
-   `tool_call_id`
-   `tool_arguments`

通常のトップレベルの実行では、`agent_tool_invocation` は `None` です。

このメタデータは特に `custom_output_extractor` 内で役立ちます。ネストされた実行結果を後処理する際、その実行を内包する `Agent.as_tool()` 呼び出しのツール名、呼び出し ID、生の引数が必要になることがあるためです。関連する `Agent.as_tool()` のパターンについては、[ツール](tools.md)を参照してください。

そのネストされた実行について、解析済みの構造化入力も必要な場合は、`context_wrapper.tool_input` を読み取ります。これは、ネストされたツールの入力として [`RunState`][agents.run_state.RunState] が汎用的にシリアル化するフィールドです。一方、`agent_tool_invocation` では、現在のネストされた呼び出しのメタデータを実行結果から直接参照できます。

## ストリーミングのライフサイクルと診断 {#streaming-lifecycle-and-diagnostics}

[`RunResultStreaming`][agents.result.RunResultStreaming] は、上記と同じ実行結果のインターフェースを継承し、次のストリーミング固有の機能を追加します。

-   [`stream_events()`][agents.result.RunResultStreaming.stream_events]：意味単位のストリームイベントを消費します。
-   [`current_agent`][agents.result.RunResultStreaming.current_agent]：実行中にアクティブなエージェントを追跡します。
-   [`is_complete`][agents.result.RunResultStreaming.is_complete]：チェックポイントや承認待ちで停止した場合も含め、ストリームが終了したかどうかを確認します。
-   [`cancel(...)`][agents.result.RunResultStreaming.cancel]：実行を直ちに、または現在のターンの終了後に停止します。

非同期イテレーターが終了するまで、`stream_events()` を消費し続けてください。ストリーミング実行が完了するのは、そのイテレーターが終了した時点です。最後に表示されるトークンが届いた後も、`final_output`、`interruptions`、`raw_responses` などのサマリープロパティの値が確定していなかったり、セッションへの永続化処理が完了していなかったりすることがあります。

`cancel()` を呼び出した場合は、キャンセルと後処理が正常に完了するよう、`stream_events()` を消費し続けてください。

Python には、ストリーミング専用の `completed` Promise や `error` プロパティはありません。実行を終了させるエラーは `stream_events()` が送出します。

### 生のレスポンス {#raw-responses}

[`raw_responses`][agents.result.RunResultBase.raw_responses] には、実行中に収集された生のモデルレスポンスが含まれます。複数ステップの実行では、ハンドオフや、モデル、ツール、モデルという呼び出しの繰り返しによって、複数のレスポンスが生成されることがあります。

[`last_response_id`][agents.result.RunResultBase.last_response_id] は、`raw_responses` の最後の項目の ID にすぎません。

各 [`ModelResponse`][agents.items.ModelResponse] では、そのモデル呼び出しに対応する次の 2 つの診断情報も参照できます。

-   [`request_id`][agents.items.ModelResponse.request_id] は、モデルアダプターとトランスポートが伝搬する場合に取得できる、トランスポートレベルのリクエスト ID です。組み込みの `OpenAIResponsesModel` と `OpenAIChatCompletionsModel` は、サーバーが生成した `x-request-id` が取得可能な場合、HTTP および SSE のトランスポート経由でその値を伝搬します。設定したエンドポイントが OpenAI API の場合は、障害発生時に OpenAI サポートと照合できるよう、本番環境で `None` 以外の値をログに記録してください。OpenAI 互換のプロバイダーやプロキシの場合は、そのサービスのサポート窓口を利用してください。現時点では、`OpenAIResponsesWSModel` は `request_id` を `None` のままにします。サードパーティ製アダプターでは、リクエスト ID の伝搬は保証されません。現時点では、AnyLLM Chat Completions アダプターと `LitellmModel` は、`request_id` を `None` のままにします。Agents SDK の AnyLLM Responses アダプターでも、プロバイダーのレスポンスを正規化する際にトランスポートレベルのリクエスト ID を保持しない場合は、`request_id` が `None` のままになることがあります。
-   [`raw_usage`][agents.items.ModelResponse.raw_usage] は、Agents SDK による正規化前のプロバイダーの使用量ペイロードを記録する、オプトインの JSON 互換スナップショットです。`ModelSettings(preserve_raw_usage=True)` を使って `raw_usage` を有効にします。詳しくは、[プロバイダーの使用量ペイロードの保持](usage.md#preserving-provider-usage-payloads)を参照してください。

`ModelResponse.request_id` と `ModelResponse.raw_usage` は、いずれも `None` になることがあります。会話状態ではなく、オプションの診断情報として扱ってください。

### ガードレールの結果 {#guardrail-results}

エージェントレベルのガードレールの結果は、[`input_guardrail_results`][agents.result.RunResultBase.input_guardrail_results] と [`output_guardrail_results`][agents.result.RunResultBase.output_guardrail_results] で参照できます。

ツールガードレールの結果は、それらとは別に [`tool_input_guardrail_results`][agents.result.RunResultBase.tool_input_guardrail_results] と [`tool_output_guardrail_results`][agents.result.RunResultBase.tool_output_guardrail_results] で参照できます。

これらの配列には、実行全体にわたって結果が蓄積されます。そのため、判定のログ記録、追加のガードレールメタデータの保存、実行がブロックされた理由のデバッグに役立ちます。

実行を終了させる関数ツールが直接生成した最終出力をエージェントレベルの出力ガードレールがブロックすると、情報を伏せるルールが適用されます。ブロックされた現在のレスポンスについて、`output_guardrail_results` は拒否されたエージェント出力を置き換え、ペイロードを含む出力メタデータを消去します。一方、`tool_output_guardrail_results` は、ペイロードを含むツールメタデータを置き換えます。それ以前に受け入れられた結果は変更されません。サニタイズされた出力ガードレールの結果は、[`OutputGuardrailTripwireTriggered`][agents.exceptions.OutputGuardrailTripwireTriggered] の `guardrail_result` として参照できます。サニタイズされた出力ガードレールとツール出力ガードレールの結果は、ストリーミング実行の結果状態と `RunState` からも参照できます。詳しくは、[出力ガードレール](guardrails.md#output-guardrails)を参照してください。

### コンテキストと使用量 {#context-and-usage}

[`context_wrapper`][agents.result.RunResultBase.context_wrapper] では、アプリのコンテキストに加え、承認、使用量、ネストされた `tool_input` など、SDK が管理する実行時メタデータを参照できます。

使用量は `context_wrapper.usage` で追跡されます。ストリーミング実行では、ストリームの最後のチャンクが処理されるまで、使用量の合計への反映が遅れることがあります。ラッパーの全体構造と永続化に関する注意事項については、[コンテキスト管理](context.md)を参照してください。