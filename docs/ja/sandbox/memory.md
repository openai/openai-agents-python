---
search:
  exclude: true
---
# エージェントメモリ

メモリを使用すると、将来のサンドボックスエージェント実行で過去の実行から学習できます。これは、メッセージ履歴を保存する SDK の会話用 [`Session`](../sessions/index.md) メモリとは別のものです。メモリは、過去の実行から得られた教訓をサンドボックスワークスペース内のファイルに集約します。

メモリにより、将来の実行における次の 3 種類のコストを削減できます。

1. エージェントのコスト: エージェントがワークフローの完了に長い時間を要した場合、次回の実行では調査の必要性が減ります。これにより、トークン使用量と完了までの時間を削減できます。
2. ユーザーのコスト: ユーザーがエージェントを修正したり、希望を伝えたりした場合、将来の実行でそのフィードバックを記憶できます。これにより、人間による介入を減らせます。
3. コンテキストのコスト: エージェントが以前にタスクを完了しており、ユーザーがそのタスクを基に作業を続けたい場合、ユーザーが以前のスレッドを探したり、すべてのコンテキストを再入力したりする必要がなくなります。これにより、タスクの説明が短くなります。

バグを修正し、メモリを生成し、スナップショットから再開して、そのメモリを後続の検証実行で使用する、完全な 2 回実行の例については、[examples/sandbox/memory.py](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/memory.py) を参照してください。個別のメモリレイアウトを使用する、マルチターンかつマルチエージェントの例については、[examples/sandbox/memory_multi_agent_multiturn.py](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/memory_multi_agent_multiturn.py) を参照してください。

## メモリの有効化 {#enable-memory}

`Memory()` をサンドボックスエージェントの機能として追加します。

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

読み取りが有効な場合、`Memory()` には `Shell()` が必要です。これにより、挿入された要約だけでは不十分なときに、エージェントがメモリファイルを読み取り、検索できます。ライブメモリ更新が有効な場合（デフォルト）、`Filesystem()` も必要です。これにより、エージェントが古いメモリを見つけた場合や、ユーザーがメモリの更新を依頼した場合に、`memories/MEMORY.md` を更新できます。

デフォルトでは、メモリアーティファクトはサンドボックスワークスペース内の `memories/` に保存されます。後の実行で再利用するには、同じライブサンドボックスセッションを維持するか、永続化されたセッション状態またはスナップショットから再開して、設定済みのメモリディレクトリ全体を保持し、再利用してください。新しい空のサンドボックスでは、メモリも空の状態から開始されます。

`Memory()` は、メモリの読み取りと生成の両方を有効にします。メモリを読み取る必要はあるものの、新しいメモリを生成すべきではないエージェントには、`Memory(generate=None)` を使用します。たとえば、内部エージェント、サブエージェント、チェッカー、単発のツールエージェントによる実行で、有用な情報があまり追加されない場合です。後で使用するメモリを生成する必要はあるものの、既存のメモリが実行に影響することをユーザーが望まない場合は、`Memory(read=None)` を使用します。

## メモリの読み取り {#read-memory}

メモリの読み取りでは、段階的開示を使用します。実行の開始時に、SDK は一般的に役立つヒント、ユーザー設定、および利用可能なメモリの小さな要約（`memory_summary.md`）をエージェントの開発者プロンプトへ挿入します。これにより、過去の作業が関連している可能性があるかどうかを判断するのに十分なコンテキストがエージェントに提供されます。

過去の作業が関連しているように見える場合、エージェントは現在のタスクのキーワードを使用して、設定済みのメモリインデックス（`memories_dir` 内の `MEMORY.md`）を検索します。より詳細な情報がタスクに必要な場合に限り、設定済みの `rollout_summaries/` ディレクトリ内にある、対応する過去のロールアウト要約を開きます。

メモリは古くなる可能性があります。エージェントには、メモリを参考情報としてのみ扱い、現在の環境を信頼するよう指示されます。デフォルトでは、メモリの読み取りで `live_update` が有効になっているため、エージェントが古いメモリを見つけた場合、同じ実行内で設定済みの `MEMORY.md` を更新できます。たとえば、レイテンシーが重視される実行など、エージェントが実行中にメモリを読み取る必要はあるものの、変更すべきではない場合は、ライブ更新を無効にしてください。

## メモリの生成 {#generate-memory}

