---
search:
  exclude: true
---
# エージェントの実行

[`Runner`][agents.run.Runner] クラスを使ってエージェントを実行できます。実行方法は 3 つあります。

1. [`Runner.run()`][agents.run.Runner.run] は非同期で実行し、[`RunResult`][agents.result.RunResult] を返します。
2. [`Runner.run_sync()`][agents.run.Runner.run_sync] は同期メソッドで、内部では `.run()` を実行するだけです。
3. [`Runner.run_streamed()`][agents.run.Runner.run_streamed] は非同期で実行し、[`RunResultStreaming`][agents.result.RunResultStreaming] を返します。LLM をストリーミングモードで呼び出し、受信したイベントを順次配信します。

```python
from agents import Agent, Runner


async def main():
    agent = Agent(name="Assistant", instructions="You are a helpful assistant")

    result = await Runner.run(agent, "Write a haiku about recursion in programming.")
    print(result.final_output)
    # Code within the code,
    # Functions calling themselves,
    # Infinite loop's dance
```

詳しくは、[実行結果ガイド](results.md)を参照してください。

## Runner のライフサイクルと設定 {#runner-lifecycle-and-configuration}

### エージェントループ {#the-agent-loop}

上記 3 つの `Runner` メソッドのいずれかを呼び出すときは、開始エージェントと入力を渡します。入力には次のいずれかを指定できます。

