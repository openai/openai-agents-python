---
search:
  exclude: true
---
# セッション

Agents SDK には、複数回のエージェント実行にわたって会話履歴を自動的に保持するセッションメモリが組み込まれています。これにより、ターン間で `.to_input_list()` を手動で扱う必要がなくなります。

セッションは、セッションごとに会話履歴を保存します。エージェントは、アプリケーション側でメモリを明示的に管理しなくても、コンテキストを維持できます。これは、エージェントに過去のやり取りを覚えさせたいチャットアプリケーションや、複数ターンの会話を構築する場合に特に便利です。

クライアント側のメモリ管理を SDK に任せる場合は、セッションを使用してください。同じ実行で、セッションと実行単位の継続オプション `conversation_id`、`previous_response_id`、`auto_previous_response_id` を併用することはできません。OpenAI のサーバー側で継続を管理する場合は、セッションを重ねて使用せず、これらの仕組みのいずれかを選択してください。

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

## 同じセッションでの中断された実行の再開 {#resuming-interrupted-runs-with-the-same-session}

承認待ちで実行が一時停止した場合は、同じセッションインスタンス（または同じセッション ID と同じストレージバックエンドを使用する別のインスタンス）で再開してください。これにより、保存済みの同じ会話履歴を引き継いでターンを再開できます。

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

