---
search:
  exclude: true
---
# 암호화된 세션

`EncryptedSession`은 모든 세션 구현에 투명한 암호화를 제공하여 대화 데이터를 보호하고 오래된 항목을 자동으로 만료시킵니다.

## 기능 {#features}

- **투명한 암호화**: 모든 세션을 래핑하여 Fernet 암호화 적용
- **세션별 키**: HKDF 키 파생을 통해 세션마다 고유한 암호화 키 사용
- **자동 만료**: TTL이 지나면 오래된 항목을 별도 알림 없이 건너뜀
- **즉시 교체 가능**: 기존의 모든 세션 구현과 호환

## 설치 {#installation}

암호화된 세션을 사용하려면 `encrypt` extra가 필요합니다.

```bash
pip install 'openai-agents[encrypt]'
```

## 빠른 시작 {#quick-start}

이 예제에서는 인메모리 `SQLiteSession`를 사용하며 실행할 때마다 새 암호화 키를 생성합니다. 기본 제공 세션에는 별도의 데이터베이스 드라이버가 필요하지 않습니다. 영구 저장소를 사용하는 경우 [암호화 키 지침](#encryption-key)에 따라 키를 보관하고 프로세스를 재시작해도 같은 키를 재사용하세요.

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

## 구성 {#configuration}

### 암호화 키 {#encryption-key}

[`Fernet.generate_key()`](https://cryptography.io/en/latest/fernet/#cryptography.fernet.Fernet.generate_key)로 생성한 키나 애플리케이션의 시크릿 관리 시스템에서 제공하는 고엔트로피 무작위 시크릿처럼, 암호학적으로 안전한 고엔트로피 무작위 마스터 키를 사용하세요. 비밀번호, 기억하기 쉬운 문구, 하드코딩된 예시 값을 암호화 키로 사용하지 마세요.

```python
from cryptography.fernet import Fernet

# Generate once when provisioning a new key, then store the value securely.
encryption_key = Fernet.generate_key().decode("ascii")
```

영구 저장소를 사용하는 경우 키를 한 번만 생성하고, 데이터를 암호화하는 데 사용하기 전에 그 값을 시크릿 관리자나 다른 보안 저장소에 저장하세요. 프로세스를 시작할 때마다 같은 키를 불러오세요. 다음 코드에서는 배포 환경이 저장된 키를 `SESSION_ENCRYPTION_KEY`로 주입한다고 가정합니다. 이 환경 변수 이름은 애플리케이션에서 정한 것이며 SDK 설정이 아닙니다.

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

키를 비밀로 유지하고 암호화된 세션 데이터베이스와 별도로 보관하세요. 재시작 후 기존 데이터를 읽으려면 같은 마스터 키와 같은 `session_id`를 사용하세요. 시작할 때 새 키를 생성하면 애플리케이션이 기존 레코드를 복호화할 수 없습니다. `encryption_key`을 변경해도 저장된 레코드는 다시 암호화되지 않습니다. 기존 레코드에는 여전히 원래 키가 필요하며 기존 TTL도 계속 적용됩니다.

`EncryptedSession`은 하위 호환성을 위해 가공되지 않은 문자열도 계속 허용합니다. 그렇다고 비밀번호나 기타 저엔트로피 시크릿을 사용해도 된다는 뜻은 아닙니다. SDK는 비밀번호 강화가 아니라 세션별 키 파생에 HKDF를 사용합니다. 솔트로 쓰이는 세션 ID는 세션별 키를 구분하지만 비밀 엔트로피를 추가하지는 않습니다. 아래 [키 파생](#key-derivation)을 참조하세요.

### TTL(유효 기간) {#ttl-time-to-live}

암호화된 항목이 유효한 기간을 설정하세요. 다음 코드에서는 위에서 불러온 `encryption_key`을 재사용합니다.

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

## 세션 유형별 사용법 {#usage-with-different-session-types}

### SQLite 세션 사용 {#with-sqlite-sessions}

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

### SQLAlchemy 세션 사용 {#with-sqlalchemy-sessions}

아래 PostgreSQL 예제를 실행하려면 `encrypt` 및 `sqlalchemy` extras를 설치하세요. `sqlalchemy` extra에는 `postgresql+asyncpg://` URL에서 사용하는 `asyncpg` 드라이버가 포함되어 있습니다.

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

`SQLAlchemySession.from_url()`로 생성한 엔진을 정리하는 것은 애플리케이션의 책임입니다. 해당 엔진을 사용하는 모든 `SQLAlchemySession` 인스턴스가 더 이상 필요하지 않으면, 실행이 실패하더라도 애플리케이션의 정리 경로에서 `await underlying.engine.dispose()`을 호출하세요.

!!! warning "고급 세션 기능"

    `EncryptedSession`을 `AdvancedSQLiteSession`과 같은 고급 세션 구현과 함께 사용할 때는 다음 사항에 유의하세요.

    - 메시지 내용이 암호화되어 `find_turns_by_content()` 같은 메서드가 제대로 작동하지 않습니다.
    - 내용 기반 검색은 암호화된 데이터를 대상으로 하므로 검색 효과가 제한됩니다.



## 키 파생 {#key-derivation}

EncryptedSession은 HKDF(HMAC 기반 키 파생 함수)를 사용하여 세션마다 고유한 암호화 키를 파생합니다.

- **마스터 키**: 사용자가 제공한 암호화 키
- **세션 솔트**: 세션 ID
- **info 문자열**: `"agents.session-store.hkdf.v1"`
- **출력**: 32바이트 Fernet 키

고엔트로피 마스터 키를 사용하면 세션 ID마다 서로 다른 파생 키가 생성됩니다. 같은 마스터 키와 세션 ID를 재사용하면 동일한 키가 파생되므로 애플리케이션이 이전에 저장한 항목 중 아직 만료되지 않은 항목을 복호화할 수 있습니다.

HKDF를 사용하더라도 약한 마스터 키가 비밀번호 추측 공격에 강해지지는 않습니다. 세션 ID는 비밀이 아닌 솔트이며, 추가적인 비밀 키 재료가 아닙니다. 키 파생과 비밀번호 강화의 차이는 [cryptography HKDF 문서](https://cryptography.io/en/latest/hazmat/primitives/key-derivation-functions/#hkdf)를 참조하세요.

## 자동 만료 {#automatic-expiration}

각 항목은 개별적으로 만료됩니다. `session.get_items()`은 만료된 항목을 건너뛰지만 기본 저장소에서 삭제하지는 않습니다.

승인을 기다리느라 실행이 일시 중지되면 함수 호출이 그 결과보다 먼저 만료될 수 있습니다. 그러면 다음 실행에서 호출 없이 결과만 전송될 수 있으며, Responses API가 HTTP 400으로 요청을 거부할 수 있습니다. 도구는 이미 실행되었을 수 있으므로 작업을 재시도하기 전에 결과를 확인하세요.

앱에서 [전송할 기록을 제한](index.md#limiting-retrieved-history)할 수 있다면 새로 실행할 때마다 항목 수 제한을 양수로 설정하세요. 기본 기록 처리 방식에서는 러너가 해당 기록에 일치하는 호출이 없는 함수 결과를 제외합니다. 이 예제는 열려 있는 암호화된 `session`에서 아직 만료되지 않은 항목을 최대 20개 사용합니다.

```python
from agents import RunConfig, Runner, SessionSettings

result = await Runner.run(
    agent,
    "Continue the conversation",
    session=session,
    run_config=RunConfig(session_settings=SessionSettings(limit=20)),
)
```

항목 수를 제한하면 턴의 일부만 포함되거나 이전 맥락이 누락될 수 있습니다. `session_input_callback`을 설정하면 러너는 이 검사를 건너뜁니다. 일치하는 호출이 없는 결과를 어떻게 처리할지는 콜백에서 결정해야 합니다.

## API 레퍼런스 {#api-reference}

- [`EncryptedSession`][agents.extensions.memory.encrypt_session.EncryptedSession] - 기본 클래스
- [`Session`][agents.memory.session.Session] - 기본 세션 프로토콜