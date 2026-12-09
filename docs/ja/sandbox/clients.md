---
search:
  exclude: true
---
# サンドボックスクライアント

このページでは、サンドボックスの処理を実行する場所を選択します。ほとんどの場合、`SandboxAgent` の定義はそのまま維持し、[`SandboxRunConfig`][agents.run_config.SandboxRunConfig] でサンドボックスクライアントとクライアント固有のオプションのみを変更します。

## 判断ガイド {#decision-guide}

<div class="sandbox-nowrap-first-column-table" markdown="1">

| 目的 | 最初の選択肢 | 理由 |
| --- | --- | --- |
| macOS または Linux での信頼できるローカル開発 | `UnixLocalSandboxClient` | 追加インストールは不要です。コマンドはローカルホストのプロセスとして実行されます。 |
| 基本的なコンテナ分離 | `DockerSandboxClient` | 特定のイメージを使用して Docker 内で処理を実行します。 |
| ホスト型の実行または本番環境に近い分離 | ホスト型サンドボックスクライアント | ワークスペースの境界をプロバイダー管理の環境に移します。 |

</div>

!!! warning "Unix-local 実行の制限"

    `UnixLocalSandboxClient` は、コマンドをローカルホストのプロセスとして実行します。Linux では、このバックエンドによる OS レベルの隔離は追加されません。コマンドは、ホストプロセスと外部の分離環境によって許可されているファイルやネットワークリソースにアクセスできます。ワークスペースディレクトリ、`HOME`、`cwd` のいずれも、そのアクセスを制限しません。

    macOS では、このバックエンドは `sandbox-exec` を使用してファイルシステムの制限を適用します。これらの制限では、ネットワーク分離やコンテナと同等の境界は提供されません。

    コマンドに 30 秒のタイムアウトを設定するには、`await session.exec(command, timeout=30)` を使用します。そのタイムアウトが経過すると、Unix-local はコマンドのプロセスグループの停止を試み、`ExecTimeoutError` を送出します。コードまたは `asyncio.wait_for()` が先に呼び出しをキャンセルした場合、コマンドが実行を継続してファイルを変更する可能性があります。

    Unix-local は、信頼できるローカル開発、または外部で分離された環境内で使用してください。信頼できない入力の影響を受けるコマンドを含め、信頼できないコマンドには、適切に構成された Docker またはホスト型サンドボックスを選択するか、外部の分離環境を用意してください。ワークロードに応じて、選択した環境の権限、マウント、認証情報、ネットワークアクセスを確認してください。

## ローカルクライアント {#local-clients}

ほとんどのユーザーは、次の 2 つのサンドボックスクライアントのいずれかから始めてください。

<div class="sandbox-nowrap-first-column-table" markdown="1">

| クライアント | インストール | 選択する場合 | 例 |
| --- | --- | --- | --- |
| `UnixLocalSandboxClient` | なし | macOS または Linux での信頼できるローカル開発、あるいは外部の分離環境内での実行。 | [Unix-local スターター](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/unix_local_runner.py) |
| `DockerSandboxClient` | `openai-agents[docker]` | コンテナ分離が必要な場合、または特定のイメージを使用して対象環境をローカルで再現する場合。 | [Docker スターター](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/docker/docker_runner.py) |

</div>

Unix-local は、コンテナを必要とせずにローカルワークスペースを提供します。そのバックエンドが提供する分離境界、または別の環境に一致するイメージが必要な場合は、Docker またはホスト型プロバイダーを選択してください。

