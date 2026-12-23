---
search:
  exclude: true
---
# リアルタイムトランスポート

このページでは、Python アプリケーションにリアルタイムエージェントを組み込む方法を選択できます。

!!! note "Python SDK の対象範囲"

    Python SDK には、ブラウザー向けの WebRTC トランスポートは **含まれていません**。このページでは、Python SDK で選択できるトランスポート、つまりサーバー側の WebSocket と SIP 通話への接続フローのみを扱います。ブラウザーでの WebRTC は別のプラットフォームのトピックです。詳しくは、公式の [WebRTC を使ったRealtime API](https://developers.openai.com/api/docs/guides/realtime-webrtc/) ガイドを参照してください。

## 選択ガイド {#decision-guide}

| 目的 | 最初に参照する資料 | 理由 |
| --- | --- | --- |
| サーバーで管理するリアルタイムアプリケーションを構築する | [クイックスタート](quickstart.md) | Python のデフォルト構成では、`RealtimeRunner` がサーバー側の WebSocket セッションを管理します。 |
| トランスポートとデプロイ構成の選び方を把握する | このページ | トランスポートやデプロイ構成を決める前に、このページを参照してください。 |
| エージェントを電話や SIP の通話に接続する | [リアルタイムガイド](guide.md)と [`examples/realtime/twilio_sip`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/twilio_sip) | リポジトリには、`call_id` を使って SIP 通話に接続するフローが含まれています。 |

## Python のデフォルトトランスポート: サーバー側の WebSocket {#server-side-websocket-is-the-default-python-path}

`RealtimeRunner` は、カスタムの `RealtimeModel` を渡さない限り、`OpenAIRealtimeWebSocketModel` を使用します。

そのため、Python の標準構成では次のように処理が進みます。

1. Python サービスが `RealtimeRunner` を作成します。
2. `await runner.run()` が `RealtimeSession` を返します。
3. `RealtimeSession` に非同期コンテキストマネージャーとして入り、テキスト、構造化メッセージ、または音声を送信します。
4. `RealtimeSessionEvent` の各項目を処理し、音声や文字起こしをアプリケーションに転送します。

この構成は、主要なデモアプリ、CLI のコード例、Twilio Media Streams のコード例で使用されています。

- [`examples/realtime/app`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/app)
- [`examples/realtime/cli`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/cli)
- [`examples/realtime/twilio`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/twilio)

音声パイプライン、ツールの実行、承認フロー、履歴の処理をサーバーで管理する場合は、この構成を使用します。

### カスタムモデルでのツール呼び出しの完了 {#complete-tool-calls-in-a-custom-model}

カスタムモデルが `OpenAIRealtimeWebSocketModel` を使ってツールの出力を送信する場合は、[`RealtimeModelToolCallEvent`][agents.realtime.model_events.RealtimeModelToolCallEvent] を発行するときに両方の ID を設定します。

- `id` には、先に `RealtimeModelItemUpdatedEvent` で発行した `in_progress` ツール呼び出しの `item_id` を設定します。`RealtimeSession` はこの項目 ID を使って、保留中の項目を、出力を含む完了済みの項目に置き換えます。結果は `history_updated` イベントで確認できます。
- `call_id` には、関数呼び出し ID を設定します。WebSocket モデルはこの値を `function_call_output` 項目の `call_id` として送信します。

ゲートウェイが両方の用途に同じ ID を使用する場合は、両方のフィールドにその値を設定します。`id` を省略すると、モデルが出力を送信した後も、元の項目が `in_progress` のままになることがあります。これは、自動で承認された呼び出しにも、手動で承認された呼び出しにも当てはまります。

履歴の更新を独自に管理するカスタムの `RealtimeModel` では、保留中の項目を別途追跡している場合、`id` を省略できます。セッション履歴を更新するには、同じ `item_id` を持つ完了済みの項目を発行します。

### WebSocket の低レベル設定 {#low-level-websocket-tuning}

サーバー側の基盤となる WebSocket 接続を調整する必要がある場合は、`OpenAIRealtimeWebSocketModel` に `transport_config` を渡します。

```python
from agents.realtime import (
    OpenAIRealtimeWebSocketModel,
    RealtimeAgent,
    RealtimeRunner,
)

agent = RealtimeAgent(name="Assistant")
model = OpenAIRealtimeWebSocketModel(
    transport_config={
        "ping_interval": 20.0,
        "ping_timeout": 60.0,
        "handshake_timeout": 30.0,
        "max_size": 8 * 1024 * 1024,
    }
)
runner = RealtimeRunner(starting_agent=agent, model=model)
```

サポートされているオプションは次のとおりです。

- `ping_interval`: クライアントが接続を維持するために送信する ping の間隔（秒）。ping を無効にするには `None` を設定します。
- `ping_timeout`: pong を待ってから切断するまでの時間（秒）。pong が遅れてもハートビートでタイムアウトしないようにするには、`None` を設定します。
- `handshake_timeout`: 初回接続時のハンドシェイクを待つ時間（秒）。
- `max_size` は、受信する WebSocket メッセージ 1 件あたりのサイズ上限をバイト単位で設定します。デフォルトは 8 MiB です。メッセージが上限を超えると、クライアントは接続を閉じます。上限を無効にするには、`max_size` に `None` を設定します。

これらの設定は、Realtime APIのセッションではなく、クライアント接続に適用されます。エンドポイント、認証、通話への接続、再生の設定には、引き続き `RealtimeModelConfig` を使用します。

## 電話連携のための SIP 通話への接続 {#sip-attach-is-the-telephony-path}

このリポジトリで説明している電話連携フローでは、Python SDK が `call_id` を介して既存のリアルタイム通話に接続します。

この構成では、次のように処理が進みます。

1. OpenAIが `realtime.call.incoming` などの Webhook をサービスに送信します。
2. サービスが Realtime Calls API を通じて通話を受け付けます。
3. Python サービスが `RealtimeRunner(..., model=OpenAIRealtimeSIPModel())` を開始します。
4. セッションが `model_config={"call_id": ...}` を使って接続し、以降は他のリアルタイムセッションと同じようにイベントを処理します。

この構成は、[`examples/realtime/twilio_sip`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/twilio_sip) で確認できます。

Realtime API全体では、一部のサーバー側制御パターンにも `call_id` を使用しますが、このリポジトリに含まれる接続のコード例は SIP 向けです。

## SDK の対象外: ブラウザーでの WebRTC {#browser-webrtc-is-outside-this-sdk}

アプリケーションの主要なクライアントが、WebRTC でRealtime APIに接続するブラウザーの場合は、次の点に留意してください。

- この構成は、このリポジトリの Python SDK ドキュメントの対象外です。
- クライアント側のフローとイベントモデルについては、公式の [WebRTC を使ったRealtime API](https://developers.openai.com/api/docs/guides/realtime-webrtc/) および [リアルタイム会話](https://developers.openai.com/api/docs/guides/realtime-conversations/) のドキュメントを参照してください。
- ブラウザーの WebRTC クライアントに加えて、サーバーへのサイドバンド接続が必要な場合は、公式の [Realtime のサーバー側制御](https://developers.openai.com/api/docs/guides/realtime-server-controls/) ガイドを参照してください。
- このリポジトリには、ブラウザー側の `RTCPeerConnection` の抽象化や、そのまま使えるブラウザー向けの WebRTC サンプルコードは含まれていません。

また、このリポジトリには現在、ブラウザーでの WebRTC と Python によるサイドバンド接続を組み合わせたコード例も含まれていません。

## カスタムエンドポイントと接続先 {#custom-endpoints-and-attach-points}

[`RealtimeModelConfig`][agents.realtime.model.RealtimeModelConfig] のトランスポート設定を使って、デフォルトのトランスポートの動作をカスタマイズできます。

- `url`: WebSocket エンドポイントを上書きします
- `headers`: Azure の認証ヘッダーなど、明示的にヘッダーを指定します
- `api_key`: API キーを直接、またはコールバック経由で渡します
- `call_id`: 既存のリアルタイム通話に接続します。このリポジトリでは、SIP のコード例を紹介しています。
- `playback_tracker`: 割り込み処理のために、実際の再生の進捗を報告します

構成を選んだら、ライフサイクルの詳細と利用できる機能について、[リアルタイムエージェントガイド](guide.md)を参照してください。