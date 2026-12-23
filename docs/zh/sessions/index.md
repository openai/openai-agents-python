---
search:
  exclude: true
---
# 会话

Agents SDK提供内置的会话记忆，可自动跨多次智能体运行维护对话历史，无需在轮次之间手动处理 `.to_input_list()`。

会话会保存特定会话的对话历史，让智能体无需显式管理记忆即可保留上下文。这尤其适合构建聊天应用或多轮对话，让智能体记住之前的交互。

如果希望由SDK管理客户端记忆，请使用会话。在同一次运行中，不能将会话与运行级续接选项 `conversation_id`、`previous_response_id` 或 `auto_previous_response_id` 一起使用。如果希望由OpenAI在服务端管理续接，请选择其中一种机制，不要再叠加使用会话。

## 快速入门 {#quick-start}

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

## 使用同一会话恢复中断的运行 {#resuming-interrupted-runs-with-the-same-session}

如果运行暂停以等待审批，请使用同一个会话实例恢复运行，也可以使用配置了相同会话ID和相同底层存储后端的另一个实例。这样，恢复的轮次就能沿用已保存的对话历史。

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

!!! warning "等待审批期间的新消息"

    请等中断的运行结束后，再使用同一会话开始另一次运行。否则，第二次运行可能会在工具调用和对应结果之间保存消息，导致Chat Completions在后续轮次中拒绝该历史记录。

    如果暂停的运行还会再次调用模型，请在恢复之前使用 [`RunState.add_input()`](../results.md#add-input-before-resuming)，将新消息加入队列供该次调用使用。如果需要立即回答一个独立的问题，请使用不同的会话ID。

## 会话的核心行为 {#core-session-behavior}

启用会话记忆后：

1. **每次运行前**: 运行器会自动检索该会话的对话历史，并将其放在输入项之前。
2. **保存新条目**: 运行器会自动将用户输入、助手回复、工具调用和工具输出保存到会话中。
3. **保留上下文**: 默认情况下，下一次使用同一会话运行时会包含已保存的历史记录。

这样就无需在运行之间手动调用 `.to_input_list()` 和管理对话状态。

!!! warning "取消后缺失工具结果"

    如果运行因取消或超时而在工具执行期间停止，那么下次使用同一会话运行时，可能会缺少某个工具调用及其输出。即使该工具已在另一个工具仍在运行时执行完毕，也可能出现这种情况。

    例如，在重试退款前，请先向支付服务核实退款状态。如果服务支持幂等键，请对该笔退款复用原来的键。新的工具调用ID不能标识原先的退款。如果服务无法防止重复退款，而您又无法排除退款已完成或仍在处理的可能性，请停止重试并进行[人工对账](../human_in_the_loop.md#recovering-after-a-crash)。

## 历史记录与新输入的合并方式 {#control-how-history-and-new-input-merge}

传入会话时，运行器通常按以下顺序准备模型输入：

1. 会话历史记录（从 `session.get_items(...)` 检索）
2. 当前轮次的新输入

使用 [`RunConfig.session_input_callback`][agents.run.RunConfig.session_input_callback] 可在调用模型前自定义合并步骤。该回调接收两个列表：

-   `history`：检索到的会话历史记录（已规范化为输入项格式）
-   `new_input`：当前轮次的新输入项

返回最终应发送给模型的输入项列表。

回调接收的是两个列表的副本，因此可以安全地修改它们。SDK使用返回的列表准备模型输入，并另外确定要追加到会话中的条目。重新排序或筛选历史记录不会导致旧条目被重复保存。

下面两个回调假设每个已保存的轮次恰好包含两个条目：一条用户消息，后接一条助手回复。如果轮次包含推理或工具调用，请参阅[历史记录检索上限](#limiting-retrieved-history)。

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

要改写当前轮次的条目，可以在 `new_input` 中就地修改它们，或用新对象替换它们，然后返回这些对象本身。也可以像上面的 `keep_recent_history` 那样构建一个新列表。如果只返回某个条目的副本，却未将该副本放入 `new_input`，SDK可能会把它与字段和值完全相同的历史条目匹配起来，即使该历史条目未包含在返回的列表中。在这种情况下，模型会收到改写后的条目，但SDK不会将其追加到会话中。

以下回调保留上一轮对话，并去除新消息首尾的空白。它要求 `new_input` 中的每个条目都是用户消息字典，且 `content` 为字符串。

```python
def trim_user_messages(history, new_input):
    new_input[:] = [{**item, "content": item["content"].strip()} for item in new_input]
    return history[-2:] + new_input
```

即使去除空白后的消息与此前的消息相同，SDK也会将其作为新一轮的一部分保存。

如果需要在紧接模型调用之前做最后一次处理，请使用[运行智能体指南](../running_agents.md)中的 [`call_model_input_filter`][agents.run.RunConfig.call_model_input_filter]。

## 历史记录检索上限 {#limiting-retrieved-history}

使用 [`SessionSettings`][agents.memory.SessionSettings] 控制运行器检索的历史记录数量。要为单次运行覆盖会话上限，请使用 [`RunConfig.session_settings`][agents.run.RunConfig.session_settings]。

-   如果某次运行使用 `SessionSettings(limit=None)`，则采用会话的默认值。如果两处都未设置上限，则检索所有可用的历史记录。
-   当 `N` 为正整数时，`SessionSettings(limit=N)` 最多检索最近的 `N` 个条目。

按条目数设置上限可能会截断一个轮次。如果请求包含函数调用，却没有包含[与之对应的推理条目](https://developers.openai.com/api/docs/guides/reasoning#keeping-reasoning-items-in-context)，Responses API可能会拒绝该请求。

要保留上限，可以跳过所检索历史记录开头不完整的轮次。此示例假设每个已保存的轮次都是完整的，并且以该轮唯一一条用户消息开头。如果运行器检索到了条目，却没有找到任何用户消息，回调会在发出模型请求前抛出 `ValueError`。请提高上限，确保包含最近一个轮次。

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

## 记忆操作 {#memory-operations}

### 基本操作 {#basic-operations}

会话支持多种用于管理对话历史的操作：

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

### 使用pop_item进行更正 {#using-pop_item-for-corrections}

当您需要撤销或修改对话中的最后一个条目时，`pop_item` 方法尤其有用：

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

## 内置会话实现 {#built-in-session-implementations}

SDK提供多种会话实现，以适应不同的使用场景：

### 内置会话实现的选择 {#choose-a-built-in-session-implementation}

在阅读下方的详细示例之前，可先参考此表选择合适的实现。

| 会话类型 | 最适合 | 说明 |
| --- | --- | --- |
| `SQLiteSession` | 本地开发和简单应用 | 内置轻量实现，支持文件存储或内存存储 |
| `AsyncSQLiteSession` | 搭配 `aiosqlite` 的异步SQLite | 支持异步驱动的扩展后端 |
| `RedisSession` | 跨工作进程或服务共享记忆 | 适合低延迟分布式部署 |
| `SQLAlchemySession` | 已有数据库的生产应用 | 适用于SQLAlchemy支持的数据库 |
| `MongoDBSession` | 已使用MongoDB或需要多进程存储的应用 | 使用异步pymongo，通过原子序列计数器维护顺序 |
| `DaprSession` | 使用Dapr sidecar的云原生部署 | 支持多种状态存储，以及TTL和一致性控制 |
| `OpenAIConversationsSession` | 由OpenAI在服务端管理存储 | 由OpenAI Conversations API提供历史记录存储 |
| `OpenAIResponsesCompactionSession` | 需要自动压缩的长对话 | 封装另一个会话后端 |
| `AdvancedSQLiteSession` | 需要分支和分析功能的SQLite应用 | 功能更丰富，详见专页 |
| `EncryptedSession` | 为另一个会话添加加密和TTL | 封装器；请先选择底层后端 |

部分实现有专门的文档页面，提供更多详细信息；链接见各自的小节。

如果您正在为ChatKit实现Python服务器，请使用 `chatkit.store.Store` 的实现来持久化ChatKit的线程和条目。`SQLAlchemySession` 等Agents SDK会话用于管理SDK侧的对话历史，但不能直接替代ChatKit的数据存储。请参阅[使用 `chatkit-python` 实现ChatKit数据存储的指南](https://github.com/openai/chatkit-python/blob/main/docs/guides/respond-to-user-message.md#implement-your-chatkit-data-store)。

### OpenAI Conversations API会话 {#openai-conversations-api-sessions}

通过 `OpenAIConversationsSession` 使用[OpenAI的Conversations API](https://platform.openai.com/docs/api-reference/conversations)。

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

### OpenAI Responses压缩会话 {#openai-responses-compaction-sessions}

使用 `OpenAIResponsesCompactionSession` 通过Responses API（`responses.compact`）压缩已保存的对话历史。它封装一个底层会话，并可根据 `should_trigger_compaction` 在每轮结束后自动压缩。不要用它封装 `OpenAIConversationsSession`，这两种功能管理历史记录的方式不同。

#### 典型用法（自动压缩） {#typical-usage-auto-compaction}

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

默认情况下，每轮结束后，SDK都会检查待压缩的内容是否达到阈值，只有达到阈值才会压缩。

如果使用 `RunState.from_json()` 恢复运行以批准工具调用，运行器可以保存工具结果和最终回复，但可能会跳过自动压缩。运行器无法从保存的状态判断暂停期间是否有其他写入方修改了会话。后续有新输入的轮次可以重新读取历史记录并进行压缩。

执行自动压缩时，SDK会等到压缩完成后，`Runner.run(...)` 才会返回，流式事件迭代器才会关闭。压缩请求报告的用量会计入该次运行的 [`Usage`](../usage.md) 总量。默认情况下，之后手动调用 `run_compaction()` 时没有所属的运行上下文，因此不会更新已完成运行的用量对象。

`compaction_mode="previous_response_id"` 使用压缩会话保留的Responses API响应ID，在该响应链仍可用时效果最佳。`compaction_mode="input"` 则根据当前会话条目重新构建压缩请求，适用于响应链不可用，或希望以会话内容为准的情况。默认的 `"auto"` 会选择可用选项中最稳妥的一种。

如果智能体使用 `ModelSettings(store=False)` 运行，Responses API不会保留最后一次响应供后续查询。在这种无状态配置下，默认的 `"auto"` 模式会回退到基于输入的压缩，而不依赖 `previous_response_id`。完整示例请参阅 [`examples/memory/compaction_session_stateless_example.py`](https://github.com/openai/openai-agents-python/tree/main/examples/memory/compaction_session_stateless_example.py)。

#### 自动压缩对流式传输的阻塞 {#auto-compaction-can-block-streaming}

压缩会清空并重写会话历史，因此SDK会等待压缩完成后才将运行标记为完成。在流式传输模式下，如果压缩耗时较长，`run.stream_events()` 可能会在最后一个输出词元发出后继续保持打开几秒。

`OpenAIResponsesCompactionSession.run_compaction()` 在封装器层将清空并重写历史记录视为可恢复的替换操作。如果底层历史记录已经发生变化，而替换操作随后失败或被取消，封装器会尝试还原之前的历史记录，并等待此次恢复尝试结束，再将原始异常或取消信号传递给调用方。如果底层后端在恢复时也发生故障，之前的历史记录可能无法还原，SDK会记录恢复失败。封装器会将 `add_items()`、`pop_item()` 和 `clear_session()` 与整个压缩操作串行执行，包括远程请求以及替换或恢复阶段。并发的封装器修改操作会等待压缩完成，然后应用到压缩后的历史记录上，不会被覆盖。自动压缩还会记录本次运行对应的封装器版本；如果另一次运行在压缩开始前更改了历史记录，SDK会跳过这次过时的压缩，而不会替换较新的历史记录。压缩期间请勿直接修改底层会话，因为直接修改会绕过封装器提供的这些保证。

如果需要低延迟的流式传输或希望快速开始下一轮，请关闭自动压缩，在轮次之间或空闲时自行调用 `run_compaction()`。您可以根据自己的标准决定何时强制压缩。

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

### SQLite会话 {#sqlite-sessions}

默认的轻量级会话实现，使用SQLite：

```python
from agents import SQLiteSession

# In-memory database (lost when process ends)
session = SQLiteSession("user_123")

# Persistent file-based database
session = SQLiteSession("user_123", "conversations.db")

# Use the session
result = await Runner.run(agent, "Hello", session=session)
```

### 异步SQLite会话 {#async-sqlite-sessions}

如果需要以 `aiosqlite` 为基础的SQLite持久化，请使用 `AsyncSQLiteSession`。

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

### Redis会话 {#redis-sessions}

使用 `RedisSession` 在多个工作进程或服务之间共享会话记忆。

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

`from_url(...)` 会创建并持有Redis客户端。执行 `close()` 后，会话将不可再用，后续会话操作会抛出 `RuntimeError`；重复或并发调用 `close()` 是安全的。如果应用已经自行管理Redis客户端，请使用 `redis_client=...` 直接构造 `RedisSession(...)`。在这种情况下，`close()` 不执行任何操作，客户端仍由调用方管理，会话也仍可使用。

### SQLAlchemy会话 {#sqlalchemy-sessions}

适用于生产环境的Agents SDK会话持久化方案，可使用任何SQLAlchemy支持的数据库：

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

有关详细文档，请参阅[SQLAlchemy会话](sqlalchemy_session.md)。

### Dapr会话 {#dapr-sessions}

如果已经在运行Dapr sidecar，或希望在不修改智能体代码的情况下切换所配置的状态存储后端，请使用 `DaprSession`。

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

注意事项：

-   `from_address(...)` 会为您创建并持有Dapr客户端。如果应用已经自行管理客户端，请使用 `dapr_client=...` 直接构造 `DaprSession(...)`。
-   退出上下文或调用 `close()` 后，持有客户端的会话将不可再用；后续会话操作会抛出 `RuntimeError`，而重复或并发调用 `close()` 是安全的。如果使用注入的客户端，`close()` 不执行任何操作，会话仍可使用。
-   如果底层状态存储支持TTL，请传入 `ttl=...`，让存储自动使会话数据在TTL到期后失效。
-   传入 `consistency=DAPR_CONSISTENCY_STRONG` 可请求对状态写入和删除操作采用强一致性（具体取决于存储）。请注意，要在协议层设置读取一致性，上游Dapr Python客户端必须支持在 `get_state` 上设置一致性。
-   Dapr Python SDK还会检查sidecar的HTTP端点。在本地开发时，启动Dapr时除了指定 `dapr_address` 中使用的gRPC端口，还要指定 `--dapr-http-port 3500`。
-   有关完整的设置步骤，包括本地组件和故障排查，请参阅 [`examples/memory/dapr_session_example.py`](https://github.com/openai/openai-agents-python/tree/main/examples/memory/dapr_session_example.py)。


### MongoDB会话 {#mongodb-sessions}

对于已经使用MongoDB或需要可横向扩展的多进程会话存储的应用，请使用 `MongoDBSession`。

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

注意事项：

-   `from_uri(...)` 会创建并持有 `AsyncMongoClient`，并在执行 `session.close()` 时将其关闭。持有客户端的会话在执行 `close()` 后将不可再用，后续会话操作会抛出 `RuntimeError`。如果应用已经自行管理客户端，请使用 `client=...` 直接构造 `MongoDBSession(...)`；在这种情况下，`session.close()` 不执行任何操作，客户端的生命周期仍由调用方负责，会话也仍可使用。
-   要连接到[MongoDB Atlas](https://www.mongodb.com/products/platform)，只需向 `from_uri(...)` 传入 `mongodb+srv://user:password@cluster.example.mongodb.net` URI，无需其他改动。
-   此实现使用两个集合，名称均可配置：`sessions_collection=`（默认值为 `agent_sessions`）和 `messages_collection=`（默认值为 `agent_messages`）。首次使用时会自动创建索引。每次以非空内容调用 `add_items()` 时，都会写入一个逻辑批次文档，其中单调递增的 `seq` 按批次最后一个条目的位置确定该批次的顺序；旧版中每个条目对应一个文档的消息仍可读取。一个逻辑批次不得超过MongoDB的单文档大小限制；如果批次超出限制，整个写入会以原子方式失败，不会只保存部分批次。
-   首次运行前，请使用 `await session.ping()` 验证连接。

### 高级SQLite会话 {#advanced-sqlite-sessions}

增强版SQLite会话，支持对话分支、用量分析和结构化查询：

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

有关详细文档，请参阅[高级SQLite会话](advanced_sqlite_session.md)。

### 加密会话 {#encrypted-sessions}

适用于任意会话实现的透明加密封装器：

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

有关详细文档，请参阅[加密会话](encrypted_session.md)。

### 其他会话类型 {#other-session-types}

还有一些其他内置选项。请参阅 `examples/memory/` 和 `extensions/memory/` 下的源代码。

## 运维实践 {#operational-patterns}

### 会话ID命名 {#session-id-naming}

使用有明确含义的会话ID，以便组织对话：

-   按用户划分：`"user_12345"`
-   按线程划分：`"thread_abc123"`
-   按上下文划分：`"support_ticket_456"`

### 记忆持久化 {#memory-persistence}

-   对于临时对话，使用内存SQLite（`SQLiteSession("session_id")`）
-   对于需要持久保存的对话，使用基于文件的SQLite（`SQLiteSession("session_id", "path/to/db.sqlite")`）
-   需要基于 `aiosqlite` 的实现时，使用异步SQLite（`AsyncSQLiteSession("session_id", db_path="...")`）
-   需要共享的低延迟会话记忆时，使用Redis后端会话（`RedisSession.from_url("session_id", url="redis://...")`）
-   对于已有数据库且该数据库受SQLAlchemy支持的生产系统，使用SQLAlchemy会话（`SQLAlchemySession("session_id", engine=engine, create_tables=True)`）
-   对于已经使用MongoDB或需要可横向扩展的多进程会话存储的应用，使用MongoDB会话（`MongoDBSession.from_uri("session_id", uri="mongodb://localhost:27017")`）
-   对于云原生生产部署，使用Dapr状态存储会话（`DaprSession.from_address("session_id", state_store_name="statestore", dapr_address="localhost:50001")`），它内置遥测、追踪和数据隔离功能，并支持30多种数据库后端
-   如果希望将历史记录保存在OpenAI Conversations API中，请使用由OpenAI托管的存储（`OpenAIConversationsSession()`）
-   使用加密会话（`EncryptedSession(session_id, underlying_session, encryption_key)`）封装任意会话，为其提供透明加密和基于TTL的过期机制
-   对于其他生产系统（例如Django）中的更高级用例，可考虑实现自定义会话后端

### SQLite存储的信任边界 {#sqlite-storage-trust-boundary}

`SQLiteSession` 假定应用信任SQLite数据库及其存储环境。该后端不会验证已存储行的真实性，也不会检测外部修改、删除、重新排序或重放。会话ID用于选择对话历史，而不是验证用户身份或授予访问该历史记录的权限。

当 `get_items()` 读取历史记录时，该方法按 `session_id` 选择行，按插入ID排序，并将每行的 `message_data` 解析为JSON。因此，直接对数据库所做的更改可能出现在返回给应用的历史记录中，并被下一次智能体运行使用。如果某行的 `message_data` 无法解析为JSON，该行会被跳过，不会报完整性错误。修改某行的 `created_at` 值不会改变返回的条目或其顺序。

应用必须对每个会话实施访问授权，并限制对数据库文件、存放该文件的存储空间及备份的访问。如果部署需要在共享或不受信任的存储上检测篡改，请使用存储层控制措施，或实现能够提供所需完整性保证的自定义 [`Session`][agents.memory.session.Session]。 [`EncryptedSession`](encrypted_session.md) 封装器提供加密，但不验证对话历史的完整性或顺序，并且接受未加密的条目；该封装器不能替代这些完整性控制措施。

### 多个会话 {#multiple-sessions}

```python
from agents import Agent, Runner, SQLiteSession

agent = Agent(name="Assistant")

# Different sessions maintain separate conversation histories
session_1 = SQLiteSession("user_123", "conversations.db")
session_2 = SQLiteSession("user_456", "conversations.db")

result1 = await Runner.run(agent, "Help me with my account", session=session_1)
result2 = await Runner.run(agent, "What are my charges?", session=session_2)
```

### 会话共享 {#session-sharing}

```python
# Different agents can share the same session
support_agent = Agent(name="Support")
billing_agent = Agent(name="Billing")
session = SQLiteSession("user_123")

# Both agents will see the same conversation history
result1 = await Runner.run(support_agent, "Help me with my account", session=session)
result2 = await Runner.run(billing_agent, "What are my charges?", session=session)
```

## 完整示例 {#complete-example}

以下是一个展示会话记忆用法的完整示例：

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

## 自定义会话实现 {#custom-session-implementations}

您可以创建一个结构上符合 [`Session`][agents.memory.session.Session] 协议的类，实现自己的会话记忆。无需继承 `SessionABC`；只需定义 `session_id` 和 `session_settings`，并直接实现四个历史记录方法：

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

### 自定义会话对运行上下文的访问 {#accessing-run-context-from-a-custom-session}

Agents SDK可以将当前的 [`RunContextWrapper`][agents.run_context.RunContextWrapper] 传给自定义会话，用于租户路由、授权或其他特定于应用的存储决策。要让Agents SDK传入该封装对象，请在全部四个历史记录方法中显式声明名为 `wrapper` 且可按关键字传入的参数：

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

只有当 `get_items`、`add_items`、`pop_item` 和 `clear_session` 都声明了 `wrapper` 时，Agents SDK才会启用此集成。通用的 `**kwargs` 参数无法通过此签名检查。未声明 `wrapper` 的现有会话实现仍沿用已发布版本的调用方式，无需修改即可继续使用。

## 社区会话实现 {#community-session-implementations}

社区开发了以下会话实现：

| 软件包 | 说明 |
|---------|-------------|
| [openai-django-sessions](https://pypi.org/project/openai-django-sessions/) | 基于Django ORM的会话，适用于所有Django支持的数据库（PostgreSQL、MySQL、SQLite等） |

如果您也构建了会话实现，欢迎提交文档PR，将它添加到这里！

## API参考 {#api-reference}

有关详细的API文档，请参阅：

-   [`Session`][agents.memory.session.Session] - 协议接口
-   [`OpenAIConversationsSession`][agents.memory.OpenAIConversationsSession] - OpenAI Conversations API实现
-   [`OpenAIResponsesCompactionSession`][agents.memory.openai_responses_compaction_session.OpenAIResponsesCompactionSession] - Responses API压缩封装器
-   [`SQLiteSession`][agents.memory.sqlite_session.SQLiteSession] - 基础SQLite实现
-   [`AsyncSQLiteSession`][agents.extensions.memory.async_sqlite_session.AsyncSQLiteSession] - 基于 `aiosqlite` 的异步SQLite实现
-   [`RedisSession`][agents.extensions.memory.redis_session.RedisSession] - 使用Redis后端的会话实现
-   [`SQLAlchemySession`][agents.extensions.memory.sqlalchemy_session.SQLAlchemySession] - 基于SQLAlchemy的实现
-   [`MongoDBSession`][agents.extensions.memory.mongodb_session.MongoDBSession] - 使用MongoDB后端的会话实现
-   [`DaprSession`][agents.extensions.memory.dapr_session.DaprSession] - Dapr状态存储实现
-   [`AdvancedSQLiteSession`][agents.extensions.memory.advanced_sqlite_session.AdvancedSQLiteSession] - 支持分支和分析功能的增强版SQLite实现
-   [`EncryptedSession`][agents.extensions.memory.encrypt_session.EncryptedSession] - 适用于任意会话的加密封装器