!!! warning "承認待ちの間に届いた新しいメッセージ"

    同じセッションで別の実行を開始する前に、中断された実行が完了するまで待ってください。そうしないと、2 回目の実行がツール呼び出しとその結果の間にメッセージを保存することがあります。以降のターンで、Chat Completions がその履歴を拒否する可能性があります。

    一時停止中の実行でモデルが再度呼び出される場合は、再開前に [`RunState.add_input()`](../results.md#add-input-before-resuming) を使い、その呼び出しに渡す新しいメッセージをキューに入れてください。別件の質問にすぐに回答するには、別のセッション ID を使用してください。

## セッションの基本動作 {#core-session-behavior}

セッションメモリを有効にすると、次のように動作します。

1. **各実行の前**: ランナーがセッションの会話履歴を自動的に取得し、入力項目の先頭に追加します。
2. **新しい項目の保存**: ランナーがユーザー入力、アシスタントの応答、ツール呼び出し、ツール出力を自動的にセッションに保存します。
3. **コンテキストの維持**: デフォルトでは、同じセッションを使う次の実行に保存済みの履歴が含まれます。

これにより、ターン間で `.to_input_list()` を手動で呼び出して会話状態を管理する必要がなくなります。

!!! warning "キャンセル後にツール結果が欠落する場合"

    ツールの実行中にキャンセルやタイムアウトでエージェントの実行が停止すると、同じセッションを使う次の実行で、ツール呼び出しとその出力が欠落することがあります。対象のツールがすでに完了していても、別のツールがまだ実行中だった場合にこの問題が発生することがあります。

    たとえば、返金を再試行する前に決済サービスで処理状況を確認してください。サービスが冪等性キーをサポートしている場合は、その返金に使用した元のキーを再利用してください。新しいツール呼び出し ID では、元の返金処理を特定できません。サービス側で重複を防止できず、返金が完了済みまたは処理中である可能性を排除できない場合は、処理を止めて[手動で照合](../human_in_the_loop.md#recovering-after-a-crash)してください。

## 履歴と新しい入力の結合方法の制御 {#control-how-history-and-new-input-merge}

セッションを渡すと、ランナーは通常、次の順序でモデル入力を組み立てます。

1. セッション履歴（`session.get_items(...)` から取得）
2. 新しいターンの入力

モデルを呼び出す前の結合処理は、[`RunConfig.session_input_callback`][agents.run.RunConfig.session_input_callback] でカスタマイズできます。このコールバックは次の 2 つのリストを受け取ります。

- `history`: 取得したセッション履歴（入力項目の形式に正規化済み）
- `new_input`: 現在のターンの新しい入力項目

モデルに送信する最終的な入力項目のリストを返してください。

コールバックは両方のリストのコピーを受け取るため、安全に変更できます。SDK は返されたリストを使ってモデル入力を準備し、セッションに追加する項目は別途特定します。履歴を並べ替えたり絞り込んだりしても、過去の項目が再保存されることはありません。

次の 2 つのコールバックは、保存済みの各ターンにユーザーメッセージとそれに続くアシスタントの応答の 2 項目だけが含まれることを前提としています。推論やツール呼び出しを含むターンについては、[取得する履歴の制限](#limiting-retrieved-history)を参照してください。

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

現在のターンの項目を書き換えるには、`new_input` 内で項目を直接変更するか、新しいオブジェクトに置き換えたうえで、それらと同じオブジェクトを返してください。上の `keep_recent_history` と同様に、新しいリストを作成して返すこともできます。コピーを `new_input` に入れずに返すと、SDK は、そのコピーをフィールドと値が同じ履歴項目に対応付けることがあります。返すリストから除外した履歴項目も対象になります。この場合、書き換え後の項目はモデルに渡されますが、SDK はその項目をセッションに追加しません。

次のコールバックは、直前のやり取りを保持し、新しいメッセージの前後の空白を取り除きます。`new_input` 内の各項目が、文字列型の `content` を持つユーザーメッセージの辞書であることを前提としています。

```python
def trim_user_messages(history, new_input):
    new_input[:] = [{**item, "content": item["content"].strip()} for item in new_input]
    return history[-2:] + new_input
```

空白を取り除いたメッセージが過去のメッセージと一致しても、SDK は新しいターンの一部として保存します。

モデル呼び出しの直前に最終調整を行う必要がある場合は、[エージェントの実行ガイド](../running_agents.md)の [`call_model_input_filter`][agents.run.RunConfig.call_model_input_filter] を使用してください。

## 取得する履歴の制限 {#limiting-retrieved-history}

ランナーが取得する履歴の量は、[`SessionSettings`][agents.memory.SessionSettings] で制御できます。特定の実行に限ってセッションの上限を上書きするには、[`RunConfig.session_settings`][agents.run.RunConfig.session_settings] を使用してください。

- 実行時に `SessionSettings(limit=None)` を指定すると、セッションのデフォルト設定が使用されます。取得可能な履歴をすべて取得するには、両方で上限を設定しないでください。
- `SessionSettings(limit=N)` は、`N` が正の整数の場合、最新の項目を最大 `N` 件取得します。

項目数の上限によって、ターンの途中で履歴が切れることがあります。関数呼び出しに[付随する推論項目](https://developers.openai.com/api/docs/guides/reasoning#keeping-reasoning-items-in-context)がリクエストに含まれていない場合、Responses API はそのリクエストを拒否する可能性があります。

上限を設けたまま運用するには、取得した履歴の先頭にある不完全なターンを除外できます。この例では、保存された各ターンが完全で、そのターン唯一のユーザーメッセージで始まることを前提としています。ランナーが項目を取得してもユーザーメッセージが 1 件も含まれていない場合、コールバックはモデルへのリクエスト前に `ValueError` を送出します。最新のターンが収まるように上限を引き上げてください。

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

セッションには、会話履歴を管理するための操作が用意されています。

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

### pop_item による修正 {#using-pop_item-for-corrections}

`pop_item` メソッドは、会話の最後の項目を取り消したり修正したりする場合に特に便利です。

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

## 組み込みのセッション実装 {#built-in-session-implementations}

SDK には、さまざまな用途に対応するセッション実装が用意されています。

### 組み込みのセッション実装の選択 {#choose-a-built-in-session-implementation}

以下の表を参考に候補を選んでから、その下にある詳しい例を参照してください。

| セッションの種類 | 適した用途 | 補足 |
| --- | --- | --- |
| `SQLiteSession` | ローカル開発やシンプルなアプリ | 軽量な組み込み実装。ファイルまたはメモリに保存可能 |
| `AsyncSQLiteSession` | `aiosqlite` を使った非同期 SQLite | 非同期ドライバーに対応する拡張バックエンド |
| `RedisSession` | ワーカーやサービス間でのメモリ共有 | 低レイテンシーが求められる分散環境に適用可能 |
| `SQLAlchemySession` | 既存のデータベースを使う本番アプリ | SQLAlchemy がサポートするデータベースに対応 |
| `MongoDBSession` | すでに MongoDB を使用しているアプリや、複数プロセスでストレージを共有するアプリ | 非同期の pymongo を使用。アトミックなシーケンスカウンターで順序を管理 |
| `DaprSession` | Dapr サイドカーを使用するクラウドネイティブ環境 | 複数のステートストアに対応し、TTL や整合性を設定可能 |
| `OpenAIConversationsSession` | OpenAI 側でのストレージ管理 | OpenAI Conversations API に履歴を保存 |
| `OpenAIResponsesCompactionSession` | 自動コンパクションが必要な長い会話 | 別のセッションバックエンドをラップ |
| `AdvancedSQLiteSession` | SQLite での分岐や分析 | 多機能な実装。詳細は専用ページを参照 |
| `EncryptedSession` | 別のセッションへの暗号化と TTL の追加 | ラッパー。先に基盤となるバックエンドを選択 |

一部の実装には、詳細を説明する専用ページがあります。各実装の節にあるリンクを参照してください。

ChatKit 用の Python サーバーを実装する場合は、ChatKit のスレッドと項目の永続化に `chatkit.store.Store` の実装を使用してください。`SQLAlchemySession` などの Agents SDK セッションは、SDK 側の会話履歴を管理するものであり、ChatKit のストアの代わりとしてそのまま使用することはできません。[`chatkit-python` の ChatKit データストア実装ガイド](https://github.com/openai/chatkit-python/blob/main/docs/guides/respond-to-user-message.md#implement-your-chatkit-data-store)を参照してください。

### OpenAI Conversations API セッション {#openai-conversations-api-sessions}

`OpenAIConversationsSession` を通じて、[OpenAI の Conversations API](https://platform.openai.com/docs/api-reference/conversations) を使用できます。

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

### OpenAI Responses コンパクションセッション {#openai-responses-compaction-sessions}

Responses API（`responses.compact`）で保存済みの会話履歴をコンパクションするには、`OpenAIResponsesCompactionSession` を使用します。この実装は基盤となるセッションをラップし、`should_trigger_compaction` に基づいて各ターンの後に自動でコンパクションを実行できます。`OpenAIConversationsSession` はこの実装でラップしないでください。両者では履歴の管理方法が異なります。

#### 一般的な使い方（自動コンパクション） {#typical-usage-auto-compaction}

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

デフォルトでは、各ターンの後に SDK がコンパクション対象がしきい値を満たしているか確認し、満たしている場合のみコンパクションを実行します。

ツール呼び出しを承認するために `RunState.from_json()` で実行を復元した場合、ランナーはツール結果と最終回答を保存しても、自動コンパクションをスキップすることがあります。保存された状態からは、一時停止中に別の書き込み元がセッションを変更したかどうかを判断できないためです。その後、新しい入力があるターンでは、履歴を読み直してからコンパクションを実行できます。

自動コンパクションが実行されると、SDK はその完了を待ってから `Runner.run(...)` が戻るか、ストリーミングイベントのイテレーターが閉じます。コンパクションリクエストが報告する使用量は、その実行の [`Usage`](../usage.md) の合計に含まれます。デフォルトでは、後から手動で呼び出した `run_compaction()` は実行コンテキスト内で動作しないため、完了済みの実行の使用量オブジェクトを更新しません。

`compaction_mode="previous_response_id"` は、コンパクションセッションが保持する Responses API のレスポンス ID を使用し、そのレスポンスチェーンを引き続き利用できる場合に最も適しています。一方、`compaction_mode="input"` は現在のセッション項目からコンパクションリクエストを組み立て直します。これは、レスポンスチェーンを利用できない場合や、セッションの内容を信頼できる唯一の情報源としたい場合に便利です。デフォルトの `"auto"` は、利用可能な方法のうち最も安全なものを選択します。

エージェントを `ModelSettings(store=False)` で実行すると、Responses API は最後のレスポンスを後から参照できるようには保持しません。このようなステートレス構成では、デフォルトの `"auto"` モードは `previous_response_id` に頼らず、入力ベースのコンパクションに切り替わります。完全なコード例については、[`examples/memory/compaction_session_stateless_example.py`](https://github.com/openai/openai-agents-python/tree/main/examples/memory/compaction_session_stateless_example.py) を参照してください。

#### 自動コンパクションによるストリーミングの待ち時間 {#auto-compaction-can-block-streaming}

コンパクションではセッション履歴を消去して書き直すため、SDK はコンパクションが完了するまで実行を完了扱いにしません。ストリーミングモードでは、コンパクションの処理負荷が高いと、最後の出力トークンが送られてからも `run.stream_events()` が数秒間開いたままになることがあります。

`OpenAIResponsesCompactionSession.run_compaction()` は、履歴の消去と書き直しを、ラッパー側で復旧可能な置換処理として扱います。基盤となる履歴が変更された後に置換が失敗したりキャンセルされたりした場合、ラッパーは元の履歴の復元を試み、その試行が終了してから、元の例外またはキャンセルを呼び出し元に伝えます。復旧中に基盤のバックエンドでも障害が発生すると、元の履歴が復元されない場合があり、SDK は復旧の失敗をログに記録します。ラッパーは、`add_items()`、`pop_item()`、`clear_session()` がコンパクション処理全体と並行して実行されないようにします。この処理には、リモートリクエストと、置換または復旧の段階も含まれます。コンパクション中にラッパー経由で変更しようとすると、コンパクションの完了を待ってから処理後の履歴に変更を適用するため、変更が上書きされることはありません。また、自動コンパクションでは、その実行に対応するラッパーの世代を記録します。コンパクションが始まる前に別の実行が履歴を変更した場合、SDK は新しい履歴を置き換えることなく、古い履歴を対象としたコンパクションをスキップします。コンパクションの実行中に基盤のセッションを直接変更しないでください。直接変更すると、ラッパーによるこれらの保証が適用されません。

ストリーミングの遅延を抑えたい場合や、ターンをすばやく切り替えたい場合は、自動コンパクションを無効にし、ターン間またはアイドル時に `run_compaction()` を自分で呼び出してください。独自の基準に基づいて、コンパクションを強制するタイミングを決めることができます。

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

SQLite を使用する、デフォルトの軽量なセッション実装です。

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

`aiosqlite` を利用して SQLite に永続化するには、`AsyncSQLiteSession` を使用してください。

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

複数のワーカーやサービス間でセッションメモリを共有するには、`RedisSession` を使用してください。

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

`from_url(...)` は Redis クライアントを作成し、所有します。`close()` の後はセッションを再利用できず、以降のセッション操作は `RuntimeError` を送出します。`close()` は、繰り返し呼び出しても、同時に呼び出しても安全です。アプリケーションがすでに Redis クライアントを管理している場合は、`redis_client=...` を渡して `RedisSession(...)` を直接作成してください。この場合、`close()` は何も行わず、クライアントは引き続き呼び出し元が所有し、セッションも引き続き使用できます。

### SQLAlchemy セッション {#sqlalchemy-sessions}

SQLAlchemy がサポートする任意のデータベースを使用して、本番環境で Agents SDK のセッションを永続化できます。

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

詳細は [SQLAlchemy セッション](sqlalchemy_session.md)を参照してください。

### Dapr セッション {#dapr-sessions}

すでに Dapr サイドカーを稼働させている場合や、エージェントのコードを変更せずに設定済みのステートストアのバックエンドを切り替えたい場合は、`DaprSession` を使用してください。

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

補足:

- `from_address(...)` は Dapr クライアントを作成し、所有します。アプリがすでにクライアントを管理している場合は、`dapr_client=...` を渡して `DaprSession(...)` を直接作成してください。
- コンテキストを抜けるか `close()` を呼び出すと、クライアントを所有するセッションは再利用できなくなり、以降のセッション操作は `RuntimeError` を送出します。`close()` は、繰り返し呼び出しても、同時に呼び出しても安全です。クライアントを外部から渡した場合、`close()` は何も行わず、セッションは引き続き使用できます。
- バックエンドのステートストアが TTL をサポートしている場合は、`ttl=...` を渡すと、TTL に基づいてセッションデータが自動的に期限切れになります。
- 状態の書き込みと削除に強い整合性を要求するには、`consistency=DAPR_CONSISTENCY_STRONG` を渡してください（対応の有無はストアによって異なります）。通信レベルで読み取り整合性を指定するには、Dapr の Python クライアント自体が `get_state` での整合性設定をサポートしている必要があります。
- Dapr Python SDK は、サイドカーの HTTP エンドポイントも確認します。ローカル開発では、`dapr_address` で使用する gRPC ポートに加えて、`--dapr-http-port 3500` も指定して Dapr を起動してください。
- ローカルコンポーネントの構成やトラブルシューティングを含むセットアップ手順の全体については、[`examples/memory/dapr_session_example.py`](https://github.com/openai/openai-agents-python/tree/main/examples/memory/dapr_session_example.py) を参照してください。


### MongoDB セッション {#mongodb-sessions}

すでに MongoDB を使用しているアプリケーションや、複数プロセスから利用でき、水平スケーリングが可能なセッションストレージが必要なアプリケーションには、`MongoDBSession` を使用してください。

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

補足:

- `from_uri(...)` は `AsyncMongoClient` を作成して所有し、`session.close()` で閉じます。クライアントを所有するセッションは `close()` の後は再利用できず、以降のセッション操作は `RuntimeError` を送出します。アプリケーションがすでにクライアントを管理している場合は、`client=...` を渡して `MongoDBSession(...)` を直接作成してください。この場合、`session.close()` は何も行わず、クライアントのライフサイクルは引き続き呼び出し元が管理し、セッションも引き続き使用できます。
- [MongoDB Atlas](https://www.mongodb.com/products/platform) に接続するには、`mongodb+srv://user:password@cluster.example.mongodb.net` の URI を `from_uri(...)` に渡してください。ほかに変更は必要ありません。
- 2 つのコレクションが使用されます。各コレクション名は `sessions_collection=`（デフォルトは `agent_sessions`）と `messages_collection=`（デフォルトは `agent_messages`）で設定できます。インデックスは初回使用時に自動作成されます。空でない項目リストを渡した `add_items()` の呼び出しごとに、論理バッチが 1 つのドキュメントとして書き込まれます。バッチは、その最後の項目に対応する単調増加の `seq` によって順序付けられます。従来の項目ごとのメッセージドキュメントも引き続き読み取れます。論理バッチは MongoDB の単一ドキュメントのサイズ上限に収まる必要があります。上限を超えた場合は、バッチの一部も保存されず、書き込み全体が失敗します。
- 初回の実行前に `await session.ping()` で接続を確認してください。

### 高機能 SQLite セッション {#advanced-sqlite-sessions}

会話の分岐、使用状況の分析、構造化クエリに対応する拡張 SQLite セッションです。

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

詳細は[高機能 SQLite セッション](advanced_sqlite_session.md)を参照してください。

### 暗号化セッション {#encrypted-sessions}

任意のセッション実装に透過的な暗号化を追加するラッパーです。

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

詳細は[暗号化セッション](encrypted_session.md)を参照してください。

### その他のセッションの種類 {#other-session-types}

ほかにもいくつかの組み込みオプションがあります。`examples/memory/` と `extensions/memory/` 配下のソースコードを参照してください。

## 運用パターン {#operational-patterns}

### セッション ID の命名 {#session-id-naming}

会話を整理しやすいよう、意味のあるセッション ID を使用してください。

- ユーザー単位: `"user_12345"`
- スレッド単位: `"thread_abc123"`
- コンテキスト単位: `"support_ticket_456"`

### メモリの永続化 {#memory-persistence}

- 一時的な会話には、インメモリ SQLite（`SQLiteSession("session_id")`）を使用します
- 会話を永続化するには、ファイルベースの SQLite（`SQLiteSession("session_id", "path/to/db.sqlite")`）を使用します
- `aiosqlite` ベースの実装が必要な場合は、非同期 SQLite（`AsyncSQLiteSession("session_id", db_path="...")`）を使用します
- 低レイテンシーでセッションメモリを共有するには、Redis ベースのセッション（`RedisSession.from_url("session_id", url="redis://...")`）を使用します
- SQLAlchemy がサポートする既存のデータベースを使う本番システムには、SQLAlchemy ベースのセッション（`SQLAlchemySession("session_id", engine=engine, create_tables=True)`）を使用します
- すでに MongoDB を使用しているアプリケーションや、複数プロセスから利用でき、水平スケーリングが可能なセッションストレージが必要なアプリケーションには、MongoDB セッション（`MongoDBSession.from_uri("session_id", uri="mongodb://localhost:27017")`）を使用します
- 組み込みのテレメトリー、トレーシング、データ分離を備え、30 種類以上のデータベースバックエンドに対応するクラウドネイティブな本番環境には、Dapr ステートストアセッション（`DaprSession.from_address("session_id", state_store_name="statestore", dapr_address="localhost:50001")`）を使用します
- OpenAI Conversations API に履歴を保存する場合は、OpenAI がホストするストレージ（`OpenAIConversationsSession()`）を使用します
- 任意のセッションに透過的な暗号化と TTL による有効期限を追加するには、暗号化セッション（`EncryptedSession(session_id, underlying_session, encryption_key)`）でラップします
- より高度なユースケースでは、Django などの他の本番システム向けに、カスタムセッションバックエンドの実装を検討してください

### SQLite ストレージの信頼境界 {#sqlite-storage-trust-boundary}

`SQLiteSession` は、アプリケーションが SQLite データベースとそのストレージを信頼することを前提としています。このバックエンドは保存された行の真正性を検証せず、外部からの編集、削除、並べ替え、リプレイも検出しません。セッション ID は会話履歴を選択するためのものであり、ユーザーを認証したり、その履歴へのアクセスを認可したりするものではありません。

`get_items()` で履歴を読み取る際、このメソッドは `session_id` で行を選択し、挿入時の ID 順に並べ、各行の `message_data` を JSON としてデコードします。そのため、データベースを直接変更すると、アプリケーションに返され、次のエージェント実行で使用される履歴にその変更が反映されることがあります。`message_data` を JSON としてデコードできない行は、整合性エラーを出さずにスキップされます。行の `created_at` の値を変更しても、返される項目やその順序は変わりません。

アプリケーションは、各セッションへのアクセスを認可し、データベースファイル、その保存先、およびバックアップへのアクセスを制限する必要があります。共有ストレージや信頼できないストレージで改ざんの検出が必要な環境では、ストレージ側の制御を使用するか、必要な整合性を保証するカスタム [`Session`][agents.memory.session.Session] 実装を使用してください。[`EncryptedSession`](encrypted_session.md) ラッパーは暗号化を提供しますが、会話履歴の完全性や順序は検証せず、暗号化されていない項目も受け入れます。このラッパーは、これらの整合性制御の代わりにはなりません。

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

セッションメモリの動作を示す完全な例を以下に示します。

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

## カスタムセッションの実装 {#custom-session-implementations}

[`Session`][agents.memory.session.Session] プロトコルの構造に従うクラスを作成することで、独自のセッションメモリを実装できます。`SessionABC` を継承する必要はありません。`session_id` と `session_settings` を定義し、履歴を操作する 4 つのメソッドを直接実装してください。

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

Agents SDK は、テナントごとのルーティングや認可など、アプリ固有のストレージ処理に利用できるよう、現在の [`RunContextWrapper`][agents.run_context.RunContextWrapper] をカスタムセッションに渡すことができます。Agents SDK からラッパーを受け取るには、4 つの履歴メソッドすべてに、明示的に名前を指定し、キーワード引数として受け取れる `wrapper` パラメーターを追加してください。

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

Agents SDK は、`get_items`、`add_items`、`pop_item`、`clear_session` のすべてが `wrapper` を宣言している場合にのみ、この連携を有効にします。汎用の `**kwargs` パラメーターは、このシグネチャチェックの条件を満たしません。`wrapper` を宣言していない既存のセッション実装では、従来の呼び出し形式が維持されるため、変更なしで引き続き動作します。

## コミュニティによるセッション実装 {#community-session-implementations}

コミュニティでは、以下の追加のセッション実装が開発されています。

| パッケージ | 説明 |
|---------|-------------|
| [openai-django-sessions](https://pypi.org/project/openai-django-sessions/) | Django ORM ベースのセッション。Django がサポートする任意のデータベース（PostgreSQL、MySQL、SQLite など）に対応 |

独自のセッション実装を作成した場合は、このページに追加するドキュメントの PR をぜひお送りください。

## API リファレンス {#api-reference}

API の詳細については、以下のドキュメントを参照してください。

- [`Session`][agents.memory.session.Session] - プロトコルインターフェース
- [`OpenAIConversationsSession`][agents.memory.OpenAIConversationsSession] - OpenAI Conversations API を使った実装
- [`OpenAIResponsesCompactionSession`][agents.memory.openai_responses_compaction_session.OpenAIResponsesCompactionSession] - Responses API のコンパクションラッパー
- [`SQLiteSession`][agents.memory.sqlite_session.SQLiteSession] - 基本的な SQLite 実装
- [`AsyncSQLiteSession`][agents.extensions.memory.async_sqlite_session.AsyncSQLiteSession] - `aiosqlite` ベースの非同期 SQLite 実装
- [`RedisSession`][agents.extensions.memory.redis_session.RedisSession] - Redis ベースのセッション実装
- [`SQLAlchemySession`][agents.extensions.memory.sqlalchemy_session.SQLAlchemySession] - SQLAlchemy ベースの実装
- [`MongoDBSession`][agents.extensions.memory.mongodb_session.MongoDBSession] - MongoDB ベースのセッション実装
- [`DaprSession`][agents.extensions.memory.dapr_session.DaprSession] - Dapr ステートストアを使った実装
- [`AdvancedSQLiteSession`][agents.extensions.memory.advanced_sqlite_session.AdvancedSQLiteSession] - 分岐と分析に対応する拡張 SQLite 実装
- [`EncryptedSession`][agents.extensions.memory.encrypt_session.EncryptedSession] - 任意のセッションに使える暗号化ラッパー