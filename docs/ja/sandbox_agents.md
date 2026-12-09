---
search:
  exclude: true
---
# クイックスタート

最新のエージェントは、ファイルシステム内の実ファイルを操作できる場合に最も効果的に機能します。Agents SDK の **サンドボックスエージェント** は、大規模なドキュメントセットの検索、ファイルの編集、コマンドの実行、成果物の生成、保存されたサンドボックス状態からの作業再開が可能な永続的ワークスペースをモデルに提供します。

SDK は、ファイルのステージング、ファイルシステムツール、シェルアクセス、サンドボックスのライフサイクル、スナップショット、プロバイダー固有の連携を自分で組み合わせることなく、この実行基盤を提供します。通常の `Agent` と `Runner` のフローを維持したまま、ワークスペース用の `Manifest`、サンドボックスネイティブツール用の機能、作業の実行場所を指定する `SandboxRunConfig` を追加します。

## 前提条件 {#prerequisites}

- Python 3.10 以降
- OpenAI Agents SDK の基本的な知識
- サンドボックスクライアント。信頼できるローカル開発では、`UnixLocalSandboxClient` から始めます。

## インストール {#installation}

SDK をまだインストールしていない場合:

```bash
pip install openai-agents
```

Docker ベースのサンドボックスの場合:

```bash
pip install "openai-agents[docker]"
```

## ローカルサンドボックスエージェントの作成 {#create-a-local-sandbox-agent}

この例では、ローカルリポジトリを `repo/` 以下にステージングし、ローカルスキルを遅延読み込みして、実行時に Runner が Unix ローカルのサンドボックスセッションを作成するようにします。

!!! warning "ローカルコマンドによるホスト権限の使用"

    Linux では、`UnixLocalSandboxClient` はコマンドに対して OS レベルの制限を追加しません。macOS では、`sandbox-exec` を通じてファイルシステムの制限を適用しますが、ネットワーク分離は提供しません。この例は、信頼できるローカル開発、または外部で隔離された環境内で使用してください。信頼できない入力の影響を受けるコマンドなど、信頼できないコマンドについては、適切に構成された Docker サンドボックスまたはホステッドサンドボックスを選択するか、外部の隔離機構を用意してください。[Unix ローカル実行の制限](sandbox/clients.md#decision-guide)を参照してください。

```python
import asyncio
from pathlib import Path

from agents import Runner
from agents.run import RunConfig
from agents.sandbox import Manifest, SandboxAgent, SandboxRunConfig
from agents.sandbox.capabilities import Capabilities, LocalDirLazySkillSource, Skills
from agents.sandbox.entries import LocalDir
from agents.sandbox.sandboxes.unix_local import UnixLocalSandboxClient

EXAMPLE_DIR = Path(__file__).resolve().parent
HOST_REPO_DIR = EXAMPLE_DIR / "repo"
HOST_SKILLS_DIR = EXAMPLE_DIR / "skills"


def build_agent(model: str) -> SandboxAgent[None]:
    return SandboxAgent(
        name="Sandbox engineer",
        model=model,
        instructions=(
            "Read `repo/task.md` before editing files. Stay grounded in the repository, preserve "
            "existing behavior, and mention the exact verification command you ran. "
            "If you edit files with apply_patch, paths are relative to the sandbox workspace root."
        ),
        default_manifest=Manifest(
            entries={
                "repo": LocalDir(src=HOST_REPO_DIR),
            }
        ),
        capabilities=Capabilities.default()
        + [
            Skills(
                lazy_from=LocalDirLazySkillSource(
                    # This is a host path read by the SDK process.
                    # Requested skills are copied into `skills_path` in the sandbox.
                    source=LocalDir(src=HOST_SKILLS_DIR),
                )
            ),
        ],
    )


async def main() -> None:
    result = await Runner.run(
        build_agent("gpt-6.2-sol"),
        "Open `repo/task.md`, fix the issue, run the targeted test, and summarize the change.",
        run_config=RunConfig(
            sandbox=SandboxRunConfig(client=UnixLocalSandboxClient()),
            workflow_name="Sandbox coding example",
        ),
    )
    print(result.final_output)


if __name__ == "__main__":
    asyncio.run(main())
```

[examples/sandbox/docs/coding_task.py](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/docs/coding_task.py)を参照してください。このコード例では、シェルベースの小さなリポジトリを使用しているため、Unix ローカル実行間で決定論的に検証できます。

## 主な選択項目 {#key-choices}

基本的な実行が機能した後、多くの場合に次に検討する項目は次のとおりです。

- `default_manifest`: 新しいサンドボックスセッションで使用するファイル、リポジトリ、ディレクトリ、マウント
- `instructions`: 複数のプロンプトに適用する短いワークフロールール
- `base_instructions`: SDK のサンドボックスプロンプトを置き換えるための高度なエスケープハッチ
- `capabilities`: ファイルシステムの編集や画像検査、シェル、スキル、メモリ、SDK のコンパクション機構などのサンドボックスネイティブツール
- `run_as`: モデル向けツールを実行するサンドボックスのユーザーアカウント
- `SandboxRunConfig.client`: サンドボックスのバックエンド
- `SandboxRunConfig.session`、`session_state`、または `snapshot`: 後続の実行で以前の作業に再接続する方法

## 次のステップ {#where-to-go-next}

- [概念](sandbox/guide.md): マニフェスト、機能、権限、スナップショット、実行設定、構成パターンについて説明します。
- [サンドボックスクライアント](sandbox/clients.md): Unix ローカル、Docker、ホステッドプロバイダー、マウント戦略を選択します。
- [エージェントメモリ](sandbox/memory.md): 以前のサンドボックス実行から得た知見を保持して再利用します。

シェルアクセスをときどき使用するツールの 1 つとして利用するだけの場合は、[ツールガイド](tools.md)のホステッドシェルから始めてください。ワークスペースの分離、サンドボックスクライアントの選択、サンドボックスセッションの再開動作が設計の一部となる場合は、サンドボックスエージェントを使用してください。