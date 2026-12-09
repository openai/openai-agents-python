---
search:
  exclude: true
---
# 智能体记忆

记忆使后续沙盒智能体的运行能够从以往的运行中学习。它不同于 SDK 的对话式 [`Session`](../sessions/index.md) 记忆，后者用于存储消息历史。记忆会将以往运行中的经验提炼到沙盒工作区的文件中。

记忆可以为后续运行降低以下三类成本：

1. 智能体成本：如果智能体花费很长时间才完成某个工作流，下一次运行应当可以减少探索。这可以降低 token 用量并缩短完成时间。
2. 用户成本：如果用户纠正了智能体或表达了偏好，后续运行可以记住这些反馈。这可以减少人工干预。
3. 上下文成本：如果智能体之前已经完成某项任务，而用户希望在该任务的基础上继续推进，用户无需查找之前的对话，也无需重新输入全部上下文。这可以缩短任务描述。

有关修复错误、生成记忆、恢复快照以及在后续验证器运行中使用该记忆的完整双次运行示例，请参阅 [examples/sandbox/memory.py](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/memory.py)。有关使用独立记忆布局的多轮、多智能体示例，请参阅 [examples/sandbox/memory_multi_agent_multiturn.py](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/memory_multi_agent_multiturn.py)。

## 记忆启用 {#enable-memory}

将 `Memory()` 作为一项能力添加到沙盒智能体。

```python
from pathlib import Path
import tempfile

from agents.sandbox import LocalSnapshotSpec, SandboxAgent
from agents.sandbox.capabilities import Filesystem, Memory, Shell

agent = SandboxAgent(
    name="Memory-enabled reviewer",
    instructions="Inspect the workspace and preserve useful lessons for follow-up runs.",
    capabilities=[Memory(), Filesystem(), Shell()],
)

with tempfile.TemporaryDirectory(prefix="sandbox-memory-example-") as snapshot_dir:
    sandbox = await client.create(
        manifest=manifest,
        snapshot=LocalSnapshotSpec(base_path=Path(snapshot_dir)),
    )
```

如果启用了读取，`Memory()` 需要 `Shell()`，以便智能体在注入的摘要不足时读取和搜索记忆文件。启用实时记忆更新时（默认启用），它还需要 `Filesystem()`，以便智能体在发现过时记忆或用户要求更新记忆时更新 `memories/MEMORY.md`。

默认情况下，记忆产物存储在沙盒工作区的 `memories/` 下。要在后续运行中复用它们，请通过保持同一个实时沙盒会话，或从持久化的会话状态或快照中恢复，来保留并复用所配置的整个记忆目录；全新的空沙盒会从空记忆开始。

`Memory()` 同时启用记忆读取和生成。对于应读取记忆但不应生成新记忆的智能体，请使用 `Memory(generate=None)`；例如，由内部智能体、子智能体、检查器或一次性工具智能体执行的运行通常不会增加太多有价值的信息。当运行应为之后生成记忆，但用户不希望现有记忆影响本次运行时，请使用 `Memory(read=None)`。

## 记忆读取 {#read-memory}

记忆读取采用渐进式披露。在运行开始时，SDK 会将常用提示、用户偏好和可用记忆的简短摘要（`memory_summary.md`）注入智能体的开发者提示词。这会为智能体提供足够的上下文，以判断以往工作是否可能与当前任务相关。

当以往工作看起来相关时，智能体会使用当前任务中的关键词搜索所配置的记忆索引（`memories_dir` 下的 `MEMORY.md`）。仅当任务需要更多细节时，它才会打开所配置 `rollout_summaries/` 目录下对应的以往运行摘要。

记忆可能会过时。智能体会收到指示，仅将记忆作为参考，并以当前环境为准。默认情况下，记忆读取会启用 `live_update`，因此如果智能体发现过时记忆，可以在同一次运行中更新所配置的 `MEMORY.md`。当智能体应读取但不应在运行期间修改记忆时，请禁用实时更新，例如对延迟敏感的运行。

## 记忆生成 {#generate-memory}

一次运行结束后，沙盒运行时会将该运行片段追加到对话文件中。累积的对话文件会在沙盒会话关闭时进行处理。

记忆生成分为两个阶段：

1. 阶段 1：对话提取。记忆生成模型会处理一个累积的对话文件并生成对话摘要。系统、开发者和推理内容会被省略。如果对话过长，则会截断以适应上下文窗口，同时保留开头和结尾。它还会生成原始记忆提取结果，即从对话中提取的精简笔记，供阶段 2 整合。
2. 阶段 2：布局整合。整合智能体会读取某个记忆布局的原始记忆，在需要更多依据时打开对话摘要，并将其中的模式提取到 `MEMORY.md` 和 `memory_summary.md` 中。

默认工作区布局如下：

```text
workspace/
├── sessions/
│   └── <rollout-id>.jsonl
└── memories/
    ├── memory_summary.md
    ├── MEMORY.md
    ├── raw_memories.md (intermediate)
    ├── phase_two_selection.json (intermediate)
    ├── raw_memories/ (intermediate)
    │   └── <rollout-id>.md
    ├── rollout_summaries/
    │   └── <rollout-id>_<slug>.md
    └── skills/
```

