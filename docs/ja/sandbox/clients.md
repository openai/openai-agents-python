---
search:
  exclude: true
---
# サンドボックスクライアント

このページでは、サンドボックスでの処理をどこで実行するかを選びます。ほとんどの場合、`SandboxAgent` の定義はそのままに、[`SandboxRunConfig`][agents.run_config.SandboxRunConfig] でサンドボックスクライアントとクライアント固有のオプションを変更します。

## 選択ガイド {#decision-guide}

<div class="sandbox-nowrap-first-column-table" markdown="1">

| 目的 | 最初に試す選択肢 | 理由 |
| --- | --- | --- |
| macOS または Linux での信頼できるローカル開発 | `UnixLocalSandboxClient` | 追加インストールは不要で、コマンドはローカルホストのプロセスとして実行されます。 |
| 基本的なコンテナ分離 | `DockerSandboxClient` | 指定したイメージを使い、Docker コンテナ内で処理を実行します。 |
| ホスト環境での実行、または本番環境に近い分離 | ホスト型サンドボックスクライアント | ワークスペースの境界をプロバイダー管理の環境に移します。 |

</div>

!!! warning "Unix-local の実行上の制約"

    `UnixLocalSandboxClient` はコマンドをローカルホストのプロセスとして実行します。Linux では、このバックエンドは OS レベルの隔離を追加しません。コマンドは、ホストプロセスの権限と外部の隔離機構が許す範囲で、ファイルやネットワークリソースにアクセスできます。ワークスペースディレクトリ、`HOME`、`cwd` では、そのアクセスは制限されません。

    macOS では、このバックエンドは `sandbox-exec` を使ってファイルシステムへのアクセスを制限します。この制限はネットワークを分離するものではなく、コンテナと同等の境界を提供するものでもありません。

    コマンドのタイムアウトを 30 秒に設定するには、`await session.exec(command, timeout=30)` を使用します。タイムアウトに達すると、Unix-local はコマンドのプロセスグループの停止を試み、`ExecTimeoutError` を発生させます。コードや `asyncio.wait_for()` が先に呼び出しをキャンセルすると、コマンドが実行を続け、ファイルを変更し続ける可能性があります。

    Unix-local は、信頼できるローカル開発や、外部の仕組みで隔離された環境で使用してください。信頼できない入力の影響を受けるコマンドなど、信頼できないコマンドには、適切に構成した Docker またはホスト型サンドボックスを選ぶか、外部の隔離機構を用意してください。ワークロードに合わせて、選択した環境の権限、マウント、認証情報、ネットワークアクセスを確認してください。

## ローカルクライアント {#local-clients}

ほとんどのユーザーは、次の 2 つのサンドボックスクライアントのいずれかから始めるとよいでしょう。

<div class="sandbox-nowrap-first-column-table" markdown="1">

| クライアント | インストール | 選択の目安 | コード例 |
| --- | --- | --- | --- |
| `UnixLocalSandboxClient` | 不要 | macOS や Linux での信頼できるローカル開発、または外部の仕組みで隔離された環境での実行に適しています。 | [Unix-local の入門コード例](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/unix_local_runner.py) |
| `DockerSandboxClient` | `openai-agents[docker]` | コンテナ分離が必要な場合や、特定のイメージを使って対象環境をローカルに再現したい場合に適しています。 | [Docker の入門コード例](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/docker/docker_runner.py) |

</div>

Unix-local は、コンテナを使わずにローカルワークスペースを提供します。バックエンドが提供する分離境界が必要な場合や、別の環境と同じイメージを使いたい場合は、Docker またはホスト型プロバイダーを選択してください。

