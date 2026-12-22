---
search:
  exclude: true
---
# Agent2Agent (A2A)

[Agent2Agent (A2A)](https://a2a-protocol.org/v1.0.0/topics/what-is-a2a/) を使うと、独立してデプロイされたエージェント同士がメッセージを交換し、作業の進捗を追跡し、結果を届けられます。たとえば、購買エージェントは、倉庫エージェントがどのモデル、ツール、フレームワークを使っているかを知らなくても、在庫数の確認を依頼できます。

| やりたいこと | 参照先 |
| --- | --- |
| Python またはツールから既存の A2A サービスを呼び出す | [クライアント](client.md) |
| Agents SDK のエージェントを A2A クライアントから利用できるようにする | [エグゼキューター](executor.md) |

どちらも単独で利用できます。両方を組み合わせて試すには、[倉庫サービス](executor.md#quickstart)を起動し、[クライアントから在庫を照会](client.md#quickstart)します。この例ではスクリプトで動作を定義したモデルを使うため、OpenAI API キーは不要です。

## A2A の利用場面 {#when-to-use-a2a}

誰が作業を制御するかに応じて、コンポーネントの接続方法を選択します。

| 目的 | 連携方法 |
| --- | --- |
| 同じアプリケーション内の別のエージェントに実行の制御を移す | [ハンドオフ](../handoffs.md) |
| マネージャーエージェントが専門エージェントを呼び出し、その結果を自身の応答に使う | [Agents as tools](../multi_agent.md) |
| エージェントがサーバーのツールやリソースにアクセスできるようにする | [Model Context Protocol (MCP)](../mcp.md) |
| 作業の進め方を自ら決める独立したサービスに作業を委任する | A2A |

これらの方法は組み合わせて使えます。購買エージェントは、A2A メッセージを送信する関数ツールを呼び出せます。倉庫エージェントは、MCP ツールを使って在庫データベースを照会できます。[A2A と MCP](https://a2a-protocol.org/v1.0.0/topics/a2a-and-mcp/) を参照してください。

## 拡張機能のインストール {#install-the-extension}

```bash
pip install 'openai-agents[a2a]'
```

この拡張機能には、[公式の A2A Python SDK](https://github.com/a2aproject/a2a-python) が含まれています。Agents SDK の連携機能は `agents.extensions.a2a` から、`Message` や `Task` などのプロトコル型は `a2a.types` からインポートします。

## リクエスト処理の流れ {#how-a-request-works}

```text
Purchasing application                     Warehouse service
A2AClient                                  A2A request handler
    |----- Fetch Agent Card --------------------->|
    |<---- Skills and supported interfaces -------|
    |----- SendMessage("blue mugs") ------------->|-- A2AExecutor
    |                                             |       |
    |                                             |   Runner.run()
    |<---- Completed task with stock report ------|<------+
```

倉庫サービスは、構造化された結果を含むタスクを返します。他のサービスでは、メッセージですぐに応答したり、追加の入力を求めたりすることもあります。[A2A の基本概念](https://a2a-protocol.org/v1.0.0/topics/key-concepts/)では、各ステップでやり取りされるオブジェクトについて説明しています。

| プロトコルの概念 | 在庫照会での意味 |
| --- | --- |
| エージェントカード | 倉庫サービスのスキル、エンドポイント、対応形式を記述します。どのエンドポイントを信頼するかは、アプリケーションが選択します。 |
| メッセージとパート | メッセージは 1 つ以上のパートで構成されます。リクエストにはテキストパートが含まれます。応答には構造化データを含められます。 |
| タスク | ID とステータスを持つ作業単位です。呼び出し元が ID を受け取った時点では、在庫の再確認がまだ進行中の場合があります。 |
| アーティファクト | タスクが生成する結果です。在庫レポートには、商品とその利用可能な数量を示す JSON データパートが含まれます。 |
| コンテキスト | 関連するやり取りをまとめます。2 件の在庫照会は、それぞれ異なるタスク ID を持ちながら、同じ `context_id` を共有できます。 |

次の操作を判断するには、[タスクのライフサイクル](https://a2a-protocol.org/v1.0.0/topics/life-of-a-task/)を参照してください。たとえば、同じタスクで[入力要求に応答する](client.md#respond-to-an-input-request)ことも、最初のタスクが完了した後に[同じ会話で別のタスクを開始する](client.md#continue-a-conversation)こともできます。

## 対応するプロトコル機能 {#supported-protocol-features}

[クライアント](../ref/extensions/a2a/client.md)は **JSON-RPC を介した A2A 1.0** を使用します。エージェントカードを検証し、`SendMessage`、`GetTask`、`CancelTask` に対応します。ポーリングで更新を確認することもできます。ストリーミングのサブスクリプション、プッシュ通知、必須の拡張機能、テナント固有のインターフェース、その他のバインディングを利用する場合は、公式の A2A Python SDK を直接使用してください。

[エグゼキューター](../ref/extensions/a2a/executor.md)は、1 つのエージェントを公式 SDK のリクエストハンドラーに接続します。ハンドラーはプロトコルに沿ってリクエストを処理し、公開タスクを管理します。エグゼキューターはエージェントを実行し、ハンドラーのイベントストリームに[進捗とアーティファクトを配信](executor.md#publish-progress-and-artifacts)できます。認証、認可、非公開の実行状態は、アプリケーションが管理します。

操作と通信形式の全容については、[A2A 1.0 仕様](https://a2a-protocol.org/v1.0.0/specification/)を参照してください。