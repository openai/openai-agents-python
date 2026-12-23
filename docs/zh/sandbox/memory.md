---
search:
  exclude: true
---
# 智能体记忆

记忆让沙箱智能体在后续运行中借鉴以往的经验。它不同于 SDK 中用于存储消息历史的会话 [`Session`](../sessions/index.md) 记忆。记忆将以往运行中的经验提炼出来，并保存为沙箱工作区中的文件。

记忆可以降低后续运行中的三类成本：

1. 智能体成本：如果智能体花了很长时间才完成某项工作流程，下次运行时就无须再做那么多探索。这可以减少 token 用量，缩短完成任务所需的时间。
2. 用户成本：如果用户纠正过智能体或表达过偏好，后续运行就能记住这些反馈。这可以减少人工干预。
3. 上下文成本：如果智能体以前完成过某项任务，而用户希望在此基础上继续，用户就无须翻找之前的对话，也不必重新输入所有背景信息。这样，任务描述可以更简短。

请参阅代码示例 [examples/sandbox/memory.py](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/memory.py)。这个完整的两次运行示例先修复一个缺陷并生成记忆，再从快照恢复，并在后续验证运行中使用该记忆。另请参阅代码示例 [examples/sandbox/memory_multi_agent_multiturn.py](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/memory_multi_agent_multiturn.py)，了解如何在多轮、多智能体场景中使用各自独立的记忆布局。

## 记忆的启用 {#enable-memory}

将 `Memory()` 作为一项能力添加到沙箱智能体中。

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

启用读取后，`Memory()` 需要 `Shell()`，这样，当注入的摘要不足以提供所需信息时，智能体就可以读取和搜索记忆文件。启用实时记忆更新时（默认启用），它还需要 `Filesystem()`，这样，智能体发现记忆已过时或用户要求更新记忆时，就可以更新 `memories/MEMORY.md`。

默认情况下，记忆产物存储在沙箱工作区的 `memories/` 下。要在后续运行中复用这些产物，请保留并复用配置的整个记忆目录：可以继续使用同一个仍在运行的沙箱会话，也可以从持久化的会话状态或快照恢复。全新的空沙箱没有任何记忆。

`Memory()` 同时启用记忆读取和生成。对于应当读取记忆但不应生成新记忆的智能体，请使用 `Memory(generate=None)`。例如，内部智能体、子智能体、检查智能体或一次性工具智能体的运行通常无法提供太多值得保留的信息。如果希望本次运行生成记忆供以后使用，但又不希望它受现有记忆影响，请使用 `Memory(read=None)`。

## 记忆的读取 {#read-memory}

读取记忆采用渐进式披露方式。运行开始时，SDK 会将一份简短的摘要（`memory_summary.md`）注入智能体的开发者提示词，其中包含通用建议、用户偏好和可用记忆。这些信息足以让智能体判断以往的工作是否可能与当前任务相关。

如果以往的工作可能相关，智能体会用当前任务的关键词搜索配置的记忆索引（`memories_dir` 下的 `MEMORY.md`）。只有在任务需要更多细节时，它才会打开配置的 `rollout_summaries/` 目录下与之对应的历史运行摘要。

记忆可能会过时。智能体应仅将记忆作为参考，并以当前环境为准。默认情况下，读取记忆时会启用 `live_update`，因此，智能体如果发现记忆已过时，可以在同一次运行中更新配置的 `MEMORY.md`。如果智能体在运行期间应只读取记忆而不修改记忆，例如该运行对延迟较为敏感，请禁用实时更新。

## 记忆的生成 {#generate-memory}

一次运行结束后，沙箱运行时会将该运行片段追加到对话文件中。累积的对话文件会在沙箱会话关闭时一并处理。

记忆生成分为两个阶段：

1. 第 1 阶段：对话提取。记忆生成模型处理一个累积的对话文件，并生成对话摘要。系统、开发者和推理内容不包含在内。如果对话过长，则会在保留开头和结尾的前提下截断，以适应上下文窗口。模型还会生成一份原始记忆摘录，即从对话中提炼出的简明笔记，供第 2 阶段整合。
2. 第 2 阶段：按布局整合。整合智能体读取同一记忆布局下的原始记忆，在需要更多依据时查阅对话摘要，并将归纳出的规律写入 `MEMORY.md` 和 `memory_summary.md`。

默认的工作区布局如下：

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

可以使用 `MemoryGenerateConfig` 配置记忆生成：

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

使用 `extra_prompt` 指明记忆生成器在你的使用场景中应优先关注哪些信息，例如面向市场拓展（GTM）的智能体应关注客户和公司详情。

对于每个记忆布局，第 2 阶段会从最近更新的对话中选取原始记忆。`max_raw_memories_for_consolidation` 限制第 2 阶段纳入 `raw_memories.md` 的原始记忆数量（默认为 256 条）。此限制不会删除单独的原始记忆文件或对话摘要。

## 多轮对话 {#multi-turn-conversations}

对于沙箱中的多轮对话，请将 SDK 常规的 `Session` 与同一个仍在运行的沙箱会话一起使用：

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

两次运行都传入同一个 SDK 对话会话（`session=conversation_session`），因此共享同一个 `session.session_id`。这样，两次运行的内容都会追加到同一个记忆对话文件中。这与沙箱标识（`sandbox`）不同：沙箱标识用于识别当前工作区，不用作记忆对话 ID。沙箱会话关闭时，第 1 阶段会处理累积下来的对话，因此可以从整个交流过程提取记忆，而不是分别处理两个孤立的轮次。

要将多次运行归入同一个记忆对话，请在各轮中使用同一个 ID。SDK 会先检查你传给 `Runner.run(...)` 的 `conversation_id`，再依次检查 `session.session_id` 和 `RunConfig.group_id`。SDK 会去除各值首尾的空白，并将第一个非空值用作运行记录 ID（rollout ID）。如果没有可用的值，则每次运行都会生成一个新 ID。

SDK 会在对话记录文件名 `<rollout-id>.jsonl` 中使用运行记录 ID。该 ID 必须包含 1 至 128 个 ASCII 字符，以字母或数字开头，且只能包含字母、数字、`.`、`_` 和 `-`。如果选中的 ID 无效，运行仍可能成功，但 SDK 会记录警告，并且不会保存该次运行以供生成记忆。例如，如果传入 `SQLiteSession("team:42")` 和 `RunConfig(group_id="team-42")`，SDK 会选择 `team:42`，不会回退到 `team-42`。

在不区分大小写的存储系统上，`team-A` 和 `team-a` 这样的 ID 可能导致 `sessions_dir` 中的对话记录混在一起，或导致 `memories_dir` 中提取出的记忆被覆盖。对于新会话，可以为每个对话分配一个唯一且不含业务含义的 ID（例如小写 UUID），并在各轮中复用。更改现有的 SQLite 会话 ID 会切换到不同的会话历史。

## 不同智能体之间的记忆隔离 {#use-different-layouts-to-isolate-memory-for-different-agents}

第 2 阶段会整合采用同一布局的各个对话中的经验，即使这些对话分别保存在不同的记录文件中。要将不同智能体组的记忆隔离开来，请使用 `MemoryLayoutConfig`，为每组的 `sessions_dir` 和 `memories_dir` 分别指定独立的物理目录。请单独设置工作区权限，以控制谁可以读取或写入这些文件。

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

这样，市场拓展分析就不会被整合到工程缺陷修复记忆中，反之亦然。