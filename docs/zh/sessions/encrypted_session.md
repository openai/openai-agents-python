---
search:
  exclude: true
---
# 加密会话

`EncryptedSession` 为任意会话实现提供透明加密，保护对话数据，并让旧条目自动过期。

## 功能 {#features}

- **透明加密**: 使用 Fernet 加密封装任意会话
- **每会话独立密钥**: 使用 HKDF 为每个会话派生独立的加密密钥
- **自动过期**: 超过 TTL 的旧条目会被直接跳过，不会报错
- **直接替换**: 兼容任何现有会话实现

## 安装 {#installation}

加密会话需要安装 `encrypt` extra：

```bash
pip install 'openai-agents[encrypt]'
```

## 快速入门 {#quick-start}

此示例使用内存中的 `SQLiteSession`，每次执行时都会生成新的加密密钥。内置会话不需要单独的数据库驱动。如果使用持久化存储，请按照[加密密钥指南](#encryption-key)保存密钥，并在进程重启后复用该密钥。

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

## 配置 {#configuration}

### 加密密钥 {#encryption-key}

请使用通过密码学安全方式生成的高熵随机主密钥，例如使用 [`Fernet.generate_key()`](https://cryptography.io/en/latest/fernet/#cryptography.fernet.Fernet.generate_key) 生成的密钥，或由应用的密钥管理系统提供的高熵随机秘密值。不要使用密码、易记短语或硬编码的示例值作为加密密钥。

```python
from cryptography.fernet import Fernet

# Generate once when provisioning a new key, then store the value securely.
encryption_key = Fernet.generate_key().decode("ascii")
```

对于持久化存储，请只生成一次密钥，并在使用它加密数据之前，将其保存到密钥管理器或其他安全存储中。每次进程启动时都加载同一个密钥。以下代码片段假定部署环境通过 `SESSION_ENCRYPTION_KEY` 注入已保存的密钥；该环境变量名是应用自行约定的，并非 SDK 设置。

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

请对密钥保密，并将其与加密会话数据库分开存储。要在重启后读取现有数据，请使用相同的主密钥和相同的 `session_id`。如果在启动时生成新密钥来替换原密钥，应用将无法解密现有记录。更改 `encryption_key` 不会重新加密已存储的记录；现有记录仍需使用原密钥解密，并且仍受各自 TTL 的限制。

为保持向后兼容，`EncryptedSession` 仍接受原始字符串。这并不意味着建议使用密码或其他低熵秘密值。SDK 使用 HKDF 为各个会话派生密钥，而不是用来强化密码。作为盐值的会话 ID 用于区分会话密钥，但不会增加秘密熵。请参阅下文的[密钥派生](#key-derivation)。

### TTL（存活时间） {#ttl-time-to-live}

设置加密条目的有效时长。以下代码片段复用上文加载的 `encryption_key`：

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

## 不同会话类型的用法 {#usage-with-different-session-types}

### SQLite 会话 {#with-sqlite-sessions}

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

### SQLAlchemy 会话 {#with-sqlalchemy-sessions}

要运行下面的 PostgreSQL 示例，请安装 `encrypt` 和 `sqlalchemy` extras。`sqlalchemy` extra 包含 `postgresql+asyncpg://` URL 所使用的 `asyncpg` 驱动。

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

应用负责释放由 `SQLAlchemySession.from_url()` 创建的引擎。使用该引擎的所有 `SQLAlchemySession` 实例都不再需要后，请在应用的清理流程中调用 `await underlying.engine.dispose()`，即使运行失败也要调用。

!!! warning "高级会话功能"

    将 `EncryptedSession` 与 `AdvancedSQLiteSession` 等高级会话实现搭配使用时，请注意：

    - 由于消息内容已加密，`find_turns_by_content()` 等方法无法有效工作
    - 基于内容的搜索只能对加密数据执行，因此效果有限



## 密钥派生 {#key-derivation}

EncryptedSession 使用 HKDF（基于 HMAC 的密钥派生函数）为每个会话派生独立的加密密钥：

- **主密钥**: 你提供的加密密钥
- **会话盐值**: 会话 ID
- **信息字符串**: `"agents.session-store.hkdf.v1"`
- **输出**: 32 字节的 Fernet 密钥

使用高熵主密钥时，不同的会话 ID 会生成不同的派生密钥。复用相同的主密钥和会话 ID 会生成相同的派生密钥，使应用能够解密此前存储且尚未过期的条目。

HKDF 无法让弱主密钥抵御密码猜测。会话 ID 是非秘密盐值，不是额外的秘密密钥材料。有关密钥派生与密码强化的区别，请参阅 [cryptography 的 HKDF 文档](https://cryptography.io/en/latest/hazmat/primitives/key-derivation-functions/#hkdf)。

## 自动过期 {#automatic-expiration}

每个条目独立过期。`session.get_items()` 会跳过过期条目，但不会从底层存储中删除它们。

如果运行暂停以等待审批，函数调用可能比其结果先过期。下一次运行就可能在未附带对应调用的情况下发送结果，导致 Responses API 以 HTTP 400 拒绝请求。此时工具可能已经执行。重试该操作之前，请先确认执行结果。

如果应用可以[限制发送的历史记录](index.md#limiting-retrieved-history)，请为每次新运行设置大于零的条目数上限。在默认的历史记录处理方式下，运行器会省略在这段历史记录中找不到对应调用的函数结果。此示例从一个已打开的加密 `session` 中使用最多 20 个未过期的条目。

```python
from agents import RunConfig, Runner, SessionSettings

result = await Runner.run(
    agent,
    "Continue the conversation",
    session=session,
    run_config=RunConfig(session_settings=SessionSettings(limit=20)),
)
```

条目数上限可能截断一个对话轮次，也可能省略更早的上下文。如果设置了 `session_input_callback`，运行器会跳过此检查。你的回调必须决定如何处理没有对应调用的结果。

## API 参考 {#api-reference}

- [`EncryptedSession`][agents.extensions.memory.encrypt_session.EncryptedSession] - 主要类
- [`Session`][agents.memory.session.Session] - 基础会话协议