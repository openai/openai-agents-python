---
search:
  exclude: true
---
# セッション

Agents SDK にはセッションメモリが組み込まれており、エージェントの複数回の実行にわたって会話履歴が自動的に維持されるため、ターン間で `.to_input_list()` を手動で扱う必要がありません。

セッションには、そのセッション固有の会話履歴が保存されます。これにより、エージェントは明示的なメモリ管理なしで文脈を維持できます。チャットアプリケーションや、エージェントに過去のやり取りを覚えておいてほしい複数ターンの会話を構築する場合に特に便利です。

SDK にクライアント側のメモリを管理させたい場合は、セッションを使用します。同じ実行では、セッションと実行単位の継続オプション `conversation_id`、`previous_response_id`、`auto_previous_response_id` を併用できません。代わりに OpenAI のサーバー側で継続を管理したい場合は、セッションを重ねて使うのではなく、これらの仕組みのいずれかを選択してください。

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

## 同じセッションでの中断した実行の再開 {#resuming-interrupted-runs-with-the-same-session}

実行が承認待ちで一時停止した場合や、[推論の期限](../running_agents.md#persistent-reasoning)に達した場合は、`result.to_state()` を保存してください。再開時には、同じセッションインスタンスを使用するか、同じセッション ID とストレージバックエンドを使用する新しいインスタンスを使用します。セッションには会話履歴が保持され、保存した実行状態によってランナーはどこから再開すべきかを判断します。

ツールの承認が必要な場合は、保留中のツール呼び出しを処理してから再開してください。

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

!!! warning "承認待ちの間に届く新しいメッセージ"

    同じセッションで別の実行を開始する前に、中断した実行が完了するまで待ってください。そうしないと、2 回目の実行によって、ツール呼び出しとその結果の間にメッセージが保存されることがあります。後続のターンで Chat Completions がその履歴を拒否する可能性があります。

    一時停止中の実行が再びモデルを呼び出す場合は、再開前に [`RunState.add_input()`](../results.md#add-input-before-resuming) を使用して、新しいメッセージをその呼び出し用のキューに追加してください。独立した質問にすぐに答えるには、別のセッション ID を使用してください。

## セッションの基本動作 {#core-session-behavior}

セッションメモリが有効な場合の動作は次のとおりです。

1. **各実行の前**: ランナーはセッションの会話履歴を自動的に取得し、入力項目の先頭に追加します。
2. **新しい項目の保存**: ランナーはユーザー入力、アシスタントの応答、ツール呼び出し、ツール出力をセッションに自動的に保存します。
3. **文脈の維持**: デフォルトでは、同じセッションでの次回の実行に保存済みの履歴が含まれます。

これにより、ターン間で `.to_input_list()` を手動で呼び出して会話の状態を管理する必要がなくなります。

!!! warning "キャンセル後のツール結果の欠落"

    ツールの実行中にキャンセルやタイムアウトで実行が停止した場合、同じセッションでの次回の実行では、ツール呼び出しとその出力が履歴から欠落していることがあります。別のツールがまだ実行中だった場合、対象のツールが完了していてもこの事象は起こり得ます。

    たとえば、返金を再試行する前に決済サービスで処理状況を確認してください。サービスが冪等性キーをサポートしている場合は、その返金に使用した元のキーを再利用してください。新しいツール呼び出し ID では、元の返金を特定できません。サービス側で重複を防げず、元の返金が完了または保留中である可能性を排除できない場合は、処理を中止して[手動で照合](../human_in_the_loop.md#recovering-after-a-crash)してください。

## 履歴と新しい入力の結合方法の制御 {#control-how-history-and-new-input-merge}

セッションを渡すと、ランナーは通常、次の順序でモデル入力を構成します。

1. セッション履歴（`session.get_items(...)` から取得）
2. 新しいターンの入力

モデル呼び出し前の結合処理をカスタマイズするには、[`RunConfig.session_input_callback`][agents.run.RunConfig.session_input_callback] を使用します。コールバックは次の 2 つのリストを受け取ります。

-   `history`: 取得したセッション履歴（入力項目の形式に正規化済み）
-   `new_input`: 現在のターンの新しい入力項目

モデルに送信する最終的な入力項目のリストを返してください。

コールバックが受け取るのは両方のリストのコピーなので、安全に変更できます。SDK は返されたリストを使ってモデル入力を準備し、セッションに追加する項目は別途特定します。履歴を並べ替えたり絞り込んだりしても、古い項目が再度保存されることはありません。

次の 2 つのコールバックは、保存された各ターンがユーザーメッセージとそれに続くアシスタントの応答の計 2 項目だけで構成されることを前提としています。推論やツール呼び出しを含むターンについては、[取得する履歴の制限](#limiting-retrieved-history)を参照してください。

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

現在のターンの項目を書き換えるには、項目を直接編集するか、`new_input` 内で新しいオブジェクトに置き換えたうえで、それらと同じオブジェクトを返してください。上の `keep_recent_history` のように、新しいリストを作成して返すこともできます。コピーを `new_input` に入れずに返すと、返却リストから除外した履歴項目であっても、フィールドと値が同じなら、SDK はそのコピーを既存の履歴項目と照合できます。この場合、書き換えた項目はモデルに渡されますが、SDK はその項目をセッションに追加しません。

次のコールバックは、直前のやり取りを残し、新しいメッセージの前後の空白を取り除きます。`new_input` の各項目が、文字列型の `content` を持つユーザーメッセージの辞書であることを前提としています。

```python
def trim_user_messages(history, new_input):
    new_input[:] = [{**item, "content": item["content"].strip()} for item in new_input]
    return history[-2:] + new_input
```

空白を取り除いたメッセージが過去のメッセージと一致していても、SDK は新しいターンの一部として保存します。

モデル呼び出しの直前に最終処理を行う必要がある場合は、[エージェントの実行ガイド](../running_agents.md)にある [`call_model_input_filter`][agents.run.RunConfig.call_model_input_filter] を使用してください。

## 取得する履歴の制限 {#limiting-retrieved-history}

ランナーが取得する履歴の量を制御するには、[`SessionSettings`][agents.memory.SessionSettings] を使用します。セッションの上限を 1 回の実行だけ上書きするには、[`RunConfig.session_settings`][agents.run.RunConfig.session_settings] を使用します。

-   実行時に `SessionSettings(limit=None)` を指定すると、セッションのデフォルトが使われます。利用可能な履歴をすべて取得するには、実行とセッションのどちらにも上限を設定しないでください。
-   `SessionSettings(limit=N)` は、`N` が正の整数の場合、最新の項目を最大 `N` 件取得します。

項目数に上限を設けると、ターンが途中で切れることがあります。関数呼び出しと[それに付随する推論項目](https://developers.openai.com/api/docs/guides/reasoning#keeping-reasoning-items-in-context)の両方が含まれていない場合、Responses API がそのリクエストを拒否することがあります。

上限を維持するには、取得した履歴の先頭にある不完全なターンをスキップできます。この例では、保存された各ターンが完全で、ターン内で唯一のユーザーメッセージから始まることを前提としています。ランナーが項目を取得してもユーザーメッセージが 1 件も含まれない場合、コールバックはモデルへのリクエスト前に `ValueError` を送出します。最新のターンが含まれるように上限を引き上げてください。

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

セッションは、会話履歴を管理するための各種操作をサポートしています。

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

会話の最後の項目を取り消したり修正したりするには、`pop_item` メソッドが特に便利です。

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

SDK には、用途に応じた複数のセッション実装が用意されています。

### 組み込みのセッション実装の選択 {#choose-a-built-in-session-implementation}

下の詳細な例を読む前に、この表を使って用途に合う実装の候補を選んでください。

| セッションの種類 | 適した用途 | 備考 |
| --- | --- | --- |
| `SQLiteSession` | ローカル開発やシンプルなアプリ | 組み込みの軽量な実装で、ファイルベースとインメモリの両方に対応 |
| `AsyncSQLiteSession` | `aiosqlite` を使った非同期 SQLite | 非同期ドライバーをサポートする拡張バックエンド |
| `RedisSession` | 複数のワーカーやサービス間でのメモリ共有 | 低レイテンシーの分散デプロイに適しています |
| `SQLAlchemySession` | 既存のデータベースを使う本番アプリ | SQLAlchemy がサポートするデータベースで動作 |
| `MongoDBSession` | すでに MongoDB を利用しているアプリや、複数プロセスから使えるストレージが必要なアプリ | 非同期の pymongo を使用し、アトミックなシーケンスカウンターで順序を管理 |
| `DaprSession` | Dapr サイドカーを使うクラウドネイティブなデプロイ | 複数のステートストアに対応し、TTL と整合性を制御可能 |
| `OpenAIConversationsSession` | OpenAI のサーバー側で管理されるストレージ | OpenAI Conversations API に履歴を保存 |
| `OpenAIResponsesCompactionSession` | 自動コンパクションを使用する長い会話 | 別のセッションバックエンドを包むラッパー |
| `AdvancedSQLiteSession` | SQLite による会話の分岐や分析 | 機能が豊富な分、構成も複雑です。専用ページを参照してください |
| `EncryptedSession` | 別のセッションへの暗号化と TTL の追加 | ラッパーのため、先に基盤となるバックエンドを選択 |

一部の実装には詳細を説明する専用ページがあり、各サブセクションからリンクされています。

ChatKit 用の Python サーバーを実装する場合は、ChatKit のスレッドや項目を永続化するために `chatkit.store.Store` の実装を使用してください。`SQLAlchemySession` などの Agents SDK のセッションは SDK 側の会話履歴を管理しますが、ChatKit のストアをそのまま置き換えることはできません。[`chatkit-python` による ChatKit データストアの実装ガイド](https://github.com/openai/chatkit-python/blob/main/docs/guides/respond-to-user-message.md#implement-your-chatkit-data-store)を参照してください。

### OpenAI Conversations API セッション {#openai-conversations-api-sessions}

`OpenAIConversationsSession` を使って [OpenAI の Conversations API](https://platform.openai.com/docs/api-reference/conversations) を利用できます。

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

### OpenAI Responses API のコンパクションセッション {#openai-responses-compaction-sessions}

`OpenAIResponsesCompactionSession` を使用すると、Responses API（`responses.compact`）で保存済みの会話履歴をコンパクションできます。これは基盤となるセッションを包むラッパーで、`should_trigger_compaction` に基づき、ターンごとに自動でコンパクションを実行できます。`OpenAIConversationsSession` をこのラッパーで包まないでください。これら 2 つの機能は履歴の管理方式が異なります。

#### 一般的な使用方法（自動コンパクション） {#typical-usage-auto-compaction}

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

デフォルトでは、SDK は各ターンの終了後に、履歴がコンパクションのしきい値に達しているかを確認します。最新のモデル入力または出力に、期限の更新などの `configuration_update` が含まれる場合、ランナーは独立したリクエストとしての自動コンパクションをスキップします。入力に `item_reference` が含まれる場合など、履歴を確認できない場合もこの処理をスキップします。

[サーバー側のコンパクション](../models/index.md#advanced-openai-responses-settings)は、`ModelSettings.context_management` で別途設定できます。コンパクションを行っても、推論の期限は更新されません。

ツール呼び出しを承認するために `RunState.from_json()` で実行を復元すると、ランナーはツールの結果と最終回答を保存できますが、自動コンパクションはスキップすることがあります。保存された状態からは、一時停止中に別の書き込み元がセッションを変更したかどうかを判断できません。新しい入力を受け取った後続のターンでは、改めて履歴を読み込んだうえでコンパクションを実行できます。

自動コンパクションが実行される場合、SDK はコンパクションの完了を待ってから `Runner.run(...)` から戻るか、ストリーミングのイベントイテレーターを閉じます。コンパクションリクエストで報告される使用量は、その実行の [`Usage`](../usage.md) の合計に加算されます。デフォルトでは、後から手動で `run_compaction()` を呼び出しても、その呼び出しを含む実行コンテキストはないため、完了済みの実行の使用量オブジェクトは更新されません。

`compaction_mode="previous_response_id"` は、コンパクションセッションが保持している Responses API のレスポンス ID を使用し、そのレスポンスチェーンを利用できる間に最も効果を発揮します。一方、`compaction_mode="input"` は、現在のセッション項目からコンパクションリクエストを再構築します。レスポンスチェーンが利用できない場合や、セッションの内容を正としたい場合に便利です。デフォルトの `"auto"` は、利用可能な選択肢のうち最も安全なものを選びます。

エージェントを `ModelSettings(store=False)` で実行すると、Responses API は後から参照できる形で最後のレスポンスを保持しません。このステートレスな構成では、デフォルトの `"auto"` モードは、`previous_response_id` に依存せず、入力ベースのコンパクションに切り替わります。完全な例については、[`examples/memory/compaction_session_stateless_example.py`](https://github.com/openai/openai-agents-python/tree/main/examples/memory/compaction_session_stateless_example.py) を参照してください。

#### 自動コンパクションによるストリーミングの終了遅延 {#auto-compaction-can-block-streaming}

コンパクションではセッション履歴を消去して書き直すため、SDK はコンパクションが終わるまで実行を完了扱いにしません。ストリーミングモードでは、コンパクションの処理が重いと、最後の出力トークンが送信されてからも `run.stream_events()` が数秒間開いたままになることがあります。

`OpenAIResponsesCompactionSession.run_compaction()` は、履歴を消去して書き直す処理を、ラッパーの境界で復旧可能な置換操作として扱います。基盤の履歴が変更された後に置換が失敗またはキャンセルされた場合、ラッパーは以前の履歴の復元を試み、その試行が完了してから、元の例外やキャンセルを呼び出し元に伝えます。復旧中に基盤のバックエンドでも障害が発生した場合、以前の履歴は復元されないままになることがあり、SDK は復旧の失敗をログに記録します。ラッパーは、リモートリクエストと置換または復旧の段階を含むコンパクション処理全体に対して、`add_items()`、`pop_item()`、`clear_session()` の実行を直列化します。ラッパーに対して同時に行われた変更操作は、コンパクションが終わるまで待ってから処理後の履歴に適用されるため、上書きされません。自動コンパクションでは、どの世代のラッパー状態がその実行に対応するかも記録します。コンパクションの開始前に別の実行が履歴を変更した場合、SDK は新しい履歴を置き換えず、古い状態に基づくコンパクションをスキップします。基盤のセッションを直接変更すると、ラッパーによるこれらの保証が適用されないため、コンパクション中は直接変更しないでください。

ストリーミングのレイテンシーを抑えたい場合や、ターンをすばやく切り替えたい場合は、自動コンパクションを無効にし、ターン間（またはアイドル時）に `run_compaction()` を手動で呼び出してください。どのタイミングでコンパクションを強制するかは、独自の基準で判断できます。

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

SQLite を使う、デフォルトの軽量なセッション実装です。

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

`aiosqlite` を使って SQLite で永続化する場合は、`AsyncSQLiteSession` を使用します。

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

複数のワーカーやサービスでセッションメモリを共有するには、`RedisSession` を使用します。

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

`from_url(...)` は Redis クライアントを作成し、そのライフサイクルを管理します。`close()` の後は、セッションが利用できなくなり、それ以降のセッション操作では `RuntimeError` が送出されます。`close()` を繰り返し、または同時に呼び出しても安全です。アプリケーションがすでに Redis クライアントを管理している場合は、`redis_client=...` を渡して `RedisSession(...)` を直接構築してください。この場合、`close()` は何も行わず、クライアントは引き続き呼び出し元が管理し、セッションも利用できます。

### SQLAlchemy セッション {#sqlalchemy-sessions}

SQLAlchemy がサポートする任意のデータベースを使って、本番環境で Agents SDK のセッションを永続化できます。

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

すでに Dapr サイドカーを実行している場合や、エージェントのコードを変更せずに設定済みのステートストアのバックエンドを切り替えたい場合は、`DaprSession` を使用します。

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

注意事項:

-   `from_address(...)` は Dapr クライアントを作成し、そのライフサイクルを管理します。アプリがすでにクライアントを管理している場合は、`dapr_client=...` を渡して `DaprSession(...)` を直接構築してください。
-   セッションがクライアントを所有している場合、コンテキストを抜けるか `close()` を呼び出すと、そのセッションは利用できなくなります。それ以降のセッション操作では `RuntimeError` が送出されますが、`close()` を繰り返し、または同時に呼び出しても安全です。クライアントが外部から渡されている場合、`close()` は何も行わず、セッションは引き続き利用できます。
-   基盤のステートストアが TTL をサポートしている場合は、`ttl=...` を渡すことで、セッションデータに TTL による有効期限が自動で適用されます。
-   ステートストアへの書き込みと削除に強い整合性を要求するには、`consistency=DAPR_CONSISTENCY_STRONG` を渡します（対応はストアによって異なります）。通信レベルでの読み取り整合性を指定するには、上流の Dapr Python クライアントが `get_state` での整合性の設定をサポートしている必要があります。
-   Dapr Python SDK は HTTP サイドカーのエンドポイントも確認します。ローカル開発では、`dapr_address` で使う gRPC ポートに加えて、`--dapr-http-port 3500` も指定して Dapr を起動してください。
-   ローカルコンポーネントやトラブルシューティングを含む設定手順の詳細については、[`examples/memory/dapr_session_example.py`](https://github.com/openai/openai-agents-python/tree/main/examples/memory/dapr_session_example.py) を参照してください。


### MongoDB セッション {#mongodb-sessions}

すでに MongoDB を使用しているアプリケーションや、複数プロセスから利用できる水平スケーラブルなセッションストレージが必要なアプリケーションでは、`MongoDBSession` を使用します。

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

注意事項:

-   `from_uri(...)` は `AsyncMongoClient` を作成して所有し、`session.close()` のタイミングで閉じます。クライアントを所有するセッションは `close()` の後に利用できなくなり、それ以降のセッション操作では `RuntimeError` が送出されます。アプリケーションがすでにクライアントを管理している場合は、`client=...` を渡して `MongoDBSession(...)` を直接構築してください。この場合、`session.close()` は何も行わず、クライアントのライフサイクルは引き続き呼び出し元が管理し、セッションも利用できます。
-   [MongoDB Atlas](https://www.mongodb.com/products/platform) に接続するには、`mongodb+srv://user:password@cluster.example.mongodb.net` URI を `from_uri(...)` に渡します。ほかの変更は不要です。
-   2 つのコレクションが使用され、名前は `sessions_collection=`（デフォルトは `agent_sessions`）と `messages_collection=`（デフォルトは `agent_messages`）でそれぞれ設定できます。インデックスは初回利用時に自動的に作成されます。空でない `add_items()` の呼び出しごとに、1 つの論理バッチが 1 つのドキュメントとして書き込まれます。単調増加する `seq` は、バッチの最後の項目を基準にバッチの順序を決めます。従来の項目ごとのメッセージドキュメントも引き続き読み取れます。論理バッチは MongoDB の単一ドキュメントのサイズ上限に収まる必要があります。上限を超えたバッチは一部だけが保存されることなく、書き込み全体が失敗します。
-   最初の実行前に `await session.ping()` を使って接続を確認してください。

### 高機能 SQLite セッション {#advanced-sqlite-sessions}

会話の分岐、使用状況の分析、構造化クエリに対応した、高機能な SQLite セッションです。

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

詳細なドキュメントについては、[高機能 SQLite セッション](advanced_sqlite_session.md)を参照してください。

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

詳細なドキュメントについては、[暗号化セッション](encrypted_session.md)を参照してください。

### その他のセッションの種類 {#other-session-types}

ほかにもいくつかの組み込みの選択肢があります。`examples/memory/` と、`extensions/memory/` 配下のソースコードを参照してください。

## 運用パターン {#operational-patterns}

### セッション ID の命名 {#session-id-naming}

会話を整理しやすい、意味のあるセッション ID を使用してください。

-   ユーザー単位: `"user_12345"`
-   スレッド単位: `"thread_abc123"`
-   コンテキスト単位: `"support_ticket_456"`

### メモリの永続化 {#memory-persistence}

-   一時的な会話には、インメモリの SQLite（`SQLiteSession("session_id")`）を使用します
-   永続化する会話には、ファイルベースの SQLite（`SQLiteSession("session_id", "path/to/db.sqlite")`）を使用します
-   `aiosqlite` ベースの実装が必要な場合は、非同期 SQLite（`AsyncSQLiteSession("session_id", db_path="...")`）を使用します
-   低レイテンシーでセッションメモリを共有するには、Redis をバックエンドとするセッション（`RedisSession.from_url("session_id", url="redis://...")`）を使用します
-   SQLAlchemy がサポートする既存のデータベースを使う本番システムでは、SQLAlchemy ベースのセッション（`SQLAlchemySession("session_id", engine=engine, create_tables=True)`）を使用します
-   すでに MongoDB を使用しているアプリケーションや、複数プロセスから利用できる水平スケーラブルなセッションストレージが必要なアプリケーションでは、MongoDB セッション（`MongoDBSession.from_uri("session_id", uri="mongodb://localhost:27017")`）を使用します
-   本番環境のクラウドネイティブなデプロイでは、Dapr ステートストアセッション（`DaprSession.from_address("session_id", state_store_name="statestore", dapr_address="localhost:50001")`）を使用します。テレメトリー、トレーシング、データ分離が組み込まれており、30 種類以上のデータベースバックエンドに対応しています
-   OpenAI Conversations API に履歴を保存したい場合は、OpenAI がホストするストレージ（`OpenAIConversationsSession()`）を使用します
-   暗号化セッション（`EncryptedSession(session_id, underlying_session, encryption_key)`）を使うと、任意のセッションに透過的な暗号化と TTL による有効期限を追加できます
-   より高度なユースケースでは、ほかの本番システム（たとえば Django）向けにカスタムのセッションバックエンドを実装することも検討してください

### SQLite ストレージの信頼境界 {#sqlite-storage-trust-boundary}

`SQLiteSession` は、アプリケーションが SQLite データベースとそのストレージを信頼していることを前提としています。このバックエンドは、保存された行の真正性を検証せず、外部からの編集、削除、並べ替え、リプレイも検出しません。セッション ID は会話履歴を選択するためのもので、ユーザーを認証したり、その履歴へのアクセスを認可したりするものではありません。

`get_items()` が履歴を読み取る際には、`session_id` で行を抽出し、挿入時の ID 順に並べ、各行の `message_data` を JSON としてデコードします。そのため、データベースに対して直接行われた変更が、アプリケーションに返される履歴に反映され、次回のエージェント実行で使われることがあります。`message_data` を JSON としてデコードできない行は、整合性エラーが発生することなくスキップされます。行の `created_at` の値を変更しても、返される項目やその順序は変わりません。

アプリケーションは、各セッションへのアクセスを認可し、データベースファイル、それが置かれているストレージ、バックアップへのアクセスを制限する必要があります。共有ストレージや信頼できないストレージで改ざん検出が必要なデプロイでは、ストレージ側の制御を使用するか、必要な整合性保証を備えたカスタムの [`Session`][agents.memory.session.Session] 実装を使用してください。[`EncryptedSession`](encrypted_session.md) ラッパーは暗号化を提供しますが、会話履歴の完全性や順序を検証せず、暗号化されていない項目も受け入れます。このラッパーは、そうした整合性制御の代わりにはなりません。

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

セッションメモリの動作を示す完全な例です。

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

[`Session`][agents.memory.session.Session] プロトコルの構造に準拠したクラスを作ることで、独自のセッションメモリを実装できます。`SessionABC` を継承する必要はありません。`session_id` と `session_settings` を定義し、4 つの履歴メソッドを直接実装してください。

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

Agents SDK は、テナントごとのルーティングや認可など、アプリ固有のストレージ処理に使えるよう、現在の [`RunContextWrapper`][agents.run_context.RunContextWrapper] をカスタムセッションに渡すことができます。Agents SDK からこのラッパーを受け取るには、4 つの履歴メソッドすべてに、名前が明示され、キーワード引数として渡せる `wrapper` パラメーターを追加してください。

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

Agents SDK は、`get_items`、`add_items`、`pop_item`、`clear_session` のすべてが `wrapper` を宣言している場合にのみ、この連携を有効にします。汎用の `**kwargs` パラメーターでは、このシグネチャのチェックを通過できません。`wrapper` を省略した既存のセッション実装では、リリース済みの呼び出し形式が維持され、変更なしで引き続き動作します。

## コミュニティによるセッション実装 {#community-session-implementations}

コミュニティによって、以下の追加のセッション実装が開発されています。

| パッケージ | 説明 |
|---------|-------------|
| [openai-django-sessions](https://pypi.org/project/openai-django-sessions/) | Django ORM ベースのセッションで、Django がサポートする任意のデータベース（PostgreSQL、MySQL、SQLite など）に対応 |

独自のセッション実装を作成した場合は、このページに追加するドキュメントのプルリクエストをぜひお送りください。

## API リファレンス {#api-reference}

API の詳細については、次のドキュメントを参照してください。

-   [`Session`][agents.memory.session.Session] - プロトコルインターフェース
-   [`OpenAIConversationsSession`][agents.memory.OpenAIConversationsSession] - OpenAI Conversations API を使用する実装
-   [`OpenAIResponsesCompactionSession`][agents.memory.openai_responses_compaction_session.OpenAIResponsesCompactionSession] - Responses API によるコンパクションのラッパー
-   [`SQLiteSession`][agents.memory.sqlite_session.SQLiteSession] - 基本的な SQLite 実装
-   [`AsyncSQLiteSession`][agents.extensions.memory.async_sqlite_session.AsyncSQLiteSession] - `aiosqlite` ベースの非同期 SQLite 実装
-   [`RedisSession`][agents.extensions.memory.redis_session.RedisSession] - Redis をバックエンドとするセッション実装
-   [`SQLAlchemySession`][agents.extensions.memory.sqlalchemy_session.SQLAlchemySession] - SQLAlchemy ベースの実装
-   [`MongoDBSession`][agents.extensions.memory.mongodb_session.MongoDBSession] - MongoDB をバックエンドとするセッション実装
-   [`DaprSession`][agents.extensions.memory.dapr_session.DaprSession] - Dapr ステートストアを使用する実装
-   [`AdvancedSQLiteSession`][agents.extensions.memory.advanced_sqlite_session.AdvancedSQLiteSession] - 分岐と分析に対応した高機能 SQLite 実装
-   [`EncryptedSession`][agents.extensions.memory.encrypt_session.EncryptedSession] - 任意のセッションを暗号化するラッパー