---
search:
  exclude: true
---
# エージェントのメモリ

メモリを使うと、今後のサンドボックスエージェントの実行で、過去の実行から得た知見を活用できます。これは、メッセージ履歴を保存する SDK の会話用 [`Session`](../sessions/index.md) メモリとは別のものです。メモリは、過去の実行から得た知見をまとめ、サンドボックスのワークスペース内のファイルに保存します。

メモリは、今後の実行で次の 3 種類のコストを削減できます。

1. エージェントのコスト: あるワークフローの完了に時間がかかった場合でも、次回の実行では調査の手間を減らせます。これにより、トークン使用量や完了までの時間を削減できます。
2. ユーザーのコスト: ユーザーがエージェントの対応を訂正したり、好みを伝えたりした場合、今後の実行ではそのフィードバックを覚えておくことができます。これにより、人が介入する必要性を減らせます。
3. コンテキストのコスト: エージェントが以前に完了したタスクをもとに作業を進めたいとき、ユーザーは以前のスレッドを探したり、背景情報をすべて入力し直したりする必要がありません。その分、タスクの説明を短くできます。

バグを修正してメモリを生成し、スナップショットから再開して、そのメモリを後続の検証実行で活用する一連の流れを、2 回の実行で示したコード例については、[examples/sandbox/memory.py](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/memory.py) を参照してください。異なるメモリレイアウトを使用する、複数ターン・複数エージェントのコード例については、[examples/sandbox/memory_multi_agent_multiturn.py](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/memory_multi_agent_multiturn.py) を参照してください。

## メモリの有効化 {#enable-memory}

サンドボックスエージェントの機能として `Memory()` を追加します。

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

読み取りが有効な場合、`Memory()` には `Shell()` が必要です。これにより、挿入された要約だけでは不十分なときに、エージェントはメモリファイルを読み取ったり検索したりできます。メモリの実行中の更新が有効な場合 (デフォルトで有効) は、`Filesystem()` も必要です。これにより、エージェントは古くなったメモリを見つけたときや、ユーザーから更新を求められたときに、`memories/MEMORY.md` を更新できます。

デフォルトでは、メモリの成果物はサンドボックスのワークスペース内の `memories/` 配下に保存されます。後続の実行で再利用するには、稼働中の同じサンドボックスセッションを維持するか、永続化されたセッション状態またはスナップショットから再開して、設定済みのメモリディレクトリ全体を保持し、再利用してください。新しく作成した空のサンドボックスでは、メモリも空です。

`Memory()` は、メモリの読み取りと生成の両方を有効にします。メモリを読み取るだけで新たに生成する必要がないエージェントには、`Memory(generate=None)` を使用します。たとえば、内部エージェント、サブエージェント、チェック用エージェント、単発のツール用エージェントなどの実行から有用な情報があまり得られない場合です。後で使うためにメモリを生成したいものの、今回の実行には既存のメモリを反映させたくない場合は、`Memory(read=None)` を使用します。

## メモリの読み取り {#read-memory}

メモリは、必要に応じて段階的に読み取られます。実行の開始時に、SDK は、広く役立つヒント、ユーザーの好み、利用可能なメモリをまとめた短い要約 (`memory_summary.md`) を、エージェントの開発者プロンプトに挿入します。これにより、エージェントは過去の作業が今回のタスクに関係するかどうかを判断できます。

過去の作業が関係しそうな場合、エージェントは設定済みのメモリインデックス (`memories_dir` 配下の `MEMORY.md`) を、現在のタスクのキーワードで検索します。タスクにさらに詳しい情報が必要な場合にのみ、設定済みの `rollout_summaries/` ディレクトリ内にある対応する過去のロールアウトの要約を開きます。

メモリは古くなることがあります。エージェントは、メモリをあくまで参考情報として扱い、現在の環境を優先するよう指示されています。メモリの読み取りでは、デフォルトで `live_update` が有効です。そのため、エージェントは古くなったメモリを見つけた場合、同じ実行中に設定済みの `MEMORY.md` を更新できます。レイテンシーを重視する場合など、実行中にメモリを読み取っても変更はしないようにするには、実行中の更新を無効にしてください。

## メモリの生成 {#generate-memory}

実行が完了すると、サンドボックスのランタイムは、その実行の内容を会話ファイルに追記します。蓄積された会話ファイルは、サンドボックスセッションの終了時に処理されます。

