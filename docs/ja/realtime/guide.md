---
search:
  exclude: true
---
# リアルタイムエージェントガイド

このガイドでは、OpenAI Agents SDK のリアルタイム層が Realtime API にどう対応し、Python SDK がその上にどのような動作を追加するかを説明します。

!!! note "はじめに"

    Python の標準的な使い方を知りたい場合は、まず [クイックスタート](quickstart.md) をお読みください。アプリでサーバー側 WebSocket と SIP のどちらを使うか検討している場合は、[リアルタイムトランスポート](transport.md) をお読みください。ブラウザーの WebRTC トランスポートは Python SDK に含まれていません。

## 概要 {#overview}

リアルタイムエージェントは Realtime API への接続を維持します。これにより、モデルはターンごとに新たなリクエストを開始することなく、テキストと音声を逐次処理し、音声出力をストリーミングし、ツールを呼び出し、割り込みに対応できます。

SDK の主なコンポーネントは次のとおりです。

- **RealtimeAgent**: 特定の役割を担うリアルタイムエージェントの指示、ツール、出力ガードレール、ハンドオフ
- **RealtimeRunner**: 開始エージェントをリアルタイムトランスポートに接続するセッションファクトリー
- **RealtimeSession**: 入力を送信し、イベントを受信し、履歴を管理してツールを実行するライブセッション
- **RealtimeModel**: トランスポートの抽象化です。デフォルトは OpenAI のサーバー側 WebSocket 実装です。

## セッションのライフサイクル {#session-lifecycle}

一般的なリアルタイムセッションの手順は次のとおりです。

1. `RealtimeAgent` を 1 つ以上作成します。
2. 開始エージェントを指定して `RealtimeRunner` を作成します。
3. `await runner.run()` を呼び出して `RealtimeSession` を取得します。
4. `async with session:` または `await session.enter()` でセッションに入ります。
5. `send_message()` または `send_audio()` でユーザー入力を送信します。
6. 会話が終了するまで、セッションイベントを順に処理します。

テキストのみの実行とは異なり、`runner.run()` は最終的な実行結果をすぐには返しません。代わりに、ローカル履歴、バックグラウンドでのツール実行、ガードレールの状態、アクティブなエージェントの設定をトランスポート層と同期させるライブセッションオブジェクトを返します。

デフォルトでは `RealtimeRunner` が `OpenAIRealtimeWebSocketModel` を使用するため、Python の標準構成では、サーバー側 WebSocket で Realtime API に接続します。別の `RealtimeModel` を渡した場合も、セッションのライフサイクルとエージェント機能は同じですが、接続の仕組みは変わることがあります。

Realtime API サーバーがデフォルトの WebSocket 接続を正常に閉じると、モデルトランスポートは `disconnected` の [`RealtimeModelConnectionStatusEvent`][agents.realtime.model_events.RealtimeModelConnectionStatusEvent] を発行し、続けて [`RealtimeModelEndOfStreamEvent`][agents.realtime.model_events.RealtimeModelEndOfStreamEvent] を発行します。`RealtimeSession` は両方を `raw_model_event` 内で転送し、すでにキューに入っているイベントをすべて処理してから、例外を発生させずに非同期イテレーションを終了します。呼び出し元が `session.close()` を実行した場合、これらのサーバー切断イベントは生成されません。予期しない WebSocket 障害は、サーバーによる正常な切断としてイテレーションを終了するのではなく、引き続きセッションの例外処理経路で処理されます。

## エージェントとセッションの設定 {#agent-and-session-configuration}

`RealtimeAgent` は、通常の `Agent` 型よりも意図的に機能を絞っています。

- モデルはエージェントごとではなく、セッション単位で設定します。
- structured outputs には対応していません。
- 音声の種類は設定できますが、セッションで一度でも音声が出力された後は変更できません。
- リアルタイムエージェントは、指示、関数ツール、ハンドオフ、出力ガードレールに対応しています。
- `RealtimeSession` は、`RealtimeAgent` に渡したライフサイクルフックを呼び出しません。`RealtimeRunner` は実行フックを受け付けません。