- ユーザーメッセージとして扱われる文字列
- OpenAI Responses API 形式の入力項目のリスト
- 一時停止した実行や `cancel(mode="after_turn")` で停止した実行を再開するときは、[`RunState`][agents.run_state.RunState]。この状態には、[再開後の最初のモデル呼び出しに備えて登録した入力](results.md#add-input-before-resuming)も保持できます。

デフォルトでは、Runner は現在のエージェントのモデルを呼び出し、その応答に基づいて次の処理を決めます。

| モデルの応答 | Runner の処理 |
| --- | --- |
| 最終回答 | 出力ガードレールを確認し、[実行結果](results.md#final-output)を返します。 |
| ハンドオフ | 引き継ぎ先のエージェントに切り替え、そのモデルを呼び出します。 |
| ツール呼び出し | ツールを呼び出すか、[承認](human_in_the_loop.md)を待つために一時停止します。デフォルトでは、Runner はツールの実行結果をモデルに返します。 |
| `end_turn=False` を使った進捗報告 | モデルを再度呼び出します。[永続的推論](#persistent-reasoning)を使うと、モデルはツール呼び出しのないメッセージを送った後も作業を続けられます。 |
| チェックポイント | 一時停止し、[保存して再開できる](#resume-in-another-process)実行結果を返します。たとえば、モデルが推論期限に達した場合に発生します。 |

もう 1 ターン実行すると `max_turns` を超える場合、Runner はデフォルトで [`MaxTurnsExceeded`][agents.exceptions.MaxTurnsExceeded] を送出します。[完了済みの処理を確認する](#inspect-completed-work-after-a-turn-limit)ことも、`max_turns=None` を渡してこの上限を無効にすることもできます。

### ストリーミング {#streaming}

ストリーミングを使うと、LLM の実行中にストリーミングイベントも受け取れます。ストリームの終了後、[`RunResultStreaming`][agents.result.RunResultStreaming] には、新たに生成されたすべての出力を含む、実行に関する完全な情報が格納されます。ストリーミングイベントを取得するには `.stream_events()` を呼び出します。詳しくは、[ストリーミングガイド](streaming.md)を参照してください。

#### Responses API の WebSocket トランスポート（オプションのヘルパー） {#responses-websocket-transport-optional-helper}

OpenAI Responses API の WebSocket トランスポートを有効にしても、通常の `Runner` API をそのまま使用できます。接続を再利用するには WebSocket セッションヘルパーを推奨しますが、必須ではありません。

これは WebSocket 経由の Responses API であり、[Realtime API](realtime/guide.md) ではありません。

トランスポートの選択ルールと、具体的なモデルオブジェクトやカスタムプロバイダーを使用する場合の注意点については、[モデル](models/index.md#responses-websocket-transport)を参照してください。

##### パターン 1: セッションヘルパーを使用しない方法 {#pattern-1-no-session-helper-works}

WebSocket トランスポートだけを使い、共有プロバイダーやセッションの管理を SDK に任せる必要がない場合は、この方法を使用します。

```python
import asyncio

from agents import Agent, Runner, set_default_openai_responses_transport


async def main():
    set_default_openai_responses_transport("websocket")

    agent = Agent(name="Assistant", instructions="Be concise.")
    result = Runner.run_streamed(agent, "Summarize recursion in one sentence.")

    async for event in result.stream_events():
        if event.type == "raw_response_event":
            continue
        print(event.type)


asyncio.run(main())
```

このパターンは単発の実行に適しています。`Runner.run()` / `Runner.run_streamed()` を繰り返し呼び出す場合は、同じ `RunConfig` またはプロバイダーインスタンスを手動で再利用しない限り、実行ごとに再接続が発生することがあります。

Runner がモデルプロバイダーのライフサイクルを管理するのは、`run_config` を省略した場合、または `dict` ベースの設定で `model_provider` を省略した場合に限ります。Runner は、非ストリーミング実行から戻った後、またはストリーミング実行が終了した後に、その暗黙的に作成されたプロバイダーを閉じます。エラーやキャンセルの場合も同様です。`RunConfig` インスタンス、または `model_provider` を含む `dict` を渡した場合、そのプロバイダーのライフサイクルはアプリケーションが管理します。Runner は再利用できるようにプロバイダーを開いたままにするため、使用後はアプリケーションで `aclose()` メソッドを呼び出す必要があります。

##### パターン 2: `responses_websocket_session()` を使用する方法（複数ターンでの再利用に推奨） {#pattern-2-use-responses_websocket_session-recommended-for-multi-turn-reuse}

WebSocket 対応のプロバイダーと `RunConfig` を複数の実行で共有する場合は、[`responses_websocket_session()`][agents.responses_websocket_session] を使用します。同じ `run_config` を継承する、エージェントをツールとして使うネストされた呼び出しでも共有できます。

```python
import asyncio

from agents import Agent, responses_websocket_session


async def main():
    agent = Agent(name="Assistant", instructions="Be concise.")

    async with responses_websocket_session(
        responses_websocket_options={"ping_interval": 20.0, "ping_timeout": 60.0},
    ) as ws:
        first = ws.run_streamed(agent, "Say hello in one short sentence.")
        async for _event in first.stream_events():
            pass

        second = ws.run_streamed(
            agent,
            "Now say goodbye.",
            previous_response_id=first.last_response_id,
        )
        async for _event in second.stream_events():
            pass


asyncio.run(main())
```

コンテキストを抜ける前に、ストリーミングの実行結果を最後まで読み取ってください。WebSocket リクエストの処理中にコンテキストを抜けると、共有接続が強制的に閉じられることがあります。

サービスは、各 WebSocket 接続で一度に 1 件のレスポンスを処理し、接続時間を 60 分に制限します。このヘルパーは接続を再利用しますが、これらの制約は変わりません。再接続後、`store=False` や ZDR を使用するフローでは、キャッシュされていない `previous_response_id` を復元できません。入力コンテキスト全体を含む新しいチェーンを開始するか、ローカルで管理しているセッション状態からチェーンを再構築してください。復旧時の動作の詳細については、[Responses API の WebSocket トランスポートに関する注意事項](models/index.md#responses-websocket-transport)を参照してください。

長時間の推論ターンで WebSocket のキープアライブがタイムアウトする場合は、`ping_timeout` を増やすか、`ping_timeout=None` を設定してハートビートのタイムアウトを無効にしてください。WebSocket の低レイテンシーよりも信頼性を重視する実行では、HTTP/SSE トランスポートを使用してください。

### 実行設定 {#run-config}

`run_config` パラメーターでは、エージェントの実行全体に適用する設定を指定できます。

#### 主な実行設定のカテゴリー {#common-run-config-categories}

個々のエージェント定義を変更せず、特定の実行だけ動作を上書きするには、`RunConfig` を使用します。

##### モデル、プロバイダー、セッションのデフォルト設定 {#model-provider-and-session-defaults}

- [`model`][agents.run.RunConfig.model]: 各エージェントの `model` に関係なく、実行全体で使用する LLM モデルを設定できます。
- [`model_provider`][agents.run.RunConfig.model_provider]: モデル名を解決するモデルプロバイダーです。デフォルトはOpenAIです。
- [`model_settings`][agents.run.RunConfig.model_settings]: エージェント固有の設定を上書きします。たとえば、実行全体に適用する `temperature` や `top_p` を設定できます。
- [`session_settings`][agents.run.RunConfig.session_settings]: 実行中に履歴を取得する際に、セッションレベルのデフォルト設定（`SessionSettings(limit=...)` など）を上書きします。
- [`session_input_callback`][agents.run.RunConfig.session_input_callback]: セッションを使用する場合に、`Runner` による各実行の前に、新しいユーザー入力とセッション履歴を結合する方法をカスタマイズします。コールバックは同期でも非同期でも構いません。

##### ガードレール、ハンドオフ、モデル入力の調整 {#guardrails-handoffs-and-model-input-shaping}

- [`input_queue`][agents.run.RunConfig.input_queue] を使うと、ユーザーは[実行中に追加情報や訂正を送信](#send-input-to-an-active-run)できます。
- [`input_guardrails`][agents.run.RunConfig.input_guardrails]、[`output_guardrails`][agents.run.RunConfig.output_guardrails]: すべての実行に適用する入力または出力ガードレールのリストです。
- [`run_handoff_input_guardrails`][agents.run.RunConfig.run_handoff_input_guardrails]（デフォルトは `False`）: ハンドオフのたびに、引き継ぎ先のエージェントで最初のモデル呼び出しを行う前に、そのエージェントの入力ガードレールの確認が完了するまで待機します。履歴と再開の要件については、[ハンドオフ後の入力ガードレール](guardrails.md#input-guardrails-after-a-handoff)を参照してください。
- [`handoff_input_filter`][agents.run.RunConfig.handoff_input_filter]: ハンドオフ自体にフィルターが設定されていない場合に適用する、共通の入力フィルターです。この入力フィルターを使うと、引き継ぎ先のエージェントに送る入力を編集できます。詳しくは、[`Handoff.input_filter`][agents.handoffs.Handoff.input_filter] のドキュメントを参照してください。
- [`nest_handoff_history`][agents.run.RunConfig.nest_handoff_history]: オプトインのベータ機能です。次のエージェントを呼び出す前に、要約可能な履歴を順序付きのアシスタント要約セグメントに圧縮し、情報を失わずに保持するメッセージ項目は元の位置に残します。ネストされたハンドオフ履歴の安定化を進めている間は、デフォルトで無効です。有効にするには `True` を設定し、元の会話記録をそのまま渡すには `False` のままにします。セッション、`RunState`、`RunResult.to_input_list()` では、SDK のデフォルトのネストされた履歴にすでに含まれている同じ出現箇所のメッセージは重複追加せず、内容が同じでも別々に出現したメッセージは保持します。[Runner の全メソッド][agents.run.Runner]は、指定がない場合に `RunConfig` を自動で作成します。そのため、クイックスタートやコード例でもデフォルトで無効のままであり、明示的に指定された [`Handoff.input_filter`][agents.handoffs.Handoff.input_filter] コールバックは引き続き優先されます。個々のハンドオフでは、[`Handoff.nest_handoff_history`][agents.handoffs.Handoff.nest_handoff_history] を使ってこの設定を上書きできます。
- [`handoff_history_mapper`][agents.run.RunConfig.handoff_history_mapper]: `nest_handoff_history` を有効にしたときに、正規化された会話記録（履歴とハンドオフ項目）を受け取るオプションの呼び出し可能オブジェクトです。次のエージェントに渡す入力項目のリストをそのまま返す必要があります。ハンドオフフィルター全体を作成せずに、組み込みの順序付き要約セグメントを置き換えられます。
- [`call_model_input_filter`][agents.run.RunConfig.call_model_input_filter]: モデル呼び出しの直前に、準備済みのモデル入力（instructions と入力項目）を編集するフックです。たとえば、履歴の切り詰めやシステムプロンプトの挿入に使用できます。
- [`reasoning_item_id_policy`][agents.run.RunConfig.reasoning_item_id_policy]: Runner が以前の出力を次のターンのモデル入力に変換する際に、推論項目の ID を保持するか省略するかを制御します。

##### トレーシングとオブザーバビリティ {#tracing-and-observability}

- [`tracing_disabled`][agents.run.RunConfig.tracing_disabled]: 実行全体で[トレーシング](tracing.md)を無効にできます。
- [`tracing`][agents.run.RunConfig.tracing]: [`TracingConfig`][agents.tracing.TracingConfig] を渡すと、実行ごとのトレーシング用 API キーなど、トレースのエクスポート設定を上書きできます。
- [`trace_include_sensitive_data`][agents.run.RunConfig.trace_include_sensitive_data]: LLM やツール呼び出しの入出力など、機密性の高いデータがトレースに含まれる可能性を許容するかどうかを設定します。
- [`workflow_name`][agents.run.RunConfig.workflow_name]、[`trace_id`][agents.run.RunConfig.trace_id]、[`group_id`][agents.run.RunConfig.group_id]: 実行のトレーシングに使うワークフロー名、トレース ID、グループ ID を設定します。少なくとも `workflow_name` の設定を推奨します。グループ ID は、複数の実行にまたがるトレースを関連付けるためのオプションフィールドです。
- [`trace_metadata`][agents.run.RunConfig.trace_metadata]: すべてのトレースに含めるメタデータです。

##### ツールの実行、承認、エラー発生時の動作 {#tool-execution-approval-and-tool-error-behavior}

- [`tool_execution`][agents.run.RunConfig.tool_execution]: 同時に実行できるローカル関数ツール呼び出しの数を制限するなど、SDK 側でのローカルツール呼び出しの実行方法を設定します。
- [`tool_not_found_behavior`][agents.run.RunConfig.tool_not_found_behavior]: モデルが出力した関数ツール呼び出しのツール名が、現在のエージェントで利用できるどの関数ツールにも一致しない場合の動作を設定します。デフォルトでは `ModelBehaviorError` を送出します。設定を変更すると、代わりにモデルにエラー出力を返せます。
- [`tool_name_collision_policy`][agents.run.RunConfig.tool_name_collision_policy]: 名前空間のない関数ツール名とハンドオフ名が衝突した場合の Runner の動作を設定します。デフォルトの `"warn"` では、対処方法がわかる警告をログに記録し、現在の呼び出し先として優先されるものだけをモデルに公開します。`"error"` を指定すると、モデルを呼び出す前に `UserError` を送出します。名前空間を持つツールや遅延読み込みされるツールに対する厳格な検証は変わりません。
- [`tool_error_formatter`][agents.run.RunConfig.tool_error_formatter]: 承認の拒否や、設定によって出力するツール未検出エラーなど、モデルに返すツールのエラーメッセージをカスタマイズします。

ネストされたハンドオフは、オプトインのベータ機能として利用できます。会話記録の順序を保ったまま圧縮するには、`RunConfig(nest_handoff_history=True)` を渡してください。特定のハンドオフだけで有効にするには、`handoff(..., nest_handoff_history=True)` を設定します。組み込みのマッパーは、会話記録全体を 1 つのメッセージにまとめるのではなく、情報を失わずに保持するメッセージ項目の前後に、生成したアシスタント要約セグメントを配置します。元の会話記録を使う場合は、デフォルトのままフラグを設定しないか、会話を必要な形でそのまま転送する `handoff_input_filter`（または `handoff_history_mapper`）を指定します。カスタムマッパーを作成せずに、生成された要約セグメントを囲むテキストを変更するには、[`set_conversation_history_wrappers`][agents.handoffs.set_conversation_history_wrappers] を呼び出します。デフォルトに戻すには、[`reset_conversation_history_wrappers`][agents.handoffs.reset_conversation_history_wrappers] を呼び出します。

#### 実行設定の詳細 {#run-config-details}

##### `tool_execution` {#tool_execution}

実行ごとにローカル関数ツールの同時実行数を制限するなど、ローカル関数ツールの SDK 側の動作を設定するには、`tool_execution` を使用します。

```python
from agents import Agent, RunConfig, Runner, ToolExecutionConfig

agent = Agent(name="Assistant", tools=[...])

result = await Runner.run(
    agent,
    "Run the required tool calls.",
    run_config=RunConfig(
        tool_execution=ToolExecutionConfig(
            max_function_tool_concurrency=2,
            pre_approval_tool_input_guardrails=True,
        ),
    ),
)
```

`max_function_tool_concurrency=None` ではデフォルトの動作が維持されます。モデルが 1 ターンで複数の関数ツール呼び出しを出力すると、SDK は出力されたローカル関数ツール呼び出しをすべて開始します。同時に実行するローカル関数ツール呼び出しの数に上限を設けるには、整数値を設定します。

これは、プロバイダー側の [`ModelSettings.parallel_tool_calls`][agents.model_settings.ModelSettings.parallel_tool_calls] とは別の設定です。`parallel_tool_calls` は、モデルが 1 回の応答で複数のツール呼び出しを出力できるかどうかを制御します。`tool_execution.max_function_tool_concurrency` は、モデルが出力したローカル関数ツール呼び出しを SDK がどのように実行するかを制御します。

`pre_approval_tool_input_guardrails=False` では、デフォルトの承認フローが維持されます。関数ツールに承認が必要な場合、まず実行が一時停止し、承認後の実行直前にのみツール入力ガードレールが実行されます。承認待ちの割り込みを通知する前に関数ツールの入力ガードレールを実行するには、`True` を設定します。承認前のチェックを通過した呼び出しでも、承認後に同じ入力ガードレールが再度実行されます。これにより、時点によって結果が変わるチェックもツール実行前に再検証されます。

##### `tool_not_found_behavior` {#tool_not_found_behavior}

デフォルトでは、モデルが出力した関数ツール呼び出しが、現在のエージェントで利用できるどの関数ツールにも一致しない場合、Runner は `ModelBehaviorError` を送出します。

実行を継続できるようにするには、`tool_not_found_behavior="return_error_to_model"` を設定します。このモードでは、SDK が解決できなかったツール呼び出しに対する `function_call_output` を追加してモデルを再度呼び出します。モデルは、利用可能なツールを選ぶか、そのツールを使わずに回答できます。

```python
from agents import Agent, RunConfig, Runner

agent = Agent(name="Assistant", tools=[...])

result = await Runner.run(
    agent,
    "Handle this request with the available tools.",
    run_config=RunConfig(tool_not_found_behavior="return_error_to_model"),
)
```

現在、このオプションはツール名の検索に失敗した関数ツール呼び出しにのみ適用されます。その他の無効なツールペイロードについては、従来どおりのエラー処理が行われます。

##### `tool_error_formatter` {#tool_error_formatter}

SDK がモデルに返すツールエラー出力を生成するときに、そのメッセージをカスタマイズするには、`tool_error_formatter` を使用します。

フォーマッターは、以下のフィールドを持つ [`ToolErrorFormatterArgs`][agents.run_config.ToolErrorFormatterArgs] を受け取ります。

- `kind`: `"approval_rejected"` や `"tool_not_found"` などのエラーカテゴリーです。
- `tool_type`: ツールのランタイムです（`"function"`、`"computer"`、`"shell"`、`"apply_patch"`、`"custom"` のいずれか）。
- `tool_name`: ツール名です。
- `call_id`: ツール呼び出し ID です。
- `default_message`: SDK がモデルに返すデフォルトのメッセージです。
- `run_context`: 現在の実行コンテキストのラッパーです。

メッセージを置き換えるには文字列を返します。SDK のデフォルトを使用するには、`None` を返します。

```python
from agents import Agent, RunConfig, Runner, ToolErrorFormatterArgs


def format_rejection(args: ToolErrorFormatterArgs[None]) -> str | None:
    if args.kind == "approval_rejected":
        return (
            f"Tool call '{args.tool_name}' was rejected by a human reviewer. "
            "Ask for confirmation or propose a safer alternative."
        )
    if args.kind == "tool_not_found":
        return f"Tool '{args.tool_name}' is not available. Choose one of the listed tools."
    return None


agent = Agent(name="Assistant")
result = Runner.run_sync(
    agent,
    "Please delete the production database.",
    run_config=RunConfig(tool_error_formatter=format_rejection),
)
```

##### `reasoning_item_id_policy` {#reasoning_item_id_policy}

`reasoning_item_id_policy` は、Runner が履歴を引き継ぐ際に、推論項目を次のターンのモデル入力に変換する方法を制御します。たとえば、`RunResult.to_input_list()` を使用する場合や、セッションを使った実行に適用されます。

- `None` または `"preserve"`（デフォルト）: 推論項目の ID を保持します。
- `"omit"`: 次のターン用に生成した入力から、推論項目の ID を取り除きます。

`"omit"` は主に、Responses API で発生する特定の HTTP 400 エラーを回避するためのオプトイン設定として使用します。このエラーは、推論項目を `id` 付きで送信したにもかかわらず、その直後に必要な項目（たとえば `Item 'rs_...' of type 'reasoning' was provided without its required following item.`）が含まれていない場合に発生します。

複数ターンのエージェント実行では、SDK が過去の出力から後続の入力を組み立てる際に、推論項目の ID を保持していても、プロバイダーがその ID と直後の対応項目を対にして送るよう要求するため、このエラーが発生することがあります。これは、セッションへの永続化、サーバー管理の会話での差分送信、ストリーミングと非ストリーミングの後続ターン、実行の再開などで発生し得ます。

`reasoning_item_id_policy="omit"` を設定すると、推論内容を保持しつつ、推論項目の `id` を取り除きます。これにより、SDK が生成する後続の入力が、その API の制約に抵触することを防げます。

適用範囲に関する注意事項:

- 変更の対象は、SDK が後続の入力を組み立てる際に生成または引き継ぐ推論項目に限られます。
- ユーザーが指定した最初の入力項目は書き換えません。
- このポリシーを適用した後でも、`call_model_input_filter` で推論項目の ID を意図的に再挿入できます。

## 永続的推論 {#persistent-reasoning}

何度も試行する可能性のあるタスクには、[永続的推論](https://developers.openai.com/api/docs/guides/persistent-reasoning)を使用します。[エージェントループ](#the-agent-loop)だけでも、モデルはツールを繰り返し呼び出せます。永続的推論を使うと、モデルは複数の呼び出しにわたって作業時間を管理できます。エージェントに変更を検証する手段を与え、どの時点で作業を終えるべきかを伝えてください。

| タスク | エージェントによる作業の検証方法 |
| --- | --- |
| API クライアントの移行 | パッケージを 1 つずつ更新します。各パッケージのテストを実行し、その後にテストスイート全体を実行して、古い API を使用している呼び出し元を見つけます。 |
| チェックアウト時の不具合修正 | テストサイトで問題を再現します。修正のたびに、デスクトップとモバイルの両方のブラウザーでチェックアウトを試します。 |
| 2 つのレポートの突合 | レコードを ID で照合して差異を調べ、一致しない項目が残っていれば一覧にします。 |

期限に達すると、Runner は **チェックポイント** を返すことがあります。未完了の実行を保存すれば、最初からやり直すことなく、エージェントに追加の作業時間を与えられます。指定した時刻にリマインダーを受け取るだけなら、[待機をスケジュール](human_in_the_loop.md#resume-a-run-on-a-timer)してください。

永続的推論は Responses API のベータ機能です。例を実行する前に、[API キーを設定](quickstart.md#set-an-openai-api-key)し、[`OPENAI_DEFAULT_MODEL`](models/index.md#default-model) を `gpt-6.3-astra` などの対応モデルに設定します。`openai` 3.67.0、または `ResponseReasoningDeadline` を含む別のバージョンの Python クライアントを使用してください。

`reasoning.experimental.persistent.deadline` には、唯一サポートされている値である `"24h"` を設定します。`reasoning.effort` は設定しないでください。SDK はホスト型の `clock` ツールを追加し、後続の呼び出しに備えて暗号化された推論データをリクエストします。[併用できる設定](models/index.md#reasoning-deadlines)を確認してください。

### API クライアントの移行 {#migrate-an-api-client}

エクスポートジョブは、ユーザーの一覧を取得するために `fetch()` を呼び出します。API の変更後、`fetch()` は `items` と `next_cursor` の 2 つのキーを持つ辞書を返します。従来のコードは辞書のキーを反復処理するようになったため、`user["id"]` が `TypeError` を送出します。

スクリプトは 2 つの回帰テストを実行し、失敗の内容をエージェントに送ります。エージェントは編集のたびに `run_tests` [関数ツール](tools.md#function-tools)を呼び出せます。この例では、2 つ目のテストで、一部のユーザーを気づかないうちに取りこぼす修正を検出します。

| `export_ids` の処理 | 1 ページ | 2 ページ |
| --- | --- | --- |
| `fetch()` を反復処理する | `TypeError` | `TypeError` |
| `fetch()["items"]` を読み取る | 成功 | `[101, 102]` ではなく `[101]` を返します。 |
| カーソルが `None` になるまで `next_cursor` を `fetch()` に渡す | 成功 | 成功 |

エージェントは、最初の試行で両方の問題を修正できる場合があります。2 つ目のテストが失敗した時点で Runner がチェックポイントを返した場合、保存される実行には修正案のコードとテストレポートが含まれます。エージェントはその両方を参考にして、次に変更する箇所を判断できます。

Docker を起動し、[Docker サポート](sandbox/clients.md#local-clients)付きで SDK をインストールします。ツールは、ネットワークを無効にした新しいコンテナで、各バージョンをテストします。サンプルデータを使用するため、プロジェクトのファイルは変更されません。

```bash
pip install "openai-agents[docker]"
docker pull python:3.14-slim
```

次のヘルパーを `export_tests.py` として保存します。このヘルパーは関数の各バージョンを表示し、テストレポートをエージェントに送ります。コードが同じページを取得し続ける場合、ツールは 10 秒後にタイムアウトを報告できます。エージェントは、同じ推論期限内に別の修正を試せます。

??? example "テストヘルパーと回帰テスト (export_tests.py)"

    ```python
    from contextlib import closing

    from docker import from_env  # type: ignore[import-untyped]

    from agents.sandbox import ExecTimeoutError, Manifest
    from agents.sandbox.entries import File
    from agents.sandbox.sandboxes.docker import DockerSandboxClient, DockerSandboxClientOptions

    original = """def export_ids(fetch):
        return [user["id"] for user in fetch()]
    """

    tests = """import unittest
    from export import export_ids


    class ExportTests(unittest.TestCase):
        def test_one_page(self):
            def fetch(cursor=None):
                return {"items": [{"id": 101}], "next_cursor": None}

            self.assertEqual(export_ids(fetch), [101])

        def test_two_pages(self):
            pages = {
                None: {"items": [{"id": 101}], "next_cursor": "abc"},
                "abc": {"items": [{"id": 102}], "next_cursor": None},
            }
            self.assertEqual(export_ids(lambda cursor=None: pages[cursor]), [101, 102])
    """


    async def run_tests(source: str) -> str:
        """Run both tests against the complete source of export.py."""
        manifest = Manifest(
            entries={
                "export.py": File(content=source.encode()),
                "test_export.py": File(content=tests.encode()),
            }
        )
        with closing(from_env()) as docker:
            client = DockerSandboxClient(docker)
            session = await client.create(
                manifest=manifest,
                options=DockerSandboxClientOptions(image="python:3.14-slim", network_mode="none"),
            )
            try:
                async with session:
                    try:
                        result = await session.exec("python -m unittest -v", timeout=10)
                    except ExecTimeoutError:
                        report = "Tests timed out after 10 seconds. Check that the cursor advances."
                    else:
                        output = result.stderr.decode(errors="replace")
                        report = f"Exit code {result.exit_code}\n{output}"
            finally:
                await client.delete(session)
        print(source, report, sep="\n")
        return report
    ```

### 実行の開始と 1 回限りの期限延長 {#start-a-run-and-renew-the-deadline-once}

この例は数ターンで完了できます。多くのパッケージにまたがる移行では、さらに時間がかかることがあります。24 時間の期限には、ツールの処理を待つ時間も含まれます。開始済みのステップは、期限を過ぎてから完了することがあります。クライアント、プロキシ、または[モデル呼び出しのタイムアウト](models/index.md#model-call-timeouts)によって、リクエストがそれより先に終了することもあります。

モデルが進捗を報告するだけの場合も、各ターンは `max_turns`（デフォルトは 10）にカウントされます。期限を延長しても、それまでのターン数と上限は変わりません。実行時間が長くなると、料金が増えることがあります。

このスクリプトを `migration.py` として `export_tests.py` と同じディレクトリに保存します。このスクリプトでは、モデルのターンを合計 12 回、期限の延長を最大 1 回まで許可します。チェックポイントはメモリに保持します。

```python
import asyncio

from export_tests import original, run_tests

from agents import Agent, ModelSettings, OpenAIResponsesModel, Runner, RunState
from agents.decorators import tool


async def migration_task() -> str:
    failures = await run_tests(original)
    return f"""Migrate export_ids(fetch) to the new API. fetch(cursor=None) returns
a page with items and next_cursor. Keep every user ID in the original order.
Call run_tests with the full source after each edit. Use the failures to guide
your next change. When both tests pass, summarize the fix. If you get stuck,
report the remaining failure.

Original export.py:
{original}
Test results:
{failures}"""


def make_agent() -> Agent:
    return Agent(
        name="Migration assistant",
        tools=[tool(run_tests)],
        model_settings=ModelSettings(
            reasoning={"experimental": {"persistent": {"deadline": "24h"}}},
        ),
    )


async def migrate():
    task = await migration_task()
    result = await Runner.run(make_agent(), task, max_turns=12)
    if result.checkpoint_reason == "reasoning_deadline_exceeded":
        saved = result.to_state().to_string()

        # Another process can start here with the same agent definition.
        agent = make_agent()
        state = await RunState.from_string(agent, saved)
        if state.has_remaining_turns:
            state.add_input([OpenAIResponsesModel.persistent_reasoning_update()])
            result = await Runner.run(agent, state)
    return result


if __name__ == "__main__":
    result = asyncio.run(migrate())
    if result.checkpoint_reason or result.interruptions:
        saved_state = result.to_state().to_string()
        print("The run paused for review.")
    else:
        print(result.final_output)
```

`python migration.py` を実行します。最初のレポートには 2 つのエラーが表示されます。テストに合格したバージョンの下にある `Ran 2 tests` と `OK` を探します。そのコードは、使用する前にレビューしてください。実行が再び一時停止するか、期限に達した時点でターンが残っていない場合、スクリプトは一時停止を知らせるメッセージを表示します。

Docker や API キーを使わず、24 時間待たずに期限延長を試すには、リポジトリのルートから[推論期限のコード例](https://github.com/openai/openai-agents-python/blob/main/examples/agent_patterns/reasoning_deadlines.py)を実行します。

```bash
uv run python examples/agent_patterns/reasoning_deadlines.py
```

このコード例は、期限への到達をシミュレートして、レポートの確認作業を再開します。30 単位の不足が表示されます。代わりに一時停止時の動作を確認するには、このコード例の `main()` に `max_renewals=0` を渡します。期限延長を何回許可するかは、アプリケーションで決めます。

### 別プロセスでの再開 {#resume-in-another-process}

`result.checkpoint_reason` が `"reasoning_deadline_exceeded"` の場合、モデルは一時停止しています。`result.final_output` は `None` になり、`result.interruptions` は空になります。[ストリーミング実行](streaming.md#streaming-and-reasoning-deadlines)の場合は、先にストリームを最後まで読み取ります。

1. `result.to_state().to_string()` を[信頼できるサーバーストレージ](human_in_the_loop.md#keep-approval-state-on-the-server)に保存します。セッションや `previous_response_id` だけでは、ターン数を復元できません。
2. チェックポイントを取得して処理するプロセスを 1 つに限定します。そのプロセスが[互換性のある SDK バージョン](human_in_the_loop.md#versioning-pending-tasks)を使っていることを確認します。`RunState.from_string()` と、instructions、tools、期限を含む同一のエージェント定義を使って状態を復元します。
3. `state.has_remaining_turns` を確認します。最後のターンで期限切れになった場合は、確認用にチェックポイントを保持します。ターンが残っている場合は、リクエストの送信前に延長の試行と延長前の期限を記録します。
4. `state.add_input()` を使い、[設定の更新][agents.models.openai_responses.OpenAIResponsesModel.persistent_reasoning_update]を次回呼び出し用に登録します。エージェントに `"24h"` を設定しても、期限は変わりません。この更新では、追加の 24 時間をリクエストします。
5. 元のガードレール、フック、[セッション](sessions/index.md#resuming-interrupted-runs-with-the-same-session)とともに、状態を `Runner.run()` または `Runner.run_streamed()` に渡します。Runner は、更新を送信する前に[入力ガードレール](guardrails.md#input-guardrails)で確認します。回答を表示する前に、[新しい実行結果](results.md#final-output)を確認してください。

最後のターンでモデルが `end_turn=False` を使って作業の継続を求めた場合、Runner はデフォルトで [`MaxTurnsExceeded`][agents.exceptions.MaxTurnsExceeded] を送出します。

### 期限延長の成否の確認 {#check-whether-a-renewal-succeeded}

2 回目の延長をリクエストする前に、サービスが期限を延長したことを確認します。[推論期限のコード例](https://github.com/openai/openai-agents-python/blob/main/examples/agent_patterns/reasoning_deadlines.py)では、`result.raw_responses` の中から、`reason="updated"` を持ち、`deadline` が変更されている `reasoning_deadline` 項目を探します。[圧縮](models/index.md#advanced-openai-responses-settings)の後に、API が同じ期限の `reason="activated"` を送ることがあります。この場合、作業時間は追加されません。

リクエストがタイムアウトすると、確認できる実行結果が得られないことがあります。延長を試みたことは記録に残してください。前回のリクエストの結果が判明するまでは、次の延長リクエストを送らないでください。

!!! warning "ツールの処理が期限後に完了した場合"

    上記の延長コードを使用できるのは、Runner がチェックポイントを返した場合に限ります。期限後にツールの実行結果だけを送ると、チェックポイントを取得する前に API が HTTP 400 を返すことがあります。Responses API でそのターンを続行するには、同じリクエスト内で、ツールの実行結果に続けて `configuration_update` を送信します。[期限切れへの対処](https://developers.openai.com/api/docs/guides/persistent-reasoning#handle-an-expired-deadline)を参照してください。

## 状態と会話の管理 {#state-and-conversation-management}

### 履歴の保持方法の選択 {#choose-a-memory-strategy}

状態を次のターンに引き継ぐには、主に 4 つの方法があります。

| 方法 | 状態の保存先 | 適した用途 | 次のターンに渡すもの |
| --- | --- | --- | --- |
| `result.to_input_list()` | アプリのメモリ | 送信する履歴を自分で選べる小規模なチャットループ。プロバイダーは問いません。 | `result.to_input_list()` から得たリストと次のユーザーメッセージ |
| `session` | アプリのストレージと SDK | チャット状態の永続化、再開可能な実行、カスタムストア | 同じ `session` インスタンス、または同じストアを参照する別のインスタンス |
| `conversation_id` | OpenAI Conversations API | ワーカーやサービス間で共有する、識別子付きのサーバー側の会話 | 同じ `conversation_id` と新しいユーザーターンのみ |
| `previous_response_id` | OpenAI Responses API | 会話リソースを作成せずに、サーバー管理で軽量に会話を継続する場合 | `result.last_response_id` と新しいユーザーターンのみ |

`result.to_input_list()` と `session` はクライアントが管理します。`conversation_id` と `previous_response_id` はOpenAIが管理し、OpenAI Responses API の使用時にのみ適用されます。ほとんどのアプリケーションでは、会話ごとに永続化の方法を 1 つ選んでください。クライアント管理の履歴とOpenAI管理の状態を併用すると、両方の内容を明示的に突き合わせて調整しない限り、コンテキストが重複することがあります。

!!! note

    同じ実行で、セッションによる永続化とサーバー管理の会話設定
    （`conversation_id`、`previous_response_id`、`auto_previous_response_id`）を併用することはできません。
    呼び出しごとに、いずれか一方を選んでください。

### 実行中の入力送信 {#send-input-to-an-active-run}

たとえば、ユーザーが会議の案内文を依頼し、エージェントが執筆中に会議の時刻を変更したとします。Runner に [`RunInputQueue`][agents.run_config.RunInputQueue] を渡しておくと、ユーザーは別の実行を開始せずに時刻を訂正できます。永続的推論を有効にしなくても、`Runner.run()` または `Runner.run_streamed()` でキューを利用できます。

| ユーザーがしたいこと | 呼び出すもの | 動作 |
| --- | --- | --- |
| 詳細を追加する | `updates.add_input("Include Room 2.")` | 現在のリクエストは完了まで続行できます。Runner は回答を受け取った後でも、次のモデル呼び出しで追加情報を送信できます。 |
| 誤りを訂正する | `updates.steer("Start at 7 PM instead.")` | 処理中のリクエストを安全にやり直せる場合、Runner はそのリクエストを中断します。それ以外の場合は、訂正をキューに追加します。 |
| 現在のターンを終えて停止する | [`result.cancel(mode="after_turn")`](streaming.md#cancel-streaming-after-the-current-turn) | ストリーミング実行はそのターンの終了後に停止します。Runner が取り出さなかったメッセージがないか、キューを確認してください。 |

実行ごとに専用のキューを 1 つ作成します。同じイベントループ内の入力ハンドラーは、`Runner.run_streamed()` が戻るとすぐに、いずれかのキューメソッドを呼び出せます。どちらのメソッドも文字列を受け取り、すぐに戻ります。この例では、[OpenAI API キー](quickstart.md#set-an-openai-api-key)を使用します。

```python
import asyncio

from agents import Agent, RunInputQueue, Runner


async def main():
    updates = RunInputQueue()
    result = Runner.run_streamed(
        Agent(name="Editor"),
        "Announce that book club starts at 6 PM.",
        run_config={"input_queue": updates},
    )

    # Simulate a correction from the user.
    updates.steer("Start at 7 PM instead.")
    async for _event in result.stream_events():
        pass

    if result.checkpoint_reason or result.interruptions:
        print("The run paused for review.")
    else:
        print(result.final_output)


if __name__ == "__main__":
    asyncio.run(main())
```

この例では、最初のリクエストが始まる前に訂正が届くため、Runner は両方のメッセージを同じターンで送信します。Runner がリクエストを送信すると、その後に入力による方向修正で中断された場合でも `max_turns` にカウントされます。再試行は同じターンに含まれます。プロバイダーは、中断されたリクエストについて、トークン使用量を報告せずに課金することがあります。

実行中の入力で処理の方向を修正しても、開始済みのツールが停止することはありません。ホスト型ツールや変更可能な会話を利用している場合、Runner は処理の重複を避けるために、訂正をキューに追加することがあります。

[ハンドオフ](handoffs.md)の後も、引き継ぎ先のエージェントは追加の入力を参照できます。新しいメッセージは、引き継ぎ先の[入力ガードレール](guardrails.md#input-guardrails-for-live-messages)でチェックされます。[ツールとして使われるネストされたエージェント](agents.md#manager-agents-as-tools)は、キューを引き継ぎません。

メッセージを送信できるユーザーを確認し、送信者ごとに送信頻度を制限してください。キューに保持できる保留中のメッセージは最大 64 件で、UTF-8 テキストの合計サイズは最大 64 KiB です。モデルの応答を待っているメッセージも上限にカウントされます。メッセージを追加するといずれかの上限を超える場合、両メソッドは、メッセージを追加したりリクエストを中断したりする前に `UserError` を送出します。

API キーを使わずに `add_input()` を試すには、リポジトリのルートから[実行中の入力のコード例](https://github.com/openai/openai-agents-python/blob/main/examples/agent_patterns/live_input.py)を実行します。

```bash
uv run python examples/agent_patterns/live_input.py
```

このコード例では、最初の回答が届くと同時に部屋の情報を追加します。終了フックは 2 回実行されます。アプリは、部屋 2 を含む最後の回答だけを表示します。

#### 実行停止時のメッセージの保持 {#keep-messages-when-a-run-stops}

キューはプロセス内に保持されます。`RunState` は、キューに残っているメッセージを保存しません。プロセスが再起動する可能性がある場合は、ユーザーメッセージをキューに追加する前にアプリで保存します。同じメッセージを二重に送らないように、エージェントがすでに受け取ったメッセージを追跡してください。

最終回答を受け取った場合でも、実行の停止後に `updates.pending_input` を確認します。これは、Runner がまだ取り出していないメッセージのコピーを返します。たとえば、エージェントが最後のターンで回答し、追加メッセージがキューに残ることがあります。そのメッセージは次のユーザーターンのために保存してください。

実行が一時停止した場合は、再開時に同じキューを渡せます。別のワーカーにメッセージを移すには、実行が停止してから `updates.take_pending_input()` を呼び出します。これにより、メッセージが順番にキューから取り出されて返されます。実行中に呼び出すと、`UserError` が送出されます。

推論期限に達した場合は、`state = result.to_state()` を呼び出して `state.has_remaining_turns` を確認します。ターンが残っていて期限を延長する場合は、先に `state.add_input([OpenAIResponsesModel.persistent_reasoning_update()])` を呼び出してください。その後、メッセージごとに [`state.add_input(text)` を呼び出します](results.md#add-input-before-resuming)。`state.pending_input` にすでに入っている入力は保持してください。更新された状態を保存するまでは、メッセージを保持しておきます。

承認を待っている場合は、ツールの実行結果によって実行が終了し得るかを確認します。終了し得る場合、ターンが残っていても `state.add_input()` が `UserError` を送出することがあります。そのメッセージは、次のユーザーターンのために別途保持します。入力を追加してもツールは承認されません。

### 会話とチャットスレッド {#conversationschat-threads}

デフォルトでは、1 回の実行がチャットの 1 ターンに相当します。そのターンには、複数のエージェントやモデル呼び出しが関与することがあります。たとえば、次のように進みます。

1. ユーザーターン: ユーザーがテキストを入力します
2. Runner による実行: 最初のエージェントがLLMを呼び出し、ツールを実行して、2 番目のエージェントにハンドオフします。2 番目のエージェントはさらにツールを実行し、出力を生成します。

エージェントの実行が終わったら、何をユーザーに表示するかを選べます。たとえば、エージェントが生成した新しい項目をすべて表示することも、最終出力だけを表示することもできます。どちらの場合も、ユーザーから追加の質問があれば、実行メソッドを再度呼び出せます。

#### 会話の手動管理 {#manual-conversation-management}

[`RunResultBase.to_input_list()`][agents.result.RunResultBase.to_input_list] メソッドで次のターンの入力を取得し、会話履歴を手動で管理できます。

```python
from agents import Agent, Runner, trace


async def main():
    agent = Agent(name="Assistant", instructions="Reply very concisely.")

    thread_id = "thread_123"  # Example thread ID
    with trace(workflow_name="Conversation", group_id=thread_id):
        # First turn
        result = await Runner.run(agent, "What city is the Golden Gate Bridge in?")
        print(result.final_output)
        # San Francisco

        # Second turn
        new_input = result.to_input_list() + [{"role": "user", "content": "What state is it in?"}]
        result = await Runner.run(agent, new_input)
        print(result.final_output)
        # California
```

先行するツール呼び出しは、エージェントがリクエストした内容の記録として扱ってください。`to_input_list()` は、関数呼び出しの `id` を保持できます。Responses API がその項目を保存している場合、ID を使って元の呼び出しを取得できます。ローカルコピー内の `arguments` を編集しても、保存済みの呼び出しは更新されません。

たとえば、ツールが数量 1 の注文フォームを表示したとします。ユーザーは数量を 3 に変更し、フォームを送信しました。[新しい情報を追加](https://developers.openai.com/api/docs/guides/keep-prefix-unchanged)して、ユーザーメッセージとして扱います。この例では、フォームを表示した実行の `agent` と `result` を使用します。

```python
from agents import Runner

history = result.to_input_list()
history.append({"role": "user", "content": "I changed the quantity to 3."})
result = await Runner.run(agent, history)
```

[セッション](sessions/index.md)を使う場合は、新しいメッセージと同じセッションだけを Runner に渡します。

#### セッションによる会話の自動管理 {#automatic-conversation-management-with-sessions}

より簡単な方法として、[セッション](sessions/index.md)を使うと、手動で `.to_input_list()` を呼び出すことなく会話履歴を自動で管理できます。

```python
from agents import Agent, Runner, SQLiteSession, trace


async def main():
    agent = Agent(name="Assistant", instructions="Reply very concisely.")

    # Create session instance
    session = SQLiteSession("conversation_123")

    thread_id = "thread_123"  # Example thread ID
    with trace(workflow_name="Conversation", group_id=thread_id):
        # First turn
        result = await Runner.run(agent, "What city is the Golden Gate Bridge in?", session=session)
        print(result.final_output)
        # San Francisco

        # Second turn - agent automatically remembers previous context
        result = await Runner.run(agent, "What state is it in?", session=session)
        print(result.final_output)
        # California
```

セッションは、以下を自動で行います。

- 実行前に会話履歴を取得します
- 実行後に新しいメッセージを保存します
- 会話をセッション ID ごとに分けて管理します

詳しくは、[セッションのドキュメント](sessions/index.md)を参照してください。


#### サーバー管理の会話 {#server-managed-conversations}

`to_input_list()` や `Sessions` を使って会話の状態をローカルで管理する代わりに、OpenAIの会話状態管理機能を使って、サーバー側で管理することもできます。これにより、過去のメッセージをすべて再送信することなく、会話履歴を保持できます。次に示すサーバー管理の方法はいずれも、リクエストごとに新しいターンの入力だけを渡し、保存済みの ID を再利用します。詳しくは、[OpenAIの会話状態ガイド](https://platform.openai.com/docs/guides/conversation-state?api-mode=responses)を参照してください。

OpenAIでは、ターンをまたいで状態を追跡する方法を 2 つ提供しています。

##### 1. `conversation_id` を使用する方法 {#1-using-conversation_id}

最初に OpenAI Conversations API で会話を作成し、それ以降の呼び出しでは毎回その ID を再利用します。

```python
from agents import Agent, Runner
from openai import AsyncOpenAI

client = AsyncOpenAI()


async def main():
    agent = Agent(name="Assistant", instructions="Reply very concisely.")

    # Create a server-managed conversation
    conversation = await client.conversations.create()
    conv_id = conversation.id

    while True:
        user_input = input("You: ")
        result = await Runner.run(agent, user_input, conversation_id=conv_id)
        print(f"Assistant: {result.final_output}")
```

##### 2. `previous_response_id` を使用する方法 {#2-using-previous_response_id}

もう 1 つの方法は **レスポンスのチェーン化** です。各ターンを前のターンのレスポンス ID に明示的に関連付けます。

```python
from agents import Agent, Runner


async def main():
    agent = Agent(name="Assistant", instructions="Reply very concisely.")

    previous_response_id = None

    while True:
        user_input = input("You: ")

        # Setting auto_previous_response_id=True enables response chaining automatically
        # for the first turn, even when there's no actual previous response ID yet.
        result = await Runner.run(
            agent,
            user_input,
            previous_response_id=previous_response_id,
            auto_previous_response_id=True,
        )
        previous_response_id = result.last_response_id
        print(f"Assistant: {result.final_output}")
```

実行が承認待ちで一時停止し、[`RunState`][agents.run_state.RunState] から再開する場合、SDK は保存済みの `conversation_id` / `previous_response_id` / `auto_previous_response_id` の設定を保持します。そのため、再開したターンは同じサーバー管理の会話で続行されます。

`conversation_id` と `previous_response_id` は併用できません。複数のシステム間で共有できる、識別子付きの会話リソースが必要な場合は、`conversation_id` を使用します。Responses API で次のターンに引き継ぐための最も軽量な仕組みが必要な場合は、`previous_response_id` を使用します。

!!! note

    SDK は `conversation_locked` エラーをバックオフ付きで自動的に再試行します。サーバー管理の
    会話を使う実行では、内部の会話トラッカーの入力状態を巻き戻して、準備済みの同じ項目を
    再送信できるようにします。

    ローカルセッションを使う実行（`conversation_id`、
    `previous_response_id`、`auto_previous_response_id` とは併用不可）では、再試行後の履歴項目の重複を
    減らすため、SDK は直近に永続化した入力項目のロールバックも可能な範囲で行います。

    互換性のためのこの再試行は、`ModelSettings.retry` を設定していない場合でも行われます。
    モデルへのリクエストに対して、より広範な再試行をオプトインで有効にする方法は、[Runner 管理の再試行](models/index.md#runner-managed-retries)を参照してください。

## フックとカスタマイズ {#hooks-and-customization}

### モデル呼び出し前の入力フィルター {#call-model-input-filter}

モデル呼び出しの直前にモデル入力を編集するには、`call_model_input_filter` を使用します。このフックは、現在のエージェント、コンテキスト、結合済みの入力項目（セッション履歴がある場合はそれも含みます）を受け取り、新しい `ModelInputData` を返します。

戻り値は、[`ModelInputData`][agents.run.ModelInputData] オブジェクトである必要があります。その `input` フィールドは必須で、入力項目のリストを指定する必要があります。それ以外の形式を返すと、`UserError` が送出されます。

```python
from agents import Agent, Runner, RunConfig
from agents.run import CallModelData, ModelInputData


def drop_old_messages(data: CallModelData[None]) -> ModelInputData:
    # Trim only histories made of user and assistant messages.
    items = data.model_data.input
    if all(
        item.get("type") in (None, "message") and item.get("role") in ("user", "assistant")
        for item in items
    ):
        items = items[-5:]
    return ModelInputData(input=items, instructions=data.model_data.instructions)


agent = Agent(name="Assistant", instructions="Answer concisely.")
result = Runner.run_sync(
    agent,
    "Explain quines",
    run_config=RunConfig(call_model_input_filter=drop_old_messages),
)
```

この例では、ほかの種類の項目が含まれる履歴は変更しません。ツール呼び出しとその出力を含む履歴を切り詰めると、出力だけが残り、対応する呼び出しが削除されることがあります。そのような履歴をフィルタリングする場合は、各呼び出しを対応する出力とともに保持し、[必須の推論項目](https://developers.openai.com/api/docs/guides/reasoning#keeping-reasoning-items-in-context)も残してください。

Runner は準備済みの入力リストのコピーをフックに渡すため、呼び出し元のリストを直接変更することなく、項目の切り詰め、置き換え、並べ替えができます。

セッションを使用する場合、`call_model_input_filter` は、セッション履歴が読み込まれ、現在のターンと結合された後に実行されます。それより前の結合処理をカスタマイズするには、[`session_input_callback`][agents.run.RunConfig.session_input_callback] を使用します。

`conversation_id`、`previous_response_id`、または `auto_previous_response_id` でOpenAIのサーバー管理の会話状態を使用している場合、フックは次の Responses API 呼び出し用に準備されたペイロードに対して実行されます。このペイロードは、以前の履歴全体ではなく、新しいターンの差分だけを含んでいることがあります。サーバー管理の継続処理では、フックが返した項目だけが送信済みとして記録されます。

`run_config` で実行ごとにフックを設定し、機密データのマスキング、長い履歴の切り詰め、システムレベルの追加指示の挿入などを行えます。

## エラーと復旧 {#errors-and-recovery}

### 繰り返し実行時のイベントループエラー {#event-loop-errors-in-repeated-runs}

実行が `Event loop is closed` または `bound to a different event loop` で失敗した場合、HTTP クライアントが別のループの接続を再利用した可能性があります。サーバーがすでにリクエストを処理した可能性もあるため、再試行の前に結果を確認してください。

可能であれば、`asyncio.run()` を 1 回呼び出し、そのループ上でプロンプトごとに `await Runner.run(...)` を使用します。

ワーカーごとにループを分ける必要がある場合は、各ループでOpenAIクライアントを作成し、同じループで閉じます。この例では HTTP を使用し、環境変数から `OPENAI_API_KEY` を読み取ります。

```python
import asyncio

from openai import AsyncOpenAI

from agents import Agent, RunConfig, Runner
from agents.models.openai_provider import OpenAIProvider


async def run_batch(prompts):
    async with AsyncOpenAI() as client:
        config = RunConfig(
            model_provider=OpenAIProvider(openai_client=client, use_responses_websocket=False)
        )
        agent = Agent(name="Assistant")
        outputs = []
        for prompt in prompts:
            result = await Runner.run(agent, prompt, run_config=config)
            outputs.append(result.final_output)
        return outputs


if __name__ == "__main__":
    print(asyncio.run(run_batch(["Hello", "Goodbye"])))
```

同期ワーカーからこのヘルパーを呼び出します。

```python
def run_worker(prompt):
    return asyncio.run(run_batch([prompt]))
```

非同期ワーカーでは、`await run_batch(prompts)` を使用します。ストリーミングの場合は、クライアントが閉じる前にストリームを最後まで読み取ってください。

`RunConfig.model_provider` はモデル名を解決します。`OpenAIResponsesModel` インスタンスを渡す場合は、`async with` ブロック内で作成し、同じクライアントを渡してください。プロバイダーは、既存のモデルのクライアントを置き換えることはできません。

### ターン上限到達後の完了済み処理の確認 {#inspect-completed-work-after-a-turn-limit}

モデルは 1 ターンで複数のツール呼び出しをリクエストできます。エージェントが回答する前にターンを使い切っても、ツールはすでに処理を完了している場合があります。再試行する前に、どの処理がすでに行われたかを確認してください。たとえば、エージェントが完了を報告していなくても、ツールがメールを送信済みの場合があります。

`MaxTurnsExceeded` を捕捉し、`exc.run_data` の[実行の詳細][agents.exceptions.RunErrorDetails]を確認します。`input` フィールドには実行時の入力が格納されます。`new_items` リストには、ツール呼び出しとその実行結果を含む、Runner が収集した項目が格納されます。この例では、設定済みの `agent` を使用し、そのリストから出力を取り出します。

```python
from agents import MaxTurnsExceeded, Runner, ToolCallOutputItem

try:
    result = await Runner.run(agent, "Look up the order status.", max_turns=1)
except MaxTurnsExceeded as exc:
    if exc.run_data is None:
        raise
    tool_outputs = [
        item.output for item in exc.run_data.new_items if isinstance(item, ToolCallOutputItem)
    ]
```

[ストリーミング実行](streaming.md)の場合は、`result.stream_events()` を反復処理する `async for` ループを囲む形で例外を捕捉します。例外の発生後に `result.new_items` を確認することもできます。[セッション](sessions/index.md)を使用している場合は、`await session.get_items()` を呼び出して、保存された履歴を読み取ります。同じ項目をセッションに再度追加しないでください。

エージェントがターンを使い切ったときに代替の回答を返すには、[`"max_turns"` エラーハンドラー](#error-handlers)を使用します。

### エラーハンドラー {#error-handlers}

すべての `Runner` エントリーポイントは、エラーの種類をキーとする辞書 `error_handlers` を受け取ります。サポートされるキーは、`"max_turns"`、`"model_refusal"`、`"invalid_final_output"` です。対応するエラーで実行を終了する代わりに、アプリケーションで定めた最終出力を返したい場合に使用します。

```python
from agents import (
    Agent,
    RunErrorHandlerInput,
    RunErrorHandlerResult,
    Runner,
)

agent = Agent(name="Assistant", instructions="Be concise.")


def on_max_turns(_data: RunErrorHandlerInput[None]) -> RunErrorHandlerResult:
    return RunErrorHandlerResult(
        final_output="I couldn't finish within the turn limit. Please narrow the request.",
        include_in_history=False,
    )


result = Runner.run_sync(
    agent,
    "Analyze this long transcript",
    max_turns=3,
    error_handlers={"max_turns": on_max_turns},
)
print(result.final_output)
```

モデルメッセージがエージェントの `output_type` による構造の検証に失敗した場合や、モデルが構造化された最終メッセージを返さない場合は、`"invalid_final_output"` を使用します。ハンドラーはアプリケーション固有の代替出力を返すことができ、SDK は同じ `output_type` を使ってその出力を検証します。モデル呼び出しの再試行や、副作用を伴うツール処理の再実行は行いません。`None` を返すと、復旧を行いません。代替出力がない場合、空ではない応答の検証に失敗すると従来どおり `ModelBehaviorError` が送出され、空の構造化応答に対する次のターンの動作も従来どおりです。

```python
from pydantic import BaseModel

from agents import Agent, ModelBehaviorError, RunErrorHandlerInput, Runner


class Recipe(BaseModel):
    ingredients: list[str]
    recovered_from_invalid_output: bool = False


def on_invalid_final_output(data: RunErrorHandlerInput[None]) -> Recipe:
    assert isinstance(data.error, ModelBehaviorError)
    return Recipe(ingredients=[], recovered_from_invalid_output=True)


agent = Agent(
    name="Recipe assistant",
    instructions="Return a structured recipe.",
    output_type=Recipe,
)

result = Runner.run_sync(
    agent,
    "Plan tonight's dinner.",
    error_handlers={"invalid_final_output": on_invalid_final_output},
)
print(result.final_output)
```

`RunErrorHandlerResult.include_in_history` のデフォルト値は `True` です。ターン上限用のハンドラーでは、この設定により、生成された代替出力が会話履歴に追加され、設定済みのセッションに保存されます。実行結果の履歴やセッションストレージには追加せず、代替出力を呼び出し元に返すだけにするには、`include_in_history=False` を設定します。

モデルが応答を拒否したときに、`ModelRefusalError` で実行を終了するのではなく、アプリケーション固有の代替出力を返すには、`"model_refusal"` を使用します。

```python
from pydantic import BaseModel

from agents import Agent, ModelRefusalError, RunErrorHandlerInput, Runner


class Recipe(BaseModel):
    ingredients: list[str]
    refusal_reason: str | None = None


def on_model_refusal(data: RunErrorHandlerInput[None]) -> Recipe:
    assert isinstance(data.error, ModelRefusalError)
    return Recipe(ingredients=[], refusal_reason=data.error.refusal)


agent = Agent(
    name="Recipe assistant",
    instructions="Return a structured recipe.",
    output_type=Recipe,
)

result = Runner.run_sync(
    agent,
    "Make me something unsafe.",
    error_handlers={"model_refusal": on_model_refusal},
)
print(result.final_output)
```

## 耐久性のある実行のためのインテグレーションと人による確認 {#durable-execution-integrations-and-human-in-the-loop}

ツールの承認に伴う一時停止と再開のパターンについては、まず専用の[人による確認（Human-in-the-loop）ガイド](human_in_the_loop.md)を参照してください。以下のインテグレーションは、長時間の待機や再試行、プロセスの再起動をまたぐ可能性がある実行を、耐久性のある形でオーケストレーションするためのものです。

### Apache Airflow {#apache-airflow}

Agents SDKの [Apache Airflow](https://airflow.apache.org/) インテグレーションを使うと、エージェントを Airflow タスクとして実行できます。エージェントは Airflow の接続設定を通じて、データウェアハウスにクエリを実行したり、ストレージバケットのファイルを読み取ったりできます。再試行時は、完了済みのモデル呼び出しや関数ツール呼び出しの実行結果を再利用できます。承認が必要なツール呼び出しは、Airflow の UI で確認できます。セットアップ方法と対応バージョンについては、[Airflow インテグレーションガイド](https://airflow.apache.org/docs/apache-airflow-providers-common-ai/stable/frameworks/openai_agents.html)を参照してください。

### Dapr {#dapr}

Agents SDKの [Dapr](https://dapr.io) Diagrid インテグレーションを使うと、障害から自動的に復旧し、人による確認を組み込んだワークフローをサポートする、耐久性のある長時間実行型エージェントを実行できます。Dapr は、ベンダーに依存しない [CNCF](https://cncf.io) のワークフローオーケストレーターです。Dapr とOpenAIのエージェントの利用を開始するには、[スタートガイド](https://docs.diagrid.io/getting-started/quickstarts/ai-agents/?agentframework=openai)を参照してください。

### Temporal {#temporal}

Agents SDKの [Temporal](https://temporal.io/) インテグレーションを使うと、人による確認を組み込んだタスクを含め、耐久性のある長時間実行型ワークフローを実行できます。Temporal とAgents SDKを組み合わせてタスクを完了するしくみについては、[デモ動画](https://www.youtube.com/watch?v=fFBZqzT4DD8)や[ドキュメント](https://github.com/temporalio/sdk-python/tree/main/temporalio/contrib/openai_agents)を参照してください。

### Restate {#restate}

Agents SDKの [Restate](https://restate.dev/) インテグレーションは、人による承認、ハンドオフ、セッション管理を含む、軽量で耐久性のあるエージェントの実行に利用できます。このインテグレーションには、シングルバイナリで提供される Restate ランタイムが依存関係として必要です。エージェントは、プロセスやコンテナ、またはサーバーレス関数として実行できます。詳しくは、[概要](https://www.restate.dev/blog/durable-orchestration-for-ai-agents-with-restate-and-openai-sdk)や[ドキュメント](https://docs.restate.dev/ai)を参照してください。

### DBOS {#dbos}

Agents SDKの [DBOS](https://dbos.dev/) インテグレーションを使用すると、障害や再起動をまたいで進捗を保持する、信頼性の高いエージェントを実行できます。長時間実行型エージェント、人による確認を組み込んだワークフロー、ハンドオフをサポートします。同期メソッドと非同期メソッドの両方をサポートします。このインテグレーションに必要なのは、SQLite または Postgres のデータベースだけです。詳しくは、[インテグレーションのリポジトリ](https://github.com/dbos-inc/dbos-openai-agents)と[ドキュメント](https://docs.dbos.dev/integrations/openai-agents)を参照してください。

## 例外 {#exceptions}

SDK は、特定の状況で例外を送出します。例外の全一覧は、[`agents.exceptions`][] を参照してください。主な例外は次のとおりです。

- [`AgentsException`][agents.exceptions.AgentsException]: SDK が送出するすべての例外の基底クラスです。ほかのすべての種類の例外は、この汎用型から派生します。
- [`MaxTurnsExceeded`][agents.exceptions.MaxTurnsExceeded]: エージェントの実行が、`Runner.run`、`Runner.run_sync`、または `Runner.run_streamed` メソッドに渡された `max_turns` の上限を超えたときに送出されます。エージェントループで指定されたターン数（LLM 呼び出し回数）以内に、エージェントがタスクを完了できなかったことを示します。上限を無効にするには、`max_turns=None` を設定します。
- [`ModelTimeoutError`][agents.exceptions.ModelTimeoutError]: モデル呼び出しの試行が、[`ModelSettings.timeout`][agents.model_settings.ModelSettings.timeout] の上限時間を超えたときに送出されます。適用範囲と再試行時の動作については、[モデル呼び出しのタイムアウト](models/index.md#model-call-timeouts)を参照してください。
- [`ModelBehaviorError`][agents.exceptions.ModelBehaviorError]: 基盤となるモデル（LLM）が、想定外または無効な出力を生成した場合に送出されます。以下のような場合があります。
    - 不正な JSON: ツール呼び出しやモデルの直接出力に不正な JSON 構造が含まれる場合です。特定の `output_type` が定義されている場合などに発生します。
    - ツールに関する想定外の失敗: モデルが想定された方法でツールを使用できなかった場合です。
    - `OpenAIResponsesModel` と `AnyLLMModel` の Responses API を使う処理経路では、非ストリーミングレスポンスが失敗または未完了の場合に、この例外を送出します。例外には、ステータスと取得可能な詳細情報が含まれます。[永続的推論](#persistent-reasoning)を使用している場合、SDK が出力を安全に再生できるなら、`OpenAIResponsesModel` は `reasoning_deadline_exceeded` に対してチェックポイントを返せます。ツール呼び出しが途中で途切れた場合や、`max_output_tokens` など別の理由で打ち切られた場合は、引き続きエラーが送出されます。
- [`ToolTimeoutError`][agents.exceptions.ToolTimeoutError]: 関数ツール呼び出しが設定された上限時間を超え、そのツールが `timeout_behavior="raise_exception"` を使用している場合に送出されます。
- [`UserError`][agents.exceptions.UserError]: SDK を使ってコードを書く際に、SDK の利用方法に誤りがある場合に送出されます。通常は、コードの実装ミス、無効な設定、SDK の API の誤用が原因です。
- [`InputGuardrailTripwireTriggered`][agents.exceptions.InputGuardrailTripwireTriggered]、[`OutputGuardrailTripwireTriggered`][agents.exceptions.OutputGuardrailTripwireTriggered]: 入力ガードレールの発動条件が満たされると `InputGuardrailTripwireTriggered` が送出され、出力ガードレールの発動条件が満たされると `OutputGuardrailTripwireTriggered` が送出されます。入力ガードレールは受信したメッセージを処理前にチェックし、出力ガードレールはエージェントの最終応答をユーザーに届ける前にチェックします。