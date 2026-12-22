---
search:
  exclude: true
---
# リアルタイムエージェントガイド

このガイドでは、OpenAI Agents SDK のリアルタイムレイヤーが OpenAI Realtime API にどう対応しているか、また Python SDK がどのような動作を追加しているかを説明します。

!!! note "はじめに"

    Python での標準的な使い方を知りたい場合は、まず [クイックスタート](quickstart.md) をお読みください。アプリでサーバー側 WebSocket と SIP のどちらを使うか検討している場合は、[リアルタイムトランスポート](transport.md) をお読みください。ブラウザーの WebRTC トランスポートは Python SDK に含まれていません。

## 概要 {#overview}

リアルタイムエージェントは Realtime API への接続を維持します。これにより、モデルはターンごとに新しいリクエストを開始することなく、テキストや音声を逐次処理し、音声出力をストリーミングし、ツールを呼び出し、割り込みに対応できます。

SDK の主なコンポーネントは次のとおりです。

- **RealtimeAgent**: リアルタイムで動作する 1 つの専門エージェントの指示、ツール、出力ガードレール、ハンドオフ
- **RealtimeRunner**: 開始エージェントをリアルタイムトランスポートに接続するセッションファクトリー
- **RealtimeSession**: 入力の送信、イベントの受信、履歴の追跡、ツールの実行を担うライブセッション
- **RealtimeModel**: トランスポートの抽象化。デフォルトは OpenAI のサーバー側 WebSocket 実装です。

## セッションのライフサイクル {#session-lifecycle}

一般的なリアルタイムセッションの流れは次のとおりです。

1. `RealtimeAgent` を 1 つ以上作成します。
2. 開始エージェントを指定して `RealtimeRunner` を作成します。
3. `await runner.run()` を呼び出して `RealtimeSession` を取得します。
4. `async with session:` または `await session.enter()` でセッションに入ります。
5. `send_message()` または `send_audio()` でユーザー入力を送信します。
6. 会話が終了するまでセッションイベントを反復処理します。

テキストのみの実行とは異なり、`runner.run()` は最終的な実行結果をすぐには返しません。代わりに、ローカル履歴、バックグラウンドでのツール実行、ガードレールの状態、アクティブなエージェントの設定をトランスポート層と同期するライブセッションオブジェクトを返します。

デフォルトでは `RealtimeRunner` が `OpenAIRealtimeWebSocketModel` を使うため、Python では標準でサーバー側 WebSocket 経由で Realtime API に接続します。別の `RealtimeModel` を渡しても、セッションのライフサイクルとエージェントの機能は変わりませんが、接続の仕組みは変わる場合があります。

Realtime API サーバーがデフォルトの WebSocket 接続を正常に閉じると、モデルトランスポートは `disconnected` の [`RealtimeModelConnectionStatusEvent`][agents.realtime.model_events.RealtimeModelConnectionStatusEvent] を発行し、続いて [`RealtimeModelEndOfStreamEvent`][agents.realtime.model_events.RealtimeModelEndOfStreamEvent] を発行します。`RealtimeSession` は両方を `raw_model_event` に包んで転送し、キューに残っているイベントをすべて処理してから、例外を発生させずに非同期イテレーションを終了します。呼び出し側が `session.close()` を実行しても、これらのサーバー切断イベントは生成されません。予期しない WebSocket 障害は、サーバーによる正常な切断としてイテレーションを終了するのではなく、引き続きセッションの例外処理経路で扱われます。

## エージェントとセッションの設定 {#agent-and-session-configuration}

`RealtimeAgent` は、通常の `Agent` 型よりも意図的に機能を絞っています。

- モデルはエージェントごとではなく、セッション単位で設定します。
- structured outputs はサポートされていません。
- 音声は設定できますが、セッションが一度でも発話音声を出力すると変更できません。
- リアルタイムエージェントは、指示、関数ツール、ハンドオフ、出力ガードレールをサポートします。
- `RealtimeSession` は、`RealtimeAgent` に渡されたライフサイクルフックを呼び出しません。`RealtimeRunner` は実行フックを受け付けません。