你可以使用 `MemoryGenerateConfig` 配置记忆生成：

```python
from agents.sandbox import MemoryGenerateConfig
from agents.sandbox.capabilities import Memory

memory = Memory(
    generate=MemoryGenerateConfig(
        max_raw_memories_for_consolidation=128,
        extra_prompt="Pay extra attention to what made the customer more satisfied or annoyed",
    ),
)
```

使用 `extra_prompt` 告知记忆生成器哪些信息对你的用例最重要，例如面向 GTM 智能体的客户和公司详细信息。

如果近期原始记忆的数量超过 `max_raw_memories_for_consolidation`（默认为 256），阶段 2 将仅保留最新对话中的记忆，并移除较旧的记忆。新近程度以对话最后一次更新时间为准。这种遗忘机制有助于让记忆反映最新环境。

## 多轮对话 {#multi-turn-conversations}

对于多轮沙盒聊天，请将常规 SDK `Session` 与同一个实时沙盒会话结合使用：

```python
from agents import Runner, SQLiteSession
from agents.run import RunConfig
from agents.sandbox import SandboxRunConfig

conversation_session = SQLiteSession("gtm-q2-pipeline-review")
sandbox = await client.create(manifest=agent.default_manifest)

async with sandbox:
    run_config = RunConfig(
        sandbox=SandboxRunConfig(session=sandbox),
        workflow_name="GTM memory example",
    )
    await Runner.run(
        agent,
        "Analyze data/leads.csv and identify one promising GTM segment.",
        session=conversation_session,
        run_config=run_config,
    )
    await Runner.run(
        agent,
        "Using that analysis, write a short outreach hypothesis.",
        session=conversation_session,
        run_config=run_config,
    )
```

两次运行都会传入同一个 SDK 对话会话（`session=conversation_session`），因此共享同一个 `session.session_id`。这样，两次运行都会追加到同一个记忆对话文件中。这不同于沙盒（`sandbox`），后者用于标识实时工作区，不会用作记忆对话 ID。阶段 1 会在沙盒会话关闭时看到累积的对话，因此可以从整个交流过程中提取记忆，而不是将其视为两个相互独立的轮次。

要将多次运行归入同一个记忆对话，请在各轮次中复用同一个 ID。SDK 会依次检查传递给 `Runner.run(...)` 的 `conversation_id`、`session.session_id` 和 `RunConfig.group_id`。它会去除两端的空白，并将第一个非空值用作运行记录 ID。如果这些值均不可用，则会为每次运行生成一个新 ID。

SDK 会在记录文件名 `<rollout-id>.jsonl` 中使用该运行记录 ID。该 ID 必须包含 1 至 128 个 ASCII 字符，以字母或数字开头，并且只能包含字母、数字、`.`、`_` 和 `-`。如果所选 ID 无效，运行仍可成功，但 SDK 会记录警告，并跳过保存该次运行，因此不会为其生成记忆。例如，如果你传入 `SQLiteSession("team:42")` 和 `RunConfig(group_id="team-42")`，SDK 会选择 `team:42`，而不会回退到 `team-42`。

在不区分大小写的存储中，`team-A` 和 `team-a` 之类的 ID 可能会导致 `sessions_dir` 中的记录混合，或覆盖 `memories_dir` 中已提取的记忆。对于新会话，你可以为每个对话分配唯一的不透明 ID，例如小写 UUID，并在各轮次中复用该 ID。更改现有的 SQLite 会话 ID 会选择另一份历史记录。

## 不同智能体的独立记忆布局 {#use-different-layouts-to-isolate-memory-for-different-agents}

阶段 2 会整合共享同一布局的多个对话中的经验，即使它们的记录彼此独立。要让不同智能体组之间的记忆相互隔离，请使用 `MemoryLayoutConfig`，为每个组的 `sessions_dir` 和 `memories_dir` 分别指定其专属的物理目录。请分别设置工作区权限，以控制哪些主体可以读取或写入这些文件。

```python
from agents import SQLiteSession
from agents.sandbox import MemoryLayoutConfig, SandboxAgent
from agents.sandbox.capabilities import Filesystem, Memory, Shell

gtm_agent = SandboxAgent(
    name="GTM reviewer",
    instructions="Analyze GTM workspace data and write concise recommendations.",
    capabilities=[
        Memory(
            layout=MemoryLayoutConfig(
                memories_dir="memories/gtm",
                sessions_dir="sessions/gtm",
            )
        ),
        Filesystem(),
        Shell(),
    ],
)

engineering_agent = SandboxAgent(
    name="Engineering reviewer",
    instructions="Inspect engineering workspaces and summarize fixes and risks.",
    capabilities=[
        Memory(
            layout=MemoryLayoutConfig(
                memories_dir="memories/engineering",
                sessions_dir="sessions/engineering",
            )
        ),
        Filesystem(),
        Shell(),
    ],
)

gtm_session = SQLiteSession("gtm-q2-pipeline-review")
engineering_session = SQLiteSession("eng-invoice-test-fix")
```

这样可以防止 GTM 分析被整合到工程错误修复记忆中，反之亦然。