モデルの応答、ツール呼び出し、ハンドオフを確認するには、[セッションイベント](#events-history-and-interruptions)を順に処理します。関数ツールの実行可否を判断するには、[ツールの承認](#tool-approvals)を使用します。`tool_start` イベントでは実行は一時停止しません。

`RealtimeSessionModelSettings` は、新しいネスト形式の `audio` 設定と、従来のフラット形式のエイリアスの両方に対応しています。新しいコードではネスト形式を推奨します。新しいリアルタイムエージェントでは、まず `gpt-realtime-2.1` を使用してください。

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

セッション単位の主な設定項目は次のとおりです。

- `audio.input.format`、`audio.output.format`
- `audio.input.transcription`
- `audio.input.noise_reduction`
- `audio.input.turn_detection`
- `audio.output.voice`、`audio.output.speed`
- `output_modalities`
- `tool_choice`
- `tracing`

`RealtimeRunner(config=...)` で指定できる実行単位の主な設定項目は次のとおりです。

- `async_tool_calls`
- `output_guardrails`
- `guardrails_settings.debounce_text_length`
- `tool_error_formatter`
- `tracing_disabled`

型付きの設定項目の全容については、[`RealtimeRunConfig`][agents.realtime.config.RealtimeRunConfig] と [`RealtimeSessionModelSettings`][agents.realtime.config.RealtimeSessionModelSettings] を参照してください。

### 入力音声の文字起こし設定 {#input-transcription-settings}

入力音声の文字起こしは、`audio.input.transcription` の下で設定します。低レイテンシーで逐次文字起こしを行うには `gpt-live-transcribe` を使用します。音声ターンのコミット後に文字起こしを開始する場合や、アプリケーションで検出された言語の出力が必要な場合は、WebSocket 経由で `gpt-transcribe` を使用します。Agents SDK は、ネストされたセッション設定内のモデル固有の GA 文字起こし設定を転送します。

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

`gpt-live-transcribe` では、`prompt` に録音の背景情報を自由形式で指定でき、`keywords` には音声に含まれる可能性がある語句をそのまま列挙し、`languages` には想定される入力言語を列挙します。このモデルでは、単数形の `language` ではなく、複数形の `languages` を使用します。両方のフィールドを送信しないでください。

この SDK がバージョンを固定している OpenAI クライアントでは、`delay` は `gpt-realtime-whisper` との組み合わせでのみサポートされます。このモデルのレイテンシーと精度のバランスは、次のように設定します。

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

`delay` に指定できる値は、`minimal`、`low`、`medium`、`high`、`xhigh` です。値が低いほど部分的な文字起こし結果が早く得られる場合があります。一方、値が高いほど文字起こしモデルが参照できる音声の範囲が広がり、認識精度が向上する場合があります。各レベルの処理時間を固定値とみなさず、実際の利用を代表する音声で測定してください。

WebSocket 経由の Realtime セッションでは、音声ターンのコミット後に文字起こしを開始する場合、またはアプリケーションで検出された言語の出力が必要な場合にのみ、`gpt-transcribe` を使用します。このモデルは、以前のターンの文字起こしをコンテキストとして自動的に使用します。`gpt-transcribe` が生成する完了イベントでは、検出された言語が出力フィールド `languages` に報告されます。この出力フィールドは、上に示した `gpt-live-transcribe` モデルへの入力として想定される言語を指定するものとは異なります。

`audio.input.turn_detection` を `None` に設定すると、自動ターン検出が無効になります。その場合、アプリケーションは、[手動での応答制御](#manual-response-control)の説明に従って、音声ターンをコミットし、応答の生成を制御する必要があります。モデルの動作、検証ルール、レイテンシーに関する指針については、OpenAI API の[リアルタイム文字起こしガイド](https://developers.openai.com/api/docs/guides/realtime-transcription)を参照してください。

## 入力と出力 {#inputs-and-outputs}

### テキストと構造化ユーザーメッセージ {#text-and-structured-user-messages}

プレーンテキストや構造化リアルタイムメッセージの送信には、[`session.send_message()`][agents.realtime.session.RealtimeSession.send_message] を使用します。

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

リアルタイムの会話に画像入力を含めるには、主に構造化メッセージを使用します。[`examples/realtime/app/server.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/app/server.py) の Web デモのコード例では、この方法で `input_image` メッセージを転送しています。

### 音声入力 {#audio-input}

生の音声バイト列をストリーミングするには、[`session.send_audio()`][agents.realtime.session.RealtimeSession.send_audio] を使用します。

```python
await session.send_audio(audio_bytes)
```

サーバー側のターン検出が無効な場合は、アプリケーションでターンの境界を指定する必要があります。高レベル API では、次のように簡単に指定できます。

```python
await session.send_audio(audio_bytes, commit=True)
```

より低レベルの制御が必要な場合は、`input_audio_buffer.commit` などの Realtime API クライアントイベントを、基盤となるモデルトランスポート経由で直接送信することもできます。

### 手動での応答制御 {#manual-response-control}

`session.send_message()` は、高レベル API 経由でユーザー入力を送信し、自動的に応答の生成を開始します。設定によっては、**生の音声をバッファーに追加するだけでは**応答の生成は自動的に開始されません。

Realtime API レベルでターンを手動制御するには、`turn_detection` を `null` に設定する `session.update` イベントを送信し、その後で `input_audio_buffer.commit` と `response.create` を自分で送信します。

ターンを手動で管理する場合は、モデルトランスポート経由でクライアントイベントを直接送信できます。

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

このパターンは、次の場合に役立ちます。

- `turn_detection` が無効で、モデルが応答するタイミングを自分で決めたい場合
- 応答を開始する前にユーザー入力を検査したり、受け付けるかどうかを判定したりしたい場合
- 帯域外応答にカスタムプロンプトが必要な場合

[`examples/realtime/twilio_sip/server.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/twilio_sip/server.py) の SIP のコード例では、`response.create` を直接送信して、会話の最初に挨拶を生成させています。

## イベント、履歴、割り込み {#events-history-and-interruptions}

`RealtimeSession` は、高レベルの SDK イベントを発行する一方で、必要に応じて未加工のモデルイベントも転送します。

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

v0.27.0 以降では、[`tool_start`][agents.realtime.events.RealtimeToolStart] と [`tool_end`][agents.realtime.events.RealtimeToolEnd] に、オプションの `event.call_id` があります。同一セッション内に両方のイベントがある場合は、この ID を使って対応付けます。同じツール名と引数の呼び出しでも、開始順とは異なる順序で完了することがあります。ID がないイベントは推測で対応付けず、そのままにしてください。拒否された呼び出しでは `tool_start` が発行されず、`tool_end` だけが発行されることがあります。そのため、終了イベントだけでは、ツールが実行されたことも、成功したことも確認できません。イベントをシリアライズするときは、`call_id` を明示的にコピーしてください。`dataclasses.asdict()` と `dataclasses.astuple()` には含まれません。

UI の状態管理で特に役立つイベントは、通常、`history_added` と `history_updated` です。これらのイベントは、ユーザーメッセージ、アシスタントメッセージ、ツール呼び出しなどを含むセッションのローカル履歴を、`RealtimeItem` オブジェクトとして公開します。

### 使用量の集計 {#usage-accounting}

完了したモデル応答に使用量が含まれる場合、SDK の OpenAI `RealtimeModel` トランスポートは、[`RealtimeModelUsageEvent`][agents.realtime.model_events.RealtimeModelUsageEvent] を `raw_model_event` 内で発行します。その `usage` フィールドには、その応答のトークン数が含まれます。`input_tokens_details` と `output_tokens_details` には、モダリティ別の内訳が含まれる場合があります。

セッションは、各応答の使用量を共有の [`RunContextWrapper.usage`][agents.run_context.RunContextWrapper.usage] にも加算します。ライブセッションの累積使用量を確認するには、`agent_end` など、その後に発行される高レベルイベントの `event.info.context.usage` を読み取ります。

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

使用量が報告されるのは、モデルプロバイダーが完了した応答に使用量を含めた場合に限ります。累積値の対象は、該当する `RealtimeSession` が受信した応答です。複数のセッションにまたがる合計ではありません。

### 割り込みと再生位置の追跡 {#interruptions-and-playback-tracking}

組み込みの OpenAI Realtime トランスポートでは、`await session.interrupt()` が、テキストのみの応答を含め、進行中のモデル応答のキャンセルを要求します。アプリが音声をバッファリングしている場合は、セッションが `audio_interrupted` を発行したときにローカル再生を停止してください。

低レイテンシーのローカル再生では、多くの場合、デフォルトの再生トラッカーで十分です。リモート再生や遅延を伴う再生、特に電話での利用では、[`RealtimePlaybackTracker`][agents.realtime.model.RealtimePlaybackTracker] を使用してください。これにより、生成済みの音声がすべて聞かれたと仮定するのではなく、割り込まれた応答を実際の再生位置で切り詰められます。

[`examples/realtime/twilio/twilio_handler.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/twilio/twilio_handler.py) の Twilio のコード例では、このパターンを示しています。

応答に割り込んでも、実行中の関数ツールはキャンセルされず、その処理の結果も取り消されません。`async_tool_calls=True`（デフォルト）では、セッションはツールをバックグラウンドで実行します。SDK がツールの結果を送信する前に、モデルが後続のメッセージに応答することがあります。ツールの実行中、SDK は仮の結果を送信しません。`async_tool_calls=False` では、セッションは関数呼び出しの処理中にツールの完了を待つため、応答が遅れることがあります。

たとえば、各返金処理に、アプリから決済サービスで照会できる ID を割り当てます。ユーザーが返金の中止を求めた場合は、すぐに中止の依頼を受け付けたことを伝えます。処理結果を報告したり再試行したりする前に、ID で返金の状況を確認してください。決済サービスにまだ記録がなくても、ツールがその後に返金リクエストを送信する可能性があります。結果が不明な間は、確認中であることをユーザーに伝え、再試行しないでください。

## ツール、承認、ハンドオフ、ガードレール {#tools-approvals-handoffs-and-guardrails}

### 関数ツール {#function-tools}

リアルタイムエージェントは、ライブ会話中の関数ツールの使用に対応しています。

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

### ツールの承認 {#tool-approvals}

関数ツールは、実行前に人による承認を必須にできます。その場合、セッションは `tool_approval_required` を発行し、`approve_tool_call()` または `reject_tool_call()` が呼び出されるまでツールの実行を保留します。

ツールに入力ガードレールも設定されている場合、ガードレールは承認後、ツールの実行直前に適用されます。承認イベントを発行する前に適用するには、`RealtimeRunner(..., config={"tool_execution": {"pre_approval_tool_input_guardrails": True}})` を指定してランナーを作成します。この承認前のチェックを通過した呼び出しも、承認後、実行前に再度チェックされます。

```python
async for event in session:
    if event.type == "tool_approval_required":
        await session.approve_tool_call(event.call_id)
```

サーバー側の具体的な承認ループについては、[`examples/realtime/app/server.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/app/server.py) を参照してください。[人による介入](../human_in_the_loop.md)のドキュメントでも、このフローを案内しています。

### ハンドオフ {#handoffs}

リアルタイムのハンドオフにより、エージェントは進行中の会話を、別の役割を担うエージェントに引き継げます。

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

ハンドオフとして直接指定された `RealtimeAgent` オブジェクトは、自動的にラップされます。`realtime_handoff(...)` を使用すると、名前、説明、検証、コールバック、利用可否をカスタマイズできます。リアルタイムのハンドオフは、通常のハンドオフの `input_filter` には **対応していません**。

### ガードレール {#guardrails}

リアルタイムエージェントは、エージェントの応答に対する出力ガードレールと、関数ツール呼び出しに対する入力ガードレールに対応しています。出力ガードレールのチェックにはデバウンスが適用されます。部分的な差分が届くたびにチェックするのではなく、蓄積された出力テキストと音声の文字起こしの差分を対象にチェックし、ガードレールに抵触すると例外を発生させる代わりに `guardrail_tripped` を発行します。1 つの差分につき、スケジュールされるチェックは最大 1 回です。その差分が `debounce_text_length` の境界を複数またいだ場合、SDK は次の境界をまたいだすべての境界より先に進め、後続の小さな差分を受信しても、飛ばした境界の分を補うチェックはスケジュールしません。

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

音声の文字起こしがリアルタイムの出力ガードレールに抵触すると、セッションは進行中の応答に割り込み、`response.cancel` を強制し、`guardrail_tripped` を発行します。そのうえで、モデルが代わりの応答を生成できるよう、抵触したガードレールの名前を含む後続のユーザーメッセージを送信します。ガードレールに抵触した時点ですでに音声がバッファーに入っている可能性があるため、音声プレーヤーは引き続き `audio_interrupted` を監視し、受信したらすぐにローカル再生を停止してください。組み込みの OpenAI Realtime トランスポートでは、チェック対象の応答が終了してからガードレールのチェックが完了した場合、その応答のバッファー済み音声の再生だけを停止し、その後に開始した応答はキャンセルしません。テキストのみの出力の場合、セッションは代わりに、対象の応答に限定した `response.cancel` を送信します。停止すべき音声再生がないため、`audio_interrupted` は発行しません。組み込みの OpenAI Realtime モデルを使用している場合は、テキストのみの処理でも、音声の場合と同じ `guardrail_tripped` イベントが発行され、後続のユーザーメッセージが送信されます。

カスタムの `RealtimeModel` トランスポートで、同様に対象の応答だけに音声の割り込みを適用するには、`RealtimeModelSendInterrupt.response_id` と `playback_only` に従う必要があります。テキストのみの出力でリカバリーメッセージをサポートするには、`RealtimeModel.send_event_if()` もオーバーライドする必要があります。実装では、トランスポートが実際にイベントをコミットする時点で、渡された条件を再確認するか、条件の確認とイベントのコミットをまとめて直列化する必要があります。デフォルト実装では、安全のためリカバリーメッセージを送信しません。条件を一度確認してから別の処理としてイベントを送信すると、確認からイベントのコミットまでの間に別の応答が開始される可能性があるためです。応答のキャンセルと `guardrail_tripped` イベントの発行は引き続き行われます。

## SIP と電話連携 {#sip-and-telephony}

Python SDK には、[`OpenAIRealtimeSIPModel`][agents.realtime.openai_realtime.OpenAIRealtimeSIPModel] を使って SIP 通話に接続するための標準フローが備わっています。

Realtime Calls API 経由で着信した通話の `call_id` にエージェントセッションを接続するには、このフローを使用します。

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

先に通話を受け付ける必要があり、受け付け時のペイロードをエージェントから導出したセッション設定と一致させたい場合は、`OpenAIRealtimeSIPModel.build_initial_session_payload(...)` を使用します。フロー全体は、[`examples/realtime/twilio_sip/server.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/twilio_sip/server.py) に示されています。

## 低レベルアクセスとカスタムエンドポイント {#low-level-access-and-custom-endpoints}

`session.model` を通じて、基盤となるトランスポートオブジェクトにアクセスできます。

これは、次のような場合に使用します。

- `session.model.add_listener(...)` を使ったカスタムリスナー
- `response.create` や `session.update` などの未加工のクライアントイベント
- `model_config` を使った `url`、`headers`、または `api_key` の独自処理
- `call_id` による既存のリアルタイム通話への接続

`RealtimeModelConfig` は次の項目に対応しています。

- `api_key`
- `url`
- `headers`
- `initial_model_settings`
- `playback_tracker`
- `call_id`

このリポジトリに同梱されている `call_id` のコード例は、SIP を使用しています。Realtime API 全体では、一部のサーバー側制御フローで `call_id` も使用しますが、ここにはそれらの Python コード例は同梱されていません。

Azure OpenAI に接続する場合は、GA 版のリアルタイムエンドポイントの URL と、明示的なヘッダーを渡してください。例を次に示します。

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

`headers` を渡す場合、SDK は `Authorization` を自動で追加しません。リアルタイムエージェントでは、旧ベータ版のパス（`/openai/realtime?api-version=...`）を使用しないでください。

## 関連資料 {#further-reading}

- [リアルタイムトランスポート](transport.md)
- [クイックスタート](quickstart.md)
- [OpenAI のリアルタイム会話](https://developers.openai.com/api/docs/guides/realtime-conversations/)
- [OpenAI のリアルタイムサーバー側制御](https://developers.openai.com/api/docs/guides/realtime-server-controls/)
- [`examples/realtime`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime)