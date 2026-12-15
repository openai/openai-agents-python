---
search:
  exclude: true
---
# クイックスタート

Python SDK のリアルタイムエージェントは、WebSocket トランスポート経由で OpenAI Realtime API を利用する、サーバー側の低レイテンシーなエージェントです。

!!! note "Python SDK の対応範囲"

    Python SDK はブラウザー向けの WebRTC トランスポートを **提供していません** 。このページでは、サーバー側の WebSocket を介して Python で管理するリアルタイムセッションのみを扱います。この SDK は、サーバー側のオーケストレーション、ツール、承認、電話連携に使用してください。[リアルタイムトランスポート](transport.md)も参照してください。

## 前提条件 {#prerequisites}

-   Python 3.10 以上
-   OpenAI API キー
-   OpenAI Agents SDK の基本的な知識

## インストール {#installation}

まだインストールしていない場合は、OpenAI Agents SDK をインストールしてください。

```bash
pip install openai-agents
```

## サーバー側のリアルタイムセッションの作成 {#create-a-server-side-realtime-session}

### 1. リアルタイムコンポーネントのインポート {#1-import-the-realtime-components}

```python
import asyncio

from agents.realtime import RealtimeAgent, RealtimeRunner
```

### 2. 開始エージェントの定義 {#2-define-the-starting-agent}

```python
agent = RealtimeAgent(
    name="Assistant",
    instructions="You are a helpful voice assistant. Keep responses short and conversational.",
)
```

### 3. ランナーの設定 {#3-configure-the-runner}

新しいコードでは、`audio.input` / `audio.output` のネストされたセッション設定形式を推奨します。新しいリアルタイムエージェントには、まず `gpt-realtime-2.1` を使用してください。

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
                    "turn_detection": {
                        "type": "semantic_vad",
                        "interrupt_response": True,
                    },
                },
                "output": {
                    "format": "pcm16",
                    "voice": "ash",
                },
            },
        }
    },
)
```

### 4. セッションの開始と入力の送信 {#4-start-the-session-and-send-input}

`runner.run()` は `RealtimeSession` を返します。セッションのコンテキストに入ると、接続が開きます。

```python
async def main() -> None:
    session = await runner.run()

    async with session:
        await session.send_message("Say hello in one short sentence.")

        async for event in session:
            if event.type == "audio":
                # Forward or play event.audio.data.
                pass
            elif event.type == "history_added":
                print(event.item)
            elif event.type == "agent_end":
                # One assistant turn finished.
                break
            elif event.type == "error":
                print(f"Error: {event.error}")


if __name__ == "__main__":
    asyncio.run(main())
```

`session.send_message()` は、通常の文字列または構造化されたリアルタイムメッセージを受け取ります。生の音声チャンクには [`session.send_audio()`][agents.realtime.session.RealtimeSession.send_audio] を使用してください。

## このクイックスタートの対象外 {#what-this-quickstart-does-not-include}

-   マイクからの音声取り込みとスピーカーでの再生を行うコード。[`examples/realtime`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime) にあるリアルタイムのコード例を参照してください。
-   SIP / 電話通話への接続フロー。[リアルタイムトランスポート](transport.md)と [SIP のセクション](guide.md#sip-and-telephony)を参照してください。

## 主な設定 {#key-settings}

基本的なセッションが動作したら、次によく使う設定は以下のとおりです。

-   `model_name`
-   `audio.input.format`、`audio.output.format`
-   `audio.input.transcription`
-   `audio.input.noise_reduction`
-   自動ターン検出用の `audio.input.turn_detection`
-   `audio.output.voice`
-   `tool_choice`、`tracing`
-   `async_tool_calls`、`tool_execution.pre_approval_tool_input_guardrails`、`guardrails_settings.debounce_text_length`、`tool_error_formatter`

`input_audio_format`、`output_audio_format`、`input_audio_transcription`、`turn_detection` などの旧来のフラットなエイリアスも引き続き使用できますが、新しいコードではネストされた `audio` 設定を推奨します。

ターンを手動で制御するには、[リアルタイムエージェントガイド](guide.md#manual-response-control)で説明されている低レベルの `session.update` / `input_audio_buffer.commit` / `response.create` のフローを使用してください。

スキーマの詳細については、[`RealtimeRunConfig`][agents.realtime.config.RealtimeRunConfig] と [`RealtimeSessionModelSettings`][agents.realtime.config.RealtimeSessionModelSettings] を参照してください。

## 接続オプション {#connection-options}

環境変数に API キーを設定します。

```bash
export OPENAI_API_KEY="your-api-key-here"
```

または、セッションの開始時に API キーを直接渡します。

```python
session = await runner.run(model_config={"api_key": "your-api-key"})
```

`model_config` は以下にも対応しています。

-   `url`: カスタム WebSocket エンドポイント
-   `headers`: カスタムリクエストヘッダー
-   `call_id`: 既存のリアルタイム通話に接続します。このリポジトリでは、SIP の接続フローを文書化しています。
-   `playback_tracker`: ユーザーが実際に聞いた音声の長さを報告します。

`headers` を明示的に渡すと、SDK は `Authorization` ヘッダーを **自動で追加しません** 。

Azure OpenAI に接続する場合は、`model_config["url"]` に一般提供 (GA) 版のリアルタイムエンドポイントの URL を設定し、ヘッダーを明示的に渡してください。リアルタイムエージェントでは、旧ベータ版のパス (`/openai/realtime?api-version=...`) を使用しないでください。詳細は[リアルタイムエージェントガイド](guide.md#low-level-access-and-custom-endpoints)を参照してください。

## 次のステップ {#next-steps}

-   [リアルタイムトランスポート](transport.md)を参照して、サーバー側の WebSocket と SIP のどちらを使用するかを選択してください。
-   ライフサイクル、構造化入力、承認、ハンドオフ、ガードレール、低レベルの制御については、[リアルタイムエージェントガイド](guide.md)を参照してください。
-   [`examples/realtime`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime) のコード例を確認してください。