`SandboxPathGrant.host_path` は Docker 専用で、ホストパスをコンテナ内の別の POSIX パスにマッピングします。Unix-local では、同一パスの許可のみがサポートされます。詳細については、[マニフェストのパス許可](guide.md#manifest)を参照してください。

### Unix-local セッションにおけるホスト環境の継承制限 {#limit-host-environment-inheritance-for-unix-local-sessions}

デフォルトでは、`UnixLocalSandboxClient` はホストプロセスの完全な環境から各コマンド環境を開始します。代わりに、ホスト変数の保守的な許可リストのみを渡すには、`inherit_host_environment=False` を設定します。

```python
from agents.sandbox.sandboxes.unix_local import UnixLocalSandboxClient

client = UnixLocalSandboxClient(
    inherit_host_environment=False,
    host_environment_allowlist={"PATH", "LANG", "SSL_CERT_FILE"},
)
```

`inherit_host_environment=False` が設定され、`host_environment_allowlist` が省略されている場合、SDK は `PATH`、`LANG`、`LC_ALL`、`LC_COLLATE`、`LC_CTYPE`、`LC_MESSAGES`、`LC_MONETARY`、`LC_NUMERIC`、`LC_TIME`、`TZ`、`TERM`、`TMPDIR`、`SSL_CERT_FILE`、`SSL_CERT_DIR`、`REQUESTS_CA_BUNDLE`、`NODE_EXTRA_CA_CERTS`、`UV_PYTHON`、`NO_COLOR`、`FORCE_COLOR`、`CI` を許可します。デフォルトの許可リストを置き換えるには、カスタムコレクションを渡します。カスタム許可リストには `inherit_host_environment=False` が必要です。

`Manifest.environment` の値はホストのフィルタリング後に適用され、継承された値を上書きします。Unix-local コマンドは、常にワークスペースルートを `HOME` として受け取ります。継承ポリシーは、シリアライズされたセッション状態ではなく現在のクライアントに属するため、`create(...)` と `resume(...)` には、その操作を実行するクライアントのポリシーが適用されます。

このオプションは、継承される環境変数のみをフィルタリングします。OS レベルの隔離は追加されません。上記の Unix-local 実行の制限は引き続き適用されます。

Unix-local から Docker に切り替えるには、エージェント定義をそのまま維持し、実行設定のみを変更します。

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

コンテナ分離が必要な場合、またはサンドボックスイメージを別の環境で使用されるイメージと一致させる場合に使用してください。[examples/sandbox/docker/docker_runner.py](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/docker/docker_runner.py)を参照してください。

### Docker ネットワークの無効化 {#disable-docker-networking}

Docker サンドボックスからネットワークにアクセスできないようにする必要がある場合は、`network_mode="none"` を設定します。

```python
options = DockerSandboxClientOptions(
    image="python:3.14-slim",
    network_mode="none",
)
```

明示的にサポートされるネットワークモードは `"none"` のみです。Docker のデフォルト動作を維持するには、`network_mode` を省略します。ネットワークが無効なサンドボックスではポートを公開できないため、`network_mode="none"` と空でない `exposed_ports` タプルを組み合わせると、オプションの検証時に失敗します。この設定はサンドボックスのセッション状態に保存され、SDK がその状態を再開する際に代替コンテナを作成する必要がある場合にも再適用されます。

### Docker コンテナへのラベル付け {#label-docker-containers}

アプリケーションで、サンドボックスセッション用に作成された Docker コンテナを識別または管理する必要がある場合は、`labels` を設定します。

```python
options = DockerSandboxClientOptions(
    image="python:3.14-slim",
    labels={
        "com.example.owner": "agents-sdk",
        "com.example.environment": "development",
    },
)
```

SDK はコンテナ作成時にこれらのキーと値のペアを Docker に渡し、[`DockerSandboxSessionState`][agents.sandbox.sandboxes.docker.DockerSandboxSessionState] に保存します。再開されたセッションが既存のコンテナに再接続すると、SDK は永続化された各ラベルが引き続き期待される値を持つことを確認し、ラベルが一致しない場合は `ValueError` を送出します。SDK が保存済みの状態から代替コンテナを作成する場合は、永続化されたラベルを再適用します。

## マウントとリモートストレージ {#mounts-and-remote-storage}

マウントエントリは公開するストレージを記述し、マウント戦略はサンドボックスバックエンドがそのストレージを接続する方法を記述します。組み込みのマウントエントリと汎用戦略は `agents.sandbox.entries` からインポートします。ホスト型プロバイダーの戦略は、`agents.extensions.sandbox` またはプロバイダー固有の拡張パッケージから利用できます。

一般的なマウントオプションは次のとおりです。

- `mount_path`: サンドボックス内でストレージが表示される場所です。相対パスはマニフェストルートを基準に解決され、絶対パスはそのまま使用されます。
- `read_only`: デフォルトは `True` です。サンドボックスからマウント済みストレージに書き戻す必要がある場合にのみ、`False` を設定します。
- `mount_strategy`: 必須です。マウントエントリとサンドボックスバックエンドの両方に適合する戦略を使用してください。

マウントは一時的なワークスペースエントリとして扱われます。スナップショットと永続化のフローでは、マウント済みのリモートストレージを保存済みワークスペースにコピーせず、マウントされたパスを切り離すかスキップします。

<div class="sandbox-nowrap-first-column-table" markdown="1">

| 戦略またはパターン | 使用する場合 | 注記 |
| --- | --- | --- |
| `InContainerMountStrategy(pattern=RcloneMountPattern(...))` | 互換性のある Docker 以外のサンドボックスで `rclone` を実行できる場合。 | S3、GCS、R2、Azure Blob、Box をサポートします。`RcloneMountPattern` は `fuse` モードまたは `nfs` モードで実行できます。 |
| `InContainerMountStrategy(pattern=MountpointMountPattern(...))` | 互換性のある Docker 以外のサンドボックスに `mount-s3` があり、Mountpoint 方式の S3 または S3 互換アクセスが必要な場合。 | `S3Mount` と `GCSMount` をサポートします。 |
| `InContainerMountStrategy(pattern=FuseMountPattern(...))` | 互換性のある Docker 以外のサンドボックスに `blobfuse2` と FUSE のサポートがある場合。 | `AzureBlobMount` をサポートします。 |
| `InContainerMountStrategy(pattern=S3FilesMountPattern(...))` | 互換性のある Docker 以外のサンドボックスに `mount.s3files` があり、既存の S3 Files マウントターゲットに到達できる場合。 | `S3FilesMount` をサポートします。 |
| `DockerVolumeMountStrategy(driver=...)` | コンテナの起動前に、`DockerSandboxClient` でボリュームドライバーを基盤とするマウントを接続する必要がある場合。 | この戦略をサポートする組み込みサンドボックスバックエンドは Docker のみです。`rclone` ドライバーは `S3Mount`、`GCSMount`、`R2Mount`、`AzureBlobMount`、`BoxMount` をサポートします。`mountpoint` ドライバーは `S3Mount` と `GCSMount` をサポートします。 |

</div>

### Docker ストレージマウントのアップグレード {#upgrade-docker-storage-mounts}

v0.25.0 で Docker とともに `InContainerMountStrategy` を使用していた場合は、次のセッションを作成する前に、アプリケーションのマウント設定を更新してください。`DockerSandboxClient` は、読み取り専用マウントを含め、作成時と再開時の両方でこの戦略を拒否します。SDK がセッションを再開する際は、保存済みのサンドボックス状態にあるマウントエントリを使用します。マウント戦略を変更するには、更新済みのマニフェストで新しいセッションを作成してください。

1. `SandboxRunConfig.manifest` または `SandboxAgent.default_manifest` で使用する、アプリケーション管理のマニフェストを更新します。Docker がストレージにアクセスする方法に適したオプションを選択してください。
    - **Docker ボリュームドライバー。** エントリの `mount_strategy` を `DockerVolumeMountStrategy` に置き換え、互換性のあるボリュームドライバーと、Docker デーモン用のストレージアクセスを設定します。エントリの `mount_path` と `read_only` の設定は維持します。古いヘルパーパターンのストレージ設定を、対応するマウントエントリフィールドまたは `DockerVolumeMountStrategy.driver_options` に移します。たとえば、`MountpointMountPattern.options` でバケットプレフィックスを設定していた場合は、サンドボックスから引き続きバケット内の同じ範囲が見えるように、そのプレフィックスを引き継ぎます。
    - **ホストマウント。** S3 Files またはその他のアプリケーション管理ストレージでは、信頼できるホストパス許可を使用します。サンドボックスを起動する前に、アプリケーションまたは管理者が Docker デーモンを実行しているマシンにストレージをマウントします。古いマウントエントリを削除し、信頼できるアプリケーション設定から `SandboxPathGrant` を `Manifest.extra_path_grants` に追加します。`host_path` には、Docker ホスト上のマウントの絶対パスを設定します。`path` には、コンテナ内の絶対 POSIX パスを設定します。ターゲットはワークスペースルートの外部にあり、そのルートの各祖先パスとも異なる必要があります。たとえば、`/workspace` をルートとするワークスペースでは `/mnt/data` を使用します。サンドボックスに読み取りアクセスのみが必要な場合は、`read_only=True` を設定します。以前のマウントターゲットを参照しているエージェントの instructions とアプリケーションパスを更新します。詳細については、[マニフェストのパス許可](guide.md#manifest)を参照してください。
2. 更新済みのマニフェストで新しいセッションを作成します。クライアントを直接使用する場合は、マニフェストを `DockerSandboxClient.create()` に渡します。Runner を使用する場合は、Docker クライアントで新しい実行を開始し、以前の `session`、`session_state`、および以前のサンドボックスセッション状態を含む `RunState` をすべて除外します。保存済みのワークスペースファイルを新しいコンテナに復元するには、[ワークスペーススナップショット](guide.md#start-from-a-snapshot)を使用します。更新済みのマニフェストによって、新しいセッションのマウントと許可が提供されます。

## サポート対象のホスト型プラットフォーム {#supported-hosted-platforms}

ホスト型環境が必要な場合、通常は同じ `SandboxAgent` 定義をそのまま使用でき、[`SandboxRunConfig`][agents.run_config.SandboxRunConfig] でサンドボックスクライアントのみを変更します。

このリポジトリのチェックアウトではなく公開版 SDK を使用している場合は、対応するパッケージの extra を使用してサンドボックスクライアントの依存関係をインストールしてください。

チェックイン済みの拡張機能のコード例に関するプロバイダー固有の設定注記とリンクについては、[examples/sandbox/extensions/README.md](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/README.md)を参照してください。

<div class="sandbox-nowrap-first-column-table" markdown="1">

| クライアント | インストール | 例 |
| --- | --- | --- |
| `BlaxelSandboxClient` | `openai-agents[blaxel]` | [Blaxel Runner](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/blaxel_runner.py) |
| `CloudflareSandboxClient` | `openai-agents[cloudflare]` | [Cloudflare Runner](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/cloudflare_runner.py) |
| `DatabricksSandboxClient` | `databricks-openai[sandbox]` | [Databricks Runner](https://github.com/databricks/databricks-ai-bridge/blob/main/integrations/openai/examples/sandbox_runner.py) |
| `DaytonaSandboxClient` | `openai-agents[daytona]` | [Daytona Runner](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/daytona/daytona_runner.py) |
| `E2BSandboxClient` | `openai-agents[e2b]` | [E2B Runner](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/e2b_runner.py) |
| `ModalSandboxClient` | `openai-agents[modal]` | [Modal Runner](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/modal_runner.py) |
| `VercelSandboxClient` | `openai-agents[vercel]` | [Vercel Runner](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/vercel_runner.py) |

</div>

### Modal サンドボックスのサイズ指定 {#size-modal-sandboxes}

新しい Modal サンドボックスのリソースをリクエストするには、`ModalSandboxClientOptions.cpu` と `ModalSandboxClientOptions.memory` を使用します。単一の値では、その量をリクエストします。2 項目の `(request, limit)` タプルでは、最初の項目をリクエスト値、2 番目の項目を上限値として使用します。メモリ値の単位は MiB です。

```python
from agents.extensions.sandbox import ModalSandboxClientOptions

options = ModalSandboxClientOptions(
    app_name="agents-sandbox",
    cpu=(1.0, 4.0),
    memory=(2048, 8192),
)
```

省略する各リソースに Modal のデフォルトを使用するには、`cpu`、`memory`、またはその両方を `None` のままにします。選択した値はサンドボックスのセッション状態に保持されるため、代替サンドボックスでも同じリソース設定が使用されます。

ホスト型サンドボックスクライアントは、プロバイダー固有のマウント戦略を公開します。ストレージプロバイダーに最適なバックエンドとマウント戦略を選択してください。

<div class="sandbox-nowrap-first-column-table" markdown="1">

| バックエンド | マウントに関する注記 |
| --- | --- |
| Docker | サポート対象のストレージエントリには `DockerVolumeMountStrategy` を使用します。Docker ホストにマウントされたストレージには、[信頼できるホストパス許可](#upgrade-docker-storage-mounts)を使用します。 |
| `ModalSandboxClient` | `ModalCloudBucketMountStrategy` を `S3Mount`、`R2Mount`、HMAC 認証済みの `GCSMount` とともに使用することで、クラウドバケットのマウントをサポートします。インライン認証情報または名前付きの Modal Secret を使用できます。 |
| `CloudflareSandboxClient` | `CloudflareBucketMountStrategy` を `S3Mount`、`R2Mount`、HMAC 認証済みの `GCSMount` とともに使用することで、バケットのマウントをサポートします。 |
| `BlaxelSandboxClient` | `BlaxelCloudBucketMountStrategy` と `S3Mount`、`R2Mount`、`GCSMount` のいずれかのエントリを組み合わせることで、クラウドバケットのマウントをサポートします。また、`BlaxelDriveMount` と `BlaxelDriveMountStrategy` を使用した永続的な Blaxel Drives もサポートします。どちらも `agents.extensions.sandbox.blaxel` から利用できます。 |
| `DaytonaSandboxClient` | `DaytonaCloudBucketMountStrategy` を使用して、`rclone` 経由でのクラウドストレージのマウントをサポートします。`S3Mount`、`GCSMount`、`R2Mount`、`AzureBlobMount`、`BoxMount` とともに使用します。 |
| `E2BSandboxClient` | `E2BCloudBucketMountStrategy` を使用して、`rclone` 経由でのクラウドストレージのマウントをサポートします。`S3Mount`、`GCSMount`、`R2Mount`、`AzureBlobMount`、`BoxMount` とともに使用します。 |
| `VercelSandboxClient` | `VercelCloudBucketMountStrategy` と `S3Mount` エントリを組み合わせることで、作成時のみの S3 および S3 互換バケットのマウントをサポートします。マウント済みセッションは再開できず、インライン認証情報には `allow_s3_credential_exposure=True` が必要です。 |
| `DatabricksSandboxClient` | Unity Catalog Volumes を介したクラウドストレージのマウントをサポートします。[AWS](https://docs.databricks.com/aws/en/connect/unity-catalog/cloud-storage/)、[Azure](https://learn.microsoft.com/en-us/azure/databricks/connect/unity-catalog/cloud-storage/)、[GCP](https://docs.databricks.com/gcp/en/connect/unity-catalog/cloud-storage/)、[Cloudflare R2](https://docs.databricks.com/aws/en/connect/unity-catalog/cloud-storage/external-locations-r2)に対応し、明示的な SDK マウント戦略は必要ありません。 |

</div>

マウントの表は、各バックエンドで実行できるストレージタイプを示しています。チェックマークが付いていても、モデルが制御するサンドボックス内で実行されるマウントヘルパーの認証情報境界が回避されるわけではなく、すべての戦略が認証情報なしで動作できることを意味するものでもありません。Agents SDK が承認なしでコンテナ内マウントを受け入れるのは、選択したヘルパーが保護対象の権限なしで動作できる場合に限られます。保護対象の権限を必要とするマウントは、信頼できるアプリケーションコードが対象のマウントパスについて、その公開を明示的に承認しない限り、サンドボックスまたはマウントヘルパーの起動前に拒否されます。

コンテナ内マウントをサポートするバックエンドでは、認証情報を使用しない `rclone` マウントは S3、GCS、R2、Azure Blob に限定されます。コンテナ内の Box マウントには、非対話型の認証ソースと、そのソースに対応する承認が必要です。`FuseMountPattern` は、インライン認証情報が設定されていない場合でも `blobfuse2` が環境内の Azure 権限を検出するため、広範な承認が必要です。同様に、`S3FilesMountPattern` は `mount.s3files` が環境内の IAM 権限を使用するため、広範な承認が必要です。

`"data"` という名前のマウントエントリについては、設定済みの権限に対応する承認から返された、コピー済みの `Manifest` を保持します。

```python
# Mount-scoped values such as inline access keys.
manifest = manifest.with_in_container_mount_credential_exposure_acknowledged("data")

# Broader authority such as managed or workload identity and external credential files.
manifest = manifest.with_in_container_mount_broad_credential_exposure_acknowledged("data")
```

承認が必要なすべての正確なマウントパスを渡します。両方の権限クラスを使用するマウントには、両方の承認が必要です。承認は実行時専用で、シリアライズされません。また、認証情報の使用をマウントパスに限定することなく、ヘルパーが認証情報を受け取ることを許可します。利用できる場合は外部戦略またはプロバイダー固有の戦略を優先し、それ以外の場合は、サンドボックスにスコープされた、有効期間が短く最小権限の認証情報を使用してください。

`VercelSandboxClientOptions(allow_s3_credential_exposure=True)` は、マウントにスコープされたインライン認証情報を使用する、作成時の Vercel S3 マウント向けの互換性オプションとして引き続き利用できます。広範な認証情報の権限は許可しません。

次の表は、各バックエンドが直接マウントできるリモートストレージエントリをまとめたものです。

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

Databricks サンドボックスは、[ADLS Gen2](https://learn.microsoft.com/en-us/azure/databricks/connect/unity-catalog/cloud-storage/external-locations-adls) 上の Unity Catalog を介して Azure ストレージにアクセスします。

実行可能なコード例については、ローカル、コーディング、メモリ、ハンドオフ、エージェント構成のパターンを扱う [examples/sandbox/](https://github.com/openai/openai-agents-python/tree/main/examples/sandbox)と、ホスト型サンドボックスクライアントを扱う [examples/sandbox/extensions/](https://github.com/openai/openai-agents-python/tree/main/examples/sandbox/extensions)を参照してください。

## 外部プロバイダー {#external-providers}

アプリケーションは、`SandboxRunConfig(client=...)` を介して、別途インストールされたパッケージからサンドボックスクライアントを提供できます。実装規約と、実行可能な外部パッケージのコード例については、[サンドボックスプロバイダーの構築](custom-providers.md)を参照してください。