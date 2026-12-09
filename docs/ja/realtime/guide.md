---
search:
  exclude: true
---
# Realtime エージェントガイド

このガイドでは、OpenAI Agents SDK の Realtime レイヤーと OpenAI Realtime API の対応関係、および Python SDK が追加する動作について説明します。

!!! note "はじめに"

    デフォルトの Python の利用方法については、まず [クイックスタート](quickstart.md)を参照してください。アプリでサーバーサイド WebSocket と SIP のどちらを使用すべきか検討している場合は、[Realtime トランスポート](transport.md)を参照してください。ブラウザーの WebRTC トランスポートは Python SDK に含まれていません。

## 概要 {#overview}

Realtime エージェントは Realtime API への長時間接続を維持するため、モデルはテキストと音声を増分処理し、音声出力をストリーミングし、ツールを呼び出し、ターンごとに新しいリクエストを開始し直すことなく中断を処理できます。

SDK の主なコンポーネントは次のとおりです。

-   **RealtimeAgent**: 1 つの Realtime スペシャリスト向けの指示、ツール、出力ガードレール、ハンドオフ
-   **RealtimeRunner**: 開始エージェントを Realtime トランスポートに接続するセッションファクトリー
-   **RealtimeSession**: 入力の送信、イベントの受信、履歴の追跡、ツールの実行を行うライブセッション
-   **RealtimeModel**: トランスポートの抽象化。デフォルトは OpenAI のサーバーサイド WebSocket 実装です。

## セッションのライフサイクル {#session-lifecycle}

一般的な Realtime セッションは次のようになります。

1. 1 つ以上の `RealtimeAgent` を作成します。
2. 開始エージェントを指定して `RealtimeRunner` を作成します。
3. `await runner.run()` を呼び出して `RealtimeSession` を取得します。
4. `async with session:` または `await session.enter()` でセッションに入ります。
5. `send_message()` または `send_audio()` でユーザー入力を送信します。
6. 会話が終了するまでセッションイベントを反復処理します。

テキストのみの実行とは異なり、`runner.run()` は最終的な実行結果をすぐには生成しません。代わりに、ローカル履歴、バックグラウンドでのツール実行、ガードレールの状態、アクティブなエージェント設定をトランスポートレイヤーと同期し続けるライブセッションオブジェクトを返します。

デフォルトでは、`RealtimeRunner` は `OpenAIRealtimeWebSocketModel` を使用するため、デフォルトの Python の利用方法では Realtime API へのサーバーサイド WebSocket 接続になります。別の `RealtimeModel` を渡しても、接続の仕組みは変更できますが、同じセッションライフサイクルとエージェント機能が引き続き適用されます。

Realtime API サーバーがデフォルトの WebSocket 接続を正常に閉じると、モデルトランスポートは `disconnected` の [`RealtimeModelConnectionStatusEvent`][agents.realtime.model_events.RealtimeModelConnectionStatusEvent] を発行し、続いて [`RealtimeModelEndOfStreamEvent`][agents.realtime.model_events.RealtimeModelEndOfStreamEvent] を発行します。`RealtimeSession` は両方を `raw_model_event` 内で転送し、すでにキューに入っているイベントを処理してから、例外を発生させずに非同期反復を終了します。呼び出し元が開始した `session.close()` では、これらのサーバー切断イベントは生成されません。予期しない WebSocket 障害は、正常なサーバー切断として反復を終了するのではなく、引き続きセッションの例外処理経路を通ります。

## エージェントとセッションの設定 {#agent-and-session-configuration}

`RealtimeAgent` は、通常の `Agent` 型よりも意図的に対象範囲が限定されています。

-   モデルの選択はエージェント単位ではなく、セッションレベルで設定します。
-   structured outputs はサポートされていません。
-   音声は設定できますが、セッションが音声を生成した後は変更できません。
-   Realtime エージェントは、指示、関数ツール、ハンドオフ、出力ガードレールをサポートします。
-   `RealtimeSession` は、`RealtimeAgent` に渡したライフサイクルフックを呼び出しません。`RealtimeRunner` は実行フックを受け付けません。