メモリの生成には 2 つのフェーズがあります。

1. フェーズ 1: 会話からの抽出。メモリ生成モデルは、蓄積された会話ファイルを 1 つ処理し、会話の要約を生成します。システム、開発者、推論の内容は除外されます。会話が長すぎる場合は、冒頭と末尾を残し、コンテキストウィンドウに収まるように切り詰められます。また、フェーズ 2 で統合できるよう、会話から要点を抜き出した短いメモを、未加工のメモリとして生成します。
2. フェーズ 2: レイアウト単位での統合。統合エージェントは、1 つのメモリレイアウトに属する未加工のメモリを読み取り、追加の根拠が必要な場合は会話の要約を開きます。そこからパターンを抽出し、`MEMORY.md` と `memory_summary.md` にまとめます。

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

`extra_prompt` を使用して、ユースケースで重視する情報をメモリ生成モデルに指定できます。たとえば、GTM エージェントでは、顧客や企業の詳細情報を指定できます。

メモリレイアウトごとに、フェーズ 2 は更新日時が新しい会話から未加工のメモリを選びます。`max_raw_memories_for_consolidation` は、フェーズ 2 が `raw_memories.md` に含める未加工のメモリの件数を制限します (デフォルトは 256 件)。この制限によって、個々の未加工のメモリファイルや会話の要約が削除されることはありません。

## 複数ターンの会話 {#multi-turn-conversations}

複数ターンのサンドボックスチャットでは、SDK の通常の `Session` と、稼働中の同じサンドボックスセッションを使用します。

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

どちらの実行にも同じ SDK の会話セッション (`session=conversation_session`) を渡すため、両方の実行で同じ `session.session_id` が使われます。その結果、両方の実行の内容が 1 つのメモリ用会話ファイルに追記されます。これは、稼働中のワークスペースを識別するサンドボックスの `sandbox` とは異なります。サンドボックスの識別子は、メモリの会話 ID としては使われません。フェーズ 1 はサンドボックスセッションの終了時に蓄積された会話を読み取るため、2 つのターンを個別に処理するのではなく、やり取り全体からメモリを抽出できます。

複数の実行を 1 つのメモリ用会話にまとめるには、ターンをまたいで同じ ID を使います。SDK は、`Runner.run(...)` に渡した `conversation_id`、`session.session_id`、`RunConfig.group_id` の順に確認します。各値の前後の空白を取り除き、最初に見つかった空でない値をロールアウト ID として使用します。該当する値がなければ、実行ごとに新しい ID を生成します。

SDK は、会話記録のファイル名 `<rollout-id>.jsonl` にロールアウト ID を使用します。ID は 1～128 文字の ASCII 文字列で、先頭は英字または数字とし、使用できる文字は英字、数字、`.`、`_`、`-` のみです。選ばれた ID が無効でも実行自体は成功し得ますが、SDK は警告をログに記録し、その実行の内容をメモリ生成用に保存しません。たとえば、`SQLiteSession("team:42")` と `RunConfig(group_id="team-42")` を渡すと、SDK は `team:42` を選択し、`team-42` にはフォールバックしません。

大文字と小文字を区別しないストレージでは、`team-A` と `team-a` のような ID を使うと、`sessions_dir` 内で会話記録が混ざったり、`memories_dir` 内で抽出済みのメモリが上書きされたりすることがあります。新しいセッションでは、会話ごとに小文字の UUID など、一意で意味を持たない ID を割り当て、ターンをまたいで再利用できます。既存の SQLite セッションの ID を変更すると、別の履歴が選択されます。

## レイアウトによるエージェント間のメモリの分離 {#use-different-layouts-to-isolate-memory-for-different-agents}

フェーズ 2 では、会話記録が別々でも、同じレイアウトを共有する会話から得た知見が統合されます。エージェントのグループ間でメモリを分離するには、`MemoryLayoutConfig` を使用し、`sessions_dir` と `memories_dir` の両方について、各グループに物理的に別のディレクトリを割り当てます。これらのファイルを読み書きできるユーザーを制御するには、ワークスペースの権限を別途設定してください。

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

これにより、GTM 分析の内容がエンジニアリングのバグ修正用メモリに統合されることも、その逆も防げます。