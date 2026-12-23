---
search:
  exclude: true
---
# 使用量

SDK は、1 回の実行に含まれる複数のモデル呼び出しにわたってトークン使用量を追跡します。使用量の監視やコストの見積もりには `result.context_wrapper.usage` を使用します。

## 追跡対象 {#what-is-tracked}

- **requests**: LLM API の呼び出し回数
- **input_tokens**: 送信した入力トークンの合計
- **output_tokens**: 受信した出力トークンの合計
- **total_tokens**: 入力トークンと出力トークンの合計
- **request_usage_entries**: リクエストごとの使用量の内訳のリスト
- **details**:
  - `input_tokens_details.cached_tokens`
  - `input_tokens_details.cache_write_tokens`
  - `output_tokens_details.reasoning_tokens`

失敗したモデルターンの使用量も、これらの合計に含まれることがあります。たとえば、モデルが最後の試行の使用量を報告した後にストリーミング中のターンが `ModelBehaviorError` で終了した場合、`requests` にはランナーによる再試行も含まれます。トークンの合計には、報告された使用量のみが含まれます。試行が使用量を報告せずに失敗した場合、SDK ではその試行で消費されたトークン数を把握できません。

`result.stream_events()` で接続エラーが発生した場合は、実行の集計値を不完全なものとして扱ってください。SDK では、最後のリクエストとそのトークンが集計値や `request_usage_entries` から抜け落ちることがあります。アプリがそのリクエストの使用量を含む `response.completed` イベントを受信していても、この状況は起こり得ます。

## 実行の使用量へのアクセス {#accessing-usage-from-a-run}

`Runner.run(...)` の後、`result.context_wrapper.usage` で使用量にアクセスできます。

```python
result = await Runner.run(agent, "What's the weather in Tokyo?")
usage = result.context_wrapper.usage

print("Requests:", usage.requests)
print("Input tokens:", usage.input_tokens)
print("Output tokens:", usage.output_tokens)
print("Total tokens:", usage.total_tokens)
```

使用量は、ツール呼び出しやハンドオフを生成するモデル呼び出しも含め、実行中のすべてのモデル呼び出しにわたって集計されます。

