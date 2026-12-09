---
search:
  exclude: true
---
# セッション

Agents SDK には、複数回のエージェント実行にわたって会話履歴を自動的に維持する組み込みのセッションメモリが用意されており、ターン間で `.to_input_list()` を手動で処理する必要がありません。

セッションは特定のセッションの会話履歴を保存し、明示的にメモリを手動管理しなくても、エージェントがコンテキストを維持できるようにします。これは、エージェントに以前のやり取りを記憶させたいチャットアプリケーションや、複数ターンの会話を構築する場合に特に役立ちます。

SDK にクライアント側メモリを管理させたい場合は、セッションを使用します。同じ実行内では、セッションを実行レベルの継続オプション `conversation_id`、`previous_response_id`、`auto_previous_response_id` と組み合わせることはできません。代わりに OpenAI サーバー管理の継続を使用する場合は、セッションを重ねて使用せず、これらのメカニズムのいずれかを選択してください。

## クイックスタート {#quick-start}

```python
from agents import Agent, Runner, SQLiteSession

# Create agent
agent = Agent(
    name="Assistant",
    instructions="Reply very concisely.",
)

# Create a session instance with a session ID
session = SQLiteSession("conversation_123")

# First turn
result = await Runner.run(agent, "What city is the Golden Gate Bridge in?", session=session)
print(result.final_output)  # "San Francisco"

# Second turn - agent automatically remembers previous context
result = await Runner.run(agent, "What state is it in?", session=session)
print(result.final_output)  # "California"

# Also works with synchronous runner
result = Runner.run_sync(agent, "What's the population?", session=session)
print(result.final_output)  # "Approximately 39 million"
```

## 同じセッションによる中断された実行の再開 {#resuming-interrupted-runs-with-the-same-session}

承認待ちで実行が一時停止した場合は、同じセッションインスタンス、または同じセッション ID と同じ基盤ストレージバックエンドで構成された別のインスタンスを使用して再開し、再開後のターンが同じ保存済み会話履歴を継続するようにします。

```python
result = await Runner.run(
    agent, "Delete temporary files that are no longer needed.", session=session
)

if result.interruptions:
    state = result.to_state()
    for interruption in result.interruptions:
        state.approve(interruption)
    result = await Runner.run(agent, state, session=session)
```

## セッションの基本動作 {#core-session-behavior}

セッションメモリが有効な場合:

1. **各実行の前**: ランナーはセッションの会話履歴を自動的に取得し、入力項目の先頭に追加します。
2. **新しい項目の保存**: ランナーはユーザー入力、アシスタントの応答、ツール呼び出し、ツール出力をセッションに自動的に保存します。
3. **コンテキストの保持**: デフォルトでは、同じセッションを使用する次回の実行に保存済みの履歴が含まれます。

これにより、`.to_input_list()` を手動で呼び出して、実行間の会話状態を管理する必要がなくなります。

