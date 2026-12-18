---
search:
  exclude: true
---
# 会话

Agents SDK提供内置会话记忆，可在多次智能体运行之间自动维护对话历史，无需在各轮次之间手动处理`.to_input_list()`。

会话存储特定会话的对话历史，使智能体无需显式手动管理记忆即可保持上下文。这尤其适用于构建聊天应用或多轮对话，让智能体能够记住之前的交互。

如果希望SDK为你管理客户端记忆，请使用会话。在同一次运行中，会话不能与运行级续接选项`conversation_id`、`previous_response_id`或`auto_previous_response_id`结合使用。如果希望改用由OpenAI服务器管理的续接机制，请选择其中一种机制，而不要在其之上叠加会话。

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

如果运行因等待批准而暂停，请使用同一会话实例恢复运行；也可以使用另一个实例，但必须配置相同的会话ID并采用相同的底层存储后端，以便恢复后的轮次沿用同一份已存储的对话历史。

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

!!! warning "等待批准期间收到新消息"

    请等中断的运行结束后，再使用同一会话启动另一次运行。否则，第二次运行可能会在工具调用及其结果之间插入消息。Chat Completions 可能会在后续轮次中拒绝这样的历史记录。

    如果暂停的运行还会再次调用模型，请在恢复运行前使用 [`RunState.add_input()`](../results.md#add-input-before-resuming) 将新消息加入队列，供下次模型调用使用。如果需要立即回答另一个独立的问题，请使用不同的会话 ID。

## 核心会话行为 {#core-session-behavior}

启用会话记忆后：

1. **每次运行前**：运行器会自动检索会话的对话历史，并将其添加到输入项之前。
2. **保存新项目**：运行器会自动将用户输入、助手回复、工具调用和工具输出保存到会话中。
3. **上下文保留**：默认情况下，使用同一会话进行的下一次运行会包含已保存的历史记录。

这样就无需手动调用`.to_input_list()`，也无需在各次运行之间管理对话状态。

!!! warning "取消后缺少工具结果"

    如果在工具执行期间因取消或超时而停止运行，则使用同一会话进行的下一次运行可能会缺少某个工具调用及其输出。即使该工具已在另一个工具仍在运行时完成，也可能发生这种情况。

    例如，在重试退款之前，请先检查支付服务。如果该服务支持幂等键，请为该笔退款复用原始幂等键。新的工具调用ID不能标识原始退款。如果服务无法防止重复操作，并且你无法排除退款已完成或仍在处理中的可能性，请停止操作并进行[人工核对](../human_in_the_loop.md#recovering-after-a-crash)。

## 历史记录与新输入的合并控制 {#control-how-history-and-new-input-merge}

传入会话时，运行器通常会按以下顺序准备模型输入：

1. 会话历史记录（从`session.get_items(...)`检索）
2. 新轮次输入

使用[`RunConfig.session_input_callback`][agents.run.RunConfig.session_input_callback]可在调用模型前自定义此合并步骤。该回调接收两个列表：

-   `history`：检索到的会话历史记录（已规范化为输入项格式）
-   `new_input`：当前轮次的新输入项

返回应发送给模型的最终输入项列表。

回调接收这两个列表的副本，因此可以安全地修改它们。SDK使用返回的列表准备模型输入，并单独识别应追加到会话中的项目。重新排序或筛选历史记录不会再次保存旧项目。

接下来的两个回调假设每个已保存的轮次恰好包含两个项目：一条用户消息，后跟一条助手回复。对于包含推理或工具调用的轮次，请参阅[限制检索的历史记录](#limiting-retrieved-history)。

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

如需重写当前轮次的项目，请直接编辑它们，或在`new_input`中将其替换为新对象，然后返回这些相同的对象。你也可以像上面的`keep_recent_history`一样构建新列表。如果返回一个副本，但未将其放入`new_input`，SDK可能会将其与字段和值相同的历史记录项目匹配，即使你已从返回的列表中省略了该历史记录项目。在这种情况下，模型会看到重写后的内容，但SDK不会将其追加到会话中。

以下回调会保留上一次交互，并移除新消息两端的空白。它要求`new_input`中的每个项目都是用户消息字典，并且具有字符串类型的`content`。

```python
def trim_user_messages(history, new_input):
    new_input[:] = [{**item, "content": item["content"].strip()} for item in new_input]
    return history[-2:] + new_input
```

即使经过空白处理的消息与之前的消息相同，SDK仍会将其保存为新轮次的一部分。

如果需要在调用模型前立即执行最后一次处理，请使用[运行智能体指南](../running_agents.md)中的[`call_model_input_filter`][agents.run.RunConfig.call_model_input_filter]。

## 检索历史记录的限制 {#limiting-retrieved-history}

使用[`SessionSettings`][agents.memory.SessionSettings]控制运行器检索的历史记录量。如需针对单次运行覆盖会话的限制，请使用[`RunConfig.session_settings`][agents.run.RunConfig.session_settings]。

-   运行中的`SessionSettings(limit=None)`会使用会话的默认值。如果两处都未设置限制，则会检索所有可用的历史记录。
-   当`N`为正整数时，`SessionSettings(limit=N)`最多检索最近项目中的`N`。

项目数量限制可能会截断某个轮次。如果请求包含函数调用，却未包含[与该调用一同生成的推理项目](https://developers.openai.com/api/docs/guides/reasoning#keeping-reasoning-items-in-context)，Responses API可能会拒绝该请求。

如需保留限制，可以跳过检索到的历史记录开头不完整的轮次。以下示例假设每个已保存的轮次都是完整的，并以该轮次唯一的用户消息开头。如果运行器检索到了一些项目，但其中没有用户消息，回调会在模型请求发出前引发`ValueError`。请增大限制，以纳入最近的轮次。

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

会话支持多种对话历史管理操作：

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

### 使用 pop_item 进行修正 {#using-pop_item-for-corrections}

当你想撤销或修改对话中的最后一个项目时，`pop_item`方法尤其有用：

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

SDK针对不同用例提供了多种会话实现：

### 内置会话实现的选择 {#choose-a-built-in-session-implementation}

在阅读下方详细示例之前，可使用此表选择起点。

| 会话类型 | 最适合 | 说明 |
| --- | --- | --- |
| `SQLiteSession` | 本地开发和简单应用 | 内置、轻量，可使用文件或内存作为后端 |
| `AsyncSQLiteSession` | 使用`aiosqlite`的异步SQLite | 支持异步驱动程序的扩展后端 |
| `RedisSession` | 在多个工作进程或服务之间共享记忆 | 适合低延迟分布式部署 |
| `SQLAlchemySession` | 使用现有数据库的生产应用 | 适用于SQLAlchemy支持的数据库 |
| `MongoDBSession` | 已使用MongoDB或需要多进程存储的应用 | 异步pymongo；使用原子序列计数器进行排序 |
| `DaprSession` | 使用Dapr sidecar的云原生部署 | 支持多种状态存储，以及TTL和一致性控制 |
| `OpenAIConversationsSession` | 由OpenAI服务器管理的存储 | 由OpenAI Conversations API支持的历史记录 |
| `OpenAIResponsesCompactionSession` | 需要自动压缩的长对话 | 对另一会话后端的封装器 |
| `AdvancedSQLiteSession` | SQLite以及分支和分析功能 | 功能集较重；请参阅专门页面 |
| `EncryptedSession` | 在另一会话之上提供加密和TTL | 封装器；请先选择底层后端 |

部分实现具有提供更多详细信息的专门页面；相应链接位于各自的小节中。

如果你正在为ChatKit实现Python服务器，请使用`chatkit.store.Store`实现来持久化ChatKit的线程和项目。`SQLAlchemySession`等Agents SDK会话用于管理SDK侧的对话历史，但不能直接替代ChatKit的存储。请参阅[有关实现ChatKit数据存储的`chatkit-python`指南](https://github.com/openai/chatkit-python/blob/main/docs/guides/respond-to-user-message.md#implement-your-chatkit-data-store)。

### OpenAI Conversations API会话 {#openai-conversations-api-sessions}

通过`OpenAIConversationsSession`使用[OpenAI的Conversations API](https://platform.openai.com/docs/api-reference/conversations)。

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

使用`OpenAIResponsesCompactionSession`通过Responses API（`responses.compact`）压缩已存储的对话历史。它会封装底层会话，并可根据`should_trigger_compaction`在每个轮次后自动压缩。不要用它封装`OpenAIConversationsSession`；这两项功能采用不同的方式管理历史记录。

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

默认情况下，SDK会在每个轮次后检查压缩候选内容是否达到阈值，并且仅在达到阈值时执行压缩。

如果使用`RunState.from_json()`恢复运行以批准工具调用，运行器可以保存工具结果和最终答案，但会跳过自动压缩。已保存的状态不会告知运行器在暂停期间是否有其他写入方修改了会话。后续包含新输入的轮次可以在再次读取历史记录后对其进行压缩。

执行自动压缩时，SDK会等待压缩完成，然后`Runner.run(...)`才会返回，或流式事件迭代器才会关闭。压缩请求所报告的用量会计入该次运行的[`Usage`](../usage.md)总量。默认情况下，稍后手动调用`run_compaction()`时，没有相应的运行上下文，因此不会更新已完成运行的用量对象。

`compaction_mode="previous_response_id"`使用压缩会话保留的Responses API响应ID，并且在该响应链仍可用时效果最佳。`compaction_mode="input"`则会根据当前会话项目重新构建压缩请求；当响应链不可用或你希望以会话内容为事实来源时，这种方式很有用。默认的`"auto"`会选择最安全的可用选项。

如果智能体使用`ModelSettings(store=False)`运行，Responses API不会保留最后一次响应供后续查找。在这种无状态设置中，默认的`"auto"`模式会回退到基于输入的压缩，而不是依赖`previous_response_id`。完整示例请参阅[`examples/memory/compaction_session_stateless_example.py`](https://github.com/openai/openai-agents-python/tree/main/examples/memory/compaction_session_stateless_example.py)。

#### 自动压缩对流式传输的阻塞 {#auto-compaction-can-block-streaming}

压缩会清除并重写会话历史，因此SDK会等待压缩完成后才将运行视为已完成。在流式传输模式下，如果压缩任务较重，`run.stream_events()`可能会在最后一个输出token生成后继续保持打开数秒。

`OpenAIResponsesCompactionSession.run_compaction()`会在封装器边界将清除并重写操作视为可恢复的替换。如果底层历史记录发生变化后，替换失败或被取消，封装器会尝试恢复之前的历史记录，并等待恢复尝试结束，然后才将原始异常或取消传递给调用方。如果底层后端在恢复期间也发生故障，之前的历史记录可能仍未恢复，SDK会记录恢复失败。封装器会将`add_items()`、`pop_item()`和`clear_session()`与整个压缩操作串行化，包括远程请求以及替换或恢复阶段。并发的封装器修改会等待压缩完成，然后应用于压缩后的历史记录，而不会被覆盖。自动压缩还会记录属于该次运行的封装器世代；如果另一次运行在压缩开始前更改了历史记录，SDK会跳过过时的压缩，而不会替换更新后的历史记录。压缩运行期间，请勿直接修改底层会话，因为直接修改会绕过这些封装器保证。

如果你希望实现低延迟流式传输或快速轮次切换，请禁用自动压缩，并在各轮次之间（或空闲期间）自行调用`run_compaction()`。你可以根据自己的标准决定何时强制压缩。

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

使用SQLite的默认轻量级会话实现：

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

如果希望使用由`aiosqlite`支持的SQLite持久化，请使用`AsyncSQLiteSession`。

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

使用`RedisSession`可在多个工作进程或服务之间共享会话记忆。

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

`from_url(...)`会创建并拥有Redis客户端。执行`close()`后，会话将进入终止状态，后续会话操作会引发`RuntimeError`；重复或并发调用`close()`是安全的。如果应用已经管理Redis客户端，请使用`redis_client=...`直接构造`RedisSession(...)`。在这种情况下，`close()`不会执行任何操作，调用方继续拥有客户端，并且会话仍可使用。

### SQLAlchemy会话 {#sqlalchemy-sessions}

使用SQLAlchemy支持的任意数据库实现可用于生产环境的Agents SDK会话持久化：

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

详细文档请参阅[SQLAlchemy会话](sqlalchemy_session.md)。

### Dapr会话 {#dapr-sessions}

如果你已经运行Dapr sidecar，或希望在不更改智能体代码的情况下切换已配置的状态存储后端，请使用`DaprSession`。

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

注意：

-   `from_address(...)`会为你创建并拥有Dapr客户端。如果应用已经管理Dapr客户端，请使用`dapr_client=...`直接构造`DaprSession(...)`。
-   退出上下文或调用`close()`后，拥有客户端的会话将进入终止状态；后续会话操作会引发`RuntimeError`，而重复或并发调用`close()`是安全的。使用注入的客户端时，`close()`不会执行任何操作，并且会话仍可使用。
-   如果底层状态存储支持TTL，请传入`ttl=...`，以便自动对会话数据应用TTL过期机制。
-   传入`consistency=DAPR_CONSISTENCY_STRONG`可请求对状态写入和删除操作使用强一致性（具体取决于存储）。请注意，要实现传输层读取一致性，需要上游Dapr Python客户端支持在`get_state`上设置一致性。
-   Dapr Python SDK还会检查HTTP sidecar端点。在本地开发中，启动Dapr时，除了`dapr_address`中使用的gRPC端口，还要使用`--dapr-http-port 3500`。
-   有关完整的设置演练（包括本地组件和问题排查），请参阅[`examples/memory/dapr_session_example.py`](https://github.com/openai/openai-agents-python/tree/main/examples/memory/dapr_session_example.py)。


### MongoDB会话 {#mongodb-sessions}

对于已经使用MongoDB或需要可水平扩展的多进程会话存储的应用，请使用`MongoDBSession`。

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

注意：

-   `from_uri(...)`会创建并拥有`AsyncMongoClient`，并在`session.close()`时将其关闭。执行`close()`后，拥有客户端的会话将进入终止状态，后续会话操作会引发`RuntimeError`。如果应用已经管理客户端，请使用`client=...`直接构造`MongoDBSession(...)`；在这种情况下，`session.close()`不会执行任何操作，调用方继续负责客户端生命周期，并且会话仍可使用。
-   如需连接到[MongoDB Atlas](https://www.mongodb.com/products/platform)，只需将`mongodb+srv://user:password@cluster.example.mongodb.net` URI传给`from_uri(...)`，无需进行其他更改。
-   系统会使用两个集合，且两者的名称均可分别通过`sessions_collection=`（默认值为`agent_sessions`）和`messages_collection=`（默认值为`agent_messages`）配置。首次使用时会自动创建索引。每次非空的`add_items()`调用都会写入一个逻辑批次文档，该文档中单调递增的`seq`会根据批次的最后一个项目对批次进行排序；旧版的逐项目消息文档仍可读取。逻辑批次必须符合MongoDB的单文档大小限制；过大的批次会以原子方式失败，不会存储部分批次。
-   首次运行前，使用`await session.ping()`验证连接。

### 高级SQLite会话 {#advanced-sqlite-sessions}

支持对话分支、用量分析和结构化查询的增强型SQLite会话：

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

详细文档请参阅[高级SQLite会话](advanced_sqlite_session.md)。

### 加密会话 {#encrypted-sessions}

适用于任何会话实现的透明加密封装器：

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

详细文档请参阅[加密会话](encrypted_session.md)。

### 其他会话类型 {#other-session-types}

此外还有一些内置选项。请参阅`examples/memory/`以及`extensions/memory/`下的源代码。

## 运维模式 {#operational-patterns}

### 会话ID命名 {#session-id-naming}

使用有意义的会话ID来帮助组织对话：

-   基于用户：`"user_12345"`
-   基于线程：`"thread_abc123"`
-   基于上下文：`"support_ticket_456"`

### 记忆持久化 {#memory-persistence}

-   对于临时对话，使用内存SQLite（`SQLiteSession("session_id")`）
-   对于持久对话，使用基于文件的SQLite（`SQLiteSession("session_id", "path/to/db.sqlite")`）
-   如果需要基于`aiosqlite`的实现，请使用异步SQLite（`AsyncSQLiteSession("session_id", db_path="...")`）
-   对于共享、低延迟的会话记忆，使用Redis后端会话（`RedisSession.from_url("session_id", url="redis://...")`）
-   对于使用SQLAlchemy所支持现有数据库的生产系统，使用由SQLAlchemy提供支持的会话（`SQLAlchemySession("session_id", engine=engine, create_tables=True)`）
-   对于已经使用MongoDB或需要多进程、可水平扩展会话存储的应用，使用MongoDB会话（`MongoDBSession.from_uri("session_id", uri="mongodb://localhost:27017")`）
-   对于需要内置遥测、追踪和数据隔离，并支持30多种数据库后端的生产级云原生部署，使用Dapr状态存储会话（`DaprSession.from_address("session_id", state_store_name="statestore", dapr_address="localhost:50001")`）
-   如果希望将历史记录存储在OpenAI Conversations API中，请使用由OpenAI托管的存储（`OpenAIConversationsSession()`）
-   使用加密会话（`EncryptedSession(session_id, underlying_session, encryption_key)`）为任意会话添加透明加密和基于TTL的过期机制
-   对于更高级的用例，可以考虑为其他生产系统（例如Django）实现自定义会话后端

### SQLite存储信任边界 {#sqlite-storage-trust-boundary}

`SQLiteSession`假设应用信任SQLite数据库及其存储。该后端不会验证已存储行的真实性，也不会检测外部编辑、删除、重新排序或重放。会话ID用于选择对话历史；它既不会验证用户身份，也不会授权访问该历史记录。

当`get_items()`读取历史记录时，该方法会按`session_id`选择行，根据行的插入ID进行排序，并将每行的`message_data`解码为JSON。因此，直接对数据库所做的更改可能会出现在返回给应用的历史记录中，并被下一次智能体运行使用。无法将`message_data`解码为JSON的行会被跳过，并且不会引发完整性错误。更改某行的`created_at`值不会改变返回的项目或其顺序。

应用必须对每个会话的访问进行授权，并限制对数据库文件、其所在存储和备份的访问。对于需要在共享或不可信存储上检测篡改的部署，请使用存储控制措施，或使用可强制实施所需完整性保证的自定义[`Session`][agents.memory.session.Session]实现。[`EncryptedSession`](encrypted_session.md)封装器可提供加密，但不会验证对话历史记录的完整性或顺序，并且接受未加密的项目；该封装器不能替代这些完整性控制措施。

### 多会话 {#multiple-sessions}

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

以下完整示例展示了会话记忆的实际工作方式：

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

你可以创建一个在结构上遵循[`Session`][agents.memory.session.Session]协议的类，从而实现自己的会话记忆。无需继承`SessionABC`；只需定义`session_id`和`session_settings`，并直接实现四个历史记录方法：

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

### 从自定义会话访问运行上下文 {#accessing-run-context-from-a-custom-session}

Agents SDK可以将当前的[`RunContextWrapper`][agents.run_context.RunContextWrapper]传给自定义会话，以便执行租户路由、授权或其他应用特定的存储决策。若要让Agents SDK传递该封装器，请向全部四个历史记录方法添加名称明确且兼容关键字调用的`wrapper`参数：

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

只有当`get_items`、`add_items`、`pop_item`和`clear_session`均声明`wrapper`时，Agents SDK才会启用此集成。通用的`**kwargs`参数不满足此签名检查。省略`wrapper`的现有会话实现会保留其已发布的调用形式，并且无需更改即可继续运行。

## 社区会话实现 {#community-session-implementations}

社区开发了更多会话实现：

| 软件包 | 描述 |
|---------|-------------|
| [openai-django-sessions](https://pypi.org/project/openai-django-sessions/) | 适用于任何Django所支持数据库（PostgreSQL、MySQL、SQLite等）的基于Django ORM的会话 |

如果你构建了会话实现，欢迎提交文档PR，将其添加到此处！

## API参考 {#api-reference}

有关详细的API文档，请参阅：

-   [`Session`][agents.memory.session.Session] - 协议接口
-   [`OpenAIConversationsSession`][agents.memory.OpenAIConversationsSession] - OpenAI Conversations API实现
-   [`OpenAIResponsesCompactionSession`][agents.memory.openai_responses_compaction_session.OpenAIResponsesCompactionSession] - Responses API压缩封装器
-   [`SQLiteSession`][agents.memory.sqlite_session.SQLiteSession] - 基础SQLite实现
-   [`AsyncSQLiteSession`][agents.extensions.memory.async_sqlite_session.AsyncSQLiteSession] - 基于`aiosqlite`的异步SQLite实现
-   [`RedisSession`][agents.extensions.memory.redis_session.RedisSession] - Redis后端会话实现
-   [`SQLAlchemySession`][agents.extensions.memory.sqlalchemy_session.SQLAlchemySession] - 由SQLAlchemy提供支持的实现
-   [`MongoDBSession`][agents.extensions.memory.mongodb_session.MongoDBSession] - MongoDB后端会话实现
-   [`DaprSession`][agents.extensions.memory.dapr_session.DaprSession] - Dapr状态存储实现
-   [`AdvancedSQLiteSession`][agents.extensions.memory.advanced_sqlite_session.AdvancedSQLiteSession] - 支持分支和分析功能的增强型SQLite
-   [`EncryptedSession`][agents.extensions.memory.encrypt_session.EncryptedSession] - 适用于任意会话的加密封装器