実行の完了後、サンドボックスランタイムはその実行セグメントを会話ファイルに追加します。蓄積された会話ファイルは、サンドボックスセッションが終了すると処理されます。

メモリの生成には、次の 2 つのフェーズがあります。

1. フェーズ 1: 会話の抽出。メモリ生成モデルが、蓄積された 1 つの会話ファイルを処理し、会話の要約を生成します。システム、開発者、および推論の内容は省略されます。会話が長すぎる場合は、先頭と末尾を保持したまま、コンテキストウィンドウに収まるように切り詰められます。また、raw メモリ抽出も生成されます。これは、フェーズ 2 で統合できる、会話からの簡潔なメモです。
2. フェーズ 2: レイアウトの統合。統合エージェントが 1 つのメモリレイアウトに含まれる raw メモリを読み取り、より多くの根拠が必要な場合は会話の要約を開き、パターンを `MEMORY.md` と `memory_summary.md` に抽出します。

デフォルトのワークスペースレイアウトは次のとおりです。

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

メモリの生成は `MemoryGenerateConfig` で設定できます。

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

GTM エージェント向けの顧客情報や企業情報など、ユースケースで最も重要なシグナルをメモリ生成器に指定するには、`extra_prompt` を使用します。

最近の raw メモリが `max_raw_memories_for_consolidation`（デフォルトは 256）を超えた場合、フェーズ 2 は最新の会話から得られたメモリのみを保持し、古いものを削除します。新しさは、会話が最後に更新された時刻に基づきます。この忘却メカニズムにより、メモリへ最新の環境を反映しやすくなります。

## マルチターン会話 {#multi-turn-conversations}

マルチターンのサンドボックスチャットでは、同じライブサンドボックスセッションとともに、通常の SDK の `Session` を使用します。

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

両方の実行で同じ SDK 会話セッション（`session=conversation_session`）が渡されるため、同じ `session.session_id` を共有します。その結果、両方の実行が 1 つのメモリ会話ファイルに追加されます。これは、ライブワークスペースを識別し、メモリ会話 ID としては使用されないサンドボックス（`sandbox`）とは異なります。フェーズ 1 はサンドボックスセッションの終了時に蓄積された会話を参照するため、分離された 2 つのターンとしてではなく、やり取り全体からメモリを抽出できます。

複数の実行を 1 つのメモリ会話にまとめるには、ターン間で同じ ID を再利用します。SDK は、`Runner.run(...)` に渡した `conversation_id`、次に `session.session_id`、その次に `RunConfig.group_id` を確認します。前後の空白を削除し、空白ではない最初の値をロールアウト ID として使用します。いずれも使用できない場合は、実行ごとに新しい ID を生成します。

SDK は、トランスクリプトのファイル名 `<rollout-id>.jsonl` にロールアウト ID を使用します。ID は 1～128 文字の ASCII 文字列で、英字または数字から始まり、英字、数字、`.`、`_`、および `-` のみを含める必要があります。選択された ID が無効でも実行自体は成功する可能性がありますが、SDK は警告をログに記録し、その実行をメモリ生成用に保存しません。たとえば、`SQLiteSession("team:42")` と `RunConfig(group_id="team-42")` を渡した場合、SDK は `team:42` を選択し、`team-42` にはフォールバックしません。

大文字と小文字を区別しないストレージでは、`team-A` と `team-a` のような ID によって、`sessions_dir` 内のトランスクリプトが混在したり、`memories_dir` 内の抽出済みメモリが上書きされたりする可能性があります。新しいセッションでは、小文字の UUID など、一意で不透明な ID を各会話に割り当て、ターン間で再利用できます。既存の SQLite セッション ID を変更すると、別の履歴が選択されます。

## エージェントごとにメモリを分離するための異なるレイアウトの使用 {#use-different-layouts-to-isolate-memory-for-different-agents}

フェーズ 2 では、トランスクリプトが別々であっても、同じレイアウトを共有する会話間の教訓が統合されます。エージェントのグループ間でメモリを分離するには、`MemoryLayoutConfig` を使用して、各グループの `sessions_dir` と `memories_dir` の両方に個別の物理ディレクトリを指定します。それらのファイルを読み書きできる対象を制御するには、ワークスペースの権限を個別に設定します。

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

これにより、GTM 分析がエンジニアリングのバグ修正用メモリへ統合されることを防ぎ、その逆も防止できます。