!!! warning "キャンセル後のツール結果の欠落"

    ツールの実行中にキャンセルまたはタイムアウトによって実行が停止すると、同じセッションを使用する次回の実行で、ツール呼び出しとその出力が欠落する場合があります。別のツールがまだ実行中である間に対象のツールが完了した場合でも、これが発生する可能性があります。

    たとえば、返金を再試行する前に、決済サービスを確認してください。サービスが冪等性キーをサポートしている場合は、その返金に元のキーを再利用します。新しいツール呼び出し ID では、元の返金を識別できません。サービスで重複を防止できず、完了済みまたは保留中の返金の可能性を除外できない場合は、処理を停止して[手動照合](../human_in_the_loop.md#recovering-after-a-crash)を行ってください。

## 履歴と新しい入力のマージ方法の制御 {#control-how-history-and-new-input-merge}

セッションを渡すと、通常、ランナーはモデル入力を次の順序で準備します。

1. セッション履歴（`session.get_items(...)` から取得）
2. 新しいターンの入力

モデル呼び出しの前にこのマージ手順をカスタマイズするには、[`RunConfig.session_input_callback`][agents.run.RunConfig.session_input_callback] を使用します。コールバックは次の 2 つのリストを受け取ります。

-   `history`: 取得されたセッション履歴（入力項目形式に正規化済み）
-   `new_input`: 現在のターンの新しい入力項目

モデルに送信する最終的な入力項目のリストを返します。

コールバックは両方のリストのコピーを受け取るため、安全に変更できます。SDK は返されたリストを使用してモデル入力を準備し、セッションに追加する項目を個別に識別します。履歴の並べ替えやフィルタリングによって、古い項目が再度保存されることはありません。

次の 2 つのコールバックでは、保存された各ターンに、ユーザーメッセージとそれに続くアシスタントの応答という正確に 2 つの項目が含まれていることを前提としています。推論やツール呼び出しを含むターンについては、[取得する履歴の制限](#limiting-retrieved-history)を参照してください。

```python
from agents import Agent, RunConfig, Runner, SQLiteSession


def keep_recent_history(history, new_input):
    # Keep only the last 10 history items, then append the new turn.
    return history[-10:] + new_input


agent = Agent(name="Assistant")
session = SQLiteSession("conversation_123")

result = await Runner.run(
    agent,
    "Continue from the latest updates only.",
    session=session,
    run_config=RunConfig(session_input_callback=keep_recent_history),
)
```

現在のターンの項目を書き換えるには、項目をその場で編集するか、`new_input` 内で新しいオブジェクトに置き換えたうえで、同じオブジェクトを返します。上記の `keep_recent_history` のように、新しいリストを構築することもできます。コピーを `new_input` に含めずに返した場合、SDK は、返されたリストから除外したものも含め、同じフィールドと値を持つ履歴項目にそのコピーを対応付けることがあります。その場合、モデルには書き換え後の内容が渡されますが、SDK はそれをセッションに追加しません。

次のコールバックは、直前のやり取りを保持し、新しいメッセージから空白を取り除きます。`new_input` の各項目が、文字列の `content` を持つユーザーメッセージの辞書であることを前提としています。

```python
def trim_user_messages(history, new_input):
    new_input[:] = [{**item, "content": item["content"].strip()} for item in new_input]
    return history[-2:] + new_input
```

トリミング後のメッセージが以前のメッセージと一致する場合でも、SDK はそれを新しいターンの一部として保存します。

モデル呼び出しの直前に最終処理を追加する必要がある場合は、[エージェント実行ガイド](../running_agents.md)の [`call_model_input_filter`][agents.run.RunConfig.call_model_input_filter] を使用してください。

## 取得する履歴の制限 {#limiting-retrieved-history}

ランナーが取得する履歴の量を制御するには、[`SessionSettings`][agents.memory.SessionSettings] を使用します。1 回の実行についてセッションの制限を上書きするには、[`RunConfig.session_settings`][agents.run.RunConfig.session_settings] を使用します。

-   実行で `SessionSettings(limit=None)` を指定すると、セッションのデフォルトが使用されます。利用可能なすべての履歴を取得するには、両方で制限を未設定のままにします。
-   `N` が正の整数の場合、`SessionSettings(limit=N)` は最新の項目を最大 `N` 件取得します。

項目数の制限によって、1 つのターンが分割される場合があります。Responses API は、関数呼び出しに[それに付随する推論項目](https://developers.openai.com/api/docs/guides/reasoning#keeping-reasoning-items-in-context)が含まれていないリクエストを拒否する場合があります。

制限を維持するには、取得された履歴の先頭にある不完全なターンをスキップできます。この例では、保存済みの各ターンが完全であり、そのターンで唯一のユーザーメッセージから始まることを前提としています。ランナーがいくつかの項目を取得したものの、ユーザーメッセージが含まれていない場合、コールバックはモデルへのリクエスト前に `ValueError` を発生させます。最新のターンが含まれるように制限を増やしてください。

```python
from agents import Agent, RunConfig, Runner, SessionSettings, SQLiteSession


def keep_complete_turns(history, new_input):
    if not history:
        return new_input
    for index, item in enumerate(history):
        if item.get("role") == "user":
            return history[index:] + new_input
    raise ValueError("Increase the history limit to include a complete turn.")


agent = Agent(name="Assistant")
session = SQLiteSession("conversation_123")

result = await Runner.run(
    agent,
    "Summarize our recent discussion.",
    session=session,
    run_config=RunConfig(
        session_settings=SessionSettings(limit=50),
        session_input_callback=keep_complete_turns,
    ),
)
```

## メモリ操作 {#memory-operations}

### 基本操作 {#basic-operations}

セッションは、会話履歴を管理するための複数の操作をサポートしています。

```python
from agents import SQLiteSession

session = SQLiteSession("user_123", "conversations.db")

# Get all items in a session
items = await session.get_items()

# Add new items to a session
new_items = [{"role": "user", "content": "Hello"}, {"role": "assistant", "content": "Hi there!"}]
await session.add_items(new_items)

# Remove and return the most recent item
last_item = await session.pop_item()
print(last_item)  # {"role": "assistant", "content": "Hi there!"}

# Clear all items from a session
await session.clear_session()
```

### 修正のための pop_item の使用 {#using-pop_item-for-corrections}

`pop_item` メソッドは、会話内の最後の項目を取り消したり変更したりする場合に特に便利です。

```python
from agents import Agent, Runner, SQLiteSession

agent = Agent(name="Assistant")
session = SQLiteSession("correction_example")

# Initial conversation
result = await Runner.run(agent, "What's 2 + 2?", session=session)
print(f"Agent: {result.final_output}")

# User wants to correct their question
assistant_item = await session.pop_item()  # Remove agent's response
user_item = await session.pop_item()  # Remove user's question

# Ask a corrected question
result = await Runner.run(agent, "What's 2 + 3?", session=session)
print(f"Agent: {result.final_output}")
```

## 組み込みセッション実装 {#built-in-session-implementations}

SDK は、さまざまなユースケースに対応する複数のセッション実装を提供します。

### 組み込みセッション実装の選択 {#choose-a-built-in-session-implementation}

以下の詳細な例を読む前に、この表を使用して出発点を選択してください。

| セッションタイプ | 最適な用途 | 注記 |
| --- | --- | --- |
| `SQLiteSession` | ローカル開発とシンプルなアプリ | 組み込みで軽量、ファイルまたはインメモリを基盤として使用 |
| `AsyncSQLiteSession` | `aiosqlite` を使用する非同期 SQLite | 非同期ドライバーをサポートする拡張バックエンド |
| `RedisSession` | ワーカーやサービス間での共有メモリ | 低レイテンシーの分散デプロイに最適 |
| `SQLAlchemySession` | 既存のデータベースを使用する本番アプリ | SQLAlchemy がサポートするデータベースで動作 |
| `MongoDBSession` | MongoDB をすでに使用しているアプリ、またはマルチプロセスストレージが必要なアプリ | 非同期 pymongo。順序付け用のアトミックなシーケンスカウンター |
| `DaprSession` | Dapr サイドカーを使用するクラウドネイティブなデプロイ | 複数の状態ストアに加え、TTL と整合性制御をサポート |
| `OpenAIConversationsSession` | OpenAI 内のサーバー管理ストレージ | OpenAI Conversations API を基盤とする履歴 |
| `OpenAIResponsesCompactionSession` | 自動圧縮を使用する長い会話 | 別のセッションバックエンドをラップ |
| `AdvancedSQLiteSession` | SQLite に加えて分岐や分析が必要な場合 | より高度な機能セット。専用ページを参照 |
| `EncryptedSession` | 別のセッションに暗号化と TTL を追加する場合 | ラッパー。最初に基盤となるバックエンドを選択 |

一部の実装には、追加の詳細を説明する専用ページがあります。各サブセクション内にリンクがあります。

ChatKit 用の Python サーバーを実装している場合は、ChatKit のスレッドと項目の永続化に `chatkit.store.Store` 実装を使用してください。`SQLAlchemySession` などの Agents SDK セッションは SDK 側の会話履歴を管理しますが、ChatKit のストアをそのまま置き換えることはできません。[ChatKit データストアの実装に関する `chatkit-python` ガイド](https://github.com/openai/chatkit-python/blob/main/docs/guides/respond-to-user-message.md#implement-your-chatkit-data-store)を参照してください。

### OpenAI Conversations API セッション {#openai-conversations-api-sessions}

`OpenAIConversationsSession` を通じて [OpenAI の Conversations API](https://platform.openai.com/docs/api-reference/conversations) を使用します。

```python
from agents import Agent, Runner, OpenAIConversationsSession

# Create agent
agent = Agent(
    name="Assistant",
    instructions="Reply very concisely.",
)

# Create a new conversation
session = OpenAIConversationsSession()

# Optionally resume a previous conversation by passing a conversation ID
# session = OpenAIConversationsSession(conversation_id="conv_123")

# Start conversation
result = await Runner.run(agent, "What city is the Golden Gate Bridge in?", session=session)
print(result.final_output)  # "San Francisco"

# Continue the conversation
result = await Runner.run(agent, "What state is it in?", session=session)
print(result.final_output)  # "California"
```

### OpenAI Responses 圧縮セッション {#openai-responses-compaction-sessions}

Responses API（`responses.compact`）を使用して保存済みの会話履歴を圧縮するには、`OpenAIResponsesCompactionSession` を使用します。これは基盤となるセッションをラップし、`should_trigger_compaction` に基づいて各ターンの後に自動的に圧縮できます。`OpenAIConversationsSession` をこれでラップしないでください。この 2 つの機能は、異なる方法で履歴を管理します。

#### 一般的な使用方法（自動圧縮） {#typical-usage-auto-compaction}

```python
from agents import Agent, Runner, SQLiteSession
from agents.memory import OpenAIResponsesCompactionSession

underlying = SQLiteSession("conversation_123")
session = OpenAIResponsesCompactionSession(
    session_id="conversation_123",
    underlying_session=underlying,
)

agent = Agent(name="Assistant")
result = await Runner.run(agent, "Hello", session=session)
print(result.final_output)
```

デフォルトでは、各ターンの後に SDK が圧縮候補がしきい値を満たしているか確認し、満たしている場合にのみ圧縮します。

ツール呼び出しを承認するために `RunState.from_json()` で実行を復元した場合、ランナーはツール結果と最終回答を保存できますが、自動圧縮をスキップすることがあります。保存された状態からは、一時停止中に別の書き込み元がセッションを変更したかどうかをランナーが判断できません。新しい入力を伴う後続のターンで、履歴を再度読み取った後に圧縮できます。

自動圧縮が実行される場合、SDK は圧縮の完了を待ってから `Runner.run(...)` を返すか、ストリーミングイベントのイテレーターを閉じます。圧縮リクエストで報告された使用量は、その実行の [`Usage`](../usage.md) の合計に加算されます。デフォルトでは、後から手動で行った `run_compaction()` 呼び出しには、それを包含する実行コンテキストがないため、完了済みの実行の使用量オブジェクトは更新されません。

`compaction_mode="previous_response_id"` は、圧縮セッションが保持する Responses API のレスポンス ID を使用し、そのレスポンスチェーンが利用可能な間に最も適切に機能します。代わりに `compaction_mode="input"` は、現在のセッション項目から圧縮リクエストを再構築します。これは、レスポンスチェーンを利用できない場合や、セッションの内容を信頼できる唯一の情報源にしたい場合に役立ちます。デフォルトの `"auto"` は、利用可能な最も安全なオプションを選択します。

エージェントを `ModelSettings(store=False)` で実行すると、Responses API は後で参照できるように最後のレスポンスを保持しません。このステートレス構成では、デフォルトの `"auto"` モードは `previous_response_id` に依存せず、入力ベースの圧縮にフォールバックします。完全な例については、[`examples/memory/compaction_session_stateless_example.py`](https://github.com/openai/openai-agents-python/tree/main/examples/memory/compaction_session_stateless_example.py) を参照してください。

#### 自動圧縮によるストリーミングのブロック {#auto-compaction-can-block-streaming}

圧縮ではセッション履歴を消去して書き換えるため、SDK は圧縮が完了するまで実行が完了したとは見なしません。ストリーミングモードでは、圧縮処理が重い場合、最後の出力トークンの後も `run.stream_events()` が数秒間開いたままになることがあります。

`OpenAIResponsesCompactionSession.run_compaction()` は、消去と書き換えの操作をラッパー境界で復元可能な置換として扱います。基盤の履歴が変更された後に置換が失敗またはキャンセルされた場合、ラッパーは以前の履歴の復元を試み、その復旧処理が完了するまで待ってから、元の例外またはキャンセルを呼び出し元に伝えます。復旧中に基盤バックエンドも失敗した場合、以前の履歴が復元されないままになる可能性があり、SDK は復旧の失敗をログに記録します。ラッパーは、リモートリクエスト、置換または復旧フェーズを含む圧縮操作全体とともに、`add_items()`、`pop_item()`、`clear_session()` を直列化します。同時に行われるラッパーの変更は圧縮を待機し、上書きされるのではなく、圧縮後の履歴に適用されます。自動圧縮では、どのラッパー世代が実行に属するかも記録されます。圧縮開始前に別の実行が履歴を変更した場合、SDK は新しい履歴を置き換えず、古くなった圧縮をスキップします。直接の変更はこれらのラッパー保証を迂回するため、圧縮の実行中に基盤セッションを直接変更しないでください。

低レイテンシーのストリーミングや高速なターンの切り替えが必要な場合は、自動圧縮を無効にし、ターン間またはアイドル時に `run_compaction()` を自身で呼び出してください。独自の基準に基づいて、圧縮を強制するタイミングを決定できます。

```python
from agents import Agent, Runner, SQLiteSession
from agents.memory import OpenAIResponsesCompactionSession

underlying = SQLiteSession("conversation_123")
session = OpenAIResponsesCompactionSession(
    session_id="conversation_123",
    underlying_session=underlying,
    # Disable triggering the auto compaction
    should_trigger_compaction=lambda _: False,
)

agent = Agent(name="Assistant")
result = await Runner.run(agent, "Hello", session=session)

# Decide when to compact (e.g., on idle, every N turns, or size thresholds).
await session.run_compaction({"force": True})
```

### SQLite セッション {#sqlite-sessions}

SQLite を使用するデフォルトの軽量なセッション実装です。

```python
from agents import SQLiteSession

# In-memory database (lost when process ends)
session = SQLiteSession("user_123")

# Persistent file-based database
session = SQLiteSession("user_123", "conversations.db")

# Use the session
result = await Runner.run(agent, "Hello", session=session)
```

### 非同期 SQLite セッション {#async-sqlite-sessions}

`aiosqlite` を基盤とする SQLite 永続化が必要な場合は、`AsyncSQLiteSession` を使用します。

```bash
pip install aiosqlite
```

```python
from agents import Agent, Runner
from agents.extensions.memory import AsyncSQLiteSession

agent = Agent(name="Assistant")
session = AsyncSQLiteSession("user_123", db_path="conversations.db")
result = await Runner.run(agent, "Hello", session=session)
```

### Redis セッション {#redis-sessions}

複数のワーカーやサービス間でセッションメモリを共有するには、`RedisSession` を使用します。

```bash
pip install openai-agents[redis]
```

```python
from agents import Agent, Runner
from agents.extensions.memory import RedisSession

agent = Agent(name="Assistant")
session = RedisSession.from_url(
    "user_123",
    url="redis://localhost:6379/0",
)
result = await Runner.run(agent, "Hello", session=session)
await session.close()
```

`from_url(...)` は Redis クライアントを作成して所有します。`close()` の後、セッションは終了状態となり、それ以降のセッション操作では `RuntimeError` が発生します。`close()` の呼び出しは、反復または同時に行っても安全です。アプリケーションですでに Redis クライアントを管理している場合は、`redis_client=...` を使用して `RedisSession(...)` を直接構築します。その場合、`close()` は何も行わず、クライアントの所有権とセッションの使用可能性はどちらも呼び出し元が維持します。

### SQLAlchemy セッション {#sqlalchemy-sessions}

SQLAlchemy がサポートする任意のデータベースを使用した、本番環境対応の Agents SDK セッション永続化です。

```python
from agents.extensions.memory import SQLAlchemySession

# Using database URL
session = SQLAlchemySession.from_url(
    "user_123", url="postgresql+asyncpg://user:pass@localhost/db", create_tables=True
)

# Using existing engine
from sqlalchemy.ext.asyncio import create_async_engine

engine = create_async_engine("postgresql+asyncpg://user:pass@localhost/db")
session = SQLAlchemySession("user_123", engine=engine, create_tables=True)
```

詳細なドキュメントについては、[SQLAlchemy セッション](sqlalchemy_session.md)を参照してください。

### Dapr セッション {#dapr-sessions}

Dapr サイドカーをすでに実行している場合や、エージェントコードを変更せずに構成済みの状態ストアバックエンドを切り替えたい場合は、`DaprSession` を使用します。

```bash
pip install openai-agents[dapr]
```

```python
from agents import Agent, Runner
from agents.extensions.memory import DaprSession

agent = Agent(name="Assistant")

async with DaprSession.from_address(
    "user_123",
    state_store_name="statestore",
    dapr_address="localhost:50001",
) as session:
    result = await Runner.run(agent, "Hello", session=session)
    print(result.final_output)
```

注記:

-   `from_address(...)` は Dapr クライアントを作成して所有します。アプリですでにクライアントを管理している場合は、`dapr_client=...` を使用して `DaprSession(...)` を直接構築します。
-   コンテキストを終了するか `close()` を呼び出すと、クライアントを所有するセッションは終了状態となり、それ以降のセッション操作では `RuntimeError` が発生します。一方、`close()` の呼び出しは、反復または同時に行っても安全です。注入されたクライアントでは、`close()` は何も行わず、セッションは引き続き使用できます。
-   基盤の状態ストアが TTL をサポートする場合は、`ttl=...` を渡すことで、セッションデータに TTL の有効期限が自動的に適用されます。
-   状態の書き込みと削除で強い整合性を要求するには、`consistency=DAPR_CONSISTENCY_STRONG` を渡します（ストアに依存します）。通信レベルの読み取り整合性には、`get_state` に整合性を設定するための Dapr Python クライアント側のサポートが必要です。
-   Dapr Python SDK は HTTP サイドカーエンドポイントも確認します。ローカル開発では、`dapr_address` で使用する gRPC ポートに加えて、`--dapr-http-port 3500` も指定して Dapr を起動してください。
-   ローカルコンポーネントやトラブルシューティングを含む完全なセットアップ手順については、[`examples/memory/dapr_session_example.py`](https://github.com/openai/openai-agents-python/tree/main/examples/memory/dapr_session_example.py) を参照してください。


### MongoDB セッション {#mongodb-sessions}

MongoDB をすでに使用しているアプリケーションや、水平方向にスケール可能なマルチプロセスのセッションストレージが必要な場合は、`MongoDBSession` を使用します。

```bash
pip install openai-agents[mongodb]
```

```python
from agents import Agent, Runner
from agents.extensions.memory import MongoDBSession

agent = Agent(name="Assistant")

# Create from URI — owns the client and closes it when session.close() is called
session = MongoDBSession.from_uri(
    "user-123",
    uri="mongodb://localhost:27017",
    database="agents",
)
result = await Runner.run(agent, "Hello", session=session)
print(result.final_output)
await session.close()
```

注記:

-   `from_uri(...)` は `AsyncMongoClient` を作成して所有し、`session.close()` で閉じます。クライアントを所有するセッションは `close()` の後に終了状態となり、それ以降のセッション操作では `RuntimeError` が発生します。アプリケーションですでにクライアントを管理している場合は、`client=...` を使用して `MongoDBSession(...)` を直接構築します。その場合、`session.close()` は何も行わず、クライアントのライフサイクル管理は引き続き呼び出し元が担い、セッションは使用可能なままです。
-   `from_uri(...)` に `mongodb+srv://user:password@cluster.example.mongodb.net` URI を渡すだけで、ほかの変更を加えずに [MongoDB Atlas](https://www.mongodb.com/products/platform) へ接続できます。
-   2 つのコレクションが使用され、どちらの名前も `sessions_collection=`（デフォルトは `agent_sessions`）と `messages_collection=`（デフォルトは `agent_messages`）で構成できます。インデックスは初回使用時に自動的に作成されます。空でない `add_items()` 呼び出しごとに、論理バッチのドキュメントが 1 つ書き込まれます。単調増加する `seq` によって、その最終項目に基づいてバッチの順序が決まります。従来の項目単位のメッセージドキュメントも引き続き読み取れます。論理バッチは MongoDB の単一ドキュメントのサイズ制限内に収まる必要があります。サイズを超えたバッチは、部分的に保存されることなくアトミックに失敗します。
-   最初の実行前に接続を確認するには、`await session.ping()` を使用します。

### 高度な SQLite セッション {#advanced-sqlite-sessions}

会話の分岐、使用量分析、構造化クエリを備えた拡張 SQLite セッションです。

```python
from agents.extensions.memory import AdvancedSQLiteSession

# Create with advanced features
session = AdvancedSQLiteSession(
    session_id="user_123", db_path="conversations.db", create_tables=True
)

# Automatic usage tracking
result = await Runner.run(agent, "Hello", session=session)
await session.store_run_usage(result)  # Track token usage

# Conversation branching
await session.create_branch_from_turn(2)  # Branch from turn 2
```

詳細なドキュメントについては、[高度な SQLite セッション](advanced_sqlite_session.md)を参照してください。

### 暗号化セッション {#encrypted-sessions}

任意のセッション実装に対応する透過的な暗号化ラッパーです。

```python
from agents.extensions.memory import EncryptedSession, SQLAlchemySession

# Create underlying session
underlying_session = SQLAlchemySession.from_url(
    "user_123", url="sqlite+aiosqlite:///conversations.db", create_tables=True
)

# Wrap with encryption and TTL
session = EncryptedSession(
    session_id="user_123",
    underlying_session=underlying_session,
    encryption_key="your-secret-key",
    ttl=600,  # 10 minutes
)

result = await Runner.run(agent, "Hello", session=session)
```

詳細なドキュメントについては、[暗号化セッション](encrypted_session.md)を参照してください。

### その他のセッションタイプ {#other-session-types}

ほかにもいくつかの組み込みオプションがあります。`examples/memory/` および `extensions/memory/` 配下のソースコードを参照してください。

## 運用パターン {#operational-patterns}

### セッション ID の命名 {#session-id-naming}

会話を整理しやすい、意味のあるセッション ID を使用してください。

-   ユーザーベース: `"user_12345"`
-   スレッドベース: `"thread_abc123"`
-   コンテキストベース: `"support_ticket_456"`

### メモリの永続化 {#memory-persistence}

-   一時的な会話には、インメモリ SQLite（`SQLiteSession("session_id")`）を使用します
-   永続的な会話には、ファイルベースの SQLite（`SQLiteSession("session_id", "path/to/db.sqlite")`）を使用します
-   `aiosqlite` ベースの実装が必要な場合は、非同期 SQLite（`AsyncSQLiteSession("session_id", db_path="...")`）を使用します
-   共有された低レイテンシーのセッションメモリには、Redis を基盤とするセッション（`RedisSession.from_url("session_id", url="redis://...")`）を使用します
-   SQLAlchemy がサポートする既存のデータベースを使用する本番システムには、SQLAlchemy ベースのセッション（`SQLAlchemySession("session_id", engine=engine, create_tables=True)`）を使用します
-   MongoDB をすでに使用しているアプリケーションや、マルチプロセスで水平方向にスケール可能なセッションストレージが必要な場合は、MongoDB セッション（`MongoDBSession.from_uri("session_id", uri="mongodb://localhost:27017")`）を使用します
-   組み込みのテレメトリ、トレーシング、データ分離を備え、30 種類以上のデータベースバックエンドをサポートする本番環境のクラウドネイティブなデプロイには、Dapr 状態ストアセッション（`DaprSession.from_address("session_id", state_store_name="statestore", dapr_address="localhost:50001")`）を使用します
-   OpenAI Conversations API に履歴を保存したい場合は、OpenAI がホストするストレージ（`OpenAIConversationsSession()`）を使用します
-   透過的な暗号化と TTL ベースの有効期限を任意のセッションに追加するには、暗号化セッション（`EncryptedSession(session_id, underlying_session, encryption_key)`）を使用します
-   より高度なユースケースでは、ほかの本番システム（たとえば Django）向けのカスタムセッションバックエンドの実装を検討してください

### SQLite ストレージの信頼境界 {#sqlite-storage-trust-boundary}

`SQLiteSession` は、アプリケーションが SQLite データベースとそのストレージを信頼していることを前提とします。バックエンドは、保存された行を認証せず、外部からの編集、削除、並べ替え、再実行を検出しません。セッション ID は会話履歴を選択しますが、ユーザーを認証したり、その履歴へのアクセスを承認したりするものではありません。

`get_items()` が履歴を読み取る際、このメソッドは `session_id` で行を選択し、挿入 ID によって並べ替え、各行の `message_data` を JSON としてデコードします。そのため、データベースに直接加えられた変更が、アプリケーションに返されて次回のエージェント実行で使用される履歴に現れる可能性があります。`message_data` を JSON としてデコードできない行は、整合性エラーを発生させずにスキップされます。行の `created_at` 値を変更しても、返される項目やその順序は変わりません。

アプリケーションは、各セッションへのアクセスを承認し、データベースファイル、その格納先ストレージ、およびバックアップへのアクセスを制限する必要があります。共有または信頼できないストレージで改ざん検出が必要なデプロイでは、ストレージ制御、または必要な整合性保証を強制するカスタムの [`Session`][agents.memory.session.Session] 実装を使用してください。[`EncryptedSession`](encrypted_session.md) ラッパーは暗号化を提供しますが、会話履歴の完全性や順序を検証せず、暗号化されていない項目も受け入れます。このラッパーは、これらの整合性制御の代替にはなりません。

### 複数のセッション {#multiple-sessions}

```python
from agents import Agent, Runner, SQLiteSession

agent = Agent(name="Assistant")

# Different sessions maintain separate conversation histories
session_1 = SQLiteSession("user_123", "conversations.db")
session_2 = SQLiteSession("user_456", "conversations.db")

result1 = await Runner.run(agent, "Help me with my account", session=session_1)
result2 = await Runner.run(agent, "What are my charges?", session=session_2)
```

### セッションの共有 {#session-sharing}

```python
# Different agents can share the same session
support_agent = Agent(name="Support")
billing_agent = Agent(name="Billing")
session = SQLiteSession("user_123")

# Both agents will see the same conversation history
result1 = await Runner.run(support_agent, "Help me with my account", session=session)
result2 = await Runner.run(billing_agent, "What are my charges?", session=session)
```

## 完全な例 {#complete-example}

セッションメモリの動作を示す完全な例を次に示します。

```python
import asyncio
from agents import Agent, Runner, SQLiteSession


async def main():
    # Create an agent
    agent = Agent(
        name="Assistant",
        instructions="Reply very concisely.",
    )

    # Create a session instance that will persist across runs
    session = SQLiteSession("conversation_123", "conversation_history.db")

    print("=== Sessions Example ===")
    print("The agent will remember previous messages automatically.\n")

    # First turn
    print("First turn:")
    print("User: What city is the Golden Gate Bridge in?")
    result = await Runner.run(agent, "What city is the Golden Gate Bridge in?", session=session)
    print(f"Assistant: {result.final_output}")
    print()

    # Second turn - the agent will remember the previous conversation
    print("Second turn:")
    print("User: What state is it in?")
    result = await Runner.run(agent, "What state is it in?", session=session)
    print(f"Assistant: {result.final_output}")
    print()

    # Third turn - continuing the conversation
    print("Third turn:")
    print("User: What's the population of that state?")
    result = await Runner.run(agent, "What's the population of that state?", session=session)
    print(f"Assistant: {result.final_output}")
    print()

    print("=== Conversation Complete ===")
    print("Notice how the agent remembered the context from previous turns!")
    print("Sessions automatically handles conversation history.")


if __name__ == "__main__":
    asyncio.run(main())
```

## カスタムセッション実装 {#custom-session-implementations}

[`Session`][agents.memory.session.Session] プロトコルの構造に従うクラスを作成することで、独自のセッションメモリを実装できます。`SessionABC` を継承する必要はありません。`session_id` と `session_settings` を定義し、4 つの履歴メソッドを直接実装してください。

```python
from agents import Agent, Runner, SessionSettings
from agents.items import TResponseInputItem


class MyCustomSession:
    """Custom session implementation following the Session protocol."""

    session_settings: SessionSettings | None = None

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.items: list[TResponseInputItem] = []

    async def get_items(self, limit: int | None = None) -> list[TResponseInputItem]:
        if limit is None:
            return list(self.items)
        if limit <= 0:
            return []
        return list(self.items[-limit:])

    async def add_items(self, items: list[TResponseInputItem]) -> None:
        self.items.extend(items)

    async def pop_item(self) -> TResponseInputItem | None:
        return self.items.pop() if self.items else None

    async def clear_session(self) -> None:
        self.items.clear()


# Use your custom session
agent = Agent(name="Assistant")
result = await Runner.run(agent, "Hello", session=MyCustomSession("my_session"))
```

### カスタムセッションからの実行コンテキストへのアクセス {#accessing-run-context-from-a-custom-session}

Agents SDK は、テナントルーティング、認可、その他のアプリ固有のストレージ判断のために、アクティブな [`RunContextWrapper`][agents.run_context.RunContextWrapper] をカスタムセッションへ渡すことができます。Agents SDK がラッパーを渡せるようにするには、4 つすべての履歴メソッドに、明示的に命名され、キーワードと互換性のある `wrapper` パラメーターを追加します。

```python
from typing import Any

from agents import RunContextWrapper
from agents.items import TResponseInputItem


class ContextAwareSession:
    async def get_items(
        self,
        limit: int | None = None,
        *,
        wrapper: RunContextWrapper[Any] | None = None,
    ) -> list[TResponseInputItem]: ...

    async def add_items(
        self,
        items: list[TResponseInputItem],
        *,
        wrapper: RunContextWrapper[Any] | None = None,
    ) -> None: ...

    async def pop_item(
        self,
        *,
        wrapper: RunContextWrapper[Any] | None = None,
    ) -> TResponseInputItem | None: ...

    async def clear_session(
        self,
        *,
        wrapper: RunContextWrapper[Any] | None = None,
    ) -> None: ...
```

Agents SDK は、`get_items`、`add_items`、`pop_item`、`clear_session` のすべてで `wrapper` が宣言されている場合にのみ、この統合を有効にします。汎用的な `**kwargs` パラメーターは、このシグネチャチェックを満たしません。`wrapper` を省略している既存のセッション実装は、リリース済みの呼び出し形式を維持し、変更なしで引き続き動作します。

## コミュニティによるセッション実装 {#community-session-implementations}

コミュニティは、追加のセッション実装を開発しています。

| パッケージ | 説明 |
|---------|-------------|
| [openai-django-sessions](https://pypi.org/project/openai-django-sessions/) | Django がサポートする任意のデータベース（PostgreSQL、MySQL、SQLite など）に対応する Django ORM ベースのセッション |

セッション実装を構築した場合は、ここに追加するためのドキュメント PR をぜひ送信してください。

## API リファレンス {#api-reference}

詳細な API ドキュメントについては、以下を参照してください。

-   [`Session`][agents.memory.session.Session] - プロトコルインターフェース
-   [`OpenAIConversationsSession`][agents.memory.OpenAIConversationsSession] - OpenAI Conversations API 実装
-   [`OpenAIResponsesCompactionSession`][agents.memory.openai_responses_compaction_session.OpenAIResponsesCompactionSession] - Responses API 圧縮ラッパー
-   [`SQLiteSession`][agents.memory.sqlite_session.SQLiteSession] - 基本的な SQLite 実装
-   [`AsyncSQLiteSession`][agents.extensions.memory.async_sqlite_session.AsyncSQLiteSession] - `aiosqlite` ベースの非同期 SQLite 実装
-   [`RedisSession`][agents.extensions.memory.redis_session.RedisSession] - Redis を基盤とするセッション実装
-   [`SQLAlchemySession`][agents.extensions.memory.sqlalchemy_session.SQLAlchemySession] - SQLAlchemy ベースの実装
-   [`MongoDBSession`][agents.extensions.memory.mongodb_session.MongoDBSession] - MongoDB を基盤とするセッション実装
-   [`DaprSession`][agents.extensions.memory.dapr_session.DaprSession] - Dapr 状態ストア実装
-   [`AdvancedSQLiteSession`][agents.extensions.memory.advanced_sqlite_session.AdvancedSQLiteSession] - 分岐と分析を備えた拡張 SQLite
-   [`EncryptedSession`][agents.extensions.memory.encrypt_session.EncryptedSession] - 任意のセッションに対応する暗号化ラッパー