`SandboxPathGrant.host_path` は Docker 専用で、ホスト上のパスをコンテナ内の別の POSIX パスにマッピングします。Unix-local では、付与元と付与先が同じパスである場合に限り、アクセスを許可できます。詳細は、[マニフェストでのパスへのアクセス許可](guide.md#manifest)を参照してください。

### Unix-local セッションでのホスト環境変数の継承制限 {#limit-host-environment-inheritance-for-unix-local-sessions}

デフォルトでは、`UnixLocalSandboxClient` は、コマンドごとにホストプロセスの環境変数をすべて引き継ぎます。ホストの変数を必要最小限の許可リストに絞って渡すには、`inherit_host_environment=False` を設定します。

```python
from agents.sandbox.sandboxes.unix_local import UnixLocalSandboxClient

client = UnixLocalSandboxClient(
    inherit_host_environment=False,
    host_environment_allowlist={"PATH", "LANG", "SSL_CERT_FILE"},
)
```

`inherit_host_environment=False` で `host_environment_allowlist` を省略すると、SDK は `PATH`、`LANG`、`LC_ALL`、`LC_COLLATE`、`LC_CTYPE`、`LC_MESSAGES`、`LC_MONETARY`、`LC_NUMERIC`、`LC_TIME`、`TZ`、`TERM`、`TMPDIR`、`SSL_CERT_FILE`、`SSL_CERT_DIR`、`REQUESTS_CA_BUNDLE`、`NODE_EXTRA_CA_CERTS`、`UV_PYTHON`、`NO_COLOR`、`FORCE_COLOR`、`CI` を許可します。デフォルトの許可リストを置き換えるには、独自のコレクションを渡します。カスタムの許可リストを使うには、`inherit_host_environment=False` が必要です。

`Manifest.environment` の値は、ホストの環境変数をフィルタリングした後に適用され、継承した値を上書きします。Unix-local のコマンドには、ワークスペースのルートが常に `HOME` として渡されます。継承ポリシーはシリアライズされたセッション状態ではなく、現在のクライアントに属します。そのため、`create(...)` と `resume(...)` では、それぞれの操作を実行するクライアントのポリシーが適用されます。

このオプションで制限されるのは継承する環境変数だけで、OS レベルの隔離は追加されません。上記の Unix-local の実行上の制約は引き続き適用されます。

Unix-local から Docker に切り替えるには、エージェントの定義はそのままに、実行設定だけを変更します。

```python
from docker import from_env as docker_from_env

from agents.run import RunConfig
from agents.sandbox import SandboxRunConfig
from agents.sandbox.sandboxes.docker import DockerSandboxClient, DockerSandboxClientOptions

run_config = RunConfig(
    sandbox=SandboxRunConfig(
        client=DockerSandboxClient(docker_from_env()),
        options=DockerSandboxClientOptions(image="python:3.14-slim"),
    ),
)
```

コンテナ分離が必要な場合や、別の環境と同じサンドボックスイメージを使いたい場合に、この方法を使用します。[examples/sandbox/docker/docker_runner.py](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/docker/docker_runner.py) を参照してください。

### Windows で Docker コマンドの出力が空になる場合 {#empty-docker-command-output-on-windows}

Windows では、名前付きパイプを介して Docker に接続すると、コマンドが実行されていても `pty_exec_start(tty=False)` の出力が空になることがあります。組み込みのサンドボックスシェルはこの接続方式を使用します。コマンドを再試行する前に、ファイルの変更など、実行の影響がないか確認してください。

アプリケーションが指定した短い非対話型コマンドを実行する場合は、エージェント用に準備済みの既存の Docker セッションで `session.exec()` を呼び出します。エージェントの `run_as` ID を渡してください。たとえば、次の固定コマンドは、セッションのワークスペースルートを出力します。

```python
result = await session.exec("pwd", shell=False, user=agent.run_as)
print(result.stdout, result.stderr, result.exit_code)
```

`session.exec()` を直接呼び出すと、セッションのワークスペースルートが使われます。このルートは、シェルツールの作業ディレクトリとは異なる場合があります。直接呼び出しには、ツールの承認や出力制限が適用されません。アプリケーションが選択し、実行を許可したコマンドだけを実行してください。

### Docker のネットワーク無効化 {#disable-docker-networking}

Docker サンドボックスからのネットワークアクセスを禁止する必要がある場合は、`network_mode="none"` を設定します。

```python
options = DockerSandboxClientOptions(
    image="python:3.14-slim",
    network_mode="none",
)
```

明示的に指定できるネットワークモードは `"none"` だけです。Docker のデフォルト動作を維持するには、`network_mode` を省略します。ネットワークを無効にしたサンドボックスではポートを公開できません。そのため、`network_mode="none"` と空でない `exposed_ports` タプルを組み合わせると、オプションの検証時にエラーになります。この設定はサンドボックスのセッション状態に保存され、その状態からセッションを再開する際に SDK が代替コンテナを作成する必要があれば、再適用されます。

### Docker コンテナへのラベル付け {#label-docker-containers}

サンドボックスセッション用に作成される Docker コンテナをアプリケーションで識別または管理する必要がある場合は、`labels` を設定します。

```python
options = DockerSandboxClientOptions(
    image="python:3.14-slim",
    labels={
        "com.example.owner": "agents-sdk",
        "com.example.environment": "development",
    },
)
```

SDK はコンテナの作成時にこれらのキーと値のペアを Docker に渡し、[`DockerSandboxSessionState`][agents.sandbox.sandboxes.docker.DockerSandboxSessionState] に保存します。再開したセッションが既存のコンテナに再接続するとき、SDK は保存済みのすべてのラベルが期待どおりの値を保持していることを確認し、一致しない場合は `ValueError` を発生させます。保存された状態から代替コンテナを作成する場合は、保存済みのラベルを再適用します。

## マウントとリモートストレージ {#mounts-and-remote-storage}

マウントエントリは公開するストレージを定義し、マウントストラテジーはサンドボックスバックエンドがそのストレージを接続する方法を定義します。組み込みのマウントエントリと汎用ストラテジーは、`agents.sandbox.entries` からインポートします。ホスト型プロバイダー固有のストラテジーは、`agents.extensions.sandbox` またはプロバイダー固有の拡張パッケージから利用できます。

共通のマウントオプション:

- `mount_path`: サンドボックス内でストレージが表示される場所です。相対パスはマニフェストのルートを基準に解決され、絶対パスはそのまま使用されます。
- `read_only`: デフォルトは `True` です。サンドボックスからマウント先のストレージに書き戻す必要がある場合にのみ、`False` を設定します。
- `mount_strategy`: 必須です。マウントエントリとサンドボックスバックエンドの両方に対応するストラテジーを使用してください。

マウントは、ワークスペース内の一時的なエントリとして扱われます。スナップショットの作成や永続化の処理では、マウントされたリモートストレージを保存先のワークスペースにコピーせず、マウントされたパスを切り離すかスキップします。

<div class="sandbox-nowrap-first-column-table" markdown="1">

| ストラテジーまたはパターン | 選択の目安 | 備考 |
| --- | --- | --- |
| `InContainerMountStrategy(pattern=RcloneMountPattern(...))` | 互換性のある Docker 以外のサンドボックスで `rclone` を実行できる場合に使用します。 | S3、GCS、R2、Azure Blob、Box に対応します。`RcloneMountPattern` は `fuse` モードまたは `nfs` モードで実行できます。 |
| `InContainerMountStrategy(pattern=MountpointMountPattern(...))` | 互換性のある Docker 以外のサンドボックスに `mount-s3` があり、Mountpoint 方式で S3 または S3 互換ストレージにアクセスする必要がある場合に使用します。 | `S3Mount` と `GCSMount` に対応します。 |
| `InContainerMountStrategy(pattern=FuseMountPattern(...))` | 互換性のある Docker 以外のサンドボックスに `blobfuse2` があり、FUSE に対応している場合に使用します。 | `AzureBlobMount` に対応します。 |
| `InContainerMountStrategy(pattern=S3FilesMountPattern(...))` | 互換性のある Docker 以外のサンドボックスに `mount.s3files` があり、既存の S3 Files マウントターゲットに到達できる場合に使用します。 | `S3FilesMount` に対応します。 |
| `DockerVolumeMountStrategy(driver=...)` | コンテナの起動前に `DockerSandboxClient` でボリュームドライバーを使ったマウントを接続する場合に使用します。 | このストラテジーに対応する組み込みのサンドボックスバックエンドは Docker だけです。`rclone` ドライバーは `S3Mount`、`GCSMount`、`R2Mount`、`AzureBlobMount`、`BoxMount` に対応します。`mountpoint` ドライバーは `S3Mount` と `GCSMount` に対応します。 |

</div>

### Docker ストレージマウントの移行 {#upgrade-docker-storage-mounts}

v0.25.0 で Docker と `InContainerMountStrategy` を併用していた場合は、次のセッションを作成する前に、アプリケーションのマウント設定を更新してください。`DockerSandboxClient` は、読み取り専用のマウントであっても、セッションの作成時と再開時の両方でこのストラテジーを拒否します。SDK はセッションを再開するとき、保存済みのサンドボックス状態に含まれるマウントエントリを使用します。マウントストラテジーを変更するには、更新したマニフェストで新しいセッションを作成してください。

1. `SandboxRunConfig.manifest` または `SandboxAgent.default_manifest` が使用する、アプリケーション管理のマニフェストを更新します。Docker がストレージにアクセスする方法に合ったオプションを選択してください。
    - **Docker ボリュームドライバー**: エントリの `mount_strategy` を `DockerVolumeMountStrategy` に置き換え、互換性のあるボリュームドライバーと、そのドライバーからストレージへのアクセスを Docker デーモンに設定します。エントリの `mount_path` と `read_only` の設定は維持してください。以前のヘルパー方式で指定していたストレージ設定は、対応するマウントエントリのフィールドまたは `DockerVolumeMountStrategy.driver_options` に移します。たとえば、`MountpointMountPattern.options` でバケットのプレフィックスを設定していた場合は、引き続きサンドボックスからバケット内の同じ範囲を参照できるよう、そのプレフィックスを引き継ぎます。
    - **ホストマウント**: S3 Files やその他のアプリケーション管理ストレージの場合は、信頼できるホストパスへのアクセス許可を使用します。サンドボックスを起動する前に、アプリケーションまたは管理者が、Docker デーモンを実行するマシンにストレージをマウントします。以前のマウントエントリを削除し、信頼できるアプリケーション設定から `SandboxPathGrant` を `Manifest.extra_path_grants` に追加します。`host_path` には Docker ホスト上のマウントの絶対パスを設定します。`path` にはコンテナ内の絶対 POSIX パスを設定します。マウント先はワークスペースルートの外部にあり、かつルートのどの祖先パスとも一致しない必要があります。たとえば、ワークスペースルートが `/workspace` の場合は、`/mnt/data` を使用します。サンドボックスに読み取りアクセスだけが必要な場合は、`read_only=True` を設定します。エージェントへの指示と、以前のマウント先を参照するアプリケーション内のパスを更新してください。詳細は、[マニフェストでのパスへのアクセス許可](guide.md#manifest)を参照してください。
2. 更新したマニフェストで新しいセッションを作成します。クライアントを直接使う場合は、マニフェストを `DockerSandboxClient.create()` に渡します。ランナーを使う場合は、Docker クライアントで新しい実行を開始し、以前の `session` と `session_state`、および以前のサンドボックスセッション状態を含む `RunState` は指定しないでください。保存済みのワークスペースファイルを新しいコンテナに復元するには、[ワークスペースのスナップショット](guide.md#start-from-a-snapshot)を使用します。新しいセッションのマウントとアクセス許可には、更新したマニフェストの設定が使われます。

## 対応ホスト型プラットフォーム {#supported-hosted-platforms}

ホスト環境が必要な場合も、通常は `SandboxAgent` の定義をそのまま使い、[`SandboxRunConfig`][agents.run_config.SandboxRunConfig] でサンドボックスクライアントだけを変更します。

このリポジトリのチェックアウトではなく、公開されている SDK を使う場合は、対応するパッケージの extra を指定してサンドボックスクライアントの依存関係をインストールしてください。

プロバイダーごとのセットアップ手順と、リポジトリに含まれる拡張機能のコード例へのリンクについては、[examples/sandbox/extensions/README.md](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/README.md) を参照してください。

<div class="sandbox-nowrap-first-column-table" markdown="1">

| クライアント | インストール | コード例 |
| --- | --- | --- |
| `BlaxelSandboxClient` | `openai-agents[blaxel]` | [Blaxel ランナー](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/blaxel_runner.py) |
| `CloudflareSandboxClient` | `openai-agents[cloudflare]` | [Cloudflare ランナー](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/cloudflare_runner.py) |
| `DatabricksSandboxClient` | `databricks-openai[sandbox]` | [Databricks ランナー](https://github.com/databricks/databricks-ai-bridge/blob/main/integrations/openai/examples/sandbox_runner.py) |
| `DaytonaSandboxClient` | `openai-agents[daytona]` | [Daytona ランナー](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/daytona/daytona_runner.py) |
| `E2BSandboxClient` | `openai-agents[e2b]` | [E2B ランナー](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/e2b_runner.py) |
| `ModalSandboxClient` | `openai-agents[modal]` | [Modal ランナー](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/modal_runner.py) |
| `VercelSandboxClient` | `openai-agents[vercel]` | [Vercel ランナー](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/vercel_runner.py) |

</div>

### Modal サンドボックスのリソース設定 {#size-modal-sandboxes}

新しい Modal サンドボックスのリソースをリクエストするには、`ModalSandboxClientOptions.cpu` と `ModalSandboxClientOptions.memory` を使用します。値を 1 つ指定すると、その量をリクエストします。2 要素の `(request, limit)` タプルを指定すると、1 番目の要素がリクエスト値、2 番目の要素が上限値になります。メモリの単位は MiB です。

```python
from agents.extensions.sandbox import ModalSandboxClientOptions

options = ModalSandboxClientOptions(
    app_name="agents-sandbox",
    cpu=(1.0, 4.0),
    memory=(2048, 8192),
)
```

`cpu`、`memory`、またはその両方を `None` のままにすると、省略したリソースにはそれぞれ Modal のデフォルト値が使われます。選択した値はサンドボックスのセッション状態に保存されるため、代替サンドボックスでも同じリソース設定が使用されます。

ホスト型サンドボックスクライアントには、プロバイダー固有のマウントストラテジーが用意されています。ストレージプロバイダーに最適なバックエンドとマウントストラテジーを選んでください。

<div class="sandbox-nowrap-first-column-table" markdown="1">

| バックエンド | マウントに関する注意事項 |
| --- | --- |
| Docker | 対応するストレージエントリには `DockerVolumeMountStrategy` を使用します。Docker ホストにマウント済みのストレージには、[信頼できるホストパスへのアクセス許可](#upgrade-docker-storage-mounts)を使用します。 |
| `ModalSandboxClient` | `ModalCloudBucketMountStrategy` を `S3Mount`、`R2Mount`、または HMAC で認証された `GCSMount` と組み合わせて、クラウドバケットをマウントできます。インライン認証情報または名前付きの Modal Secret を使用できます。 |
| `CloudflareSandboxClient` | `CloudflareBucketMountStrategy` を `S3Mount`、`R2Mount`、または HMAC で認証された `GCSMount` と組み合わせて、バケットをマウントできます。 |
| `BlaxelSandboxClient` | `BlaxelCloudBucketMountStrategy` を `S3Mount`、`R2Mount`、または `GCSMount` エントリと組み合わせて、クラウドバケットをマウントできます。また、`BlaxelDriveMount` と `BlaxelDriveMountStrategy` を使った永続的な Blaxel Drives にも対応しています。どちらも `agents.extensions.sandbox.blaxel` から利用できます。 |
| `DaytonaSandboxClient` | `DaytonaCloudBucketMountStrategy` を使用して、`rclone` 経由でクラウドストレージをマウントできます。`S3Mount`、`GCSMount`、`R2Mount`、`AzureBlobMount`、`BoxMount` と組み合わせて使用します。 |
| `E2BSandboxClient` | `E2BCloudBucketMountStrategy` を使用して、`rclone` 経由でクラウドストレージをマウントできます。`S3Mount`、`GCSMount`、`R2Mount`、`AzureBlobMount`、`BoxMount` と組み合わせて使用します。 |
| `VercelSandboxClient` | `VercelCloudBucketMountStrategy` と `S3Mount` エントリを組み合わせると、セッション作成時に限り、S3 バケットや S3 互換バケットをマウントできます。マウントしたセッションは再開できません。インライン認証情報を使用するには `allow_s3_credential_exposure=True` が必要です。 |
| `DatabricksSandboxClient` | クラウドストレージは Unity Catalog Volumes 経由でマウントできます。対応先は [AWS](https://docs.databricks.com/aws/en/connect/unity-catalog/cloud-storage/)、[Azure](https://learn.microsoft.com/en-us/azure/databricks/connect/unity-catalog/cloud-storage/)、[GCP](https://docs.databricks.com/gcp/en/connect/unity-catalog/cloud-storage/)、[Cloudflare R2](https://docs.databricks.com/aws/en/connect/unity-catalog/cloud-storage/external-locations-r2) です。SDK のマウントストラテジーを明示的に指定する必要はありません。 |

</div>

マウントの表は、各バックエンドが扱えるストレージの種類を示しています。チェックマークが付いていても、モデルが制御するサンドボックス内で実行されるマウントヘルパーに対する認証情報の境界が解除されるわけではなく、すべてのストラテジーが認証情報なしで動作するわけでもありません。Agents SDKは、選択したヘルパーが保護対象の権限なしで動作できる場合に限り、明示的な了承なしでコンテナ内マウントを受け入れます。マウントに保護対象の権限が必要な場合、信頼できるアプリケーションコードが対象のマウントパスを正確に指定して、その権限を公開することを明示的に了承しない限り、サンドボックスやマウントヘルパーを起動する前にマウントを拒否します。

コンテナ内マウントに対応するバックエンドで、認証情報なしで `rclone` をマウントできるのは、S3、GCS、R2、Azure Blob に限られます。コンテナ内で Box をマウントするには、非対話型の認証ソースと、そのソースに対応する明示的な了承が必要です。`FuseMountPattern` には、広範な権限の公開に対する明示的な了承が必要です。これは、インライン認証情報が設定されていなくても、`blobfuse2` が実行環境から利用できる Azure の権限を検出するためです。同様に、`S3FilesMountPattern` にも広範な権限の公開に対する明示的な了承が必要です。これは、`mount.s3files` が実行環境から利用できる IAM 権限を使用するためです。

`"data"` という名前のマウントエントリでは、設定した権限に対応する了承操作から返された `Manifest` のコピーを保持してください。

```python
# Mount-scoped values such as inline access keys.
manifest = manifest.with_in_container_mount_credential_exposure_acknowledged("data")

# Broader authority such as managed or workload identity and external credential files.
manifest = manifest.with_in_container_mount_broad_credential_exposure_acknowledged("data")
```

了承が必要なマウントパスをすべて正確に指定してください。両方の種類の権限を使用するマウントには、両方の了承が必要です。了承は実行時にのみ有効で、シリアライズされません。了承するとヘルパーが認証情報を受け取れるようになりますが、その認証情報の使用がマウント先のパスに限定されるわけではありません。利用できる場合は外部またはプロバイダーネイティブのストラテジーを優先し、それ以外の場合は、サンドボックスにスコープを限定した短期間有効な最小権限の認証情報を使用してください。

`VercelSandboxClientOptions(allow_s3_credential_exposure=True)` は、マウントにスコープを限定したインライン認証情報を使う、作成時の Vercel S3 マウントの互換性オプションとして引き続き利用できます。認証情報に基づく広範な権限の使用を許可するものではありません。

次の表は、各バックエンドで直接マウントできるリモートストレージエントリをまとめたものです。

<div class="sandbox-nowrap-first-column-table" markdown="1">

| バックエンド | AWS S3 | Cloudflare R2 | GCS | Azure Blob Storage | Box | S3 Files |
| --- | --- | --- | --- | --- | --- | --- |
| Docker | ✓ | ✓ | ✓ | ✓ | ✓ | - |
| `ModalSandboxClient` | ✓ | ✓ | ✓ | - | - | - |
| `CloudflareSandboxClient` | ✓ | ✓ | ✓ | - | - | - |
| `BlaxelSandboxClient` | ✓ | ✓ | ✓ | - | - | - |
| `DaytonaSandboxClient` | ✓ | ✓ | ✓ | ✓ | ✓ | - |
| `E2BSandboxClient` | ✓ | ✓ | ✓ | ✓ | ✓ | - |
| `VercelSandboxClient` | ✓ | - | - | - | - | - |
| `DatabricksSandboxClient` | ✓ | ✓ | ✓ | - | - | - |

</div>

Databricks サンドボックスは、[ADLS Gen2](https://learn.microsoft.com/en-us/azure/databricks/connect/unity-catalog/cloud-storage/external-locations-adls) の Unity Catalog を通じて Azure ストレージにアクセスします。

実行可能なコード例をさらに確認するには、ローカル実行、コーディング、メモリ、ハンドオフ、エージェント構成のパターンについては [examples/sandbox/](https://github.com/openai/openai-agents-python/tree/main/examples/sandbox) を、ホスト型サンドボックスクライアントについては [examples/sandbox/extensions/](https://github.com/openai/openai-agents-python/tree/main/examples/sandbox/extensions) を参照してください。

## 外部プロバイダー {#external-providers}

アプリケーションは `SandboxRunConfig(client=...)` を通じて、別途インストールしたパッケージのサンドボックスクライアントを利用できます。実装時に満たすべき仕様と、実行可能な外部パッケージのコード例については、[サンドボックスプロバイダーの作成](custom-providers.md)を参照してください。