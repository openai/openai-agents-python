---
search:
  exclude: true
---
# A2A によるエージェントの提供

[`A2AExecutor`](../ref/extensions/a2a/executor.md#agents.extensions.a2a.executor.A2AExecutor) を使うと、既存の `Agent` を公式の A2A Python SDK 経由で提供できます。呼び出し元は、エージェントのツールや非公開の実行状態にアクセスすることなく、作業を依頼し、ステータスを確認し、結果を取得できます。

## クイックスタート {#quickstart}

[拡張機能をインストール](index.md#install-the-extension)し、[Agents SDK リポジトリ](https://github.com/openai/openai-agents-python)のルートから [uv](https://docs.astral.sh/uv/) で[倉庫サービス](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/server.py)を起動します。このサービスは、固定の在庫データを使う[スクリプト化されたモデル](../testing.md)で動作するため、OpenAI API キーは不要です。このデモには認証がないため、ループバックインターフェースでのみ実行してください。

```bash
uv run --extra a2a --with uvicorn python -m uvicorn examples.a2a.server:create_app --factory --host 127.0.0.1 --port 8765
```

サーバーは 1 つだけ起動したまま、別のターミナルで[クライアントから在庫を照会](client.md#quickstart)します。クライアントは `blue mugs` を送信します。エグゼキューターは、`{"product": "blue mugs", "available": 7}` を含む JSON アーティファクトが付いた完了済みタスクを返します。

ポートを開かずにエグゼキューターを試すには、`uv run --extra a2a python -m examples.a2a.basic` を実行します。[インプロセスで実行するコード例](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/basic.py)では、テキスト形式の結果を使い、`Seven blue mugs available.` を出力します。

## エグゼキューターの仕組み {#how-the-executor-works}

| コンポーネント | 役割 |
| --- | --- |
| アプリケーション | エージェントの選択、カードの公開、リクエストの認可、ストレージと共有リソースの管理を行います。 |
| A2A リクエストハンドラー | プロトコル操作を振り分け、公開タスクを保存し、購読者にイベントを配信します。 |
| `A2AExecutor` | 新しいメッセージをエージェントの入力に変換し、実行を準備して、ステータスとアーティファクトを公開します。 |
| [`Runner.run()`](../running_agents.md) | エージェントを実行し、ツール、ガードレール、中断を処理します。 |

各エグゼキューターは、あらかじめ指定された 1 つのエージェントを使用します。新しいタスクはユーザーメッセージから始まります。一時停止中のタスクに有効なフォローアップが届くと、非公開の承認判断が記録されているかを確認します。呼び出し元が確認できる内容については、[タスクのライフサイクル](https://a2a-protocol.org/v1.0.0/topics/life-of-a-task/)を参照してください。

## エージェントカードの公開とリクエストの処理 {#publish-an-agent-card-and-serve-requests}

[エージェントの検出](https://a2a-protocol.org/v1.0.0/topics/agent-discovery/)は、エージェントカードから始まります。サービスが実際に対応しているスキル、入出力形式、機能を記載してください。倉庫サービスは、`inventory` スキル、テキスト入力、JSON 出力、ストリーミングに対応していることを公開します。`supported_interfaces` のエントリーは `http://127.0.0.1:8765/rpc` を指し、バインディングは `JSONRPC`、プロトコルバージョンは `1.0` です。

次のアプリは、[コード例のカード、出力型、モデルプロバイダー](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/server.py)を再利用します。独自のアプリに合わせるには、これらの定義を差し替え、カードに記載する URL がデプロイ先のルートと一致するようにしてください。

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

アプリをリポジトリのルートに `warehouse.py` として保存します。元のサーバーを停止し、`uv run --extra a2a --with uvicorn python -m uvicorn warehouse:app --host 127.0.0.1 --port 8765` を実行します。`curl http://127.0.0.1:8765/.well-known/agent-card.json` でカードの内容を確認します。もう一度クライアントから照会し、カードに記載したインターフェースが動作することを確認します。

## メッセージからエージェント入力への変換 {#map-messages-to-agent-input}

デフォルトでは、エグゼキューターはテキストパートと JSON にエンコードしたデータパートを改行で連結します。たとえば、テキストパート `blue mugs` は、Runner に渡される入力文字列になります。独自の形式を検証する場合、添付ファイルを受け付ける場合、またはモデル入力項目のリストを生成する場合は、`input_mapper` を使います。

このコード例では、新しいタスクの入力を 1 つのテキストパートに限定します。ハンドラーを作成する前に、上記のエグゼキューターの生成部分を次のコードに置き換えます。

```python
from a2a.types import Message


def product_name(message: Message) -> str:
    if len(message.parts) != 1 or not message.parts[0].HasField("text"):
        raise ValueError("Expected one product name")
    return message.parts[0].text.strip()


executor = A2AExecutor(agent, run_config=config, input_mapper=product_name)
```

結果が空の場合や `ValueError` の場合は、実行が始まる前に入力が拒否されます。承認後の再開時には、エグゼキューターはこのマッパーを呼び出しません。[添付ファイルのマッピング](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/custom_input.py)を参照してください。

## アーティファクトとしての結果の返却 {#return-results-as-artifacts}

デフォルトのマッパーは、最終出力を 1 つのアーティファクトに変換します。呼び出し元が両方の形式を受け入れる場合、文字列は `text/plain` パートに、構造化された結果は `application/json` データパートになります。呼び出し元がテキストのみを受け入れる場合、エグゼキューターは構造化された結果を JSON テキストにエンコードできます。

公開するフィールドを選んだり、複数のアーティファクトを返したりするには、`output_mapper(result, request)` を使います。カスタムマッパーでは、要求された出力モードに従ってください。各アーティファクトにはタスク内で一意の ID を割り当て、少なくとも 1 つのパートを含めます。[出力をカスタマイズするコード例](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/custom_output.py)では、棚の位置を非公開にしたまま、概要と在庫数を返します。

エグゼキューターは、実行が正常に完了した場合にのみこのマッパーを呼び出します。空のリストを返せるのは、タスクにすでにアーティファクトがある場合だけです。[出力モードの選択](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/output_modes.py)を参照してください。

## コンテキスト、セッション、フックの準備 {#prepare-context-sessions-and-hooks}

有効な試行ごとにアプリケーションデータを取得するには、`prepare(request)` を渡します。このコールバックは A2A の `RequestContext` を受け取り、[`A2ARunOptions`](../ref/extensions/a2a/executor.md#agents.extensions.a2a.executor.A2ARunOptions) の辞書を返します。入力マッパー、準備コールバック、出力マッパーは、それぞれ同期でも非同期でも実装できます。

| オプション | 用途 |
| --- | --- |
| `context` | アクセスが許可された店舗の所在地や接続ファクトリーなど、ツールが使う[ローカルデータ](../context.md)。 |
| `session` | 会話履歴を提供する SDK の `Session`。 |
| `hooks` | ツールの開始を通知するなど、実行単位で動作するフック。 |

準備処理は、判断が保留中の場合も含め、承認の確認前に毎回実行されます。繰り返し実行しても問題がないようにしてください。提供するリソースはアプリケーションが管理します。たとえば、共有ファクトリーを使って[ツール自身が接続を開閉する](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/tool_resources.py)こともできます。

### 会話履歴の維持 {#maintain-conversation-history}

クライアントが[コンテキスト ID を再利用](client.md#continue-a-conversation)すると、サービスは新しいタスクを以前の会話に関連付けられます。エージェントに履歴を渡すには、`prepare` で、認証済みの所有者とコンテキストに対応する [Session](../sessions/index.md) を取得します。呼び出し元から渡された ID を使って保存済みデータにアクセスする前に、所有権を確認してください。

`uv run --extra a2a python -m examples.a2a.conversation` を実行します。[会話のコード例](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/conversation.py)では、異なる ID を持つ 2 つのタスクを作成します。どちらも同じ SQLite セッションを使用するため、2 回目の実行で最初の商品を思い出せます。

## 進捗とアーティファクトの公開 {#publish-progress-and-artifacts}

エグゼキューターが `Runner.run()` を使っている間、A2A ハンドラーは[タスクイベントをストリーミング](https://a2a-protocol.org/v1.0.0/topics/streaming-and-async/)できます。このストリームでは、公開タスクの更新情報と、アーティファクト全体が配信されます。エグゼキューターはモデルのトークンや `Runner.run_streamed()` イベントを転送しません。

`prepare` 内で [`with_publisher()`](../ref/extensions/a2a/executor.md#agents.extensions.a2a.executor.with_publisher) を使うと、フックやツールのコンテキストに、その実行で使う [`A2APublisher`](../ref/extensions/a2a/executor.md#agents.extensions.a2a.A2APublisher) を渡せます。在庫照会ツールを呼び出すエージェントでは、ハンドラーを作成する前に次のフックを設定します。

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

クイックスタートのモデルは、ツールを呼び出さずに直接回答します。実際のツール呼び出しでフックが動作することを確認するには、`uv run --extra a2a python -m examples.a2a.progress` を実行します。[進捗を公開するコード例](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/progress.py)では、最終回答の前にステータスメッセージと受領証を公開します。

実行中は、更新処理が終わるのをその都度待ってください。呼び出しが成功すると、イベントがキューに入ります。保存と配信は別に行われます。パブリッシャーは保存する状態に含めず、再開時に新しいものをバインドしてください。[ツールからの公開](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/publish_from_tool.py)を参照してください。個々のイベントを確認するには、ストリーミングに対応した A2A クライアントを使います。

## 承認の処理とタスクの再開 {#handle-approvals-and-resume-tasks}

[人による承認](../human_in_the_loop.md)が必要なツールを使う場合は、エグゼキューターの生成時に `approvals=...` を指定します。承認ハンドラーがなければ、中断した実行は失敗します。[`A2AApprovalHandler`](../ref/extensions/a2a/executor.md#agents.extensions.a2a.executor.A2AApprovalHandler) の 2 つの非同期メソッドを実装してください。

1. **一時停止状態の保存。** `save(request, state)` で、`RunState` を、認証済みの所有者、タスク、コンテキスト、承認の世代とともに非公開で保存します。保存に成功すると、エグゼキューターは `INPUT_REQUIRED` を報告します。
2. **判断の記録。** 信頼できるアプリケーションのフローを使って、実際に発生した中断に対して承認または拒否を記録します。リモートから「承認済み」というメッセージが届いても、それだけではツールを実行する権限にはなりません。
3. **判断の確認。** [クライアントからのフォローアップ](client.md#respond-to-an-input-request)を受けると、`prepare` に続いて `claim(request)` が呼び出されます。エグゼキューターは入力マッパーを呼び出さず、フォローアップのテキストもモデルに渡しません。判断が保留中は、`claim(request)` が `None` を返すようにします。
4. **一度だけの再開。** 所有権と、タスクがまだ有効であることを確認します。現在の判断をアトミックに取得して他の処理が使えないようにし、その判断を適用した、復元済みの `RunState` を返します。実行は完了することも、再び一時停止することもあります。

`uv run --extra a2a python -m examples.a2a.approval` を試し、次に `--reject` で繰り返します。[予約のコード例](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/approval.py)では、タスクが一時停止している間にエグゼキューターを入れ替えます。新しいエグゼキューターは、同じアプリケーションのストアを使います。

承認判断を消費する前に一時的な障害が発生したとアプリケーションが把握している場合、[`A2ARetryableResumeError`](../ref/extensions/a2a/executor.md#agents.extensions.a2a.executor.A2ARetryableResumeError) でタスクを一時停止のままにできます。判断の取得やツール呼び出しの成否が不明な場合は、保存済みの判断と外部への影響を照合し、整合性を確認してから再試行してください。[一時的な障害](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/retryable_resume.py)と[承認後の失敗](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/after_approval.py)のコード例を比較してください。

## キャンセルと失敗への対処 {#handle-cancellation-and-failures}

クライアントは[キャンセルを要求](client.md#monitor-and-cancel-tasks)できます。購読を閉じても、その購読者への配信が止まるだけです。Runner は協調的に処理を停止します。ツールがまだリソースを解放している途中でも、クライアントには `CANCELED` と表示されることがあります。キャンセルや失敗が発生しても、完了した書き込みや公開済みのアーティファクトは残る場合があります。

`uv run --extra a2a python -m examples.a2a.cancel` を実行すると、元のストリーム上で[キャンセルイベント](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/cancel.py)を確認できます。

## デプロイ前の確認事項 {#before-deploying}

- 呼び出し元を認証し、タスクとコンテキストごとにアクセスを認可してください。認証情報、非公開のチェックポイント、ツールの内部出力を公開イベントに含めないでください。
- 再起動後もタスクを保持する必要がある場合は、インメモリのタスクストアを置き換えてください。非公開の承認状態は信頼できるストレージに保管し、タスクが終了したら、残っている古い判断を無効化してください。
- タスク ID の名前空間ごとに 1 つのエグゼキューターを使ってください。各タスクのフォローアップは一度に 1 件だけ処理してください。実行中のタスクに対するキャンセル要求は、そのタスクを実行しているワーカーとイベントループに送ってください。
- ブロッキング処理には期限を設けてください。共有リソースは利用側の処理が完了するまで使える状態に保ち、シャットダウン時はハンドラーを閉じ、再起動後は未完了の処理の状態を確認して整合性を取ってください。

[エグゼキューターの API リファレンス](../ref/extensions/a2a/executor.md)と[エグゼキューターの全コード例](https://github.com/openai/openai-agents-python/tree/main/examples/a2a)を参照してください。