モデルの応答、ツール呼び出し、ハンドオフを監視するには、[セッションイベント](#events-history-and-interruptions)を反復処理します。関数ツールの実行可否を判断するには、[ツール承認](#tool-approvals)を使います。`tool_start` イベントは実行を一時停止しません。

`RealtimeSessionModelSettings` は、新しいネスト形式の `audio` 設定と、従来のフラットなエイリアスの両方をサポートします。新しいコードではネスト形式を推奨します。新規のリアルタイムエージェントでは `gpt-realtime-2.1` から始めてください。

```python
runner = RealtimeRunner(
    starting_agent=agent,
    config={
        "model_settings": {
            "model_name": "gpt-realtime-2.1",
            "audio": {
                "input": {
                    "format": "pcm16",
                    "transcription": {"model": "gpt-live-transcribe"},
                    "turn_detection": {"type": "semantic_vad", "interrupt_response": True},
                },
                "output": {"format": "pcm16", "voice": "ash"},
            },
            "tool_choice": "auto",
        }
    },
)
```

主なセッションレベルの設定は次のとおりです。

- `audio.input.format`、`audio.output.format`
- `audio.input.transcription`
- `audio.input.noise_reduction`
- `audio.input.turn_detection`
- `audio.output.voice`、`audio.output.speed`
- `output_modalities`
- `tool_choice`
- `tracing`

`RealtimeRunner(config=...)` の主な実行レベルの設定は次のとおりです。

- `async_tool_calls`
- `output_guardrails`
- `guardrails_settings.debounce_text_length`
- ツールの承認を却下する際の `tool_error_formatter`
- `tracing_disabled`

型付き設定の全項目については、[`RealtimeRunConfig`][agents.realtime.config.RealtimeRunConfig] と [`RealtimeSessionModelSettings`][agents.realtime.config.RealtimeSessionModelSettings] を参照してください。

リアルタイムセッションでは、明示的な却下メッセージなしで関数ツール呼び出しが却下されると、`tool_error_formatter` は `kind="approval_rejected"` を受け取ります。`rejection_message` が明示されていれば、そちらが優先されます。フォーマッターが `None` を返すか例外を発生させた場合は、SDK のデフォルトの却下メッセージが使われます。

`RealtimeRunConfig.tool_error_formatter` は、関数ツールの例外や不明なツールのエラーを整形しません。通常の `Runner` では、`RunConfig.tool_error_formatter` を通じて、より幅広いエラーを整形できます。リアルタイムセッションで関数ツールのエラーメッセージをカスタマイズするには、[関数ツールのエラー処理](../tools.md#handling-errors-in-function-tools)に示すように、`@tool` に `failure_error_function` を設定します。モデルに開示してよいとアプリケーションが判断した情報だけを返してください。注文が存在しないといった想定内の業務上の結果は、ツールから直接返すことができます。

### 入力音声の文字起こし設定 {#input-transcription-settings}

Agents SDK `0.28.0` 以降、OpenAI のリアルタイムセッションでは、低遅延で逐次文字起こしを行うために `gpt-live-transcribe` をデフォルトで使います。入力音声の文字起こしは `audio.input.transcription` で設定します。音声ターンの確定後に文字起こしを開始したい場合や、検出された言語をアプリケーションで必要とする場合は、WebSocket 経由で `gpt-transcribe` を使います。Agents SDK は、モデル固有の GA 版の文字起こし設定を、ネストされたセッション設定の中で転送します。

```python
runner = RealtimeRunner(
    starting_agent=agent,
    config={
        "model_settings": {
            "audio": {
                "input": {
                    "transcription": {
                        "model": "gpt-live-transcribe",
                        "prompt": "A support call about the OpenAI Agents SDK.",
                        "keywords": ["RunState", "MCPServerManager"],
                        "languages": ["en", "ja"],
                    },
                    "turn_detection": None,
                }
            }
        }
    },
)
```

`gpt-live-transcribe` では、`prompt` に録音の背景情報を自由形式で指定し、`keywords` に音声に現れる可能性のある語句をそのまま列挙し、`languages` に想定される入力言語を列挙します。このモデルは単数形の `language` ではなく複数形の `languages` を使います。両方のフィールドを送信しないでください。

この SDK がバージョンを固定している OpenAI クライアントでは、`delay` は `gpt-realtime-whisper` と組み合わせる場合にのみサポートされます。このモデルの遅延と精度のバランスは、次のように設定します。

```python
runner = RealtimeRunner(
    starting_agent=agent,
    config={
        "model_settings": {
            "audio": {
                "input": {
                    "transcription": {
                        "model": "gpt-realtime-whisper",
                        "delay": "low",
                    },
                    "turn_detection": None,
                }
            }
        }
    },
)
```

`delay` に指定できる値は、`minimal`、`low`、`medium`、`high`、`xhigh` です。値を低くすると部分的なテキストが早く得られる場合があります。値を高くすると文字起こしモデルがより多くの音声コンテキストを参照でき、認識精度が向上する場合があります。各レベルの処理時間を決めつけず、実際の利用状況を代表する音声でベンチマークを行ってください。

WebSocket 経由のリアルタイムセッションで `gpt-transcribe` を使うのは、確定済みの音声ターンから文字起こしを開始したい場合、または検出された言語をアプリケーションで必要とする場合に限ります。モデルは、以前のターンの文字起こしを自動的にコンテキストとして使います。完了イベント `gpt-transcribe` は、検出された言語を出力フィールド `languages` で報告します。この出力フィールドは、前述の想定言語を指定する入力フィールド `gpt-live-transcribe` とは異なります。

`audio.input.turn_detection` を `None` に設定すると、自動ターン検出が無効になります。その場合、アプリケーションが音声ターンを確定し、[応答の手動制御](#manual-response-control)に記載のとおり応答の生成を制御する必要があります。モデルの動作、検証ルール、遅延に関するガイダンスについては、OpenAI API の[リアルタイム文字起こしガイド](https://developers.openai.com/api/docs/guides/realtime-transcription)を参照してください。

## 入力と出力 {#inputs-and-outputs}

### テキストと構造化ユーザーメッセージ {#text-and-structured-user-messages}

プレーンテキストや構造化リアルタイムメッセージには、[`session.send_message()`][agents.realtime.session.RealtimeSession.send_message] を使います。

```python
from agents.realtime import RealtimeUserInputMessage

await session.send_message("Summarize what we discussed so far.")

message: RealtimeUserInputMessage = {
    "type": "message",
    "role": "user",
    "content": [
        {"type": "input_text", "text": "Describe this image."},
        {"type": "input_image", "image_url": image_data_url, "detail": "high"},
    ],
}
await session.send_message(message)
```

リアルタイムの会話に画像を入力する主な方法は、構造化メッセージを使うことです。[`examples/realtime/app/server.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/app/server.py) の Web デモのコード例では、この方法で `input_image` メッセージを転送しています。

### 音声入力 {#audio-input}

未加工の音声バイト列をストリーミングするには、[`session.send_audio()`][agents.realtime.session.RealtimeSession.send_audio] を使います。

```python
await session.send_audio(audio_bytes)
```

サーバー側のターン検出が無効な場合は、アプリケーションでターンの境界を指定する必要があります。そのための高レベル API は次のとおりです。

```python
await session.send_audio(audio_bytes, commit=True)
```

より低レベルの制御が必要な場合は、`input_audio_buffer.commit` などの Realtime API クライアントイベントを、基盤となるモデルトランスポート経由で直接送信することもできます。

### 応答の手動制御 {#manual-response-control}

`session.send_message()` は、高レベル API を通じてユーザー入力を送信し、応答の生成を開始します。一方、設定によっては、音声データをバッファリングするだけでは応答は自動的に開始されません。

Realtime API レベルでターンを手動制御するには、`turn_detection` を `null` に設定する `session.update` イベントを送信し、その後 `input_audio_buffer.commit` と `response.create` をアプリケーションから送信します。

ターンを手動で管理する場合は、モデルトランスポート経由で未加工のクライアントイベントを送信できます。

```python
from agents.realtime.model_inputs import RealtimeModelSendRawMessage

await session.model.send_event(
    RealtimeModelSendRawMessage(
        message={
            "type": "response.create",
        }
    )
)
```

このパターンは、次のような場合に役立ちます。

- `turn_detection` が無効で、モデルが応答するタイミングをアプリケーション側で決めたい場合
- 応答を開始する前に、ユーザー入力を確認したり、入力を通すかどうか判断したりしたい場合
- 会話の外で応答を生成するためにカスタムプロンプトが必要な場合

[`examples/realtime/twilio_sip/server.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/twilio_sip/server.py) の SIP コード例では、未加工の `response.create` を使って、会話の冒頭で必ず挨拶するようにしています。

## イベント、履歴、割り込み {#events-history-and-interruptions}

`RealtimeSession` は高レベルの SDK イベントを発行し、必要に応じて未加工のモデルイベントも転送します。

主なセッションイベントは次のとおりです。

- `audio`、`audio_end`、`audio_interrupted`
- `agent_start`、`agent_end`
- `tool_start`、`tool_end`、`tool_approval_required`
- `handoff`
- `history_added`、`history_updated`
- `guardrail_tripped`
- `input_audio_timeout_triggered`
- `error`
- `raw_model_event`

v0.27.0 以降、[`tool_start`][agents.realtime.events.RealtimeToolStart] と [`tool_end`][agents.realtime.events.RealtimeToolEnd] は、オプションの `event.call_id` を公開します。同じセッション内で両方のイベントがそろっている場合は、この ID で対応付けてください。複数の呼び出しでツール名と引数が同じになることがあり、完了順も呼び出し順と異なる場合があります。ID のないイベントは推測で対応付けず、そのままにしてください。却下された呼び出しでは `tool_start` が発行されず、`tool_end` だけが発行される場合があります。そのため、終了イベントだけでは、ツールが実行されたことや成功したことは確認できません。イベントをシリアライズする場合は、`call_id` を明示的にコピーしてください。`dataclasses.asdict()` と `dataclasses.astuple()` には含まれません。

UI の状態管理では、通常、`history_added` と `history_updated` が最も役立ちます。これらのイベントは、ユーザーメッセージ、アシスタントメッセージ、ツール呼び出しなどを含むセッションのローカル履歴を `RealtimeItem` オブジェクトとして公開します。

### 使用量の集計 {#usage-accounting}

完了したモデル応答に使用量が含まれている場合、SDK の OpenAI `RealtimeModel` トランスポートは、[`RealtimeModelUsageEvent`][agents.realtime.model_events.RealtimeModelUsageEvent] を `raw_model_event` に包んで発行します。その応答のトークン数は `usage` フィールドに格納され、`input_tokens_details` と `output_tokens_details` にはモダリティ別の内訳が含まれる場合があります。

セッションは、各応答の使用量を共有の [`RunContextWrapper.usage`][agents.run_context.RunContextWrapper.usage] にも加算します。ライブセッションの累積使用量は、`agent_end` など、後続の高レベルイベントの `event.info.context.usage` から確認できます。

```python
from agents.realtime import RealtimeModelUsageEvent

async for event in session:
    if event.type == "raw_model_event" and isinstance(event.data, RealtimeModelUsageEvent):
        response_usage = event.data.usage
        print("Response tokens:", response_usage.total_tokens)
        print("Input modalities:", event.data.input_tokens_details)
        print("Output modalities:", event.data.output_tokens_details)
    elif event.type == "agent_end":
        session_usage = event.info.context.usage
        print("Session tokens:", session_usage.total_tokens)
```

使用量が報告されるのは、モデルプロバイダーが完了した応答にその情報を含めた場合に限ります。累積値の対象は、その `RealtimeSession` が受信した応答のみです。複数セッションをまたいだ合計ではありません。

### 割り込みと再生位置の追跡 {#interruptions-and-playback-tracking}

組み込みの OpenAI Realtime トランスポートでは、`await session.interrupt()` は処理中のモデル応答のキャンセルを要求します。テキストのみの応答も対象です。アプリが音声をバッファリングしている場合は、セッションが `audio_interrupted` を発行した時点でローカル再生を停止してください。

低遅延のローカル再生では、通常、デフォルトの再生トラッカーで十分です。リモート再生や遅延のある再生、特に電話連携では、[`RealtimePlaybackTracker`][agents.realtime.model.RealtimePlaybackTracker] を使ってください。生成済みの音声をすべてユーザーが聞いたとみなすのではなく、実際の再生位置で、割り込まれた応答を切り詰めることができます。

[`examples/realtime/twilio/twilio_handler.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/twilio/twilio_handler.py) の Twilio コード例で、このパターンを確認できます。

応答に割り込んでも、実行中の関数ツールはキャンセルされず、その処理の効果も取り消されません。`async_tool_calls=True`（デフォルト）の場合、セッションはツールをバックグラウンドで実行します。SDK がツールの結果を送信する前に、モデルが後続のメッセージに応答することがあります。ツールの実行中、SDK は仮の結果を送信しません。`async_tool_calls=False` の場合、セッションは関数呼び出しの処理中にツールの完了を待つため、応答が遅れることがあります。

たとえば、返金ごとに、アプリから決済サービスに問い合わせる際に使える ID を割り当てます。ユーザーが返金の停止を求めたら、停止の依頼を受け付けたことをすぐに伝えます。結果を伝えたり再試行したりする前に、ID で返金の状況を確認します。決済サービスにまだ記録がなくても、ツールがその後に返金を申請する可能性があります。結果が不明な間は、確認中であることをユーザーに伝え、再試行はしないでください。

## ツール、承認、ハンドオフ、ガードレール {#tools-approvals-handoffs-and-guardrails}

### 関数ツール {#function-tools}

リアルタイムエージェントは、ライブ会話中の関数ツールの使用をサポートします。

```python
from agents.decorators import tool


@tool
def get_weather(city: str) -> str:
    """Get current weather for a city."""
    return f"The weather in {city} is sunny, 72F."


agent = RealtimeAgent(
    name="Assistant",
    instructions="You can answer weather questions.",
    tools=[get_weather],
)
```

### ツール承認 {#tool-approvals}

関数ツールは、実行前に人間の承認を必須にできます。その場合、セッションは `tool_approval_required` を発行し、`approve_tool_call()` または `reject_tool_call()` が呼び出されるまでツールの実行を保留します。

ツールに入力ガードレールも設定されている場合、そのガードレールは承認後、実行の直前にチェックされます。承認イベントが発行される前にもチェックするには、`RealtimeRunner(..., config={"tool_execution": {"pre_approval_tool_input_guardrails": True}})` を指定してランナーを作成します。承認前のチェックを通過した呼び出しも、承認後、実行の直前に再度チェックされます。

```python
async for event in session:
    if event.type == "tool_approval_required":
        await session.approve_tool_call(event.call_id)
```

サーバー側の承認ループの具体例については、[`examples/realtime/app/server.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/app/server.py) を参照してください。[ヒューマンインザループ](../human_in_the_loop.md)のドキュメントでも、このフローを案内しています。

### ハンドオフ {#handoffs}

リアルタイムのハンドオフを使うと、あるエージェントが進行中の会話を別の専門エージェントに引き継げます。

```python
from agents.realtime import RealtimeAgent, realtime_handoff

billing_agent = RealtimeAgent(
    name="Billing Support",
    instructions="You specialize in billing issues.",
)

main_agent = RealtimeAgent(
    name="Customer Service",
    instructions="Triage the request and hand off when needed.",
    handoffs=[
        realtime_handoff(
            billing_agent,
            tool_description_override="Transfer to billing support",
        )
    ],
)
```

ハンドオフとして直接使われる `RealtimeAgent` オブジェクトは自動的にラップされます。`realtime_handoff(...)` を使うと、名前、説明、検証、コールバック、利用可否をカスタマイズできます。リアルタイムのハンドオフは、通常のハンドオフの `input_filter` を **サポートしていません**。

### ガードレール {#guardrails}

リアルタイムエージェントは、エージェントの応答に対する出力ガードレールと、関数ツール呼び出しに対する入力ガードレールをサポートします。出力ガードレールのチェックにはデバウンスが適用されます。部分的な差分が届くたびにチェックするのではなく、出力テキストと音声の文字起こしの差分を蓄積してからチェックし、例外を発生させる代わりに `guardrail_tripped` を発行します。1 つの差分でスケジュールされるチェックは最大 1 回です。その差分が複数の `debounce_text_length` の境界を越えた場合、SDK は次の境界を越えた分より先に進めます。後から小さな差分が届いても、越えた分を補うチェックはスケジュールしません。

```python
from agents.guardrail import GuardrailFunctionOutput, OutputGuardrail


def sensitive_data_check(context, agent, output):
    return GuardrailFunctionOutput(
        tripwire_triggered="password" in output,
        output_info=None,
    )


agent = RealtimeAgent(
    name="Assistant",
    instructions="...",
    output_guardrails=[OutputGuardrail(guardrail_function=sensitive_data_check)],
)
```

音声の文字起こしに対してリアルタイム出力ガードレールが作動すると、セッションは処理中の応答に割り込み、`response.cancel` を強制し、`guardrail_tripped` を発行します。その後、モデルが代わりの応答を生成できるように、作動したガードレールの名前を含む後続のユーザーメッセージを送信します。ガードレールの作動時点ですでに音声がバッファリングされている可能性があるため、音声プレーヤーでも `audio_interrupted` を監視し、ローカル再生を直ちに停止してください。組み込みの OpenAI Realtime トランスポートでは、ガードレールのチェックが対象の応答の終了後に完了した場合、その応答のバッファ済み音声の再生だけを中断し、後から開始された応答はキャンセルしません。テキストのみの出力の場合、セッションは代わりに、対象の応答に限定した `response.cancel` を送信します。停止する音声再生がないため、`audio_interrupted` は発行しません。組み込みの OpenAI Realtime モデルを使う場合、テキストのみの経路でも、同じ `guardrail_tripped` イベントが発行され、後続のユーザーメッセージが送信されます。

カスタムの `RealtimeModel` トランスポートで、同様に対象の応答だけに音声の割り込みを適用するには、`RealtimeModelSendInterrupt.response_id` と `playback_only` に従う必要があります。また、テキストのみの出力経路で復旧用メッセージをサポートするには、`RealtimeModel.send_event_if()` をオーバーライドする必要があります。実装では、トランスポートがイベントを実際にコミットする時点で、渡された条件を再チェックするか、条件チェックとイベントのコミットを一体の処理として直列化する必要があります。デフォルト実装は、安全のために復旧用メッセージを送信しません。条件を一度だけチェックしてイベントを別処理で送信すると、チェックからイベントのコミットまでの間に別の応答が開始される可能性があるためです。応答のキャンセルと `guardrail_tripped` イベントの発行は引き続き行われます。

## SIP と電話連携 {#sip-and-telephony}

Python SDK は、[`OpenAIRealtimeSIPModel`][agents.realtime.openai_realtime.OpenAIRealtimeSIPModel] を使った SIP 接続フローを標準でサポートしています。

Realtime Calls API 経由で着信し、その結果得られた `call_id` にエージェントセッションを接続する場合に使います。

```python
from agents.realtime import RealtimeRunner
from agents.realtime.openai_realtime import OpenAIRealtimeSIPModel

runner = RealtimeRunner(starting_agent=agent, model=OpenAIRealtimeSIPModel())

async with await runner.run(
    model_config={
        "call_id": call_id_from_webhook,
    }
) as session:
    async for event in session:
        ...
```

先に着信を受け付ける必要があり、その受け付け時のペイロードをエージェントから導出されたセッション設定と一致させたい場合は、`OpenAIRealtimeSIPModel.build_initial_session_payload(...)` を使います。フロー全体は、[`examples/realtime/twilio_sip/server.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/twilio_sip/server.py) に示されています。

## 低レベルアクセスとカスタムエンドポイント {#low-level-access-and-custom-endpoints}

基盤となるトランスポートオブジェクトには、`session.model` を通じてアクセスできます。

次のような場合に使います。

- `session.model.add_listener(...)` 経由でカスタムリスナーを使う場合
- `response.create` や `session.update` などの未加工のクライアントイベントを扱う場合
- `model_config` を通じて、`url`、`headers`、`api_key` を独自に処理する場合
- `call_id` で既存のリアルタイム通話に接続する場合

`RealtimeModelConfig` は、次をサポートします。

- `api_key`
- `url`
- `headers`
- `initial_model_settings`
- `playback_tracker`
- `call_id`

このリポジトリに同梱されている `call_id` のコード例は SIP を使っています。Realtime API 全体では、一部のサーバー側制御フローで `call_id` も使われますが、それらの Python コード例はこのリポジトリに同梱されていません。

Azure OpenAI に接続する場合は、GA 版の Realtime エンドポイント URL を渡し、ヘッダーを明示的に指定します。たとえば、次のように設定します。

```python
session = await runner.run(
    model_config={
        "url": "wss://<your-resource>.openai.azure.com/openai/v1/realtime?model=<deployment-name>",
        "headers": {"api-key": "<your-azure-api-key>"},
    }
)
```

トークンベースの認証では、`headers` にベアラートークンを指定します。

```python
session = await runner.run(
    model_config={
        "url": "wss://<your-resource>.openai.azure.com/openai/v1/realtime?model=<deployment-name>",
        "headers": {"authorization": f"Bearer {token}"},
    }
)
```

`headers` を渡すと、SDK は `Authorization` を自動追加しません。リアルタイムエージェントでは、従来のベータ版のパス（`/openai/realtime?api-version=...`）を使わないでください。

## 参考資料 {#further-reading}

- [リアルタイムトランスポート](transport.md)
- [クイックスタート](quickstart.md)
- [OpenAI Realtime の会話](https://developers.openai.com/api/docs/guides/realtime-conversations/)
- [OpenAI Realtime のサーバー側制御](https://developers.openai.com/api/docs/guides/realtime-server-controls/)
- [`examples/realtime`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime)