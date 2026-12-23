---
search:
  exclude: true
---
# 実行結果

`Runner.run` のメソッドを呼び出すと、次の 2 種類の実行結果のいずれかが返されます。

- [`RunResult`][agents.result.RunResult] は `Runner.run(...)` または `Runner.run_sync(...)` から返されます
- [`RunResultStreaming`][agents.result.RunResultStreaming] は `Runner.run_streamed(...)` から返されます

どちらも [`RunResultBase`][agents.result.RunResultBase] を継承します。この基底クラスは、`final_output`、`new_items`、`last_agent`、`raw_responses`、`to_state()` など、実行結果にアクセスするための共通インターフェースを提供します。

`RunResultStreaming` には、[`stream_events()`][agents.result.RunResultStreaming.stream_events]、[`current_agent`][agents.result.RunResultStreaming.current_agent]、[`is_complete`][agents.result.RunResultStreaming.is_complete]、[`cancel(...)`][agents.result.RunResultStreaming.cancel] など、ストリーミング専用の機能が追加されています。

## 用途に応じた実行結果の参照方法 {#choose-the-right-result-surface}

ほとんどのアプリケーションでは、実行結果のプロパティやヘルパーのうち、ごく一部を使うだけで十分です。

| 必要なもの | 使用するもの |
| --- | --- |
| 1 回の実行の最終出力 | `final_output` |
| ローカルの会話記録全体を含み、そのまま次のターンに渡せる入力リスト | `to_input_list()` |
| エージェント、ツール、ハンドオフ、承認のメタデータを含む詳細な実行項目 | `new_items` |
| 通常、次のユーザーターンを担当するエージェント | `last_agent` |
| `previous_response_id` を使った OpenAI Responses API のチェーン | `last_response_id` |
| 保留中の承認と再開可能なスナップショット | `interruptions` と `to_state()` |
| 現在のネストされた `Agent.as_tool()` 呼び出しに関するメタデータ | `agent_tool_invocation` |
| モデル呼び出しの生データやガードレールの診断情報 | `raw_responses` とガードレール結果の配列 |

## 最終出力 {#final-output}

[`final_output`][agents.result.RunResultBase.final_output] プロパティには、最後に実行されたエージェントの最終出力が格納されます。値は次のいずれかです。

- 最後のエージェントに `output_type` が定義されていない場合は、`str`
- 最後のエージェントに出力型が定義されており、モデルが最終回答を生成した場合は、`last_agent.output_type` 型のオブジェクト
- 承認待ちで中断した場合など、最終出力が生成される前に実行が停止した場合は、`None`

`stop_on_first_tool` などの [ツール使用時の動作](agents.md#tool-use-behavior) によってツールの結果を最終出力として実行が終了する場合、SDK は `output_type` を使って回答を解析するモデルステップをスキップします。カスタムの `output_type` を使う場合は、`final_output` をその型として扱う前に、ツールの結果を自分で検証してください。

出力ガードレールは実行が終了する前に動作します。出力ガードレールが Pydantic モデルを想定している場合は、検証済みのモデルインスタンスをツールから返してください。ツールでエラーが発生すると文字列が返されることがあるため、ガードレールでモデルのフィールドを読み取る前に出力型を確認してください。`final_output_as()` は値を解析も変換もしません。

!!! note

    `final_output` の型は `Any` です。ハンドオフによって実行を完了するエージェントが変わることがあるため、SDK は取り得る出力型のすべてを静的に特定できません。

ストリーミング実行では、`stream_events()` を最後まで消費し、保留中の承認がないか確認してから、`final_output` を読み取ってください。[ユーザーに表示する内容の選択](streaming.md#choose-what-to-show-users) を参照してください。

## チャットに表示するメッセージの選択 {#choose-which-messages-to-show-in-chat}

ユーザーからの 1 つの質問で、複数の実行が始まることがあります。たとえば、ルーターが `math` を返してチューターを選択し、2 回目の実行でそのチューターが質問に答えます。各実行にはそれぞれの `final_output` があります。`assistant` ロールからも、メッセージの `phase` からも、どの出力をチャットに表示すべきかは判断できません。

チャットに表示する内容は、アプリで管理してください。この例では、2 回の実行で [サーバー管理の会話](running_agents.md#server-managed-conversations) を共有します。チューターの履歴には質問とルーティングの判断がすでに含まれているため、2 回目の実行では新しい指示だけを送信します。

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

質問と、`visible_chat` から取得したチューターの回答をアプリに保存してください。ユーザーがチャットを開き直したときに、それらのメッセージを読み込みます。次のターンでは会話 ID を再利用し、新しい質問だけを送信してください。`to_input_list()` を送ると、サーバーがすでに保持している項目を重複して送信することになります。

## 入力、次のターンの履歴、新規項目 {#input-next-turn-history-and-new-items}

これらのインターフェースは、それぞれ異なる目的に対応します。

| プロパティまたはヘルパー | 含まれる内容 | 主な用途 |
| --- | --- | --- |
| [`input`][agents.result.RunResultBase.input] | この実行区間の基礎となる入力です。ハンドオフの入力フィルターが履歴を書き換えた場合は、実行の継続に使われたフィルター適用後の入力が反映されます。 | 実行で実際に使われた入力の監査 |
| [`to_input_list()`][agents.result.RunResultBase.to_input_list] | 実行内容を入力項目として表したものです。デフォルトの `mode="preserve_all"` は `new_items` から変換された履歴を保持します。ただし、SDK のデフォルトのネストされたハンドオフ履歴にすでに移されたセッション項目そのものは、重ねて追加しません。`mode="normalized"` は、ハンドオフのフィルタリングでモデル履歴が書き換えられた場合に、継続用の正規の入力を優先します。 | 手動のチャットループ、クライアント管理の会話状態、メタデータを含まない項目単位の履歴確認 |
| [`new_items`][agents.result.RunResultBase.new_items] | エージェント、ツール、ハンドオフ、承認のメタデータを含む詳細な [`RunItem`][agents.items.RunItem] ラッパーです。 | ログ、UI、監査、デバッグ |
| [`raw_responses`][agents.result.RunResultBase.raw_responses] | 実行中の各モデル呼び出しから得られた未加工の [`ModelResponse`][agents.items.ModelResponse] オブジェクトです。 | プロバイダー側の診断や未加工のレスポンスの確認 |

実際には、次のように使い分けます。

- 実行内容をシンプルな入力項目として確認するには、`to_input_list()` を使用します。
- ハンドオフのフィルタリングやネストされたハンドオフ履歴の書き換え後に、次の `Runner.run(..., input=...)` 呼び出しで使う正規のローカル入力が必要な場合は、`to_input_list(mode="normalized")` を使用します。
- SDK に履歴を読み込ませたり保存させたりするには、[`session=...`](sessions/index.md) を使用します。
- `conversation_id` または `previous_response_id` で OpenAI のサーバー管理状態を使用している場合は、通常、`to_input_list()` を再送せず、新しいユーザー入力だけを渡して保存済みの ID を再利用します。
- ログ、UI、監査のために変換済みの履歴全体が必要な場合は、デフォルトの `to_input_list()` モードまたは `new_items` を使用します。

SDK のデフォルトのネストされたハンドオフ履歴にメッセージ項目がそのまま保持される場合、セッション、`RunState`、`to_input_list()` は、内容で重複排除するのではなく、すでに取り込まれた項目そのものを追跡します。同じ内容でも別々に現れたメッセージは別項目のままで、すでに取り込まれた同一の項目だけが再追加されません。

モデル出力を再送可能な入力に変換するとき、`to_input_list()`、[`ModelResponse.to_input_items()`][agents.items.ModelResponse.to_input_items]、および各 [`RunItemBase.to_input_item()`][agents.items.RunItemBase.to_input_item] 呼び出しは、プロバイダーの出力専用の `created_by` メタデータを取り除きます。これには、ネストされた `shell_call_output` チャンク内の `created_by` も含まれます。この変換は対象のマッピングを再構築し、元の未加工の項目は変更しません。

JavaScript SDK とは異なり、Python では、実行中に新しく生成されたモデル形式の項目だけを含む独立した `output` プロパティは公開されていません。SDK のメタデータが必要なら `new_items` を使用し、未加工のモデルペイロードが必要なら `raw_responses` を確認してください。

コンピュータ操作ツールの項目を会話の入力として再送するときは、Responses のペイロード形式をそのまま使います。プレビューモデルの `computer_call` 項目では単一の `action` が保持され、`gpt-5.5` のコンピュータ操作呼び出しではバッチ化された `actions[]` を保持できます。[`to_input_list()`][agents.result.RunResultBase.to_input_list] と [`RunState`][agents.run_state.RunState] はモデルが生成した形式をそのまま保持します。そのため、プレビュー版と GA 版のどちらのコンピュータ操作呼び出しでも、会話入力としての手動再送、一時停止と再開、保存済みの会話記録を引き続き利用できます。ローカルでの実行結果は、引き続き `new_items` 内の `computer_call_output` 項目として表示されます。

### 新規項目 {#new-items}

[`new_items`][agents.result.RunResultBase.new_items] では、実行中に起きたことを最も詳しく確認できます。主な項目型は次のとおりです。

- [`InputItem`][agents.items.InputItem]：再開後のモデル呼び出しの直前に `RunState.pending_input` から受け入れられた入力
- [`MessageOutputItem`][agents.items.MessageOutputItem]：アシスタントメッセージ
- [`ReasoningItem`][agents.items.ReasoningItem]：推論項目
- [`ToolSearchCallItem`][agents.items.ToolSearchCallItem] と [`ToolSearchOutputItem`][agents.items.ToolSearchOutputItem]：Responses のツール検索リクエストと、読み込まれたツール検索結果
- [`ToolCallItem`][agents.items.ToolCallItem] と [`ToolCallOutputItem`][agents.items.ToolCallOutputItem]：ツール呼び出しとその結果
- [`ToolApprovalItem`][agents.items.ToolApprovalItem]：承認待ちで一時停止したツール呼び出し
- [`MCPApprovalRequestItem`][agents.items.MCPApprovalRequestItem]、[`MCPApprovalResponseItem`][agents.items.MCPApprovalResponseItem]、[`MCPListToolsItem`][agents.items.MCPListToolsItem]：ホスト型MCPの承認とツールカタログ
- [`HandoffCallItem`][agents.items.HandoffCallItem] と [`HandoffOutputItem`][agents.items.HandoffOutputItem]：ハンドオフのリクエストと完了した引き継ぎ

どのエージェントに関連するか、ツールが何を出力したか、どこでハンドオフや承認が発生したかを確認するには、`to_input_list()` ではなく `new_items` を使用してください。

ホスト型のツール検索を使用する場合は、`ToolSearchCallItem.raw_item` でモデルが生成した検索リクエストを、`ToolSearchOutputItem.raw_item` でそのターンに読み込まれた名前空間、関数、ホスト型MCPサーバーを確認できます。

プログラムによるツール呼び出し（Programmatic Tool Calling）では、生成された `program` は `ToolCallItem` になります。そのプログラムに属する通常の子ツール呼び出しも `ToolCallItem` のエントリーになり、対応する `program_output` は `ToolCallOutputItem` になります。例外として、プログラムに属するホスト型MCPの `mcp_approval_request` と `mcp_list_tools` の項目は、それぞれ `MCPApprovalRequestItem` と `MCPListToolsItem` のエントリーになります。

未加工の項目には、型付きの Responses オブジェクトとマッピングの両方があります。特に、プログラムに属するシェル呼び出しとパッチ適用呼び出しにはマッピングが使われます。マッピングでも安全に項目を確認できる、次のパターンを使用してください。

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

プログラムに属する子呼び出しでは、`caller` の `type` フィールドは `program` になり、`caller_id` によって親のプログラム呼び出しを識別できます。

## 会話の継続と再開 {#continue-or-resume-the-conversation}

### 次のターンのエージェント {#next-turn-agent}

[`last_agent`][agents.result.RunResultBase.last_agent] には、最後に実行されたエージェントが格納されます。ハンドオフ後の次のユーザーターンでは、多くの場合、このエージェントを再利用するのが適切です。

ストリーミングモードでは、実行の進行に伴って [`RunResultStreaming.current_agent`][agents.result.RunResultStreaming.current_agent] が更新されるため、ストリームの終了前にハンドオフを確認できます。

### 中断と実行状態 {#interruptions-and-run-state}

ツールに承認が必要な場合、保留中の承認は [`RunResult.interruptions`][agents.result.RunResult.interruptions] または [`RunResultStreaming.interruptions`][agents.result.RunResultStreaming.interruptions] で確認できます。これには、直接呼び出されたツール、ハンドオフ後に呼び出されたツール、ネストされた [`Agent.as_tool()`][agents.agent.Agent.as_tool] の実行で要求された承認が含まれることがあります。

[`to_state()`][agents.result.RunResult.to_state] を呼び出して再開可能な [`RunState`][agents.run_state.RunState] を取得し、保留中の項目を承認または拒否した後、`Runner.run(...)` または `Runner.run_streamed(...)` で再開します。

[`ToolCallOutputItem`][agents.items.ToolCallOutputItem] の出力が Pydantic モデルまたはデータクラスの場合、`RunState` はその出力を構造化データとしてシリアライズします。`RunState` は辞書、リスト、タプルの中もたどり、コンテナー内で見つかった Pydantic モデルやデータクラスを変換します。タプルは JSON への変換と復元を経ると、リストとして復元されます。ほかの JSON 非互換の値は文字列表現に置き換えられる場合があるため、カスタム型を正確に復元する必要がある場合は、明示的に JSON 互換のデータを返してください。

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

#### 再開後のセッション書き込み失敗からの復旧 {#recover-a-failed-resumed-session-write}

再開した実行では、承認済みのツール処理が完了した後に、さらにモデル呼び出しが必要になることがあります。たとえば、同じモデルレスポンスにハンドオフが含まれる場合です。このとき、完了したツール呼び出しとその出力をクライアント管理の [`Session`][agents.memory.session.Session] に書き込む処理が失敗することがあります。同じ [`RunState`][agents.run_state.RunState] を保持するか、シリアライズして復元し、元のセッションバックエンドと `session_id` を使って `Runner.run(...)` または `Runner.run_streamed(...)` を再試行してください。SDK は次のモデル呼び出しの前に、保留中のバッチとセッション履歴を照合します。セッションでバッチ全体のコミットに成功したものの、成功の通知に失敗した場合、SDK は履歴の末尾が完全に一致することを確認し、バッチを再追加しません。書き込みがコミットされていなければ、SDK は追記を再試行します。SDK は、完了済みのツール、ツールガードレール、フック、ハンドオフを再実行しません。再開した実行は、完了済みのハンドオフで選ばれたエージェントで継続します。

セッション履歴が完全に一致しない場合、復旧は安全のため中止されます。元のセッションバックエンドと `session_id` を使い、再開した実行がその履歴に排他的にアクセスできるようにしてください。別の書き込み処理が履歴の末尾を変更した場合、保留中のバッチの一部しか存在しない場合、またはその他の理由で履歴の状態を一意に判断できない場合、SDK は次のモデル呼び出しの前に [`UserError`][agents.exceptions.UserError] を発生させます。元のセッション履歴を修復してから再開し、完了済みの処理は再実行しないでください。保留中のバッチ、選択されたエージェント、蓄積されたツールガードレールの結果は、`RunState` を JSON や文字列に変換して復元しても保持されます。復旧が完了する前に再び承認待ちで中断した場合も同様です。[`stream_events()`][agents.result.RunResultStreaming.stream_events] がセッション書き込みエラーを発生させた後は、[`RunResultStreaming.to_state()`][agents.result.RunResultStreaming.to_state] からも、同じ復旧データを保持した独立の状態を取得できます。

この復旧は、実行が最終出力を受け入れ、出力ガードレールと終了時のフックを完了した後、その最終ターンの永続化に失敗した場合には適用されません。その状態を再実行すると終了時の処理の副作用が繰り返されるおそれがあるため、SDK は `RunState` に復旧不能のマークを付けます。その状態で `Runner.run(...)` または `Runner.run_streamed(...)` を再試行すると、セッションの照合、サンドボックスの準備、モデル呼び出し、ツール、ガードレール、フックのいずれよりも先に、必ず [`UserError`][agents.exceptions.UserError] が発生します。このマークは `RunState` をシリアライズしても保持されます。その状態を再試行せず、新しい実行を開始してください。この制約は、実行を終了させる関数ツールの出力や、履歴への記録対象として受け入れられた `max_turns` ハンドラーの出力にも適用されます。

#### 再開前の入力の追加 {#add-input-before-resuming}

実行が一時停止した後、またはターンの完了後に停止した後で、未完了の実行が次のモデル呼び出しに進む前に新しいユーザー入力が届いた場合は、[`RunState.add_input()`][agents.run_state.RunState.add_input] を使用します。文字列はユーザーメッセージに変換され、複数回呼び出した場合は追加順が保持されます。追加して待機中の入力はシリアライズされる `RunState` に含まれるため、`to_json()` / `from_json()` や `to_string()` / `from_string()` で変換と復元を行っても保持されます。

```python
state = result.to_state()
state.add_input("Also keep the generated report in the project folder.")

for interruption in state.get_interruptions():
    state.approve(interruption)

result = await Runner.run(agent, state)
```

再開時に、ランナーは現在のエージェントの入力ガードレールと、[`RunConfig`][agents.run.RunConfig] の入力ガードレールの両方を、待機中の入力だけに適用します。クライアント管理の [`Session`][agents.memory.session.Session] が設定されている場合、ランナーは受け入れた入力を永続化可能な [`InputItem`][agents.items.InputItem] に変換し、セッションへの書き込みが完了してからモデルにリクエストを送ります。クライアント管理のセッションもサーバー管理の会話も使用していない場合、ランナーは受け入れた入力を `InputItem` に変換してからモデルにリクエストを送ります。サーバー管理の会話では、サーバーがリクエストを受け入れるまで入力は保留されたままになります。シリアライズ、再開、再実行が安全な再試行を経ても、SDK は同じ `InputItem` 項目を永続的に 1 件だけ保持します。SDK が保証するのは項目の件数であり、プロバイダーへの配信が 1 回だけになることではありません。リクエストがプロバイダーに到達した可能性がある状態で再試行ポリシーが `RetryDecision(approve_unsafe_replay=True)` を返すと、ランナーが待機中の入力を再送し、プロバイダー側で処理が繰り返されることがあります。正常に受け入れられた入力は `new_items` に `InputItem` として表示されます。独立したコピーを取得するには [`RunState.pending_input`][agents.run_state.RunState.pending_input] を読み取り、再開前に待機中の入力をすべて破棄するには [`RunState.clear_pending_input()`][agents.run_state.RunState.clear_pending_input] を呼び出してください。

`RunState.add_input()` は、終了済みの状態、残りのモデルターンがない状態、受け入れ済みのモデルレスポンスがローカル処理を待っている状態、および保留中のツールの結果によって次のモデル呼び出し前に実行が終了する可能性がある中断状態では、入力の追加を拒否します。その場合は、現在の実行を完了してから、新しいユーザーターンを開始してください。

ストリーミング実行では、まず [`stream_events()`][agents.result.RunResultStreaming.stream_events] を最後まで消費してから、`result.interruptions` を確認し、`result.to_state()` から再開してください。承認フローの全体については、[人間の介在](human_in_the_loop.md) を参照してください。

### サーバー管理の会話の継続 {#server-managed-continuation}

[`last_response_id`][agents.result.RunResultBase.last_response_id] は、その実行で得られた最新のモデルレスポンス ID です。OpenAI Responses API のチェーンを継続するには、次のターンでこの値を `previous_response_id` として渡してください。

すでに `to_input_list()`、`session`、または `conversation_id` を使って会話を継続している場合は、通常、`last_response_id` は不要です。複数ステップの実行で得られたすべてのモデルレスポンスが必要な場合は、代わりに `raw_responses` を確認してください。

## ツールとしてのエージェントのメタデータ {#agent-as-tool-metadata}

実行結果がネストされた [`Agent.as_tool()`][agents.agent.Agent.as_tool] の実行から得られた場合、[`agent_tool_invocation`][agents.result.RunResultBase.agent_tool_invocation] では、それを開始した `Agent.as_tool()` 呼び出しに関する不変のメタデータを参照できます。

- `tool_name`
- `tool_call_id`
- `tool_arguments`

通常のトップレベルの実行では、`agent_tool_invocation` は `None` です。

これは特に `custom_output_extractor` 内で、ネストされた実行結果を後処理するときに、呼び出し元の `Agent.as_tool()` 呼び出しのツール名、呼び出し ID、未加工の引数が必要な場合に役立ちます。関連する `Agent.as_tool()` のパターンについては、[ツール](tools.md) を参照してください。

そのネストされた実行について、解析済みの構造化入力も必要な場合は、`context_wrapper.tool_input` を読み取ってください。これは、ネストされたツールの入力として [`RunState`][agents.run_state.RunState] が汎用的な方法でシリアライズするフィールドです。一方、`agent_tool_invocation` では、現在のネストされた呼び出しのメタデータを実行結果から直接参照できます。

## ストリーミングのライフサイクルと診断 {#streaming-lifecycle-and-diagnostics}

[`RunResultStreaming`][agents.result.RunResultStreaming] は、上記と同じ実行結果のインターフェースを継承し、さらにストリーミング専用の機能を提供します。

- [`stream_events()`][agents.result.RunResultStreaming.stream_events]：セマンティックなストリームイベントの消費
- [`current_agent`][agents.result.RunResultStreaming.current_agent]：実行中にアクティブなエージェントの追跡
- [`is_complete`][agents.result.RunResultStreaming.is_complete]：ストリーミング実行が完全に終了したかどうかの確認
- [`cancel(...)`][agents.result.RunResultStreaming.cancel]：実行の即時停止、または現在のターン終了後の停止

非同期イテレーターが終了するまで `stream_events()` を消費し続けてください。イテレーターが終了するまで、ストリーミング実行は完了していません。画面に表示される最後のトークンが届いた後も、`final_output`、`interruptions`、`raw_responses` などの集約プロパティの確定や、セッションの永続化処理が続いていることがあります。

`cancel()` を呼び出した場合も、キャンセルと後処理が正常に完了するよう、`stream_events()` を消費し続けてください。

Python では、ストリーミング専用の `completed` Promise や `error` プロパティは公開されていません。実行を終了させるストリーミングのエラーは `stream_events()` から送出され、`is_complete` は実行が終了状態に達したかどうかを示します。

### 未加工のレスポンス {#raw-responses}

[`raw_responses`][agents.result.RunResultBase.raw_responses] には、実行中に収集された未加工のモデルレスポンスが含まれます。複数ステップの実行では、たとえばハンドオフや、モデル、ツール、モデルという呼び出しの繰り返しによって、複数のレスポンスが生成されることがあります。

[`last_response_id`][agents.result.RunResultBase.last_response_id] は、`raw_responses` の最後のエントリーの ID です。

各 [`ModelResponse`][agents.items.ModelResponse] では、そのモデル呼び出しに固有の次の 2 つの診断情報も参照できます。

- [`request_id`][agents.items.ModelResponse.request_id] は、モデルアダプターとトランスポートがリクエスト ID を伝搬する場合に得られる、トランスポートのリクエスト ID です。組み込みの `OpenAIResponsesModel` と `OpenAIChatCompletionsModel` は、サーバーが生成した `x-request-id` が利用可能な場合、HTTP および SSE のトランスポート経路でこれを伝搬します。設定したエンドポイントが OpenAI API の場合、本番環境では `None` 以外の値をログに記録し、障害の問い合わせ時にOpenAIのサポートが対象のリクエストを特定できるようにしてください。OpenAI互換のプロバイダーやプロキシを使用する場合は、そのサービスのサポート窓口を利用してください。`OpenAIResponsesWSModel` は現在、`request_id` を `None` のままにします。サードパーティーのアダプターでは、リクエスト ID の伝搬は保証されません。AnyLLM Chat Completions アダプターと `LitellmModel` は現在、`request_id` を `None` のままにします。Agents SDKの AnyLLM Responses アダプターも、トランスポートのリクエスト ID を保持せずにプロバイダーのレスポンスを正規化する場合、`request_id` を `None` のままにすることがあります。
- [`raw_usage`][agents.items.ModelResponse.raw_usage] は、Agents SDKが正規化する前のプロバイダーの使用量ペイロードを保持する、オプトインの JSON 互換スナップショットです。`raw_usage` を `ModelSettings(preserve_raw_usage=True)` で有効にしてください。[プロバイダーの使用量ペイロードの保持](usage.md#preserving-provider-usage-payloads) を参照してください。

`ModelResponse.request_id` と `ModelResponse.raw_usage` はどちらも `None` になることがあるため、会話状態ではなく、任意の診断情報として扱ってください。

### ガードレールの結果 {#guardrail-results}

エージェントレベルのガードレールの結果は、[`input_guardrail_results`][agents.result.RunResultBase.input_guardrail_results] と [`output_guardrail_results`][agents.result.RunResultBase.output_guardrail_results] で参照できます。

ツールガードレールの結果は、[`tool_input_guardrail_results`][agents.result.RunResultBase.tool_input_guardrail_results] と [`tool_output_guardrail_results`][agents.result.RunResultBase.tool_output_guardrail_results] で個別に参照できます。

これらの配列には実行全体の結果が蓄積されるため、判断内容のログ記録、ガードレールの付加メタデータの保存、実行がブロックされた理由の調査に役立ちます。

実行を終了させる関数ツールが直接生成した最終出力を、エージェントレベルの出力ガードレールがブロックした場合は、次のマスキング規則が適用されます。ブロックされた現在のレスポンスについて、`output_guardrail_results` は拒否されたエージェント出力を置き換え、ペイロードを含む出力メタデータを消去します。一方、`tool_output_guardrail_results` はペイロードを含むツールメタデータを置き換えます。それ以前に受け入れられた結果は変更されません。サニタイズ済みの出力ガードレールの結果は、[`OutputGuardrailTripwireTriggered`][agents.exceptions.OutputGuardrailTripwireTriggered] の `guardrail_result` として参照できます。サニタイズ済みの出力ガードレールとツール出力ガードレールの結果は、ストリーミング実行結果の状態と `RunState` からも参照できます。[出力ガードレール](guardrails.md#output-guardrails) を参照してください。

### コンテキストと使用量 {#context-and-usage}

[`context_wrapper`][agents.result.RunResultBase.context_wrapper] では、アプリのコンテキストとともに、承認、使用量、ネストされた `tool_input` など、SDK が管理するランタイムメタデータを参照できます。

使用量は `context_wrapper.usage` で追跡されます。ストリーミング実行では、ストリームの最後のチャンクが処理されるまで、使用量の合計への反映が遅れることがあります。ラッパーの全体構造と永続化に関する注意事項については、[コンテキスト管理](context.md) を参照してください。