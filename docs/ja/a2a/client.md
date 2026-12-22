---
search:
  exclude: true
---
# A2A によるリモートエージェントの呼び出し

[`A2AClient`](../ref/extensions/a2a/client.md#agents.extensions.a2a.client.A2AClient) を使うと、Python からリモートエージェントを呼び出せます。直接リクエストを送ることも、[関数ツール](#call-a-remote-agent-from-a-tool)を介して、特定の操作をローカルエージェントから使えるようにすることもできます。

## クイックスタート {#quickstart}

[A2A 拡張機能をインストールします](index.md#install-the-extension)。このローカルデモでは、[Agents SDK リポジトリ](https://github.com/openai/openai-agents-python)のルートで [uv](https://docs.astral.sh/uv/) を使います。まず、1 つ目のターミナルで[サンプルの倉庫サービス](executor.md#quickstart)を起動します。デモはループバック上で動作し、認証は行いません。ローカルのテストデータのみを使用してください。

```bash
uv run --extra a2a --with uvicorn python -m uvicorn examples.a2a.server:create_app --factory --host 127.0.0.1 --port 8765
```

このコードをリポジトリのルートに `lookup.py` として保存します。倉庫サービスは商品名を受け取り、JSON 形式の在庫レポートを 1 件含むタスクを返します。レポートを読む前に、タスクの状態を確認してください。

```python
import asyncio

from a2a.helpers import get_data_parts, get_message_text
from a2a.types import Message, TaskState
from pydantic import BaseModel, Field

from agents.extensions.a2a import A2AClient


class Stock(BaseModel):
    product: str
    available: int = Field(ge=0)


client = A2AClient(
    rpc_url="http://127.0.0.1:8765/rpc",
    card_url="http://127.0.0.1:8765/.well-known/agent-card.json",
)


async def main():
    reply = await client.send_message("blue mugs", accepted_output_modes=["application/json"])
    if isinstance(reply, Message):
        print(get_message_text(reply))
    elif reply.status.state == TaskState.TASK_STATE_COMPLETED:
        report = Stock.model_validate(get_data_parts(reply.artifacts[0].parts)[0])
        print(f"{report.product}: {report.available} available")
    else:
        print(reply.id, TaskState.Name(reply.status.state))


if __name__ == "__main__":
    asyncio.run(main())
```

2 つ目のターミナルで、リポジトリのルートから `uv run --extra a2a python lookup.py` を実行します。`blue mugs: 7 available` が表示されます。以降のコード例でも使うため、サービスは起動したままにしてください。すべて試し終えたら、Ctrl+C で停止します。

## エージェントの検出 {#discover-an-agent}

[エージェントカード](https://a2a-protocol.org/v1.0.0/topics/agent-discovery/)には、サービスのスキル、インターフェース、機能が記載されています。エンドポイントの URL は、信頼できる情報源から取得してください。`card_url` を指定すると、クライアントは RPC のたびに事前にカードを取得し、設定済みの A2A 1.0 JSON-RPC エンドポイントがカードに記載されていることを確認します。カードの内容を明示的に確認することもできます。

以下のコード例では、`lookup.py` の定義を使います。`await` を使う文は、`main()` の中で実行してください。

```python
card = await client.discover()
print(card.name, [skill.id for skill in card.skills])
```

倉庫サービスは `inventory` スキルを公開しています。カードのテキストはリモートから取得したデータとして扱ってください。使用するエンドポイントと認証情報は、アプリケーションコードで決定してください。信頼できるスナップショットを再利用するには、新しいクライアントを作成するときに `card_url` の代わりに `card=card` を渡します。スナップショットを更新したら、そのクライアントも作り直してください。

## メッセージの送信と結果の読み取り {#send-a-message-and-read-the-result}

[`send_message()`](../ref/extensions/a2a/client.md#agents.extensions.a2a.client.A2AClient.send_message) は、プロトコルの [Send Message](https://a2a-protocol.org/v1.0.0/specification/#311-send-message) 操作を実装しています。テキスト、または `Part` オブジェクトのシーケンスを渡します。JSON 値にはデータパートを使います。JSON 文字列を送ると、テキストパートになります。

`accepted_output_modes` には、読み取れる形式が記載されています。返されたパートがサービスの仕様に合っていることを確認してから使用してください。クイックスタートでは、この倉庫サービスがデータパートを 1 つだけ返すことを想定しています。他のサービスでは、複数の成果物が返されたり、タスクを介さずに直接応答が返されたりすることがあります。

| レスポンス | 次の手順 |
| --- | --- |
| `Message` | メッセージのパートを読み取ります。ポーリング対象のタスクがない場合もあります。 |
| `SUBMITTED` または `WORKING` 状態の `Task` | タスク ID を保持し、[更新を確認します](#monitor-and-cancel-tasks)。 |
| `INPUT_REQUIRED` 状態の `Task` | サービスが必要としている情報を確認し、[タスクを続行します](#respond-to-an-input-request)。 |
| `AUTH_REQUIRED` 状態の `Task` | サービスの認証フローに従います。メッセージには認証情報を含めないでください。 |
| `COMPLETED` 状態の `Task` | 成果物を読み取ります。 |
| `FAILED`、`REJECTED`、または `CANCELED` 状態の `Task` | 終了状態に応じて処理します。RPC が成功しても、タスクが成功したとは限りません。 |

## 会話の継続 {#continue-a-conversation}

別の商品について問い合わせるには、前回の `context_id` を指定して新しいメッセージを送ります。倉庫サービスは別のタスクを作成します。そのコンテキストでどの履歴を保持するかは、サービスが決定します。

```python
first = await client.send_message("blue mugs")
if first.context_id:
    second = await client.send_message("green mugs", context_id=first.context_id)
    print(second.context_id == first.context_id)
```

コンテキスト ID がない場合もあります。ID を保存する場合は、その ID が属するサービスと認証済みユーザーに関連付けてください。[複数ターンのやり取り](https://a2a-protocol.org/v1.0.0/specification/#34-multi-turn-interactions)と[サーバー側の会話履歴](executor.md#maintain-conversation-history)を参照してください。

## 入力要求への応答 {#respond-to-an-input-request}

既存のタスクについてサービスから追加情報を求められた場合は、[`continue_task()`](../ref/extensions/a2a/client.md#agents.extensions.a2a.client.A2AClient.continue_task) を使用します。このメソッドは `GetTask` を呼び出して `INPUT_REQUIRED` であることを確認し、その後、タスク ID を付けて新しいメッセージを送信します。この 2 つの操作の間に、別の呼び出し元がタスクを変更する可能性があります。同時に応答する場合は、アプリケーション側で調整してください。

たとえば、サービスが検索対象の倉庫を尋ねることがあります。この関数は、タスクが拠点の選択を待っていることをアプリケーションで確認したうえで、構造化パートを使って応答します。

```python
from a2a.types import Part, Task
from google.protobuf.struct_pb2 import Value


async def select_site(peer: A2AClient, task: Task):
    site = Value()
    site.struct_value.update({"site": "east"})
    return await peer.continue_task(
        [Part(data=site)],
        task_id=task.id,
        context_id=task.context_id or None,
        accepted_output_modes=["application/json"],
    )
```

[構造化入力のコード例](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/client/structured.py)を、[ポート 8754 で動作する別のデモサービス](https://github.com/openai/openai-agents-python/tree/main/examples/a2a/client)で試してください。ポート 8765 のクイックスタート用サービスは、拠点の選択を求めません。[Executor の承認機能](executor.md#handle-approvals-and-resume-tasks)を使うサービスは、`INPUT_REQUIRED` を返すこともあります。その場合、後続の呼び出しでは、サービス側のアプリケーションで承認可否が決まったかどうかを確認します。

## タスクの監視とキャンセル {#monitor-and-cancel-tasks}

長時間かかる処理では、`return_immediately=True` を指定して、処理の完了を待たずに応答を返すようリクエストできます。ただし、サービス側ではすでに処理が完了している場合もあります。同じ接続先から受け取ったタスクには `refresh_task()` を、保存済みの ID には `get_task()` を使います。どちらも [Get Task](https://a2a-protocol.org/v1.0.0/specification/#313-get-task) 操作を 1 回実行します。

クイックスタート用サービスは、時間のかかる在庫の再集計をシミュレートします。この例では、最大 3 回のポーリング間隔にわたって状態を確認し、再集計がまだ実行中であればキャンセルをリクエストします。

```python
from a2a.types import Task

reply = await client.send_message("recount blue mugs", return_immediately=True)
active = {TaskState.TASK_STATE_SUBMITTED, TaskState.TASK_STATE_WORKING}
if isinstance(reply, Task):
    for _ in range(3):
        if reply.status.state not in active:
            break
        await asyncio.sleep(0.5)
        reply = await client.refresh_task(reply)
    if reply.status.state in active:
        reply = await client.cancel_task(reply.id, context_id=reply.context_id or None)
    print(TaskState.Name(reply.status.state))
```

[Cancel Task](https://a2a-protocol.org/v1.0.0/specification/#315-cancel-task) を送信するのは、[`cancel_task()`](../ref/extensions/a2a/client.md#agents.extensions.a2a.client.A2AClient.cancel_task) だけです。返された状態を確認してください。リクエストが届く前に処理が完了することもあります。ローカルでタイムアウトやキャンセルが発生しても、サービスに処理の停止は要求されません。

## ツールからのリモートエージェントの呼び出し {#call-a-remote-agent-from-a-tool}

モデルに公開する操作は、用途を限定してください。サービスの URL と認可は、アプリケーション側で管理します。このツールは、クイックスタートの `client` と `Stock` の定義を使い、指定された商品の検証済みの在庫数だけを返します。

```python
from typing import Literal

from agents import Agent
from agents.decorators import tool


@tool
async def check_stock(color: Literal["blue", "green"]) -> int:
    """Return the available mug count for the selected color."""
    product = f"{color} mugs"
    reply = await client.send_message(product, accepted_output_modes=["application/json"])
    if isinstance(reply, Message) or reply.status.state != TaskState.TASK_STATE_COMPLETED:
        raise ValueError("No completed stock report")
    report = Stock.model_validate(get_data_parts(reply.artifacts[0].parts)[0])
    if report.product != product:
        raise ValueError("Unexpected product")
    return report.available


buyer = Agent(name="Buyer", tools=[check_stock])
```

別のデモサービスを使った一連の実行手順については、[ツールのコード例](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/client/as_tool.py)を参照してください。実際のモデルで購入担当エージェントを動かすには、OpenAI API キーが必要で、利用料金が発生します。

## 認証と HTTP クライアントの設定 {#configure-authentication-and-http-clients}

本番環境では HTTPS を使用してください。非公開サービスでは、RPC の認証情報を渡すために、`httpx2.AsyncClient` を `http_client` として指定します。カードの取得は、デフォルトでは認証なしで行われます。カードの取得にも認証が必要な場合は、別の `card_http_client` を使用してください。認証情報の使用範囲は対象のエンドポイントに限定し、リトライやリクエストを再送する認証フローは無効にしてください。使用後は両方のクライアントを閉じます。[認証付きのエージェント検出](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/client/authenticated.py)を参照してください。

## エラーと結果が不明な場合の対処 {#handle-errors-and-uncertain-outcomes}

通信の失敗は、[`A2AError`](../ref/extensions/a2a/client.md#agents.extensions.a2a.client.A2AError) を捕捉して処理します。`reason` で失敗を分類し、`outcome_unknown` で処理による変更が生じていないか確認する必要があるかを判断します。たとえば、倉庫サービスが予約を受け付けた後にタイムアウトが発生することがあります。

- タスク ID がわかっている場合は、同じクライアントで `get_task(task_id, context_id=context_id)` を呼び出し、取得した結果をアプリケーション側の状態と照合してください。タスクがまだ入力待ちであっても、前回のリクエストが届かなかったとは限りません。
- 最初の応答が届かなかった場合は、サービスにリクエストの照会機能があれば使用してください。なければ処理を一時停止し、手動で状況を照合してください。`message_id` を再利用するだけでは、予約の重複は防げません。
- 呼び出し元の処理がキャンセルされた場合は、別の操作でタスクの状態を確認してください。クライアントはキャンセルを伝播し、リクエストを自動でリトライすることはありません。

期限、制限、エラーの理由については、[応答が失われた場合の復旧](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/client/reconcile.py)と[クライアント API リファレンス](../ref/extensions/a2a/client.md)を参照してください。