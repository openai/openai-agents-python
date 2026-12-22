---
search:
  exclude: true
---
# 세션

Agents SDK는 여러 에이전트 실행에 걸쳐 대화 기록을 자동으로 유지하는 내장 세션 메모리를 제공합니다. 따라서 턴 사이에 `.to_input_list()`을 수동으로 관리할 필요가 없습니다.

세션은 특정 세션의 대화 기록을 저장하므로, 에이전트가 별도의 수동 메모리 관리 없이도 대화 맥락을 유지할 수 있습니다. 이는 에이전트가 이전 상호작용을 기억해야 하는 채팅 애플리케이션이나 멀티턴 대화를 구현할 때 특히 유용합니다.

SDK가 클라이언트 측 메모리를 관리하도록 하려면 세션을 사용하세요. 같은 실행에서 세션을 실행 수준의 이어가기 옵션인 `conversation_id`, `previous_response_id` 또는 `auto_previous_response_id`과 함께 사용할 수 없습니다. 대신 OpenAI 서버에서 대화 이어가기를 관리하려면 세션을 함께 사용하지 말고 해당 방식 중 하나를 선택하세요.

## 빠른 시작 {#quick-start}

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

## 동일한 세션에서 중단된 실행 재개 {#resuming-interrupted-runs-with-the-same-session}

승인을 기다리느라 실행이 일시 중지된 경우, 재개할 때 동일한 세션 인스턴스(또는 동일한 세션 ID와 동일한 기반 스토리지 백엔드로 구성된 다른 인스턴스)를 사용하세요. 그러면 재개된 턴에서 기존에 저장된 대화 기록을 이어서 사용할 수 있습니다.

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

