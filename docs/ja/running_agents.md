---
search:
  exclude: true
---
# エージェントの実行

エージェントの実行には [`Runner`][agents.run.Runner] クラスを使用します。実行方法は 3 つあります。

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

上記 3 つの `Runner` メソッドのいずれかを呼び出す際は、開始エージェントと入力を渡します。入力には次のいずれかを指定できます。

- 文字列（ユーザーメッセージとして扱われます）。
- OpenAI Responses API 形式の入力項目のリスト。
- 一時停止した実行や、`cancel(mode="after_turn")` で停止した実行を再開する場合は、[`RunState`][agents.run_state.RunState]。この状態には、[再開後の次回モデル呼び出し用に準備した入力](results.md#add-input-before-resuming)も保持できます。

その後、Runner は次のループを実行します。

1. 現在の入力を使って、現在のエージェントのLLM を呼び出します。
2. LLM が出力を生成します。
    1. Runner がLLM の出力を最終出力と判定した場合、ループを終了し、実行結果を返します。
    2. LLM がハンドオフを要求した場合、現在のエージェントと入力を更新し、ループを繰り返します。
    3. LLM がツール呼び出しを出力した場合、それらを実行して実行結果を追加し、ループを繰り返します。
3. 次のターンで `max_turns` を超える場合、Runner は [`MaxTurnsExceeded`][agents.exceptions.MaxTurnsExceeded] を発生させます。[完了済みの処理を確認する](#inspect-completed-work-after-a-turn-limit)ことも、`max_turns=None` を渡してこの上限を無効にすることもできます。

!!! note

    LLM の出力が「最終出力」と見なされるのは、出力が所定の型のテキストであり、ツール呼び出しが含まれていない場合です。

### ストリーミング {#streaming}

ストリーミングを使うと、LLM の実行中にストリーミングイベントも受信できます。ストリームが終了すると、[`RunResultStreaming`][agents.result.RunResultStreaming] に、新しく生成されたすべての出力を含む実行情報が格納されます。ストリーミングイベントを取得するには `.stream_events()` を呼び出します。詳しくは、[ストリーミングガイド](streaming.md)を参照してください。

#### Responses WebSocket トランスポート（オプションのヘルパー） {#responses-websocket-transport-optional-helper}

OpenAI Responses の WebSocket トランスポートを有効にしても、通常の `Runner` API をそのまま使用できます。接続を再利用するには WebSocket セッションヘルパーを推奨しますが、必須ではありません。

これは WebSocket トランスポートを使用する Responses API であり、[Realtime API](realtime/guide.md) ではありません。

トランスポートの選択ルールや、具体的なモデルオブジェクトやカスタムプロバイダーを使う場合の注意点については、[モデル](models/index.md#responses-websocket-transport)を参照してください。

##### パターン 1: セッションヘルパーを使用しない場合（利用可能） {#pattern-1-no-session-helper-works}

WebSocket トランスポートだけを使い、共有プロバイダーやセッションをSDK に管理させる必要がない場合は、このパターンを使用します。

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

このパターンは単発の実行に適しています。`Runner.run()` / `Runner.run_streamed()` を繰り返し呼び出す場合、同じ `RunConfig` またはプロバイダーインスタンスを手動で再利用しない限り、実行ごとに再接続が発生することがあります。

Runner がモデルプロバイダーを所有するのは、`run_config` を省略した場合、または `dict` ベースの設定で `model_provider` を省略した場合に限ります。Runner は、非ストリーミングの実行から戻った後、またはストリーミング実行の処理が確定した後に、暗黙的に作成したプロバイダーを閉じます。エラーやキャンセルの場合も同様です。`RunConfig` インスタンス、または `model_provider` を含む `dict` を渡した場合、そのプロバイダーはアプリケーションが所有します。Runner は再利用できるようにプロバイダーを閉じないため、最終的にアプリケーションがその `aclose()` メソッドを呼び出す必要があります。

##### パターン 2: `responses_websocket_session()` の使用（複数ターンでの再利用に推奨） {#pattern-2-use-responses_websocket_session-recommended-for-multi-turn-reuse}

WebSocket 対応のプロバイダーと `RunConfig` を複数の実行で共有するには、[`responses_websocket_session()`][agents.responses_websocket_session] を使用します。同じ `run_config` を継承する、エージェントをツールとして使うネストされた呼び出しも対象です。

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

コンテキストを抜ける前に、ストリーミングの実行結果を最後まで読み取ってください。WebSocket リクエストが処理中のままコンテキストを抜けると、共有接続が強制的に閉じられることがあります。

サービスは WebSocket 接続ごとに一度に 1 件のレスポンスを処理し、接続時間の上限は 60 分です。ヘルパーは接続を再利用しますが、これらの制約はなくなりません。再接続後、`store=False` や ZDR を利用するフローでは、キャッシュされていない `previous_response_id` を復元できません。入力コンテキスト全体を渡して新しいチェーンを開始するか、ローカルで管理しているセッション状態からチェーンを再構築してください。復旧時の動作の詳細は、[Responses WebSocket トランスポートに関する注意事項](models/index.md#responses-websocket-transport)を参照してください。

推論に時間がかかるターンで WebSocket のキープアライブがタイムアウトする場合は、`ping_timeout` を増やすか、`ping_timeout=None` を設定してハートビートのタイムアウトを無効にしてください。WebSocket の低レイテンシーよりも信頼性が重要な実行には、HTTP/SSE トランスポートを使用してください。

### 実行設定 {#run-config}

`run_config` パラメーターを使用すると、エージェントの実行全体に適用される設定を指定できます。

#### 主な実行設定のカテゴリー {#common-run-config-categories}

各エージェントの定義を変更せずに 1 回の実行だけ動作を上書きするには、`RunConfig` を使用します。

##### モデル、プロバイダー、セッションのデフォルト設定 {#model-provider-and-session-defaults}

- [`model`][agents.run.RunConfig.model]: 各エージェントの `model` に関係なく、実行全体で使用するLLM モデルを設定できます。
- [`model_provider`][agents.run.RunConfig.model_provider]: モデル名の解決に使用するモデルプロバイダーです。デフォルトはOpenAIです。
- [`model_settings`][agents.run.RunConfig.model_settings]: エージェント固有の設定を上書きします。たとえば、実行全体に適用する `temperature` や `top_p` を設定できます。
- [`session_settings`][agents.run.RunConfig.session_settings]: 実行中に履歴を取得する際に、セッションレベルのデフォルト設定（例: `SessionSettings(limit=...)`）を上書きします。
- [`session_input_callback`][agents.run.RunConfig.session_input_callback]: セッションを使用する場合に、`Runner` の各実行前に、新しいユーザー入力をセッション履歴とどのように結合するかをカスタマイズします。コールバックは同期でも非同期でも構いません。

##### ガードレール、ハンドオフ、モデル入力の調整 {#guardrails-handoffs-and-model-input-shaping}

- [`input_guardrails`][agents.run.RunConfig.input_guardrails]、[`output_guardrails`][agents.run.RunConfig.output_guardrails]: すべての実行に適用する入力ガードレールまたは出力ガードレールのリストです。
- [`run_handoff_input_guardrails`][agents.run.RunConfig.run_handoff_input_guardrails]（デフォルトは `False`）: 各ハンドオフ後、引き継ぎ先のエージェントが最初にモデルを呼び出す前に、そのエージェントの入力ガードレールの処理が完了するまで待機します。履歴と再開に関する要件については、[ハンドオフ後の入力ガードレール](guardrails.md#input-guardrails-after-a-handoff)を参照してください。
- [`handoff_input_filter`][agents.run.RunConfig.handoff_input_filter]: 個別に入力フィルターが指定されていないすべてのハンドオフに適用する共通の入力フィルターです。入力フィルターを使用すると、新しいエージェントに送信する入力を編集できます。詳しくは、[`Handoff.input_filter`][agents.handoffs.Handoff.input_filter] のドキュメントを参照してください。
- [`nest_handoff_history`][agents.run.RunConfig.nest_handoff_history]: オプトインのベータ機能です。次のエージェントを呼び出す前に、要約可能な履歴を順序付きのアシスタント要約セグメントに圧縮します。その際、情報を欠落させずに保持するメッセージ項目は元の位置に残します。ネストされたハンドオフが安定するまでは、この機能はデフォルトで無効です。有効にするには `True` を設定し、未加工の会話記録をそのまま渡すには `False` のままにします。セッション、`RunState`、および `RunResult.to_input_list()` は、SDK のデフォルトのネストされた履歴にすでに含まれている同一のメッセージ項目を重複して追加しません。ただし、内容が同じでも別々に送信されたメッセージは保持します。設定を渡さない場合、すべての [Runner メソッド][agents.run.Runner]が自動的に `RunConfig` を作成するため、クイックスタートやコード例でもデフォルトでは無効のままです。また、明示的に指定した [`Handoff.input_filter`][agents.handoffs.Handoff.input_filter] コールバックは引き続き優先されます。個別のハンドオフでは、[`Handoff.nest_handoff_history`][agents.handoffs.Handoff.nest_handoff_history] を使ってこの設定を上書きできます。
- [`handoff_history_mapper`][agents.run.RunConfig.handoff_history_mapper]: `nest_handoff_history` を有効にしたときに、正規化された会話記録（履歴とハンドオフ項目）を受け取るオプションの呼び出し可能オブジェクトです。このオブジェクトは、次のエージェントにそのまま転送する入力項目のリストを返す必要があります。これにより、ハンドオフフィルター全体を記述せずに、組み込みの順序付き要約セグメントを置き換えられます。
- [`call_model_input_filter`][agents.run.RunConfig.call_model_input_filter]: モデルを呼び出す直前に、準備済みのモデル入力（instructions と入力項目）を編集するためのフックです。たとえば、履歴の一部を削除したり、システムプロンプトを挿入したりできます。
- [`reasoning_item_id_policy`][agents.run.RunConfig.reasoning_item_id_policy]: Runner が以前の出力を次のターンのモデル入力に変換する際、推論項目 ID を保持するか省略するかを制御します。

##### トレーシングとオブザーバビリティ {#tracing-and-observability}

- [`tracing_disabled`][agents.run.RunConfig.tracing_disabled]: 実行全体の[トレーシング](tracing.md)を無効にできます。
- [`tracing`][agents.run.RunConfig.tracing]: [`TracingConfig`][agents.tracing.TracingConfig] を渡して、実行ごとのトレーシング用 API キーなど、トレースのエクスポート設定を上書きします。
- [`trace_include_sensitive_data`][agents.run.RunConfig.trace_include_sensitive_data]: LLM やツール呼び出しの入出力など、機密性の高い可能性があるデータをトレースに含めるかどうかを設定します。
- [`workflow_name`][agents.run.RunConfig.workflow_name]、[`trace_id`][agents.run.RunConfig.trace_id]、[`group_id`][agents.run.RunConfig.group_id]: 実行のトレーシングに使用するワークフロー名、トレース ID、トレースグループ ID を設定します。少なくとも `workflow_name` を設定することを推奨します。グループ ID はオプションのフィールドで、複数の実行にまたがるトレースを関連付けるために使います。
- [`trace_metadata`][agents.run.RunConfig.trace_metadata]: すべてのトレースに含めるメタデータです。

##### ツールの実行、承認、エラー時の動作 {#tool-execution-approval-and-tool-error-behavior}

- [`tool_execution`][agents.run.RunConfig.tool_execution]: ローカルツール呼び出しをSDK がどのように実行するかを設定します。たとえば、ローカルの関数ツール呼び出しの同時実行数を制限できます。
- [`tool_not_found_behavior`][agents.run.RunConfig.tool_not_found_behavior]: モデルが出力した関数ツール呼び出しのツール名が、現在のエージェントで使用できるどの関数ツールにも一致しない場合の動作を設定します。デフォルトでは `ModelBehaviorError` を発生させます。設定を変更すると、代わりにモデルにエラー出力を返せます。
- [`tool_name_collision_policy`][agents.run.RunConfig.tool_name_collision_policy]: 名前空間のない関数ツールとハンドオフの名前が衝突した場合の動作を設定します。デフォルトの `"warn"` では、対処方法を示す警告をログに記録し、その時点で呼び出し先として選ばれたものだけを公開します。`"error"` では、モデルを呼び出す前に `UserError` を発生させます。名前空間付きツールと遅延読み込みツールに対する厳格な検証は変わりません。
- [`tool_error_formatter`][agents.run.RunConfig.tool_error_formatter]: 承認の却下や、ツールが見つからない場合にオプトイン設定で返す出力など、モデルに提示するツールエラーメッセージをカスタマイズします。

ネストされたハンドオフは、オプトインのベータ機能として利用できます。順序を保った会話記録の圧縮を有効にするには `RunConfig(nest_handoff_history=True)` を渡します。特定のハンドオフで有効にするには `handoff(..., nest_handoff_history=True)` を設定します。組み込みのマッパーは、会話記録全体を 1 つのメッセージにまとめるのではなく、情報を欠落させずに保持するメッセージ項目の前後に、生成したアシスタント要約セグメントを配置します。未加工の会話記録を保持する場合（デフォルト）は、フラグを設定しないか、必要な形で会話を転送する `handoff_input_filter`（または `handoff_history_mapper`）を指定してください。カスタムマッパーを作成せずに、生成される要約セグメントを囲むテキストを変更するには、[`set_conversation_history_wrappers`][agents.handoffs.set_conversation_history_wrappers] を呼び出します（デフォルトに戻すには [`reset_conversation_history_wrappers`][agents.handoffs.reset_conversation_history_wrappers] を呼び出します）。

#### 実行設定の詳細 {#run-config-details}

##### `tool_execution` {#tool_execution}

実行ごとにローカルの関数ツールの同時実行数を制限するなど、ローカルの関数ツールに対するSDK 側の動作を設定するには、`tool_execution` を使用します。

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

`max_function_tool_concurrency=None` を指定すると、デフォルトの動作が維持されます。モデルが 1 ターンで複数の関数ツール呼び出しを出力すると、SDK は出力されたローカルの関数ツール呼び出しをすべて開始します。整数値を設定すると、同時に実行するローカルの関数ツール呼び出しの数に上限を設けられます。

これは、プロバイダー側の [`ModelSettings.parallel_tool_calls`][agents.model_settings.ModelSettings.parallel_tool_calls] とは別の設定です。`parallel_tool_calls` は、モデルが 1 回のレスポンスで複数のツール呼び出しを出力できるかどうかを制御します。`tool_execution.max_function_tool_concurrency` は、モデルが出力したローカルの関数ツール呼び出しをSDK がどのように実行するかを制御します。

`pre_approval_tool_input_guardrails=False` を指定すると、デフォルトの承認フローが維持されます。関数ツールに承認が必要な場合、まず実行を一時停止し、承認後の実行直前にのみツールの入力ガードレールを実行します。承認待ちの中断が通知される前に関数ツールの入力ガードレールを実行するには、`True` を設定します。この承認前チェックを通過した呼び出しにも、承認後に同じ入力ガードレールが再度適用されるため、時間の経過に影響される条件は実行前に再検証されます。

##### `tool_not_found_behavior` {#tool_not_found_behavior}

デフォルトでは、モデルが出力した関数ツール呼び出しが、現在のエージェントで使用できるどの関数ツールにも一致しない場合、Runner は `ModelBehaviorError` を発生させます。

実行を継続できるようにするには、`tool_not_found_behavior="return_error_to_model"` を設定します。このモードでは、SDK が解決できなかったツール呼び出しに対して `function_call_output` を追加し、モデルを再度呼び出します。これにより、モデルは利用可能なツールを選ぶか、そのツールを使わずに回答できます。

```python
from agents import Agent, RunConfig, Runner

agent = Agent(name="Assistant", tools=[...])

result = await Runner.run(
    agent,
    "Handle this request with the available tools.",
    run_config=RunConfig(tool_not_found_behavior="return_error_to_model"),
)
```

現在、このオプションはツール名を解決できなかった関数ツール呼び出しにのみ適用されます。その他の無効なツールペイロードに対するエラー処理は、従来どおりです。

##### `tool_error_formatter` {#tool_error_formatter}

SDK がモデルに提示するツールエラー出力を生成する際に、返すメッセージをカスタマイズするには、`tool_error_formatter` を使用します。

フォーマッターは、以下の項目を持つ [`ToolErrorFormatterArgs`][agents.run_config.ToolErrorFormatterArgs] を受け取ります。

- `kind`: `"approval_rejected"` や `"tool_not_found"` などのエラーカテゴリー。
- `tool_type`: ツールのランタイム（`"function"`、`"computer"`、`"shell"`、`"apply_patch"`、または `"custom"`）。
- `tool_name`: ツール名。
- `call_id`: ツール呼び出し ID。
- `default_message`: SDK がモデルに提示するデフォルトのメッセージ。
- `run_context`: 現在の実行コンテキストラッパー。

メッセージを置き換えるには文字列を返します。SDK のデフォルトを使用するには `None` を返します。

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

`reasoning_item_id_policy` は、Runner が履歴を引き継ぐ際（たとえば、`RunResult.to_input_list()` を使用する場合やセッションを使って実行する場合）に、推論項目を次のターンのモデル入力にどう変換するかを制御します。

- `None` または `"preserve"`（デフォルト）: 推論項目 ID を保持します。
- `"omit"`: 生成される次のターンの入力から推論項目 ID を削除します。

`"omit"` は主に、推論項目に `id` を付けて送信したものの、その直後に必要な項目（例: `Item 'rs_...' of type 'reasoning' was provided without its required following item.`）がない場合に発生する Responses API の 400 エラーを回避するためのオプトイン設定として使用します。

このエラーは、複数ターンにわたるエージェントの実行で、SDK が以前の出力から後続の入力を組み立てるときに発生することがあります。セッションへの永続化、サーバー管理の会話で差分を送信する場合、ストリーミングと非ストリーミングの後続ターン、実行の再開などで、推論項目 ID が保持されており、プロバイダーがその ID と対応する後続項目をセットで送信するよう要求する場合に発生します。

`reasoning_item_id_policy="omit"` を設定すると、推論の内容を保持したまま推論項目の `id` が削除されます。これにより、SDK が生成する後続の入力で、API が要求するこの条件に違反することを防げます。

適用範囲に関する注意事項:

- SDK が後続の入力を組み立てる際に生成または転送する推論項目のみが対象です。
- ユーザーが指定した初回の入力項目は書き換えません。
- このポリシーの適用後も、`call_model_input_filter` で意図的に推論 ID を再追加できます。

## 状態と会話の管理 {#state-and-conversation-management}

### メモリ戦略の選択 {#choose-a-memory-strategy}

次のターンに状態を引き継ぐには、主に 4 つの方法があります。

| 戦略 | 状態の保存先 | 適した用途 | 次のターンで渡すもの |
| --- | --- | --- | --- |
| `result.to_input_list()` | アプリのメモリ | 任意のプロバイダーを使い、送信する履歴を自分で選ぶ小規模なチャットループ | `result.to_input_list()` から取得したリストと次のユーザーメッセージ |
| `session` | アプリ側のストレージとSDK | チャット状態の永続化、再開可能な実行、カスタムストア | 同じ `session` インスタンス、または同じストアを参照する別のインスタンス |
| `conversation_id` | OpenAI Conversations API | ワーカー間やサービス間で共有する、名前付きのサーバー側会話 | 同じ `conversation_id` と新しいユーザーターンの入力のみ |
| `previous_response_id` | OpenAI Responses API | 会話リソースを作成せずに、サーバー側で軽量に会話を継続 | `result.last_response_id` と新しいユーザーターンの入力のみ |

`result.to_input_list()` と `session` はクライアント側で管理します。`conversation_id` と `previous_response_id` はOpenAIが管理し、OpenAI Responses API を使用している場合にのみ適用されます。ほとんどのアプリケーションでは、会話ごとに永続化の方法を 1 つ選んでください。クライアント管理の履歴とOpenAI管理の状態を併用すると、両者の整合を明示的に取らない限り、コンテキストが重複する可能性があります。

!!! note

    同一の実行で、セッションの永続化とサーバー管理の会話設定
    （`conversation_id`、`previous_response_id`、または `auto_previous_response_id`）を併用することはできません。
    呼び出しごとにいずれか一方を選んでください。

### 会話とチャットスレッド {#conversationschat-threads}

いずれの実行メソッドでも、1 回の呼び出しで 1 つ以上のエージェントが動作し、それに伴ってLLM が 1 回以上呼び出されることがありますが、チャット会話では論理的に 1 ターンに相当します。たとえば、次のようになります。

1. ユーザーのターン: ユーザーがテキストを入力します。
2. Runner の実行: 最初のエージェントがLLM を呼び出してツールを実行し、2 番目のエージェントにハンドオフします。2 番目のエージェントはさらにツールを実行し、出力を生成します。

エージェントの実行が終わったら、ユーザーに何を表示するかを選べます。たとえば、エージェントが生成したすべての新規項目を表示することも、最終出力だけを表示することもできます。どちらの場合も、ユーザーが続けて質問すれば、実行メソッドをもう一度呼び出せます。

#### 手動での会話管理 {#manual-conversation-management}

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

以前のツール呼び出しは、エージェントが要求した内容の記録として扱ってください。`to_input_list()` は、関数呼び出しの `id` を保持できます。Responses API がその項目を保存している場合、ID を使って元の呼び出しを取得できます。ローカルコピーの `arguments` を編集しても、保存済みの呼び出しは更新されません。

たとえば、ツールが数量を 1 とした注文フォームを表示したとします。ユーザーは数量を 3 に変更してフォームを送信しました。この場合は、[新しい情報を追加する](https://developers.openai.com/api/docs/guides/keep-prefix-unchanged)際に、ユーザーメッセージとして追加してください。この例では、フォームを表示した実行の `agent` と `result` を使用します。

```python
from agents import Runner

history = result.to_input_list()
history.append({"role": "user", "content": "I changed the quantity to 3."})
result = await Runner.run(agent, history)
```

[セッション](sessions/index.md)を使用する場合は、新しいメッセージと同じセッションだけを Runner に渡します。

#### セッションによる会話の自動管理 {#automatic-conversation-management-with-sessions}

より簡単な方法として、[セッション](sessions/index.md)を使うと、`.to_input_list()` を手動で呼び出さなくても会話履歴を自動で管理できます。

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

セッションは次の処理を自動で行います。

- 各実行の前に会話履歴を取得します
- 各実行の後に新しいメッセージを保存します
- セッション ID ごとに会話を分けて管理します

詳しくは、[セッションのドキュメント](sessions/index.md)を参照してください。


#### サーバー管理の会話 {#server-managed-conversations}

`to_input_list()` や `Sessions` を使って会話状態をローカルで管理する代わりに、OpenAIの会話状態管理機能を使ってサーバー側で管理することもできます。これにより、過去のメッセージを毎回すべて再送せずに会話履歴を保持できます。以下のどちらのサーバー管理方式でも、リクエストごとに新しいターンの入力だけを渡し、保存済みの ID を再利用します。詳しくは、[OpenAIの会話状態管理ガイド](https://platform.openai.com/docs/guides/conversation-state?api-mode=responses)を参照してください。

OpenAIでは、ターンをまたいで状態を追跡する方法を 2 つ提供しています。

##### 1. `conversation_id` の使用 {#1-using-conversation_id}

まずOpenAI Conversations API を使って会話を作成し、以降の呼び出しでその ID を再利用します。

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

##### 2. `previous_response_id` の使用 {#2-using-previous_response_id}

もう 1 つの方法は、 **レスポンスのチェーン化** です。各ターンを、直前のターンのレスポンス ID に明示的に関連付けます。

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

承認のために実行を一時停止し、[`RunState`][agents.run_state.RunState] から再開する場合、SDK は保存済みの `conversation_id` / `previous_response_id` / `auto_previous_response_id` の設定を保持します。そのため、再開したターンは同じサーバー管理の会話内で継続します。

`conversation_id` と `previous_response_id` は同時に使用できません。システム間で共有できる名前付きの会話リソースが必要な場合は、`conversation_id` を使用します。Responses API でターン間の会話を継続するための最も軽量な仕組みが必要な場合は、`previous_response_id` を使用します。

!!! note

    SDK は `conversation_locked` エラーが発生すると、バックオフを適用して自動的に再試行します。サーバー管理の
    会話で実行する場合、SDK は再試行前に内部の会話トラッカーの入力を元に戻し、
    準備済みの同じ項目を問題なく再送できるようにします。

    ローカルセッションを使用する実行（`conversation_id`、
    `previous_response_id`、または `auto_previous_response_id` とは併用できません）では、再試行後の履歴項目の重複を減らすため、
    SDK は直近に永続化した入力項目のロールバックも可能な範囲で試みます。

    この互換性維持のための再試行は、`ModelSettings.retry` を設定していない場合でも行われます。
    モデルリクエストに対するより広範なオプトインの再試行については、[Runner が管理する再試行](models/index.md#runner-managed-retries)を参照してください。

## フックとカスタマイズ {#hooks-and-customization}

### モデル呼び出し時の入力フィルター {#call-model-input-filter}

モデルを呼び出す直前にモデル入力を編集するには、`call_model_input_filter` を使用します。このフックは、現在のエージェント、コンテキスト、結合済みの入力項目（セッション履歴がある場合はそれも含みます）を受け取り、新しい `ModelInputData` を返します。

戻り値は [`ModelInputData`][agents.run.ModelInputData] オブジェクトでなければなりません。その `input` フィールドは必須で、入力項目のリストである必要があります。それ以外の形式で返すと、`UserError` が発生します。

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

このコード例では、他の種類の項目を含む履歴は変更しません。ツール呼び出しとその出力を含む履歴を切り詰めると、呼び出しが削除されて出力だけが残ることがあります。そのような履歴をフィルタリングする場合は、各呼び出しとその出力をセットで残し、[必要な推論項目](https://developers.openai.com/api/docs/guides/reasoning#keeping-reasoning-items-in-context)も保持してください。

Runner は準備済みの入力リストのコピーをフックに渡します。そのため、呼び出し元の元のリストを直接変更することなく、項目を削除、置換、並べ替えできます。

セッションを使用している場合、`call_model_input_filter` は、セッション履歴が読み込まれ、現在のターンの入力と結合された後に実行されます。それより前に行われる結合処理自体をカスタマイズするには、[`session_input_callback`][agents.run.RunConfig.session_input_callback] を使用します。

`conversation_id`、`previous_response_id`、または `auto_previous_response_id` を使ってOpenAIのサーバー管理の会話状態を利用している場合、フックは次回の Responses API 呼び出し用に準備されたペイロードに対して実行されます。そのペイロードには、それ以前の履歴全体ではなく、新しいターンの差分だけが含まれていることがあります。サーバー管理の会話の継続では、フックが返した項目だけが送信済みとしてマークされます。

機密データの削除、長い履歴の短縮、システムレベルの追加指示の挿入を行うには、`run_config` を使って実行ごとにフックを設定します。

## エラーと復旧 {#errors-and-recovery}

### 繰り返し実行した場合のイベントループエラー {#event-loop-errors-in-repeated-runs}

実行が `Event loop is closed` または `bound to a different event loop` で失敗する場合、HTTP クライアントが別のループの接続を再利用した可能性があります。サーバーはすでにリクエストを処理している場合があるため、再試行する前に結果を確認してください。

可能であれば、`asyncio.run()` を 1 回だけ呼び出し、そのループ上でプロンプトごとに `await Runner.run(...)` を使用します。

ワーカーごとに別のループが必要な場合は、各ループでOpenAIクライアントを作成し、使用後に閉じてください。このコード例では HTTP を使用し、環境から `OPENAI_API_KEY` を読み取ります。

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

同期ワーカーからヘルパーを呼び出します。

```python
def run_worker(prompt):
    return asyncio.run(run_batch([prompt]))
```

非同期ワーカーでは `await run_batch(prompts)` を使用します。ストリーミングの場合は、クライアントを閉じる前にストリームを最後まで読み取ってください。

`RunConfig.model_provider` はモデル名を解決します。`OpenAIResponsesModel` インスタンスを渡す場合は、`async with` ブロック内で作成し、同じクライアントを渡してください。プロバイダーは既存のモデルのクライアントを置き換えることはできません。

### ターン数の上限に達した後の完了済み処理の確認 {#inspect-completed-work-after-a-turn-limit}

1 回のモデルターンで複数のツールが要求されることがあります。エージェントが回答する前にターン数の上限に達しても、ツールの処理は完了している場合があります。再試行する前に、どのアクションがすでに実行されたかを確認してください。たとえば、エージェントから完了の報告がなくても、ツールがメールを送信している可能性があります。

`MaxTurnsExceeded` を捕捉し、`exc.run_data` の[実行詳細][agents.exceptions.RunErrorDetails]を確認します。`input` フィールドには実行時の入力が含まれます。`new_items` リストには、ツール呼び出しとその実行結果など、Runner が収集した項目が含まれます。このコード例では、設定済みの `agent` を使用し、このリストに格納された出力を抽出します。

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

ストリーミング実行では、`result.stream_events()` を反復処理する `async for` ループの外側で例外を捕捉してください。例外の発生後に `result.new_items` を確認することもできます。[セッション](sessions/index.md)を使用している場合は、`await session.get_items()` を呼び出して保存された履歴を読み取ります。同じ項目をセッションに再度追加しないでください。

エージェントがターン数の上限に達したときに代替の回答を返すには、[`"max_turns"` エラーハンドラー](#error-handlers)を使用します。

### エラーハンドラー {#error-handlers}

すべての `Runner` のエントリーポイントは、エラーの種類をキーとする辞書 `error_handlers` を受け取ります。サポートされているキーは `"max_turns"`、`"model_refusal"`、`"invalid_final_output"` です。該当するエラーで実行を終了する代わりに、指定した最終出力を返したい場合に使用します。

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

モデルメッセージがエージェントの構造化された `output_type` に対する検証に失敗した場合や、モデルが構造化された最終メッセージを返さない場合は、`"invalid_final_output"` を使用します。ハンドラーはアプリケーション固有の代替出力を返せます。SDK はその出力を同じ `output_type` に対して検証します。この処理ではモデル呼び出しを再試行せず、ツールの副作用も再実行しません。`None` を返すと復旧処理は行われません。代替出力がない場合、空ではないレスポンスの検証に失敗すると引き続き `ModelBehaviorError` が発生し、構造化レスポンスが空の場合は従来どおり次のターンに進みます。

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

`RunErrorHandlerResult.include_in_history` のデフォルトは `True` です。ターン数の上限に対するハンドラーでは、この設定により、生成した代替出力が会話履歴に追加され、設定済みのセッションに永続化されます。代替出力を呼び出し元に返しつつ、実行結果の履歴やセッションストレージには追加しない場合は、`include_in_history=False` を設定します。

モデルが応答を拒否したときに、`ModelRefusalError` で実行を終了する代わりにアプリケーション固有の代替出力を返すには、`"model_refusal"` を使用します。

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

## 耐久性のある実行のための統合とヒューマンインザループ {#durable-execution-integrations-and-human-in-the-loop}

ツールの承認に伴う一時停止と再開のパターンについては、まず[ヒューマンインザループガイド](human_in_the_loop.md)を参照してください。以下の統合は、長時間の待機や再試行、プロセスの再起動をまたぐ可能性がある実行を、耐久性のある形でオーケストレーションするためのものです。

### Apache Airflow {#apache-airflow}

Agents SDK の [Apache Airflow](https://airflow.apache.org/) 統合を使うと、エージェントを Airflow のタスクとして実行できます。エージェントは Airflow の接続を通じて、データウェアハウスへのクエリやストレージバケットからのファイルの読み取りを行えます。再試行時には、完了済みのモデル呼び出しや関数ツール呼び出しの実行結果を再利用できます。承認が必要なツール呼び出しは、Airflow UI で確認できます。セットアップ方法とサポート対象のバージョンについては、[Airflow 統合ガイド](https://airflow.apache.org/docs/apache-airflow-providers-common-ai/stable/frameworks/openai_agents.html)を参照してください。

### Dapr {#dapr}

Agents SDK と [Dapr](https://dapr.io) の Diagrid 統合を使うと、障害から自動で復旧し、ヒューマンインザループのワークフローをサポートする、耐久性のある長時間実行エージェントを動かせます。Dapr は、ベンダーに依存しない [CNCF](https://cncf.io) のワークフローオーケストレーターです。Dapr とOpenAIのエージェントを使い始めるには、[こちら](https://docs.diagrid.io/getting-started/quickstarts/ai-agents/?agentframework=openai)を参照してください。

### Temporal {#temporal}

Agents SDK の [Temporal](https://temporal.io/) 統合を使うと、人による確認や操作を含むタスクに対応した、耐久性のある長時間実行ワークフローを実行できます。[こちらの動画](https://www.youtube.com/watch?v=fFBZqzT4DD8)で、Temporal とAgents SDK を組み合わせて長時間実行のタスクを完了するデモをご覧いただけます。[ドキュメントはこちら](https://github.com/temporalio/sdk-python/tree/main/temporalio/contrib/openai_agents)です。 

### Restate {#restate}

Agents SDK の [Restate](https://restate.dev/) 統合を使うと、人による承認、ハンドオフ、セッション管理を含む、軽量で耐久性のあるエージェントを構築できます。この統合は、単一バイナリで配布される Restate のランタイムに依存します。エージェントは、プロセスやコンテナ、またはサーバーレス関数として実行できます。詳しくは、[概要](https://www.restate.dev/blog/durable-orchestration-for-ai-agents-with-restate-and-openai-sdk)または[ドキュメント](https://docs.restate.dev/ai)を参照してください。

### DBOS {#dbos}

Agents SDK の [DBOS](https://dbos.dev/) 統合を使うと、障害や再起動をまたいで進行状況を保持する、信頼性の高いエージェントを実行できます。この統合は、長時間実行エージェント、ヒューマンインザループのワークフロー、ハンドオフをサポートします。同期メソッドと非同期メソッドの両方に対応しています。必要なのは SQLite または Postgres のデータベースだけです。詳しくは、[統合のリポジトリ](https://github.com/dbos-inc/dbos-openai-agents)と[ドキュメント](https://docs.dbos.dev/integrations/openai-agents)を参照してください。

## 例外 {#exceptions}

SDK は特定の状況で例外を発生させます。完全な一覧は [`agents.exceptions`][] を参照してください。主な例外は次のとおりです。

- [`AgentsException`][agents.exceptions.AgentsException]: SDK が発生させるすべての例外の基底クラスです。個別の例外はすべてこの汎用クラスを継承します。
- [`MaxTurnsExceeded`][agents.exceptions.MaxTurnsExceeded]: エージェントの実行が、`max_turns` として `Runner.run`、`Runner.run_sync`、または `Runner.run_streamed` メソッドに渡した上限を超えたときに発生します。指定されたエージェントループのターン数（LLM 呼び出し回数）以内にタスクを完了できなかったことを示します。上限を無効にするには `max_turns=None` を設定します。
- [`ModelTimeoutError`][agents.exceptions.ModelTimeoutError]: モデル呼び出しの試行が [`ModelSettings.timeout`][agents.model_settings.ModelSettings.timeout] を超えたときに発生します。適用範囲と再試行の動作については、[モデル呼び出しのタイムアウト](models/index.md#model-call-timeouts)を参照してください。
- [`ModelBehaviorError`][agents.exceptions.ModelBehaviorError]: 基盤となるモデル（LLM）が予期しない出力や無効な出力を生成したときに発生します。たとえば、次の場合が該当します。
    - 不正な JSON: モデルがツール呼び出しや直接の出力に対して不正な JSON 構造を生成した場合です。特に、特定の `output_type` が定義されている場合が該当します。
    - ツールに関する予期しない失敗: モデルが想定どおりにツールを使用できなかった場合です。
    - 非ストリーミングの Responses 呼び出しの失敗または未完了: `OpenAIResponsesModel` と、`AnyLLMModel` 内の Responses API を使用する処理は、返されたレスポンスの最終ステータスが `failed` または `incomplete` の場合に、この例外を発生させます。この例外には、最終ステータスと、レスポンスから取得できるエラーまたは未完了の詳細が含まれます。
- [`ToolTimeoutError`][agents.exceptions.ToolTimeoutError]: 関数ツール呼び出しが設定されたタイムアウトを超え、そのツールが `timeout_behavior="raise_exception"` を使用している場合に発生します。
- [`UserError`][agents.exceptions.UserError]: SDK を使用するコードの作成者が誤りを犯した場合に発生します。通常は、コードの実装ミス、無効な設定、SDK の API の誤用が原因です。
- [`InputGuardrailTripwireTriggered`][agents.exceptions.InputGuardrailTripwireTriggered]、[`OutputGuardrailTripwireTriggered`][agents.exceptions.OutputGuardrailTripwireTriggered]: 入力ガードレールの条件が満たされると `InputGuardrailTripwireTriggered` が発生し、出力ガードレールの条件が満たされると `OutputGuardrailTripwireTriggered` が発生します。入力ガードレールは受信メッセージを処理前にチェックし、出力ガードレールはエージェントの最終応答をユーザーに返す前にチェックします。