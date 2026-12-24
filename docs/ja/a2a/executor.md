---
search:
  exclude: true
---
# A2A によるエージェントの提供

[`A2AExecutor`](../ref/extensions/a2a/executor.md#agents.extensions.a2a.executor.A2AExecutor) を使用すると、既存の `Agent` を公式の A2A Python SDK 経由で提供できます。呼び出し元は、エージェントのツールや非公開の実行状態にアクセスすることなく、処理を依頼し、ステータスを確認し、結果を取得できます。

## クイックスタート {#quickstart}

[拡張機能をインストール](index.md#install-the-extension)し、[Agents SDK リポジトリ](https://github.com/openai/openai-agents-python)のルートから [uv](https://docs.astral.sh/uv/) で[倉庫サービス](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/server.py)を起動します。このサービスは固定の在庫データを使う[スクリプト化されたモデル](../testing.md)で動作し、OpenAI API キーは不要です。このデモには認証がないため、ループバックインターフェースでのみ実行してください。

```bash
uv run --extra a2a --with uvicorn python -m uvicorn examples.a2a.server:create_app --factory --host 127.0.0.1 --port 8765
```

サーバーを 1 つだけ起動したまま、別のターミナルで[クライアントからの在庫照会](client.md#quickstart)を実行します。クライアントは `blue mugs` を送信します。エグゼキューターは `{"product": "blue mugs", "available": 7}` を含む JSON アーティファクトを付けて、完了済みのタスクを返します。

ポートを開かずにエグゼキューターを試すには、`uv run --extra a2a python -m examples.a2a.basic` を実行します。[インプロセスのコード例](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/basic.py)では、結果をテキストとして扱い、`Seven blue mugs available.` を出力します。

## エグゼキューターの仕組み {#how-the-executor-works}

| コンポーネント | 役割 |
| --- | --- |
| アプリケーション | エージェントの選択、カードの公開、リクエストの認可、ストレージと共有リソースの管理を行います。 |
| A2A リクエストハンドラー | プロトコル操作を振り分け、公開タスクを保存し、購読者にイベントを配信します。 |
| `A2AExecutor` | 新しいメッセージをエージェントの入力に変換し、実行を準備し、ステータスとアーティファクトを公開します。 |
| [`Runner.run()`](../running_agents.md) | ツール、ガードレール、中断処理を含め、エージェントを実行します。 |

各エグゼキューターは、固定のエージェントを 1 つ使用します。新しいタスクはユーザーメッセージから始まります。一時停止中のタスクに有効なフォローアップが届くと、非公開の承認判断が記録されているかを確認します。[タスクのライフサイクル](https://a2a-protocol.org/v1.0.0/topics/life-of-a-task/)では、呼び出し元が確認できる情報について説明しています。

## エージェントカードの公開とリクエストの処理 {#publish-an-agent-card-and-serve-requests}

[エージェントの検出](https://a2a-protocol.org/v1.0.0/topics/agent-discovery/)は、エージェントカードから始まります。サービスが実際にサポートするスキル、入出力形式、機能を記載します。倉庫サービスでは、`inventory` スキル、テキスト入力、JSON 出力、ストリーミングを公開しています。`supported_interfaces` エントリは `http://127.0.0.1:8765/rpc` を指し、バインディングには `JSONRPC`、プロトコルバージョンには `1.0` を指定しています。

以下のアプリは、[コード例のカード、出力型、モデルプロバイダー](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/server.py)を再利用します。独自のアプリに合わせるには、それらを独自の定義に置き換え、カードに記載した URL がデプロイ先のルートと一致することを確認してください。

```python
from contextlib import asynccontextmanager

from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore
from starlette.applications import Starlette

from agents import Agent, RunConfig
from agents.extensions.a2a import A2AExecutor
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider
from examples.a2a.server import CARD, Stock, WarehouseModels

set_trace_provider(DefaultTraceProvider())
agent = Agent(name="Warehouse", output_type=Stock)
config = RunConfig(model_provider=WarehouseModels(), tracing_disabled=True)
executor = A2AExecutor(agent, run_config=config)
handler = DefaultRequestHandler(
    agent_executor=executor,
    task_store=InMemoryTaskStore(),
    agent_card=CARD,
)


@asynccontextmanager
async def lifespan(app):
    try:
        yield
    finally:
        await handler.aclose()


app = Starlette(
    routes=[*create_agent_card_routes(CARD), *create_jsonrpc_routes(handler, "/rpc")],
    lifespan=lifespan,
)
```

アプリをリポジトリのルートに `warehouse.py` として保存します。元のサーバーを停止してから、`uv run --extra a2a --with uvicorn python -m uvicorn warehouse:app --host 127.0.0.1 --port 8765` を実行します。`curl http://127.0.0.1:8765/.well-known/agent-card.json` でカードを確認します。クライアントから再度照会を実行し、カードに記載されたインターフェースが動作することを確認します。

## メッセージからエージェント入力への変換 {#map-messages-to-agent-input}

デフォルトでは、エグゼキューターはテキストパートと JSON にエンコードしたデータパートを改行で連結します。たとえば、テキストパート `blue mugs` は、そのまま Runner に渡す入力文字列になります。カスタム形式を検証する場合、添付ファイルを受け付ける場合、モデル入力項目のリストを生成する場合は、`input_mapper` を使用します。

このコード例では、新しいタスクの入力を 1 つのテキストパートに制限します。ハンドラーを作成する前に、上のエグゼキューターの生成処理を次のコードに置き換えます。

```python
from a2a.types import Message


def product_name(message: Message) -> str:
    if len(message.parts) != 1 or not message.parts[0].HasField("text"):
        raise ValueError("Expected one product name")
    return message.parts[0].text.strip()


executor = A2AExecutor(agent, run_config=config, input_mapper=product_name)
```

結果が空の場合、または `ValueError` が発生した場合は、実行前に入力が拒否されます。承認後に再開する際、エグゼキューターはこのマッパーを呼び出しません。[添付ファイルのマッピング](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/custom_input.py)を参照してください。

## 結果のアーティファクトとしての返却 {#return-results-as-artifacts}

デフォルトのマッパーは、最終出力を 1 つのアーティファクトに変換します。呼び出し元が両方の形式を受け付ける場合、文字列は `text/plain` パートに、構造化された結果は `application/json` データパートになります。呼び出し元がテキストのみを受け付ける場合、エグゼキューターは構造化された結果を JSON テキストにエンコードできます。

公開するフィールドを選択したり、複数のアーティファクトを返したりするには、`output_mapper(result, request)` を使用します。カスタムマッパーは、リクエストで指定された出力モードに従う必要があります。各アーティファクトには、タスク内で一意の ID と、少なくとも 1 つのパートを設定してください。[カスタム出力のコード例](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/custom_output.py)では、棚の位置を非公開にしたまま、概要と在庫数を返します。

エグゼキューターは、実行が正常に完了した後にのみ、このマッパーを呼び出します。空のリストを返すのは、タスクにすでにアーティファクトがある場合に限ります。[出力モードの選択](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/output_modes.py)を参照してください。

## コンテキスト、セッション、フックの準備 {#prepare-context-sessions-and-hooks}

有効な試行ごとにアプリケーションデータを取得するには、`prepare(request)` を渡します。このコールバックは A2A の `RequestContext` を受け取り、[`A2ARunOptions`](../ref/extensions/a2a/executor.md#agents.extensions.a2a.executor.A2ARunOptions) 辞書を返します。入力マッパー、準備コールバック、出力マッパーは、それぞれ同期でも非同期でも実装できます。

| オプション | 用途 |
| --- | --- |
| `context` | アクセスが許可された店舗の所在地や接続ファクトリーなど、ツールが使う[ローカルデータ](../context.md)です。 |
| `session` | 会話履歴を提供する SDK の `Session` です。 |
| `hooks` | ツールの実行開始を通知するなど、実行単位のフックです。 |

承認判断が保留中であっても、承認を確認するたびに、その前に準備処理が実行されます。準備処理は、繰り返し実行しても安全なようにしてください。渡したリソースはアプリケーションが管理します。たとえば、共有ファクトリーを使って、[ツールが自身の接続を開閉する](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/tool_resources.py)ことができます。

### 会話履歴の維持 {#maintain-conversation-history}

クライアントが[コンテキスト ID を再利用する](client.md#continue-a-conversation)と、サービスは新しいタスクを以前の会話に関連付けることができます。エージェントに履歴を渡すには、`prepare` で、認証済みの所有者とコンテキストに対応する [Session](../sessions/index.md) を取得します。呼び出し元が指定した ID を使って保存済みデータにアクセスする前に、所有権を確認してください。

`uv run --extra a2a python -m examples.a2a.conversation` を実行します。[会話のコード例](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/conversation.py)では、ID の異なる 2 つのタスクを作成します。どちらも同じ SQLite セッションを使用するため、2 回目の実行で最初の商品を思い出せます。

## 進捗とアーティファクトの公開 {#publish-progress-and-artifacts}

エグゼキューターが `Runner.run()` を使用している間、A2A ハンドラーは[タスクイベントをストリーミング](https://a2a-protocol.org/v1.0.0/topics/streaming-and-async/)できます。ストリームには、公開のタスク更新と、完成したアーティファクトが流れます。エグゼキューターは、モデルのトークンや `Runner.run_streamed()` イベントを転送しません。

`prepare` で [`with_publisher()`](../ref/extensions/a2a/executor.md#agents.extensions.a2a.executor.with_publisher) を使用すると、その実行用の [`A2APublisher`](../ref/extensions/a2a/executor.md#agents.extensions.a2a.A2APublisher) をフックやツールコンテキストに渡せます。在庫照会ツールを呼び出すエージェントでは、ハンドラーを作成する前にこのフックを設定してください。

```python
from agents import RunHooks
from agents.extensions.a2a import A2APublisher, with_publisher


class Progress(RunHooks):
    def __init__(self, publish: A2APublisher):
        self.publish = publish

    async def on_tool_start(self, context, agent, tool):
        await self.publish("Checking stock")


executor = A2AExecutor(
    agent,
    run_config=config,
    prepare=lambda request: {"hooks": with_publisher(Progress)},
)
```

クイックスタートのモデルはツールを使わずに回答します。実際のツールでフックが動作することを確認するには、`uv run --extra a2a python -m examples.a2a.progress` を実行します。[進捗のコード例](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/progress.py)では、最終回答の前にステータスメッセージと処理の受領記録を公開します。

実行中は、各更新の呼び出しを await してください。呼び出しが成功すると、イベントがキューに登録されます。保存と配信は別途行われます。パブリッシャーは保存する状態に含めず、再開時に新しいインスタンスを紐付けてください。[ツールからの公開](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/publish_from_tool.py)を参照してください。個々のイベントを確認するには、ストリーミング対応の A2A クライアントを使用します。

## 承認の処理とタスクの再開 {#handle-approvals-and-resume-tasks}

エグゼキューターは、ツールの承認待ちで中断した実行を再開できます。モデルが[推論の期限](../running_agents.md#persistent-reasoning)や別のチェックポイントで一時停止した場合、エグゼキューターはタスクを失敗として扱います。そのチェックポイントを承認ハンドラーに渡すことはありません。

[人による承認](../human_in_the_loop.md)が必要なツールを使う場合は、エグゼキューターの生成時に `approvals=...` を指定します。承認ハンドラーがなければ、中断した実行は失敗します。[`A2AApprovalHandler`](../ref/extensions/a2a/executor.md#agents.extensions.a2a.executor.A2AApprovalHandler) の 2 つの非同期メソッドを実装してください。

1. **一時停止状態の保存。** `save(request, state)` では、`RunState` を、認証済みの所有者、タスク、コンテキスト、承認の世代とともに非公開で保存します。保存が成功すると、エグゼキューターは `INPUT_REQUIRED` を報告します。
2. **判断の記録。** 信頼できるアプリケーションフローを使って、実際の中断に対して承認または拒否を記録します。リモートから「Approved」と書かれたメッセージが届いても、それだけでツールを実行する権限が与えられるわけではありません。
3. **判断の確認。** [クライアントのフォローアップ](client.md#respond-to-an-input-request)によって、`prepare`、続いて `claim(request)` が呼び出されます。エグゼキューターは入力マッパーを呼び出さず、フォローアップのテキストもモデルに送りません。判断が保留中は、`claim(request)` が `None` を返すようにします。
4. **一度だけ再開。** 所有権とタスクがまだ有効であることを確認します。現在の判断をアトミックに取得し、復元した `RunState` にその判断を適用して返します。実行は完了することも、再び一時停止することもあります。

`uv run --extra a2a python -m examples.a2a.approval` を試し、次に `--reject` でも同じ手順を試します。[予約のコード例](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/approval.py)では、タスクが一時停止している間にエグゼキューターを入れ替えます。入れ替え後のエグゼキューターも、同じアプリケーションのストアを使用します。

アプリケーションが、判断を消費する前に一時的な障害が発生したと確認できる場合は、[`A2ARetryableResumeError`](../ref/extensions/a2a/executor.md#agents.extensions.a2a.executor.A2ARetryableResumeError) を使用してタスクを一時停止のままにできます。判断の取得やツール呼び出しの成否が不明な場合は、再試行する前に、保存済みの判断と外部で発生した副作用を照合し、整合性を確保してください。[一時的な障害](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/retryable_resume.py)と[承認後の失敗](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/after_approval.py)を比較してください。

## キャンセルと失敗への対応 {#handle-cancellation-and-failures}

クライアントは[キャンセルをリクエスト](client.md#monitor-and-cancel-tasks)できます。購読を閉じても、その購読者への配信が止まるだけです。Runner は協調的に処理を停止します。ツールがまだリソースを解放している間に、クライアントに `CANCELED` が表示されることがあります。完了済みの書き込みやすでに公開されたアーティファクトは、キャンセルや失敗の後も残る場合があります。

`uv run --extra a2a python -m examples.a2a.cancel` を実行すると、元のストリームに[キャンセルイベント](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/cancel.py)が表示されます。

## デプロイ前の確認事項 {#before-deploying}

- 呼び出し元を認証し、タスクやコンテキストごとにアクセスを認可してください。認証情報、非公開のチェックポイント、内部ツールの出力を公開イベントに含めないでください。
- 再起動後もタスクを保持する必要がある場合は、インメモリのタスクストアを置き換えてください。非公開の承認状態は信頼できるストレージに保存し、タスクが終了したら古い判断を無効にしてください。
- タスク ID の名前空間ごとに 1 つのエグゼキューターを使用してください。各タスクのフォローアップは一度に 1 件ずつ処理してください。実行中のタスクに対するキャンセルは、そのタスクを実行しているワーカーとイベントループにルーティングしてください。
- ブロッキング処理には期限を設けてください。共有リソースは利用側の処理が終わるまで使える状態に保ち、シャットダウン時にはハンドラーを閉じ、再起動後は未完了の処理の状態を照合して整合性を確保してください。

[エグゼキューターの API リファレンス](../ref/extensions/a2a/executor.md)と[エグゼキューターのすべてのコード例](https://github.com/openai/openai-agents-python/tree/main/examples/a2a)を参照してください。