---
search:
  exclude: true
---
# 沙箱客户端

使用本页选择沙箱工作应在何处运行。在大多数情况下，`SandboxAgent` 定义保持不变，仅更改 [`SandboxRunConfig`][agents.run_config.SandboxRunConfig] 中的沙箱客户端及客户端特定选项。

## 决策指南 {#decision-guide}

<div class="sandbox-nowrap-first-column-table" markdown="1">

| 目标 | 首选方案 | 原因 |
| --- | --- | --- |
| 在 macOS 或 Linux 上进行可信的本地开发 | `UnixLocalSandboxClient` | 无需额外安装；命令作为本地主机进程运行。 |
| 基本容器隔离 | `DockerSandboxClient` | 在使用指定镜像的 Docker 内运行工作。 |
| 托管执行或生产环境式隔离 | 托管沙箱客户端 | 将工作区边界移至由提供商管理的环境。 |

</div>

!!! warning "Unix 本地执行限制"

    `UnixLocalSandboxClient` 将命令作为本地主机进程运行。在 Linux 上，此后端不会增加任何操作系统级限制：命令可以访问主机进程和任何外部隔离机制所允许的文件及网络资源。工作区目录、`HOME` 或 `cwd` 都不会限制此类访问。

    在 macOS 上，此后端使用 `sandbox-exec` 应用文件系统限制。这些限制不提供网络隔离，也无法提供与容器相同的边界。

    如需为命令设置 30 秒超时，请使用 `await session.exec(command, timeout=30)`。该超时到期时，Unix 本地后端会尝试停止命令的进程组并引发 `ExecTimeoutError`。如果你的代码或 `asyncio.wait_for()` 先取消调用，该命令可能会继续运行并修改文件。

    请将 Unix 本地后端用于可信的本地开发或外部隔离的环境。对于不可信命令（包括受不可信输入影响的命令），请选择经过适当配置的 Docker 或托管沙箱，或者提供外部隔离。请根据你的工作负载检查所选环境的权限、挂载、凭据和网络访问。

## 本地客户端 {#local-clients}

对于大多数用户，请从以下两个沙箱客户端之一开始：

<div class="sandbox-nowrap-first-column-table" markdown="1">

| 客户端 | 安装 | 适用场景 | 示例 |
| --- | --- | --- | --- |
| `UnixLocalSandboxClient` | 无 | 在 macOS 或 Linux 上进行可信的本地开发，或在外部隔离环境中执行。 | [Unix 本地入门示例](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/unix_local_runner.py) |
| `DockerSandboxClient` | `openai-agents[docker]` | 你需要容器隔离，或需要使用指定镜像在本地复现目标环境。 | [Docker 入门示例](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/docker/docker_runner.py) |

</div>

Unix 本地后端无需容器即可提供本地工作区。如果你需要由后端提供隔离边界，或需要与其他环境匹配的镜像，请选择 Docker 或托管提供商。