!!! warning "승인 대기 중 새 메시지"

    동일한 세션에서 다른 실행을 시작하기 전에 중단된 실행이 끝날 때까지 기다리세요. 그렇지 않으면 두 번째 실행이 도구 호출과 그 결과 사이에 메시지를 저장할 수 있습니다. 이후 턴에서 Chat Completions가 해당 기록을 거부할 수 있습니다.

    일시 중지된 실행이 모델을 다시 호출할 예정이라면, 재개하기 전에 [`RunState.add_input()`](../results.md#add-input-before-resuming)를 사용해 해당 호출에 전달할 새 메시지를 대기열에 추가하세요. 별개의 질문에 즉시 답하려면 다른 세션 ID를 사용하세요.

## 세션의 기본 동작 {#core-session-behavior}

세션 메모리를 사용하면 다음과 같이 동작합니다.

1. **각 실행 전**: 러너가 세션의 대화 기록을 자동으로 가져와 입력 항목 앞에 추가합니다.
2. **새 항목 저장**: 러너가 사용자 입력, 어시스턴트 응답, 도구 호출, 도구 출력을 세션에 자동으로 저장합니다.
3. **맥락 유지**: 기본적으로 같은 세션의 다음 실행에 저장된 기록이 포함됩니다.

따라서 `.to_input_list()`를 수동으로 호출하거나 실행 간에 대화 상태를 관리할 필요가 없습니다.

!!! warning "취소 후 누락된 도구 결과"

    도구가 실행되는 중에 취소 또는 시간 초과로 실행이 중단되면, 동일한 세션의 다음 실행에서 도구 호출과 그 출력이 누락될 수 있습니다. 다른 도구가 아직 실행 중인 동안 해당 도구가 완료된 경우에도 이런 일이 발생할 수 있습니다.

    예를 들어 환불을 재시도하기 전에 결제 서비스에서 기존 환불 상태를 확인하세요. 서비스에서 멱등성 키를 지원한다면 해당 환불에 사용한 원래 키를 재사용하세요. 새 도구 호출 ID로는 기존 환불을 식별할 수 없습니다. 서비스에서 중복 처리를 막을 수 없고 환불이 이미 완료되었거나 처리 중일 가능성을 배제할 수 없다면, 재시도하지 말고 [수동 대사](../human_in_the_loop.md#recovering-after-a-crash)를 진행하세요.

## 기록과 새 입력의 병합 제어 {#control-how-history-and-new-input-merge}

세션을 전달하면 러너는 일반적으로 모델 입력을 다음 순서로 구성합니다.

1. 세션 기록(`session.get_items(...)`에서 가져옴)
2. 새 턴의 입력

모델을 호출하기 전에 이 병합 방식을 맞춤 설정하려면 [`RunConfig.session_input_callback`][agents.run.RunConfig.session_input_callback]을 사용하세요. 콜백은 두 개의 목록을 받습니다.

-   `history`: 가져온 세션 기록(이미 입력 항목 형식으로 정규화됨)
-   `new_input`: 현재 턴의 새 입력 항목

모델에 전송할 최종 입력 항목 목록을 반환하세요.

콜백은 두 목록의 복사본을 받으므로 목록을 안전하게 수정할 수 있습니다. SDK는 반환된 목록으로 모델 입력을 구성하고, 세션에 추가할 항목은 별도로 식별합니다. 기록의 순서를 바꾸거나 일부를 필터링해도 기존 항목이 다시 저장되지는 않습니다.

다음 두 콜백은 저장된 각 턴이 사용자 메시지와 그에 이은 어시스턴트 답변, 총 두 항목으로 이루어져 있다고 가정합니다. 추론이나 도구 호출이 포함된 턴은 [가져올 기록 제한](#limiting-retrieved-history)을 참조하세요.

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

현재 턴의 항목을 수정하려면 `new_input`에서 항목을 직접 편집하거나 새 객체로 교체한 다음, 그 객체를 그대로 반환하세요. 위의 `keep_recent_history`처럼 새 목록을 만들 수도 있습니다. 복사본을 `new_input`에 넣지 않고 반환하면, SDK는 필드와 값이 동일한 기록 항목과 그 복사본을 일치하는 항목으로 판단할 수 있습니다. 반환된 목록에서 해당 기록 항목을 제외했더라도 마찬가지입니다. 이 경우 수정된 항목은 모델에 전달되지만 SDK가 세션에 추가하지는 않습니다.

다음 콜백은 직전 대화를 유지하고 새 메시지의 앞뒤 공백을 제거합니다. 이 콜백은 `new_input`의 각 항목이 문자열 `content`를 포함한 사용자 메시지 딕셔너리라고 가정합니다.

```python
def trim_user_messages(history, new_input):
    new_input[:] = [{**item, "content": item["content"].strip()} for item in new_input]
    return history[-2:] + new_input
```

공백을 제거한 메시지가 이전 메시지와 같더라도 SDK는 새 턴의 일부로 저장합니다.

모델을 호출하기 직전에 입력을 마지막으로 한 번 더 처리해야 한다면 [에이전트 실행 가이드](../running_agents.md)의 [`call_model_input_filter`][agents.run.RunConfig.call_model_input_filter]를 사용하세요.

## 가져올 기록 제한 {#limiting-retrieved-history}

러너가 가져올 기록의 양을 제어하려면 [`SessionSettings`][agents.memory.SessionSettings]을 사용하세요. 한 번의 실행에 한해 세션의 제한을 재정의하려면 [`RunConfig.session_settings`][agents.run.RunConfig.session_settings]을 사용하세요.

-   실행에 `SessionSettings(limit=None)`을 지정하면 세션의 기본값을 사용합니다. 사용 가능한 기록을 모두 가져오려면 두 곳 모두에서 제한을 설정하지 마세요.
-   `N`이 양의 정수이면 `SessionSettings(limit=N)`는 최신 항목을 최대 `N`개 가져옵니다.

항목 수를 제한하면 한 턴의 일부만 가져올 수 있습니다. 함수 호출에 [그 호출과 함께 생성된 추론 항목](https://developers.openai.com/api/docs/guides/reasoning#keeping-reasoning-items-in-context)이 빠져 있으면 Responses API가 요청을 거부할 수 있습니다.

제한을 유지하면서 이 문제를 피하려면 가져온 기록의 맨 앞에 있는 불완전한 턴을 건너뛸 수 있습니다. 이 예제는 저장된 각 턴이 완전하며, 턴마다 사용자 메시지가 하나만 있고 그 메시지로 시작한다고 가정합니다. 러너가 항목을 가져왔지만 사용자 메시지가 하나도 없다면, 콜백은 모델에 요청을 보내기 전에 `ValueError`를 발생시킵니다. 가장 최근 턴 전체가 포함되도록 제한을 높이세요.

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

## 메모리 작업 {#memory-operations}

### 기본 작업 {#basic-operations}

세션은 대화 기록을 관리하는 여러 작업을 지원합니다.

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

### pop_item을 사용한 수정 {#using-pop_item-for-corrections}

`pop_item` 메서드는 대화의 마지막 항목을 제거하거나 수정할 때 특히 유용합니다.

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

## 기본 제공 세션 구현 {#built-in-session-implementations}

SDK는 다양한 용도에 맞는 여러 세션 구현을 제공합니다.

### 기본 제공 세션 구현 선택 {#choose-a-built-in-session-implementation}

아래 표를 참고해 적합한 구현을 선택한 뒤 이어지는 상세 예제를 확인하세요.

| 세션 유형 | 적합한 용도 | 참고 사항 |
| --- | --- | --- |
| `SQLiteSession` | 로컬 개발 및 간단한 앱 | 기본 제공 경량 구현, 파일 기반 또는 인메모리 |
| `AsyncSQLiteSession` | `aiosqlite`을 사용하는 비동기 SQLite | 비동기 드라이버를 지원하는 확장 백엔드 |
| `RedisSession` | 여러 워커 또는 서비스 간 메모리 공유 | 지연 시간이 짧아야 하는 분산 배포에 적합 |
| `SQLAlchemySession` | 기존 데이터베이스를 사용하는 프로덕션 앱 | SQLAlchemy가 지원하는 데이터베이스와 호환 |
| `MongoDBSession` | 이미 MongoDB를 사용하거나 여러 프로세스에서 저장소를 사용해야 하는 앱 | 비동기 pymongo 사용, 원자적 시퀀스 카운터로 순서 유지 |
| `DaprSession` | Dapr 사이드카를 사용하는 클라우드 네이티브 배포 | 여러 상태 저장소와 TTL 및 일관성 제어 지원 |
| `OpenAIConversationsSession` | OpenAI에서 서버 측으로 관리하는 저장소 | OpenAI Conversations API 기반 기록 저장 |
| `OpenAIResponsesCompactionSession` | 자동 압축이 필요한 긴 대화 | 다른 세션 백엔드를 감싸는 래퍼 |
| `AdvancedSQLiteSession` | 분기 및 분석 기능이 필요한 SQLite 사용 사례 | 더 많은 기능을 제공하며, 자세한 내용은 전용 페이지 참조 |
| `EncryptedSession` | 다른 세션에 암호화와 TTL 추가 | 래퍼이므로 기반 백엔드를 먼저 선택 |

일부 구현은 자세한 내용을 설명하는 전용 페이지가 있으며, 해당 하위 섹션에 링크가 포함되어 있습니다.

ChatKit용 Python 서버를 구현하는 경우, ChatKit의 스레드와 항목을 영구 저장하려면 `chatkit.store.Store` 구현을 사용하세요. `SQLAlchemySession`과 같은 Agents SDK 세션은 SDK 측 대화 기록을 관리하지만, ChatKit 저장소를 그대로 대체할 수는 없습니다. [ChatKit 데이터 저장소 구현에 관한 `chatkit-python` 가이드](https://github.com/openai/chatkit-python/blob/main/docs/guides/respond-to-user-message.md#implement-your-chatkit-data-store)를 참조하세요.

### OpenAI Conversations API 세션 {#openai-conversations-api-sessions}

`OpenAIConversationsSession`을 통해 [OpenAI의 Conversations API](https://platform.openai.com/docs/api-reference/conversations)를 사용하세요.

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

### OpenAI Responses 압축 세션 {#openai-responses-compaction-sessions}

`OpenAIResponsesCompactionSession`를 사용하면 Responses API(`responses.compact`)로 저장된 대화 기록을 압축할 수 있습니다. 이 구현은 기반 세션을 감싸며, `should_trigger_compaction`에 따라 각 턴이 끝난 후 자동으로 압축할 수 있습니다. 두 기능은 서로 다른 방식으로 기록을 관리하므로, 이 래퍼로 `OpenAIConversationsSession`를 감싸지 마세요.

#### 일반적인 사용법(자동 압축) {#typical-usage-auto-compaction}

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

기본적으로 SDK는 각 턴이 끝날 때 압축 대상이 임계값을 충족하는지 확인하고, 충족하는 경우에만 압축합니다.

도구 호출을 승인하기 위해 `RunState.from_json()`으로 실행을 복원하면, 러너는 도구 결과와 최종 답변을 저장하되 자동 압축을 건너뛸 수 있습니다. 저장된 상태만으로는 일시 중지된 동안 다른 쓰기 작업이 세션을 변경했는지 러너가 알 수 없기 때문입니다. 이후 새 입력이 들어오는 턴에서 기록을 다시 읽은 뒤 압축할 수 있습니다.

자동 압축이 실행되면 SDK는 압축이 완료될 때까지 `Runner.run(...)`의 반환 또는 스트리밍 이벤트 반복자의 종료를 기다립니다. 압축 요청에서 보고된 사용량은 해당 실행의 [`Usage`](../usage.md) 합계에 포함됩니다. 기본적으로 나중에 `run_compaction()`을 수동으로 호출하면 이를 감싸는 실행 컨텍스트가 없으므로, 완료된 실행의 사용량 객체는 업데이트되지 않습니다.

`compaction_mode="previous_response_id"`은 압축 세션이 보관한 Responses API 응답 ID를 사용하며, 해당 응답 체인을 계속 사용할 수 있을 때 가장 잘 작동합니다. 반면 `compaction_mode="input"`은 현재 세션 항목을 바탕으로 압축 요청을 다시 구성합니다. 이 방식은 응답 체인을 사용할 수 없거나 세션 내용을 기준 데이터로 삼으려는 경우에 유용합니다. 기본값인 `"auto"`는 사용 가능한 옵션 중 가장 안전한 것을 선택합니다.

에이전트를 `ModelSettings(store=False)`으로 실행하면 Responses API가 나중에 조회할 수 있도록 마지막 응답을 보관하지 않습니다. 이처럼 상태를 저장하지 않는 구성에서는 기본 `"auto"` 모드가 `previous_response_id`에 의존하지 않고 입력 기반 압축으로 전환합니다. 전체 예제는 [`examples/memory/compaction_session_stateless_example.py`](https://github.com/openai/openai-agents-python/tree/main/examples/memory/compaction_session_stateless_example.py)을 참조하세요.

#### 자동 압축에 따른 스트리밍 종료 지연 {#auto-compaction-can-block-streaming}

압축은 세션 기록을 지우고 다시 쓰므로, SDK는 압축이 완료된 뒤에야 실행이 끝난 것으로 간주합니다. 따라서 스트리밍 모드에서 압축 작업이 오래 걸리면 마지막 출력 토큰이 전송된 후에도 `run.stream_events()`가 몇 초간 열린 상태로 남을 수 있습니다.

`OpenAIResponsesCompactionSession.run_compaction()`는 기록을 지우고 다시 쓰는 작업을 래퍼 수준에서 복구 가능한 교체 작업으로 처리합니다. 기반 기록이 변경된 후 교체 작업이 실패하거나 취소되면, 래퍼는 이전 기록의 복구를 시도합니다. 복구 시도가 끝날 때까지 기다린 뒤 원래의 예외나 취소를 호출자에게 전달합니다. 복구 중에 기반 백엔드에서도 오류가 발생하면 이전 기록이 복원되지 않을 수 있으며, SDK는 복구 실패를 로그에 남깁니다. 래퍼는 `add_items()`, `pop_item()`, `clear_session()` 작업이 원격 요청과 교체 또는 복구 단계를 포함한 전체 압축 작업과 동시에 실행되지 않도록 직렬화합니다. 래퍼를 통해 동시에 들어온 변경 작업은 압축이 끝날 때까지 기다린 뒤 압축 결과에 적용되므로 덮어써지지 않습니다. 또한 자동 압축은 실행에 해당하는 래퍼의 세대 번호를 기록합니다. 압축이 시작되기 전에 다른 실행이 기록을 변경했다면, SDK는 최신 기록을 덮어쓰지 않고 오래된 압축 작업을 건너뜁니다. 기반 세션을 직접 변경하면 래퍼가 제공하는 이러한 보장이 적용되지 않으므로, 압축 중에는 기반 세션을 직접 변경하지 마세요.

스트리밍 지연을 줄이거나 턴을 빠르게 전환하려면 자동 압축을 비활성화하고 턴 사이 또는 유휴 시간에 `run_compaction()`를 직접 호출하세요. 자체 기준에 따라 압축을 강제로 실행할 시점을 정할 수 있습니다.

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

### SQLite 세션 {#sqlite-sessions}

SQLite를 사용하는 기본 경량 세션 구현입니다.

```python
from agents import SQLiteSession

# In-memory database (lost when process ends)
session = SQLiteSession("user_123")

# Persistent file-based database
session = SQLiteSession("user_123", "conversations.db")

# Use the session
result = await Runner.run(agent, "Hello", session=session)
```

### 비동기 SQLite 세션 {#async-sqlite-sessions}

`aiosqlite`을 기반으로 SQLite에 데이터를 영구 저장하려면 `AsyncSQLiteSession`을 사용하세요.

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

### Redis 세션 {#redis-sessions}

여러 워커 또는 서비스에서 세션 메모리를 공유하려면 `RedisSession`를 사용하세요.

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

`from_url(...)`은 Redis 클라이언트를 생성하고 소유합니다. `close()`를 호출하면 세션이 종료되어 이후 세션 작업에서 `RuntimeError`가 발생합니다. `close()`을 반복해서 또는 동시에 호출해도 안전합니다. 애플리케이션에서 이미 Redis 클라이언트를 관리하고 있다면, `redis_client=...`을 전달해 `RedisSession(...)`을 직접 생성하세요. 이 경우 `close()`는 아무 작업도 하지 않으며, 호출자가 클라이언트를 계속 소유하고 세션도 계속 사용할 수 있습니다.

### SQLAlchemy 세션 {#sqlalchemy-sessions}

SQLAlchemy가 지원하는 모든 데이터베이스에 Agents SDK 세션을 영구 저장할 수 있는 프로덕션용 구현입니다.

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

자세한 내용은 [SQLAlchemy 세션](sqlalchemy_session.md) 문서를 참조하세요.

### Dapr 세션 {#dapr-sessions}

이미 Dapr 사이드카를 실행 중이거나 에이전트 코드를 변경하지 않고 구성된 상태 저장소 백엔드를 바꾸려면 `DaprSession`을 사용하세요.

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

참고 사항:

-   `from_address(...)`은 Dapr 클라이언트를 생성하고 소유합니다. 앱에서 이미 클라이언트를 관리하고 있다면, `dapr_client=...`을 전달해 `DaprSession(...)`를 직접 생성하세요.
-   컨텍스트를 벗어나거나 `close()`를 호출하면 자체 소유 클라이언트를 사용하는 세션이 종료됩니다. 이후 세션 작업에서는 `RuntimeError`가 발생하지만, `close()`을 반복해서 또는 동시에 호출해도 안전합니다. 클라이언트를 주입한 경우 `close()`은 아무 작업도 하지 않으며 세션을 계속 사용할 수 있습니다.
-   기반 상태 저장소가 TTL을 지원하는 경우 `ttl=...`을 전달하면 세션 데이터가 TTL에 따라 자동으로 만료됩니다.
-   상태 쓰기 및 삭제에 강한 일관성을 요청하려면 `consistency=DAPR_CONSISTENCY_STRONG`를 전달하세요(저장소에 따라 지원 여부가 다름). 통신 프로토콜 수준의 읽기 일관성을 적용하려면 업스트림 Dapr Python 클라이언트에서 `get_state`의 일관성 설정을 지원해야 합니다.
-   Dapr Python SDK는 HTTP 사이드카 엔드포인트도 확인합니다. 로컬 개발 환경에서 Dapr를 시작할 때는 `dapr_address`에서 사용하는 gRPC 포트 외에 `--dapr-http-port 3500`도 지정하세요.
-   로컬 구성 요소와 문제 해결을 포함한 전체 설정 절차는 [`examples/memory/dapr_session_example.py`](https://github.com/openai/openai-agents-python/tree/main/examples/memory/dapr_session_example.py)을 참조하세요.


### MongoDB 세션 {#mongodb-sessions}

이미 MongoDB를 사용하는 애플리케이션이나 여러 프로세스에서 사용할 수 있고 수평 확장이 가능한 세션 저장소가 필요한 애플리케이션에는 `MongoDBSession`를 사용하세요.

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

참고 사항:

-   `from_uri(...)`는 `AsyncMongoClient`을 생성하고 소유하며, `session.close()` 호출 시 이를 닫습니다. 자체 소유 클라이언트를 사용하는 세션은 `close()` 호출 후 종료되며, 이후 세션 작업에서는 `RuntimeError`가 발생합니다. 애플리케이션에서 이미 클라이언트를 관리하고 있다면, `client=...`을 전달해 `MongoDBSession(...)`을 직접 생성하세요. 이 경우 `session.close()`는 아무 작업도 하지 않고, 호출자가 클라이언트 수명 주기를 계속 관리하며, 세션도 계속 사용할 수 있습니다.
-   [MongoDB Atlas](https://www.mongodb.com/products/platform)에 연결하려면 `mongodb+srv://user:password@cluster.example.mongodb.net` URI를 `from_uri(...)`에 전달하세요. 그 밖의 변경은 필요하지 않습니다.
-   두 개의 컬렉션을 사용하며, 이름은 각각 `sessions_collection=`(기본값 `agent_sessions`)와 `messages_collection=`(기본값 `agent_messages`)로 설정할 수 있습니다. 인덱스는 처음 사용할 때 자동으로 생성됩니다. 빈 배치를 제외하고 `add_items()`를 호출할 때마다 논리적 배치 하나를 문서 하나에 기록합니다. 단조 증가하는 `seq`은 배치의 마지막 항목을 기준으로 배치의 순서를 정합니다. 이전 형식의 항목별 메시지 문서도 계속 읽을 수 있습니다. 논리적 배치 하나는 MongoDB의 단일 문서 크기 제한을 넘지 않아야 합니다. 제한을 초과하면 배치의 일부도 저장되지 않고 쓰기 작업 전체가 실패합니다.
-   첫 실행 전에 `await session.ping()`로 연결을 확인하세요.

### 고급 SQLite 세션 {#advanced-sqlite-sessions}

대화 분기, 사용량 분석, 구조화된 쿼리를 지원하는 향상된 SQLite 세션입니다.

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

자세한 내용은 [고급 SQLite 세션](advanced_sqlite_session.md) 문서를 참조하세요.

### 암호화 세션 {#encrypted-sessions}

모든 세션 구현에 투명하게 암호화를 적용할 수 있는 래퍼입니다.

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

자세한 내용은 [암호화 세션](encrypted_session.md) 문서를 참조하세요.

### 기타 세션 유형 {#other-session-types}

이 외에도 몇 가지 기본 제공 옵션이 있습니다. `examples/memory/`와 `extensions/memory/`의 소스 코드를 참조하세요.

## 운영 패턴 {#operational-patterns}

### 세션 ID 명명 {#session-id-naming}

대화를 쉽게 정리할 수 있도록 의미 있는 세션 ID를 사용하세요.

-   사용자 기반: `"user_12345"`
-   스레드 기반: `"thread_abc123"`
-   컨텍스트 기반: `"support_ticket_456"`

### 메모리 영구 저장 {#memory-persistence}

-   임시 대화에는 인메모리 SQLite(`SQLiteSession("session_id")`) 사용
-   대화를 영구 저장하려면 파일 기반 SQLite(`SQLiteSession("session_id", "path/to/db.sqlite")`) 사용
-   `aiosqlite` 기반 구현이 필요한 경우 비동기 SQLite(`AsyncSQLiteSession("session_id", db_path="...")`) 사용
-   여러 곳에서 공유할 수 있고 지연 시간이 짧은 세션 메모리가 필요하면 Redis 기반 세션(`RedisSession.from_url("session_id", url="redis://...")`) 사용
-   SQLAlchemy에서 지원하는 기존 데이터베이스를 사용하는 프로덕션 시스템에는 SQLAlchemy 기반 세션(`SQLAlchemySession("session_id", engine=engine, create_tables=True)`) 사용
-   이미 MongoDB를 사용하거나 여러 프로세스에서 세션을 저장해야 하는 애플리케이션에는 MongoDB 세션(`MongoDBSession.from_uri("session_id", uri="mongodb://localhost:27017")`) 사용
-   기본 제공 원격 측정, 트레이싱, 데이터 격리가 필요하거나 30개 이상의 데이터베이스 백엔드를 지원해야 하는 클라우드 네이티브 프로덕션 배포에는 Dapr 상태 저장소 세션(`DaprSession.from_address("session_id", state_store_name="statestore", dapr_address="localhost:50001")`) 사용
-   OpenAI Conversations API에 기록을 저장하려면 OpenAI 호스티드 저장소(`OpenAIConversationsSession()`) 사용
-   임의의 세션에 투명한 암호화와 TTL 기반 만료를 적용하려면 암호화 세션(`EncryptedSession(session_id, underlying_session, encryption_key)`)으로 래핑
-   더 복잡한 사용 사례의 경우 Django와 같은 다른 프로덕션 시스템에 맞춘 사용자 정의 세션 백엔드 구현 고려

### SQLite 저장소의 신뢰 경계 {#sqlite-storage-trust-boundary}

`SQLiteSession`은 애플리케이션이 SQLite 데이터베이스와 그 저장소를 신뢰한다고 가정합니다. 백엔드는 저장된 행의 진위를 검증하지 않으며, 외부 편집, 삭제, 순서 변경 또는 재생을 감지하지 않습니다. 세션 ID는 대화 기록을 선택하는 데 사용되며, 사용자를 인증하거나 해당 기록에 대한 접근을 인가하지 않습니다.

`get_items()`이 기록을 읽을 때는 `session_id`를 기준으로 행을 선택하고, 삽입 ID 순으로 정렬한 뒤, 각 행의 `message_data`을 JSON으로 디코딩합니다. 따라서 데이터베이스에 직접 적용된 변경 사항이 애플리케이션에 반환되는 기록에 반영되어 다음 에이전트 실행에 사용될 수 있습니다. `message_data`을 JSON으로 디코딩할 수 없는 행은 무결성 오류 없이 건너뜁니다. 행의 `created_at` 값을 변경해도 반환되는 항목이나 그 순서는 바뀌지 않습니다.

애플리케이션은 각 세션에 대한 접근 권한을 확인하고 데이터베이스 파일, 파일이 있는 저장소, 백업에 대한 접근을 제한해야 합니다. 공유 저장소 또는 신뢰할 수 없는 저장소에서 변조를 감지해야 하는 배포 환경에서는 저장소 제어 기능이나 필요한 무결성 보장을 적용하는 사용자 정의 [`Session`][agents.memory.session.Session] 구현을 사용하세요. [`EncryptedSession`](encrypted_session.md) 래퍼는 암호화를 제공하지만, 대화 기록의 완전성이나 순서를 확인하지 않고 암호화되지 않은 항목도 허용합니다. 따라서 이 래퍼로 무결성 제어를 대체할 수는 없습니다.

### 여러 세션 {#multiple-sessions}

```python
from agents import Agent, Runner, SQLiteSession

agent = Agent(name="Assistant")

# Different sessions maintain separate conversation histories
session_1 = SQLiteSession("user_123", "conversations.db")
session_2 = SQLiteSession("user_456", "conversations.db")

result1 = await Runner.run(agent, "Help me with my account", session=session_1)
result2 = await Runner.run(agent, "What are my charges?", session=session_2)
```

### 세션 공유 {#session-sharing}

```python
# Different agents can share the same session
support_agent = Agent(name="Support")
billing_agent = Agent(name="Billing")
session = SQLiteSession("user_123")

# Both agents will see the same conversation history
result1 = await Runner.run(support_agent, "Help me with my account", session=session)
result2 = await Runner.run(billing_agent, "What are my charges?", session=session)
```

## 전체 예제 {#complete-example}

다음 전체 예제는 세션 메모리가 어떻게 동작하는지 보여 줍니다.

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

## 사용자 정의 세션 구현 {#custom-session-implementations}

[`Session`][agents.memory.session.Session] 프로토콜의 구조를 따르는 클래스를 만들어 자체 세션 메모리를 구현할 수 있습니다. `SessionABC`을 상속할 필요는 없습니다. `session_id`과 `session_settings`을 정의하고, 기록을 관리하는 네 개의 메서드를 직접 구현하세요.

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

### 사용자 정의 세션에서의 실행 컨텍스트 접근 {#accessing-run-context-from-a-custom-session}

Agents SDK는 테넌트 라우팅, 접근 인가 또는 기타 애플리케이션별 저장소 결정을 위해 활성 [`RunContextWrapper`][agents.run_context.RunContextWrapper]를 사용자 정의 세션에 전달할 수 있습니다. Agents SDK가 이 래퍼를 전달하도록 하려면, 기록을 관리하는 네 개의 메서드 모두에 이름이 명시되어 있고 키워드 인수로 전달할 수 있는 `wrapper` 매개변수를 추가하세요.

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

Agents SDK는 `get_items`, `add_items`, `pop_item`, `clear_session`가 모두 `wrapper`를 선언한 경우에만 이 연동을 활성화합니다. 범용 `**kwargs` 매개변수는 이 시그니처 검사 조건을 충족하지 않습니다. `wrapper`을 선언하지 않는 기존 세션 구현은 기존 호출 형식을 유지하며 변경 없이 계속 작동합니다.

## 커뮤니티 세션 구현 {#community-session-implementations}

커뮤니티에서도 세션 구현을 추가로 개발했습니다.

| 패키지 | 설명 |
|---------|-------------|
| [openai-django-sessions](https://pypi.org/project/openai-django-sessions/) | Django가 지원하는 모든 데이터베이스(PostgreSQL, MySQL, SQLite 등)에서 사용할 수 있는 Django ORM 기반 세션 |

직접 세션 구현을 개발했다면 이 문서에 추가할 수 있도록 PR을 제출해 주세요!

## API 레퍼런스 {#api-reference}

자세한 API 문서는 다음을 참조하세요.

-   [`Session`][agents.memory.session.Session] - 프로토콜 인터페이스
-   [`OpenAIConversationsSession`][agents.memory.OpenAIConversationsSession] - OpenAI Conversations API 구현
-   [`OpenAIResponsesCompactionSession`][agents.memory.openai_responses_compaction_session.OpenAIResponsesCompactionSession] - Responses API 압축 래퍼
-   [`SQLiteSession`][agents.memory.sqlite_session.SQLiteSession] - 기본 SQLite 구현
-   [`AsyncSQLiteSession`][agents.extensions.memory.async_sqlite_session.AsyncSQLiteSession] - `aiosqlite` 기반 비동기 SQLite 구현
-   [`RedisSession`][agents.extensions.memory.redis_session.RedisSession] - Redis 기반 세션 구현
-   [`SQLAlchemySession`][agents.extensions.memory.sqlalchemy_session.SQLAlchemySession] - SQLAlchemy 기반 구현
-   [`MongoDBSession`][agents.extensions.memory.mongodb_session.MongoDBSession] - MongoDB 기반 세션 구현
-   [`DaprSession`][agents.extensions.memory.dapr_session.DaprSession] - Dapr 상태 저장소 구현
-   [`AdvancedSQLiteSession`][agents.extensions.memory.advanced_sqlite_session.AdvancedSQLiteSession] - 분기와 분석을 지원하는 고급 SQLite 구현
-   [`EncryptedSession`][agents.extensions.memory.encrypt_session.EncryptedSession] - 모든 세션에 적용할 수 있는 암호화 래퍼