[`OpenAIResponsesCompactionSession`][agents.memory.openai_responses_compaction_session.OpenAIResponsesCompactionSession] が実行の終了前に履歴を自動的に圧縮する場合、その `responses.compact` リクエストで報告された使用量も同じ実行の合計に加算されます。実行の外部で手動で行う `run_compaction()` の呼び出しには、それを含む実行コンテキストがありません。そのため、以前の実行で返された使用量オブジェクトは更新されません。[OpenAI Responses の圧縮セッション](sessions/index.md#openai-responses-compaction-sessions)を参照してください。

### サードパーティーアダプターでの使用量レポートの有効化 {#enabling-usage-with-third-party-adapters}

使用量の報告方法は、サードパーティーアダプターやプロバイダーのバックエンドによって異なります。サードパーティーアダプター経由でモデルにアクセスし、正確な `result.context_wrapper.usage` の値が必要な場合は、次の点に注意してください。

- `AnyLLMModel` では、上流のプロバイダーが使用量を返すと、その情報が自動的に伝達されます。Chat Completions バックエンドからレスポンスをストリーミングする場合、使用量を含むチャンクを出力させるには `ModelSettings(include_usage=True)` が必要なことがあります。
- `LitellmModel` では、一部のプロバイダーのバックエンドがデフォルトで使用量を報告しないため、`ModelSettings(include_usage=True)` が必要となる場合が多くあります。

モデルガイドの[サードパーティーアダプター](models/index.md#third-party-adapters)のセクションでアダプターごとの注意事項を確認し、実際にデプロイするプロバイダーのバックエンドで使用量が報告されることを検証してください。

## リクエストごとの使用量の追跡 {#per-request-usage-tracking}

SDK が各リクエストで何トークンをカウントしたかを確認するには、`request_usage_entries` を使用します。

```python
result = await Runner.run(agent, "What's the weather in Tokyo?")

for i, request in enumerate(result.context_wrapper.usage.request_usage_entries):
    print(f"Request {i + 1}: {request.input_tokens} in, {request.output_tokens} out")
```

モデルリクエストの再試行が成功した場合、`usage.requests` にはそれ以前に失敗した試行も含まれます。使用量が報告されなかった失敗試行ごとに、`usage.request_usage_entries` には 0 トークンと表示されます。その試行の実際のトークン数は不明です。

SDK がある [`Usage`][agents.usage.Usage] オブジェクトを別のオブジェクトに集計するときは、リクエストごとのエントリーと、各エントリーに含まれる入出力トークンの詳細をコピーします。後から集計元の使用量オブジェクトを変更しても集計先の `request_usage_entries` は変わらず、集計先のオブジェクトを変更しても集計元のエントリーは変わりません。

## プロバイダーの使用量ペイロードの保持 {#preserving-provider-usage-payloads}

Agents SDK は、プロバイダーの使用量を [`Usage`][agents.usage.Usage] のフィールドに正規化し、モデルプロバイダー間で一貫した集計値を提供します。プロバイダー固有の使用量フィールドを保持する必要がある場合や、省略されたフィールドとプロバイダーが報告したゼロ値を区別する必要がある場合は、[`ModelSettings.preserve_raw_usage`][agents.model_settings.ModelSettings.preserve_raw_usage] を `True` に設定します。

```python
from agents import Agent, ModelSettings, Runner

agent = Agent(
    name="Assistant",
    model_settings=ModelSettings(preserve_raw_usage=True),
)
result = await Runner.run(agent, "What's the weather in Tokyo?")

for response in result.raw_responses:
    print(response.raw_usage)
```

Agents SDK は、各 [`ModelResponse.raw_usage`][agents.items.ModelResponse.raw_usage] の値を、そのモデル呼び出しに対するプロバイダーのペイロードから切り離した JSON 互換のスナップショットとして保存します。Agents SDK は `raw_usage` を実行全体で集計しません。保持が無効な場合、プロバイダーが使用量ペイロードを返さない場合、または上流のアダプターが元のフィールドの有無を示す情報をすでに破棄している場合、この値は `None` のままです。

`preserve_raw_usage` が保持するのは、モデルアダプターまで届いた使用量ペイロードのみです。この設定でプロバイダーに使用量を要求することはありません。ストリーミング時に使用量を取得するために Chat Completions プロバイダーへの明示的な要求が必要な場合は、`ModelSettings(include_usage=True)` も設定してください。

`LitellmModel` は現時点では、ストリーミングの有無にかかわらず、実行時に `ModelResponse.raw_usage` に値を設定しません。そのため、このアダプターでは `preserve_raw_usage=True` は効果がありません。`LitellmModel` を使用する場合は、引き続き正規化された [`Usage`][agents.usage.Usage] のフィールドを使用してください。プロバイダー固有のフィールドの有無を確認する必要がある場合は、未加工の使用量の保持に対応したアダプターを選択してください。

## セッションでの使用量へのアクセス {#accessing-usage-with-sessions}

`Session`（例: `SQLiteSession`）を使用する場合、`Runner.run(...)` を呼び出すたびに、その実行の使用量が返されます。セッションではコンテキストとして会話履歴が保持されますが、使用量は実行ごとに独立しています。

```python
session = SQLiteSession("my_conversation")

first = await Runner.run(agent, "Hi!", session=session)
print(first.context_wrapper.usage.total_tokens)  # Usage for first run

second = await Runner.run(agent, "Can you elaborate?", session=session)
print(second.context_wrapper.usage.total_tokens)  # Usage for second run
```

セッションは実行間で会話のコンテキストを保持しますが、`Runner.run()` を呼び出すたびに返される使用量の指標は、その実行のみを対象とします。セッションでは、過去のメッセージが各実行の入力として再度渡されることがあり、以降のターンの入力トークン数に影響します。

## RunState チェックポイントの使用量 {#usage-in-runstate-checkpoints}

[`RunResult.to_state()`][agents.result.RunResult.to_state] は、それまでに累積した使用量を独立したスナップショットとして取得します。そのチェックポイントから再開した実行は、保存された集計値を引き継ぎ、再開後のモデル呼び出しの使用量を加算します。再開した実行で加算された使用量は、元の `RunResult` や、同じ実行結果から作成された別のチェックポイントには反映されません。

```python
first = await Runner.run(agent, "First request")
checkpoint_a = first.to_state()
checkpoint_b = first.to_state()

resumed_a = await Runner.run(agent, checkpoint_a)
resumed_b = await Runner.run(agent, checkpoint_b)

assert resumed_a.context_wrapper.usage is not first.context_wrapper.usage
assert resumed_b.context_wrapper.usage is not resumed_a.context_wrapper.usage
```

この分離は、[`Usage`][agents.usage.Usage] 内の `request_usage_entries` リストにも適用されます。ただし、再開されたネストされた [`Agent.as_tool()`][agents.agent.Agent.as_tool] の実行は、トップレベルの実行ごとに独立して集計する原則の例外です。そのネストされた実行で再開前に行われたモデル呼び出しと同様、再開後のモデル使用量も、実行中の外側の実行の使用量に加算される設計です。

## フックでの使用量の利用 {#using-usage-in-hooks}

`RunHooks` を使用している場合、各フックに渡される `context` オブジェクトには `usage` が含まれています。これにより、ライフサイクルの主要なタイミングで使用量を記録できます。

```python
class MyHooks(RunHooks):
    async def on_agent_end(self, context: RunContextWrapper, agent: Agent, output: Any) -> None:
        u = context.usage
        print(f"{agent.name} → {u.requests} requests, {u.total_tokens} total tokens")
```

## API リファレンス {#api-reference}

API の詳細については、以下を参照してください。

-   [`Usage`][agents.usage.Usage] - 使用量を追跡するためのデータ構造
-   [`RequestUsage`][agents.usage.RequestUsage] - リクエストごとの使用量の詳細
-   [`RunContextWrapper`][agents.run.RunContextWrapper] - 実行コンテキストからの使用量へのアクセス
-   [`RunHooks`][agents.run.RunHooks] - 使用量追跡のライフサイクルにフックするための仕組み