`SandboxPathGrant.host_path` 仅适用于 Docker，可将主机路径映射到容器内不同的 POSIX 路径。Unix 本地后端仅支持相同路径的授权。详情请参阅[清单路径授权](guide.md#manifest)。

### Unix 本地会话的主机环境继承限制 {#limit-host-environment-inheritance-for-unix-local-sessions}

默认情况下，`UnixLocalSandboxClient` 会以完整的主机进程环境作为每个命令环境的起点。设置 `inherit_host_environment=False`，可改为仅传递保守的主机变量允许列表：

```python
from agents.sandbox.sandboxes.unix_local import UnixLocalSandboxClient

client = UnixLocalSandboxClient(
    inherit_host_environment=False,
    host_environment_allowlist={"PATH", "LANG", "SSL_CERT_FILE"},
)
```

当 `inherit_host_environment=False` 且省略 `host_environment_allowlist` 时，SDK 允许 `PATH`、`LANG`、`LC_ALL`、`LC_COLLATE`、`LC_CTYPE`、`LC_MESSAGES`、`LC_MONETARY`、`LC_NUMERIC`、`LC_TIME`、`TZ`、`TERM`、`TMPDIR`、`SSL_CERT_FILE`、`SSL_CERT_DIR`、`REQUESTS_CA_BUNDLE`、`NODE_EXTRA_CA_CERTS`、`UV_PYTHON`、`NO_COLOR`、`FORCE_COLOR` 和 `CI`。传入自定义集合可替换该默认允许列表。自定义允许列表要求使用 `inherit_host_environment=False`。

来自 `Manifest.environment` 的值会在主机环境筛选后应用，并覆盖继承的值。Unix 本地命令始终通过 `HOME` 接收工作区根目录。继承策略属于当前客户端，而不是已序列化的会话状态，因此 `create(...)` 和 `resume(...)` 会应用执行相应操作的客户端所采用的策略。

此选项仅筛选继承的环境变量；它不会增加操作系统级限制。上述 Unix 本地执行限制仍然适用。

如需从 Unix 本地后端切换到 Docker，请保持智能体定义不变，仅更改运行配置：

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

如果你需要容器隔离，或希望沙箱镜像与其他环境中使用的镜像保持一致，请采用此方式。请参阅 [examples/sandbox/docker/docker_runner.py](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/docker/docker_runner.py)。

### Docker 网络禁用 {#disable-docker-networking}

当 Docker 沙箱不得访问网络时，请设置 `network_mode="none"`：

```python
options = DockerSandboxClientOptions(
    image="python:3.14-slim",
    network_mode="none",
)
```

唯一受支持的显式网络模式是 `"none"`；省略 `network_mode` 可保留 Docker 的默认行为。禁用网络的沙箱无法公开端口，因此将 `network_mode="none"` 与非空的 `exposed_ports` 元组组合使用会导致选项验证失败。此设置存储在沙箱会话状态中；如果 SDK 在恢复该状态时必须创建替代容器，则会重新应用此设置。

### Docker 容器标签 {#label-docker-containers}

当应用需要识别或管理为沙箱会话创建的 Docker 容器时，请设置 `labels`：

```python
options = DockerSandboxClientOptions(
    image="python:3.14-slim",
    labels={
        "com.example.owner": "agents-sdk",
        "com.example.environment": "development",
    },
)
```

SDK 创建容器时会将这些键值对传递给 Docker，并将其存储在 [`DockerSandboxSessionState`][agents.sandbox.sandboxes.docker.DockerSandboxSessionState] 中。当恢复的会话重新连接到现有容器时，SDK 会验证每个已持久化标签是否仍具有预期值；如果标签不匹配，则引发 `ValueError`。当 SDK 根据已保存状态创建替代容器时，会重新应用已持久化的标签。

## 挂载与远程存储 {#mounts-and-remote-storage}

挂载条目用于描述要公开的存储；挂载策略用于描述沙箱后端如何附加该存储。从 `agents.sandbox.entries` 导入内置挂载条目和通用策略。托管提供商策略可从 `agents.extensions.sandbox` 或特定提供商的扩展包中获取。

常用挂载选项：

- `mount_path`：存储在沙箱中显示的位置。相对路径基于清单根目录解析；绝对路径按原样使用。
- `read_only`：默认为 `True`。仅当沙箱应将更改写回已挂载存储时，才设置 `False`。
- `mount_strategy`：必填。使用同时匹配挂载条目和沙箱后端的策略。

挂载会被视为临时工作区条目。快照和持久化流程会分离或跳过已挂载路径，而不会将已挂载的远程存储复制到已保存的工作区中。

<div class="sandbox-nowrap-first-column-table" markdown="1">

| 策略或模式 | 适用场景 | 说明 |
| --- | --- | --- |
| `InContainerMountStrategy(pattern=RcloneMountPattern(...))` | 兼容的非 Docker 沙箱可以运行 `rclone`。 | 支持 S3、GCS、R2、Azure Blob 和 Box。`RcloneMountPattern` 可在 `fuse` 模式或 `nfs` 模式下运行。 |
| `InContainerMountStrategy(pattern=MountpointMountPattern(...))` | 兼容的非 Docker 沙箱具有 `mount-s3`，并且需要 Mountpoint 风格的 S3 或 S3 兼容访问。 | 支持 `S3Mount` 和 `GCSMount`。 |
| `InContainerMountStrategy(pattern=FuseMountPattern(...))` | 兼容的非 Docker 沙箱具有 `blobfuse2` 和 FUSE 支持。 | 支持 `AzureBlobMount`。 |
| `InContainerMountStrategy(pattern=S3FilesMountPattern(...))` | 兼容的非 Docker 沙箱具有 `mount.s3files`，并且可以访问现有的 S3 Files 挂载目标。 | 支持 `S3FilesMount`。 |
| `DockerVolumeMountStrategy(driver=...)` | `DockerSandboxClient` 应在容器启动前附加由卷驱动程序支持的挂载。 | Docker 是唯一支持此策略的内置沙箱后端。`rclone` 驱动程序支持 `S3Mount`、`GCSMount`、`R2Mount`、`AzureBlobMount` 和 `BoxMount`。`mountpoint` 驱动程序支持 `S3Mount` 和 `GCSMount`。 |

</div>

### Docker 存储挂载升级 {#upgrade-docker-storage-mounts}

如果你在 v0.25.0 中将 `InContainerMountStrategy` 与 Docker 搭配使用，请在创建下一个会话前更新应用的挂载配置。`DockerSandboxClient` 会在创建和恢复期间拒绝此策略，包括只读挂载。SDK 恢复会话时，会使用已保存沙箱状态中的挂载条目。如需更改挂载策略，请使用更新后的清单创建新会话。

1. 更新由应用拥有且供 `SandboxRunConfig.manifest` 或 `SandboxAgent.default_manifest` 使用的清单。请选择与 Docker 访问存储方式相匹配的选项。
    - **Docker 卷驱动程序。**将条目的 `mount_strategy` 替换为 `DockerVolumeMountStrategy`，并为 Docker 守护进程配置兼容的卷驱动程序及其存储访问。保留条目的 `mount_path` 和 `read_only` 设置。将旧辅助程序模式中的存储设置迁移到对应的挂载条目字段或 `DockerVolumeMountStrategy.driver_options`。例如，如果你在 `MountpointMountPattern.options` 中设置了存储桶前缀，请迁移该前缀，以便沙箱继续查看存储桶的同一部分。
    - **主机挂载。**对于 S3 Files 或其他由应用管理的存储，请使用可信的主机路径授权。让你的应用或管理员在启动沙箱前，将存储挂载到运行 Docker 守护进程的计算机上。移除旧挂载条目，并根据可信的应用配置添加从 `SandboxPathGrant` 到 `Manifest.extra_path_grants` 的授权。将 `host_path` 设置为 Docker 主机上挂载点的绝对路径。将 `path` 设置为容器内的绝对 POSIX 路径。目标必须位于工作区根目录之外，并且不得与该根目录的任何祖先路径相同。例如，对于根目录为 `/workspace` 的工作区，请使用 `/mnt/data`。当沙箱仅需要读取权限时，请设置 `read_only=True`。更新智能体的 instructions，以及引用先前挂载目标的所有应用路径。详情请参阅[清单路径授权](guide.md#manifest)。
2. 使用更新后的清单创建新会话。直接使用客户端时，将清单传递给 `DockerSandboxClient.create()`。使用运行器时，请通过 Docker 客户端启动新的运行，并省略之前的 `session`、`session_state`，以及包含先前沙箱会话状态的所有 `RunState`。如需将已保存的工作区文件恢复到新容器中，请使用[工作区快照](guide.md#start-from-a-snapshot)。更新后的清单会为新会话提供挂载和授权。

## 支持的托管平台 {#supported-hosted-platforms}

当你需要托管环境时，通常可以沿用相同的 `SandboxAgent` 定义，仅更改 [`SandboxRunConfig`][agents.run_config.SandboxRunConfig] 中的沙箱客户端。

如果你使用的是已发布的 SDK，而不是此代码仓库的检出版本，请通过匹配的包 extra 安装沙箱客户端依赖项。

有关特定提供商的设置说明，以及代码仓库中扩展代码示例的链接，请参阅 [examples/sandbox/extensions/README.md](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/README.md)。

<div class="sandbox-nowrap-first-column-table" markdown="1">

| 客户端 | 安装 | 示例 |
| --- | --- | --- |
| `BlaxelSandboxClient` | `openai-agents[blaxel]` | [Blaxel 运行器](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/blaxel_runner.py) |
| `CloudflareSandboxClient` | `openai-agents[cloudflare]` | [Cloudflare 运行器](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/cloudflare_runner.py) |
| `DatabricksSandboxClient` | `databricks-openai[sandbox]` | [Databricks 运行器](https://github.com/databricks/databricks-ai-bridge/blob/main/integrations/openai/examples/sandbox_runner.py) |
| `DaytonaSandboxClient` | `openai-agents[daytona]` | [Daytona 运行器](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/daytona/daytona_runner.py) |
| `E2BSandboxClient` | `openai-agents[e2b]` | [E2B 运行器](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/e2b_runner.py) |
| `ModalSandboxClient` | `openai-agents[modal]` | [Modal 运行器](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/modal_runner.py) |
| `VercelSandboxClient` | `openai-agents[vercel]` | [Vercel 运行器](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/vercel_runner.py) |

</div>

### Modal 沙箱资源规格 {#size-modal-sandboxes}

使用 `ModalSandboxClientOptions.cpu` 和 `ModalSandboxClientOptions.memory` 为新的 Modal 沙箱请求资源。单个值表示请求该数量的资源。包含两个元素的 `(request, limit)` 元组使用第一个元素作为请求值，第二个元素作为限制值。内存值以 MiB 为单位。

```python
from agents.extensions.sandbox import ModalSandboxClientOptions

options = ModalSandboxClientOptions(
    app_name="agents-sandbox",
    cpu=(1.0, 4.0),
    memory=(2048, 8192),
)
```

将 `cpu`、`memory` 或两者保留为 `None`，即可对每项省略的资源使用 Modal 默认值。所选值会保存在沙箱会话状态中，因此替代沙箱会使用相同的资源配置。

托管沙箱客户端会公开特定提供商的挂载策略。请选择最适合你的存储提供商的后端和挂载策略：

<div class="sandbox-nowrap-first-column-table" markdown="1">

| 后端 | 挂载说明 |
| --- | --- |
| Docker | 对受支持的存储条目使用 `DockerVolumeMountStrategy`。对于挂载在 Docker 主机上的存储，请使用[可信的主机路径授权](#upgrade-docker-storage-mounts)。 |
| `ModalSandboxClient` | 支持通过 `ModalCloudBucketMountStrategy` 使用 `S3Mount`、`R2Mount` 和经 HMAC 身份验证的 `GCSMount` 来挂载云存储桶。你可以使用内联凭据或具名 Modal Secret。 |
| `CloudflareSandboxClient` | 支持通过 `CloudflareBucketMountStrategy` 使用 `S3Mount`、`R2Mount` 和经 HMAC 身份验证的 `GCSMount` 来挂载存储桶。 |
| `BlaxelSandboxClient` | 支持将 `BlaxelCloudBucketMountStrategy` 与 `S3Mount`、`R2Mount` 或 `GCSMount` 条目配对，以挂载云存储桶。还支持通过 `BlaxelDriveMount` 和 `BlaxelDriveMountStrategy` 使用持久化 Blaxel Drives，这两者均可从 `agents.extensions.sandbox.blaxel` 获取。 |
| `DaytonaSandboxClient` | 支持使用 `DaytonaCloudBucketMountStrategy` 通过 `rclone` 挂载云存储；可将其与 `S3Mount`、`GCSMount`、`R2Mount`、`AzureBlobMount` 和 `BoxMount` 搭配使用。 |
| `E2BSandboxClient` | 支持使用 `E2BCloudBucketMountStrategy` 通过 `rclone` 挂载云存储；可将其与 `S3Mount`、`GCSMount`、`R2Mount`、`AzureBlobMount` 和 `BoxMount` 搭配使用。 |
| `VercelSandboxClient` | 支持将 `VercelCloudBucketMountStrategy` 与 `S3Mount` 条目配对，以创建仅在创建时生效的 S3 和 S3 兼容存储桶挂载；无法恢复已挂载的会话，并且内联凭据要求使用 `allow_s3_credential_exposure=True`。 |
| `DatabricksSandboxClient` | 支持通过 Unity Catalog Volumes 挂载云存储：[AWS](https://docs.databricks.com/aws/en/connect/unity-catalog/cloud-storage/)、[Azure](https://learn.microsoft.com/en-us/azure/databricks/connect/unity-catalog/cloud-storage/)、[GCP](https://docs.databricks.com/gcp/en/connect/unity-catalog/cloud-storage/) 或 [Cloudflare R2](https://docs.databricks.com/aws/en/connect/unity-catalog/cloud-storage/external-locations-r2)，且不需要显式的 SDK 挂载策略。 |

</div>

挂载表说明了每个后端可以处理哪些存储类型。即使某种挂载辅助程序在模型控制的沙箱内运行，复选标记也不会绕过其凭据边界，也不表示每种策略都可以在没有凭据的情况下运行。仅当所选辅助程序无需受保护权限即可运行时，Agents SDK 才会接受未经确认的容器内挂载。如果某个挂载需要受保护权限，而可信的应用代码没有针对确切挂载路径明确确认暴露该权限，Agents SDK 会在启动沙箱或挂载辅助程序之前拒绝该挂载。

对于支持容器内挂载的后端，无凭据的 `rclone` 挂载仅限于 S3、GCS、R2 和 Azure Blob。容器内 Box 挂载需要非交互式身份验证来源，以及与该来源匹配的确认。`FuseMountPattern` 需要广泛权限确认，因为即使没有配置内联凭据，`blobfuse2` 也会发现环境中的 Azure 权限。`S3FilesMountPattern` 同样需要广泛权限确认，因为 `mount.s3files` 会使用环境中的 IAM 权限。

对于名为 `"data"` 的挂载条目，请保留由与已配置权限匹配的确认所返回并复制的 `Manifest`：

```python
# Mount-scoped values such as inline access keys.
manifest = manifest.with_in_container_mount_credential_exposure_acknowledged("data")

# Broader authority such as managed or workload identity and external credential files.
manifest = manifest.with_in_container_mount_broad_credential_exposure_acknowledged("data")
```

传入需要确认的每个确切挂载路径。同时使用两类权限的挂载需要两项确认。这些确认仅在运行时有效，不会被序列化，并且允许辅助程序接收凭据，但不会将凭据的使用限制在已挂载路径内。应优先使用外部策略或提供商原生策略；如果无法使用，则应采用沙箱范围内、短期且遵循最小权限原则的凭据。

`VercelSandboxClientOptions(allow_s3_credential_exposure=True)` 仍是创建时 Vercel S3 挂载的兼容选项，适用于内联且仅限挂载范围的凭据。它不授权广泛的凭据权限。

下表汇总了每个后端可以直接挂载的远程存储条目。

<div class="sandbox-nowrap-first-column-table" markdown="1">

| 后端 | AWS S3 | Cloudflare R2 | GCS | Azure Blob Storage | Box | S3 Files |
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

Databricks 沙箱通过 Unity Catalog 访问 [ADLS Gen2](https://learn.microsoft.com/en-us/azure/databricks/connect/unity-catalog/cloud-storage/external-locations-adls) 上的 Azure 存储。

如需更多可运行的代码示例，请浏览 [examples/sandbox/](https://github.com/openai/openai-agents-python/tree/main/examples/sandbox)，其中包含本地、编码、内存、任务转移和智能体组合模式；托管沙箱客户端的代码示例则可参阅 [examples/sandbox/extensions/](https://github.com/openai/openai-agents-python/tree/main/examples/sandbox/extensions)。

## 外部提供商 {#external-providers}

应用可以通过 `SandboxRunConfig(client=...)` 从单独安装的软件包中提供沙箱客户端。有关开发约定和可运行的外部软件包代码示例，请参阅[构建沙箱提供商](custom-providers.md)。