モデルのレスポンス、ツール呼び出し、ハンドオフを監視するには、[セッションイベント](#events-history-and-interruptions)を反復処理します。関数ツールを実行できるかどうかを判断するには、[ツールの承認](#tool-approvals)を使用します。`tool_start` イベントによって実行が一時停止することはありません。

`RealtimeSessionModelSettings` は、新しいネスト形式の `audio` 設定と、従来のフラットなエイリアスの両方をサポートします。新しいコードではネスト形式を使用し、新しい Realtime エージェントでは `gpt-realtime-2.1` から始めることを推奨します。

```python
runner = RealtimeRunner(
    starting_agent=agent,
    config={
        "model_settings": {
            "model_name": "gpt-realtime-2.1",
            "audio": {
                "input": {
                    "format": "pcm16",
                    "transcription": {"model": "gpt-4o-mini-transcribe"},
                    "turn_detection": {"type": "semantic_vad", "interrupt_response": True},
                },
                "output": {"format": "pcm16", "voice": "ash"},
            },
            "tool_choice": "auto",
        }
    },
)
```

便利なセッションレベルの設定は次のとおりです。

-   `audio.input.format`、`audio.output.format`
-   `audio.input.transcription`
-   `audio.input.noise_reduction`
-   `audio.input.turn_detection`
-   `audio.output.voice`、`audio.output.speed`
-   `output_modalities`
-   `tool_choice`
-   `tracing`

`RealtimeRunner(config=...)` で利用できる便利な実行レベルの設定は次のとおりです。

-   `async_tool_calls`
-   `output_guardrails`
-   `guardrails_settings.debounce_text_length`
-   `tool_error_formatter`
-   `tracing_disabled`

型付けされたすべての設定項目については、[`RealtimeRunConfig`][agents.realtime.config.RealtimeRunConfig] および [`RealtimeSessionModelSettings`][agents.realtime.config.RealtimeSessionModelSettings] を参照してください。

### 入力文字起こし設定 {#input-transcription-settings}

入力文字起こしは `audio.input.transcription` で設定します。低レイテンシーの増分文字起こしには `gpt-live-transcribe` を使用します。音声ターンのコミット後に文字起こしを開始する場合や、アプリケーションで検出言語の出力が必要な場合は、WebSocket 経由で `gpt-transcribe` を使用します。Agents SDK は、モデル固有の GA 文字起こし設定をネストされたセッション設定で転送します。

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

`gpt-live-transcribe` では、`prompt` で自由形式の録音コンテキストを指定し、`keywords` で音声内に現れる可能性があるリテラル用語を列挙し、`languages` で想定される入力言語を列挙します。このモデルでは、単数形の `language` ではなく複数形の `languages` を使用します。両方のフィールドを送信しないでください。

この SDK で固定されている OpenAI クライアントのバージョンでは、`delay` は `gpt-realtime-whisper` との組み合わせでのみサポートされます。このモデルにおけるレイテンシーと精度のトレードオフは、次のように設定します。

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

`delay` 設定には、`minimal`、`low`、`medium`、`high`、または `xhigh` を指定できます。値を小さくすると部分的なテキストが早く生成される可能性があり、値を大きくすると文字起こしモデルにより多くの音声コンテキストが与えられ、認識精度が向上する可能性があります。各レベルのタイミングを固定的に想定するのではなく、代表的な音声でベンチマークしてください。

WebSocket 経由の Realtime セッションで `gpt-transcribe` を使用するのは、コミット済みの音声ターンの後に文字起こしを開始する場合、またはアプリケーションで検出言語の出力が必要な場合に限ります。モデルは、それ以前に文字起こしされたターンをコンテキストとして自動的に使用します。`gpt-transcribe` 完了イベントでは、検出された言語が `languages` 出力フィールドで報告されます。この出力フィールドは、上記の想定言語入力である `gpt-live-transcribe` とは異なります。

`audio.input.turn_detection` を `None` に設定すると、自動ターン検出が無効になります。その場合、アプリケーションは[手動レスポンス制御](#manual-response-control)で説明するように、音声ターンをコミットしてレスポンスの作成を制御する必要があります。モデルの動作、検証ルール、レイテンシーに関するガイダンスについては、OpenAI API の [Realtime 文字起こしガイド](https://developers.openai.com/api/docs/guides/realtime-transcription)を参照してください。

## 入出力 {#inputs-and-outputs}

### テキストと構造化ユーザーメッセージ {#text-and-structured-user-messages}

プレーンテキストまたは構造化された Realtime メッセージには、[`session.send_message()`][agents.realtime.session.RealtimeSession.send_message] を使用します。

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

構造化メッセージは、Realtime の会話に画像入力を含めるための主な方法です。[`examples/realtime/app/server.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/app/server.py) の Web デモ例では、この方法で `input_image` メッセージを転送します。

### 音声入力 {#audio-input}

raw 音声バイトをストリーミングするには、[`session.send_audio()`][agents.realtime.session.RealtimeSession.send_audio] を使用します。

```python
await session.send_audio(audio_bytes)
```

サーバーサイドのターン検出が無効な場合、ターンの境界を指定するのはアプリケーション側の責任です。高レベルの便利な方法は次のとおりです。

```python
await session.send_audio(audio_bytes, commit=True)
```

より低レベルの制御が必要な場合は、`input_audio_buffer.commit` などの Realtime API クライアントイベントを、基盤となるモデルトランスポート経由で直接送信することもできます。

### 手動レスポンス制御 {#manual-response-control}

`session.send_message()` は、高レベルの経路を使用してユーザー入力を送信し、レスポンスを開始します。一部の設定では、raw 音声のバッファリングだけでは、同じ処理が自動的に行われる**わけではありません**。

Realtime API レベルで手動ターン制御を行うには、`turn_detection` を `null` に設定する `session.update` イベントを送信してから、`input_audio_buffer.commit` と `response.create` を自身で送信します。

ターンを手動で管理する場合は、モデルトランスポート経由で raw クライアントイベントを送信できます。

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

-   `turn_detection` が無効で、モデルが応答するタイミングを制御する場合
-   レスポンスを開始する前にユーザー入力を確認または制限する場合
-   帯域外レスポンスにカスタムプロンプトが必要な場合

[`examples/realtime/twilio_sip/server.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/twilio_sip/server.py) の SIP コード例では、開始時の挨拶を強制するために raw `response.create` を使用しています。

## イベント、履歴、中断 {#events-history-and-interruptions}

`RealtimeSession` は高レベルの SDK イベントを発行し、必要な場合には raw モデルイベントも引き続き転送します。

特に重要なセッションイベントは次のとおりです。

-   `audio`、`audio_end`、`audio_interrupted`
-   `agent_start`、`agent_end`
-   `tool_start`、`tool_end`、`tool_approval_required`
-   `handoff`
-   `history_added`、`history_updated`
-   `guardrail_tripped`
-   `input_audio_timeout_triggered`
-   `error`
-   `raw_model_event`

UI の状態管理に最も役立つイベントは、通常 `history_added` と `history_updated` です。これらは、ユーザーメッセージ、アシスタントメッセージ、ツール呼び出しを含むセッションのローカル履歴を `RealtimeItem` オブジェクトとして公開します。

### 使用量の集計 {#usage-accounting}

完了したモデルレスポンスに使用量が含まれている場合、SDK の OpenAI `RealtimeModel` トランスポートは、`raw_model_event` 内で [`RealtimeModelUsageEvent`][agents.realtime.model_events.RealtimeModelUsageEvent] を発行します。その `usage` フィールドには、そのレスポンスのトークン数が含まれ、`input_tokens_details` と `output_tokens_details` には任意のモダリティ別内訳が含まれます。

また、セッションは各レスポンスの使用量を共有の [`RunContextWrapper.usage`][agents.run_context.RunContextWrapper.usage] に加算します。ライブセッションの累積使用量を確認するには、後続の `agent_end` などの高レベルイベントで `event.info.context.usage` から読み取ります。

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

使用量が報告されるのは、モデルプロバイダーが完了レスポンスに使用量を含める場合に限られます。累積値の対象は、その `RealtimeSession` が受信したレスポンスです。複数セッションをまたぐ合計ではありません。

### 中断と再生追跡 {#interruptions-and-playback-tracking}

組み込みの OpenAI Realtime トランスポートでは、`await session.interrupt()` はテキストのみのレスポンスを含むアクティブなモデルレスポンスのキャンセルを要求します。アプリが音声をバッファリングする場合は、セッションが `audio_interrupted` を発行した時点でローカル再生を停止してください。

低レイテンシーのローカル再生では、通常はデフォルトの再生トラッカーで十分です。リモート再生や遅延再生、特にテレフォニーでは、[`RealtimePlaybackTracker`][agents.realtime.model.RealtimePlaybackTracker] を使用してください。これにより、生成された音声がすべてすでに再生されたと仮定するのではなく、実際の再生位置で中断されたレスポンスが切り詰められます。

[`examples/realtime/twilio/twilio_handler.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/twilio/twilio_handler.py) の Twilio コード例では、このパターンを示しています。

レスポンスを中断しても、実行中の関数ツールがキャンセルされたり、その効果が取り消されたりすることはありません。`async_tool_calls=True`（デフォルト）では、セッションはツールをバックグラウンドで実行します。SDK がツールの実行結果を送信する前に、モデルが後続のメッセージへ応答することがあります。ツールの実行中に、SDK がプレースホルダーの実行結果を送信することはありません。`async_tool_calls=False` では、セッションは関数呼び出しを処理しながらツールを待機するため、応答が遅延する可能性があります。

たとえば、各返金処理に、アプリが決済サービスで検索できる ID を割り当てます。ユーザーが返金の停止を求めた場合は、停止要求をすぐに受け付けたことを伝えます。結果を報告したり再試行したりする前に、ID を使用して返金状況を確認してください。サービスにまだ記録がない場合でも、ツールが返金を送信する可能性があります。結果が不明な間は、確認中であることをユーザーに伝え、再試行しないでください。

## ツール、承認、ハンドオフ、ガードレール {#tools-approvals-handoffs-and-guardrails}

### 関数ツール {#function-tools}

Realtime エージェントは、ライブ会話中の関数ツールをサポートします。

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

関数ツールでは、実行前に人間による承認を必須にできます。その場合、セッションは `tool_approval_required` を発行し、`approve_tool_call()` または `reject_tool_call()` が呼び出されるまでツールの実行を一時停止します。

ツールに入力ガードレールも設定されている場合、承認後、実行直前にそのガードレールが実行されます。承認イベントが発行される前にガードレールを実行するには、`RealtimeRunner(..., config={"tool_execution": {"pre_approval_tool_input_guardrails": True}})` を指定して Runner を作成します。この事前承認チェックを通過した呼び出しも、承認後、実行前に再度チェックされます。

```python
async for event in session:
    if event.type == "tool_approval_required":
        await session.approve_tool_call(event.call_id)
```

具体的なサーバーサイド承認ループについては、[`examples/realtime/app/server.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/app/server.py) を参照してください。Human-in-the-loop のドキュメントでも、[Human in the loop](../human_in_the_loop.md)でこのフローを参照しています。

### ハンドオフ {#handoffs}

Realtime ハンドオフを使用すると、あるエージェントから別のスペシャリストへライブ会話を引き継げます。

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

ハンドオフとして直接使用される `RealtimeAgent` オブジェクトは自動的にラップされます。また、`realtime_handoff(...)` を使用すると、名前、説明、検証、コールバック、利用可否をカスタマイズできます。Realtime ハンドオフは、通常のハンドオフの `input_filter` をサポートして**いません**。

### ガードレール {#guardrails}

Realtime エージェントは、エージェントのレスポンスに対する出力ガードレールと、関数ツール呼び出しに対する入力ガードレールをサポートします。出力ガードレールのチェックはデバウンスされます。各チェックは、部分的なデルタごとではなく、累積された出力テキストと音声文字起こしのデルタに対して実行され、例外を発生させる代わりに `guardrail_tripped` を発行します。1 つのデルタがスケジュールするチェックは最大 1 回です。そのデルタが複数の `debounce_text_length` 境界を越えた場合、SDK は、後続の小さなデルタの後に追いつくためのチェックをスケジュールするのではなく、次の境界をそれらすべてより先へ進めます。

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

Realtime 出力ガードレールが音声文字起こしでトリガーされると、セッションはアクティブなレスポンスを中断し、`response.cancel` を強制し、`guardrail_tripped` を発行します。さらに、トリガーされたガードレールの名前を含む後続のユーザーメッセージを送信し、モデルが代替レスポンスを生成できるようにします。トリップワイヤーが作動した時点ですでに一部の音声がバッファリングされている可能性があるため、音声プレーヤーでは引き続き `audio_interrupted` を監視し、ローカル再生を直ちに停止する必要があります。組み込みの OpenAI Realtime トランスポートでは、ガードレールのチェックが対象レスポンスの終了後に完了した場合、セッションはそのレスポンスのバッファリング済み再生のみを中断し、後から開始されたレスポンスはキャンセルしません。テキストのみの出力では、代わりにセッションがレスポンス単位の `response.cancel` を送信します。停止すべき音声再生がないため、`audio_interrupted` は発行しません。組み込みの OpenAI Realtime モデルを使用している場合、テキストのみの経路でも同じ `guardrail_tripped` イベントと後続のユーザーメッセージが発行されます。

カスタム `RealtimeModel` トランスポートで同じ発生元レスポンス単位の音声中断動作を実現するには、`RealtimeModelSendInterrupt.response_id` と `playback_only` に従う必要があります。また、テキストのみの出力経路で復旧メッセージをサポートするには、`RealtimeModel.send_event_if()` をオーバーライドする必要があります。実装では、トランスポートが実際にイベントをコミットする境界で指定された条件を再チェックするか、条件チェックとイベントのコミットをまとめて直列化する必要があります。デフォルト実装では復旧メッセージを安全にスキップします。条件を一度確認してからイベントを別途送信すると、その確認とイベントのコミットの間に別のレスポンスが開始される可能性があるためです。レスポンスのキャンセルと `guardrail_tripped` イベントは引き続き発生します。

## SIP とテレフォニー {#sip-and-telephony}

Python SDK には、[`OpenAIRealtimeSIPModel`][agents.realtime.openai_realtime.OpenAIRealtimeSIPModel] を介したファーストクラスの SIP 接続フローが含まれています。

Realtime Calls API 経由で着信し、生成された `call_id` にエージェントセッションを接続する場合に使用します。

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

先に通話を受け付ける必要があり、受け付け時のペイロードをエージェントから導出されたセッション設定と一致させたい場合は、`OpenAIRealtimeSIPModel.build_initial_session_payload(...)` を使用します。完全なフローは [`examples/realtime/twilio_sip/server.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/twilio_sip/server.py) で確認できます。

## 低レベルアクセスとカスタムエンドポイント {#low-level-access-and-custom-endpoints}

基盤となるトランスポートオブジェクトには、`session.model` を通じてアクセスできます。

次の場合に使用します。

-   `session.model.add_listener(...)` によるカスタムリスナー
-   `response.create` や `session.update` などの raw クライアントイベント
-   `model_config` を通じたカスタムの `url`、`headers`、または `api_key` の処理
-   既存の Realtime 通話への `call_id` の接続

`RealtimeModelConfig` は次をサポートします。

-   `api_key`
-   `url`
-   `headers`
-   `initial_model_settings`
-   `playback_tracker`
-   `call_id`

このリポジトリに同梱されている `call_id` コード例は SIP です。より広範な Realtime API では、一部のサーバーサイド制御フローに `call_id` も使用しますが、ここでは Python のコード例としてパッケージ化されていません。

Azure OpenAI に接続する場合は、GA Realtime エンドポイント URL と明示的なヘッダーを渡します。次に例を示します。

```python
session = await runner.run(
    model_config={
        "url": "wss://<your-resource>.openai.azure.com/openai/v1/realtime?model=<deployment-name>",
        "headers": {"api-key": "<your-azure-api-key>"},
    }
)
```

トークンベース認証では、`headers` に Bearer トークンを使用します。

```python
session = await runner.run(
    model_config={
        "url": "wss://<your-resource>.openai.azure.com/openai/v1/realtime?model=<deployment-name>",
        "headers": {"authorization": f"Bearer {token}"},
    }
)
```

`headers` を渡した場合、SDK は `Authorization` を自動的に追加しません。Realtime エージェントでは、従来のベータ版パス（`/openai/realtime?api-version=...`）を使用しないでください。

## 関連情報 {#further-reading}

-   [Realtime トランスポート](transport.md)
-   [クイックスタート](quickstart.md)
-   [OpenAI Realtime の会話](https://developers.openai.com/api/docs/guides/realtime-conversations/)
-   [OpenAI Realtime のサーバーサイド制御](https://developers.openai.com/api/docs/guides/realtime-server-controls/)
-   [`examples/realtime`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime)