---
search:
  exclude: true
---
# 暗号化セッション

`EncryptedSession` は、あらゆるセッション実装に透過的な暗号化を提供します。会話データを保護し、古い項目を自動的に期限切れにします。

## 機能 {#features}

- **透過的な暗号化**: あらゆるセッションをラップし、Fernet で暗号化します
- **セッションごとの鍵**: HKDF で鍵を導出し、セッションごとに異なる鍵で暗号化します
- **自動有効期限**: TTL を過ぎた項目は通知なしでスキップされます
- **そのまま置き換え可能**: 既存のセッション実装を問わず利用できます

## インストール {#installation}

暗号化セッションを使うには、`encrypt` extra が必要です。

```bash
pip install 'openai-agents[encrypt]'
```

## クイックスタート {#quick-start}

この例では、インメモリの `SQLiteSession` を使い、実行するたびに新しい暗号化鍵を生成します。この組み込みセッションには、別途データベースドライバーを用意する必要はありません。永続ストレージを使う場合は、[暗号化鍵のガイダンス](#encryption-key)に従って鍵を保存し、プロセスの再起動後も同じ鍵を使ってください。

```python
import asyncio
from cryptography.fernet import Fernet
from agents import Agent, Runner, SQLiteSession
from agents.extensions.memory import EncryptedSession


async def main():
    agent = Agent("Assistant")
    encryption_key = Fernet.generate_key().decode("ascii")

    underlying_session = SQLiteSession("user-123")
    try:
        session = EncryptedSession(
            session_id="user-123",
            underlying_session=underlying_session,
            encryption_key=encryption_key,
            ttl=600,  # 10 minutes
        )

        result = await Runner.run(agent, "Hello", session=session)
        print(result.final_output)
    finally:
        underlying_session.close()


if __name__ == "__main__":
    asyncio.run(main())
```

## 設定 {#configuration}

### 暗号化鍵 {#encryption-key}

暗号学的に安全な乱数で生成した、エントロピーの高いマスター鍵を使ってください。たとえば、[`Fernet.generate_key()`](https://cryptography.io/en/latest/fernet/#cryptography.fernet.Fernet.generate_key) で生成した鍵や、アプリケーションのシークレット管理システムで払い出した、エントロピーの高いランダムなシークレットを使えます。パスワード、覚えやすいフレーズ、ハードコードされたサンプル値を暗号化鍵に使わないでください。

```python
from cryptography.fernet import Fernet

# Generate once when provisioning a new key, then store the value securely.
encryption_key = Fernet.generate_key().decode("ascii")
```

永続ストレージを使う場合は、一度だけ鍵を生成し、データを暗号化する前にシークレットマネージャーなどの安全なストアに保存してください。プロセスを起動するたびに、同じ鍵を読み込んでください。以下のコード例では、デプロイ環境で保存済みの鍵が `SESSION_ENCRYPTION_KEY` として注入されることを前提としています。この環境変数名はアプリケーション側の取り決めであり、SDK の設定項目ではありません。

```python
import os
from agents.extensions.memory import EncryptedSession

encryption_key = os.environ["SESSION_ENCRYPTION_KEY"]
session = EncryptedSession(
    session_id="user-123",
    underlying_session=underlying_session,
    encryption_key=encryption_key,
    ttl=600,
)
```

鍵は秘密にし、暗号化済みのセッションデータベースとは別に保管してください。再起動後に既存のデータを読み取るには、同じマスター鍵と同じ `session_id` を使ってください。起動時に新しい鍵を生成すると、アプリケーションは既存のレコードを復号できなくなります。`encryption_key` を変更しても、保存済みのレコードは再暗号化されません。既存のレコードには引き続き元の鍵が必要で、有効期限も引き続き適用されます。

`EncryptedSession` は、後方互換性のため、引き続き文字列をそのまま受け付けます。ただし、パスワードなどのエントロピーが低いシークレットの使用を推奨するものではありません。SDK が HKDF を使うのは、セッションごとの鍵を導出するためであり、パスワードを強化するためではありません。セッション ID をソルトに使うことでセッションごとに鍵を分けられますが、秘密のエントロピーが増えるわけではありません。以下の[鍵導出](#key-derivation)を参照してください。

### TTL（有効期間） {#ttl-time-to-live}

暗号化された項目の有効期間を設定します。以下のコード例では、前の手順で読み込んだ `encryption_key` を再利用します。

```python
# Items expire after 1 hour
session = EncryptedSession(
    session_id="user-123",
    underlying_session=underlying_session,
    encryption_key=encryption_key,
    ttl=3600,  # 1 hour in seconds
)

# Items expire after 1 day
session = EncryptedSession(
    session_id="user-123",
    underlying_session=underlying_session,
    encryption_key=encryption_key,
    ttl=86400,  # 24 hours in seconds
)
```

## セッションの種類別の使用方法 {#usage-with-different-session-types}

### SQLite セッション {#with-sqlite-sessions}

```python
import os
from agents import SQLiteSession
from agents.extensions.memory import EncryptedSession

# Load the same securely stored key each time this database is opened.
encryption_key = os.environ["SESSION_ENCRYPTION_KEY"]

# Create encrypted SQLite session
underlying = SQLiteSession("user-123", "conversations.db")

session = EncryptedSession(
    session_id="user-123", underlying_session=underlying, encryption_key=encryption_key
)
```

### SQLAlchemy セッション {#with-sqlalchemy-sessions}

以下の PostgreSQL の例を実行するには、`encrypt` と `sqlalchemy` の extras をインストールしてください。`sqlalchemy` extra には、`postgresql+asyncpg://` URL で使われる `asyncpg` ドライバーが含まれています。

```bash
pip install 'openai-agents[encrypt,sqlalchemy]'
```

```python
import os
from agents.extensions.memory import EncryptedSession, SQLAlchemySession

# Load the same securely stored key each time this database is opened.
encryption_key = os.environ["SESSION_ENCRYPTION_KEY"]

# Create encrypted SQLAlchemy session
underlying = SQLAlchemySession.from_url(
    "user-123", url="postgresql+asyncpg://user:pass@localhost/db", create_tables=True
)

session = EncryptedSession(
    session_id="user-123", underlying_session=underlying, encryption_key=encryption_key
)
```

`SQLAlchemySession.from_url()` で作成したエンジンは、アプリケーションが破棄する必要があります。そのエンジンを使う `SQLAlchemySession` インスタンスがすべて不要になったら、実行が失敗した場合でも、アプリケーションのクリーンアップ処理で `await underlying.engine.dispose()` を呼び出してください。

!!! warning "高度なセッション機能"

    `AdvancedSQLiteSession` などの高度なセッション実装と `EncryptedSession` を組み合わせて使う場合は、次の点に注意してください。

    - メッセージの内容が暗号化されるため、`find_turns_by_content()` などのメソッドは十分に機能しません
    - 内容に基づく検索は暗号化されたデータを対象とするため、検索の有効性が制限されます



## 鍵導出 {#key-derivation}

EncryptedSession は HKDF（HMAC ベースの鍵導出関数）を使って、セッションごとに異なる暗号化鍵を導出します。

- **マスター鍵**: 指定した暗号化鍵
- **セッションソルト**: セッション ID
- **Info 文字列**: `"agents.session-store.hkdf.v1"`
- **出力**: 32 バイトの Fernet 鍵

エントロピーの高いマスター鍵を使うと、セッション ID が異なれば、導出される鍵も異なります。同じマスター鍵とセッション ID を再利用すると同じ鍵が導出されるため、保存済みで有効期限内の項目を復号できます。

HKDF を使っても、弱いマスター鍵のパスワード推測に対する耐性は高まりません。セッション ID は秘密ではないソルトであり、秘密の鍵素材を追加するものではありません。鍵導出とパスワード強化の違いについては、[cryptography の HKDF ドキュメント](https://cryptography.io/en/latest/hazmat/primitives/key-derivation-functions/#hkdf)を参照してください。

## 自動有効期限 {#automatic-expiration}

有効期限は項目ごとに適用されます。`session.get_items()` は、期限切れの項目を基盤のストアから削除せずにスキップします。

承認待ちで実行が一時停止すると、関数呼び出しがその結果より先に期限切れになることがあります。その場合、次回の実行で対応する呼び出しがないまま結果だけが送信され、Responses API が HTTP 400 でリクエストを拒否することがあります。ツールはすでに実行されている可能性があるため、操作を再試行する前に実行結果を確認してください。

アプリが[送信する履歴を制限](index.md#limiting-retrieved-history)できる場合は、新しい実行のたびに項目数の上限を正の値に設定してください。デフォルトの履歴処理では、ランナーは、その履歴内に対応する呼び出しがない関数の結果を送信対象から除外します。この例では、開いている暗号化済みの `session` から、有効期限内の項目を最大 20 件使います。

```python
from agents import RunConfig, Runner, SessionSettings

result = await Runner.run(
    agent,
    "Continue the conversation",
    session=session,
    run_config=RunConfig(session_settings=SessionSettings(limit=20)),
)
```

上限を設定すると、ターンの途中で履歴が切れたり、それより前のコンテキストが省かれたりすることがあります。`session_input_callback` を設定すると、ランナーはこのチェックをスキップします。対応する呼び出しがない結果をどう扱うかは、コールバックで決める必要があります。

## API リファレンス {#api-reference}

- [`EncryptedSession`][agents.extensions.memory.encrypt_session.EncryptedSession] - メインクラス
- [`Session`][agents.memory.session.Session] - 基本セッションプロトコル