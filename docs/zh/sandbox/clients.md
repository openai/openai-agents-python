---
search:
  exclude: true
---
# 沙箱客户端

本页帮助你选择运行沙箱任务的环境。在大多数情况下，`SandboxAgent` 的定义保持不变，只需在 [`SandboxRunConfig`][agents.run_config.SandboxRunConfig] 中更改沙箱客户端及其专用选项。

## 选择指南 {#decision-guide}

<div class="sandbox-nowrap-first-column-table" markdown="1">

| 目标 | 首选 | 原因 |
| --- | --- | --- |
| 在 macOS 或 Linux 上进行可信的本地开发 | `UnixLocalSandboxClient` | 无需额外安装；命令以本地主机进程的形式运行。 |
| 基本容器隔离 | `DockerSandboxClient` | 使用指定镜像在 Docker 容器中运行任务。 |
| 托管执行或生产环境级别的隔离 | 托管沙箱客户端 | 将工作区的隔离边界移至由提供商管理的环境。 |

</div>

!!! warning "Unix-local 执行限制"

    `UnixLocalSandboxClient` 以本地主机进程的形式运行命令。在 Linux 上，此后端不会添加任何操作系统级别的隔离：命令可以访问主机进程权限和任何外部隔离机制所允许访问的文件和网络资源。工作区目录、`HOME` 或 `cwd` 都不会限制此类访问。

    在 macOS 上，此后端使用 `sandbox-exec` 实施文件系统限制。这些限制不提供网络隔离，也不提供与容器相同的隔离边界。

    要为命令设置 30 秒的超时，请使用 `await session.exec(command, timeout=30)`。超时后，Unix-local 会尝试终止命令的进程组，并抛出 `ExecTimeoutError`。如果你的代码或 `asyncio.wait_for()` 先取消了调用，命令可能会继续运行并修改文件。

    请仅将 Unix-local 用于可信的本地开发，或在已有外部隔离的环境中使用它。对于不受信任的命令（包括受不可信输入影响的命令），请选择配置得当的 Docker 沙箱或托管沙箱，或者提供外部隔离。请根据工作负载检查所选环境的权限、挂载、凭据和网络访问设置。

## 本地客户端 {#local-clients}

对于大多数用户，建议从以下两个沙箱客户端中选择一个：

<div class="sandbox-nowrap-first-column-table" markdown="1">

| 客户端 | 安装 | 适用场景 | 示例 |
| --- | --- | --- | --- |
| `UnixLocalSandboxClient` | 无需安装 | 在 macOS 或 Linux 上进行可信的本地开发，或在有外部隔离的环境中执行任务。 | [Unix-local 入门示例](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/unix_local_runner.py) |
| `DockerSandboxClient` | `openai-agents[docker]` | 需要容器隔离，或需要使用指定镜像在本地复现目标环境。 | [Docker 入门示例](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/docker/docker_runner.py) |

</div>

Unix-local 无需容器即可提供本地工作区。如果需要由后端提供的隔离边界，或需要使用与其他环境一致的镜像，请选择 Docker 或托管提供商。

`SandboxPathGrant.host_path` 仅适用于 Docker，可将主机路径映射到容器内的另一个 POSIX 路径。Unix-local 仅支持授权前后路径相同的情况。有关详情，请参阅[清单中的路径授权](guide.md#manifest)。

### Unix-local 会话的主机环境继承限制 {#limit-host-environment-inheritance-for-unix-local-sessions}

默认情况下，`UnixLocalSandboxClient` 会以主机进程的完整环境为基础构建每条命令的执行环境。设置 `inherit_host_environment=False` 后，只会传递保守的允许列表中所列的主机环境变量：

```python
from agents.sandbox.sandboxes.unix_local import UnixLocalSandboxClient

client = UnixLocalSandboxClient(
    inherit_host_environment=False,
    host_environment_allowlist={"PATH", "LANG", "SSL_CERT_FILE"},
)
```

启用 `inherit_host_environment=False` 且省略 `host_environment_allowlist` 时，SDK 允许传递 `PATH`、`LANG`、`LC_ALL`、`LC_COLLATE`、`LC_CTYPE`、`LC_MESSAGES`、`LC_MONETARY`、`LC_NUMERIC`、`LC_TIME`、`TZ`、`TERM`、`TMPDIR`、`SSL_CERT_FILE`、`SSL_CERT_DIR`、`REQUESTS_CA_BUNDLE`、`NODE_EXTRA_CA_CERTS`、`UV_PYTHON`、`NO_COLOR`、`FORCE_COLOR` 和 `CI`。传入自定义集合可替换默认允许列表。使用自定义允许列表需要 `inherit_host_environment=False`。

`Manifest.environment` 中的值会在筛选主机环境变量后应用，并覆盖继承的值。Unix-local 始终会将工作区根目录作为 `HOME` 传给命令。继承策略由当前客户端决定，不保存在序列化的会话状态中，因此 `create(...)` 和 `resume(...)` 会采用执行相应操作的客户端的策略。

此选项只筛选继承的环境变量，不会添加操作系统级别的隔离。上述 Unix-local 执行限制仍然适用。

要从 Unix-local 切换到 Docker，请保留智能体定义，只更改运行配置：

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

当你需要容器隔离，或希望沙箱镜像与其他环境所用镜像一致时，可采用这一配置。请参阅 [examples/sandbox/docker/docker_runner.py](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/docker/docker_runner.py)。

### Windows 上的 Docker 命令输出为空 {#empty-docker-command-output-on-windows}

在 Windows 上，通过命名管道连接到 Docker 时，即使命令已执行，`pty_exec_start(tty=False)` 也可能返回空输出。内置沙箱 shell 使用这种连接方式。重试命令前，请先检查是否有文件变更或其他执行结果。

对于由应用选定的简短非交互式命令，请在已为智能体准备好的 Docker 会话上调用 `session.exec()`，并传入该智能体的 `run_as` 标识。例如，以下固定命令会打印会话的工作区根目录：

```python
result = await session.exec("pwd", shell=False, user=agent.run_as)
print(result.stdout, result.stderr, result.exit_code)
```

直接调用 `session.exec()` 时使用的是会话的工作区根目录，它可能与 shell 工具的工作目录不同。这类调用不受工具的审批流程和输出限制约束。请仅运行由应用选定并授权的命令。

### Docker 网络禁用 {#disable-docker-networking}

如果 Docker 沙箱不得访问网络，请设置 `network_mode="none"`：

```python
options = DockerSandboxClientOptions(
    image="python:3.14-slim",
    network_mode="none",
)
```

唯一支持显式设置的网络模式是 `"none"`；省略 `network_mode` 可保留 Docker 的默认行为。禁用网络的沙箱无法暴露端口，因此将 `network_mode="none"` 与非空的 `exposed_ports` 元组搭配使用会导致选项验证失败。此设置会保存在沙箱会话状态中。如果恢复该状态时 SDK 必须创建替代容器，则会重新应用此设置。

### Docker 容器标签 {#label-docker-containers}

如果应用需要识别或管理为沙箱会话创建的 Docker 容器，请设置 `labels`：

```python
options = DockerSandboxClientOptions(
    image="python:3.14-slim",
    labels={
        "com.example.owner": "agents-sdk",
        "com.example.environment": "development",
    },
)
```

SDK 在创建容器时会将这些键值对传给 Docker，并将其保存在 [`DockerSandboxSessionState`][agents.sandbox.sandboxes.docker.DockerSandboxSessionState] 中。恢复会话并重新连接到现有容器时，SDK 会验证每个已保存标签的值是否仍与预期一致；如果不一致，则会抛出 `ValueError`。SDK 根据保存的状态创建替代容器时，会重新应用已保存的标签。

## 挂载与远程存储 {#mounts-and-remote-storage}

挂载条目描述要提供给沙箱的存储，挂载策略描述沙箱后端如何接入该存储。请从 `agents.sandbox.entries` 导入内置挂载条目和通用策略。托管提供商的策略可从 `agents.extensions.sandbox` 或相应提供商的扩展包导入。

常用挂载选项：

- `mount_path`：存储在沙箱中的挂载位置。相对路径以清单根目录为基准解析；绝对路径按原样使用。
- `read_only`：默认为 `True`。仅当沙箱需要将更改写回挂载的存储时，才设置 `False`。
- `mount_strategy`：必填。请使用与挂载条目和沙箱后端均兼容的策略。

挂载会被视为工作区中的临时条目。创建快照或持久化工作区时，系统会卸载或跳过挂载路径，而不会将已挂载的远程存储复制到保存的工作区中。

<div class="sandbox-nowrap-first-column-table" markdown="1">

| 策略或模式 | 适用场景 | 说明 |
| --- | --- | --- |
| `InContainerMountStrategy(pattern=RcloneMountPattern(...))` | 兼容的非 Docker 沙箱可以运行 `rclone`。 | 支持 S3、GCS、R2、Azure Blob 和 Box。`RcloneMountPattern` 可以在 `fuse` 模式或 `nfs` 模式下运行。 |
| `InContainerMountStrategy(pattern=MountpointMountPattern(...))` | 兼容的非 Docker 沙箱具备 `mount-s3`，并需要通过 Mountpoint 方式访问 S3 或 S3 兼容存储。 | 支持 `S3Mount` 和 `GCSMount`。 |
| `InContainerMountStrategy(pattern=FuseMountPattern(...))` | 兼容的非 Docker 沙箱具备 `blobfuse2` 并支持 FUSE。 | 支持 `AzureBlobMount`。 |
| `InContainerMountStrategy(pattern=S3FilesMountPattern(...))` | 兼容的非 Docker 沙箱具备 `mount.s3files`，且可访问现有的 S3 Files 挂载目标。 | 支持 `S3FilesMount`。 |
| `DockerVolumeMountStrategy(driver=...)` | `DockerSandboxClient` 需要在容器启动前通过卷驱动程序挂载存储。 | Docker 是唯一支持此策略的内置沙箱后端。`rclone` 驱动程序支持 `S3Mount`、`GCSMount`、`R2Mount`、`AzureBlobMount` 和 `BoxMount`。`mountpoint` 驱动程序支持 `S3Mount` 和 `GCSMount`。 |

</div>

### Docker 存储挂载升级 {#upgrade-docker-storage-mounts}

如果你曾在 v0.25.0 中将 `InContainerMountStrategy` 与 Docker 搭配使用，请在创建下一个会话之前更新应用的挂载配置。`DockerSandboxClient` 在创建和恢复会话时都会拒绝此策略，即使挂载是只读的。SDK 恢复会话时会使用已保存的沙箱状态中的挂载条目。要更改挂载策略，请使用更新后的清单创建新会话。

1. 更新 `SandboxRunConfig.manifest` 或 `SandboxAgent.default_manifest` 所用的、由应用管理的清单。请根据 Docker 访问存储的方式选择相应选项。
    - **Docker 卷驱动程序。** 将条目中的 `mount_strategy` 替换为 `DockerVolumeMountStrategy`，并为 Docker 守护进程配置兼容的卷驱动程序及其存储访问权限。保留条目的 `mount_path` 和 `read_only` 设置。将旧辅助程序模式中的存储设置迁移到挂载条目的相应字段或 `DockerVolumeMountStrategy.driver_options` 中。例如，如果你在 `MountpointMountPattern.options` 中设置了存储桶前缀，请保留该前缀，以便沙箱继续访问存储桶中的同一部分。
    - **主机挂载。** 对于 S3 Files 或其他由应用管理的存储，请使用可信的主机路径授权。请让应用或管理员在沙箱启动前，将存储挂载到运行 Docker 守护进程的主机上。移除旧的挂载条目，并根据可信的应用配置，将一个 `SandboxPathGrant` 添加到 `Manifest.extra_path_grants`。将 `host_path` 设置为 Docker 主机上的绝对挂载路径。将 `path` 设置为容器内的绝对 POSIX 路径。目标必须位于工作区根目录之外，且不得与该根目录的任何祖先路径相同。例如，工作区根目录为 `/workspace` 时，可使用 `/mnt/data`。如果沙箱只需要读取权限，请设置 `read_only=True`。更新智能体指令以及应用中所有引用旧挂载目标的路径。有关详情，请参阅[清单中的路径授权](guide.md#manifest)。
2. 使用更新后的清单创建新会话。如果直接使用客户端，请将清单传给 `DockerSandboxClient.create()`。如果使用运行器，请使用 Docker 客户端启动一次新的运行，不要传入之前的 `session`、`session_state`，以及任何包含先前沙箱会话状态的 `RunState`。要将已保存的工作区文件恢复到新容器中，请使用[工作区快照](guide.md#start-from-a-snapshot)。更新后的清单会为新会话提供挂载和授权。

## 支持的托管平台 {#supported-hosted-platforms}

需要托管环境时，通常可以沿用同一个 `SandboxAgent` 定义，只需在 [`SandboxRunConfig`][agents.run_config.SandboxRunConfig] 中更换沙箱客户端。

如果你使用的是已发布的 SDK，而不是从当前仓库检出的代码，请通过相应的包 extra 安装沙箱客户端的依赖项。

有关各提供商的配置说明及仓库中扩展代码示例的链接，请参阅 [examples/sandbox/extensions/README.md](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/README.md)。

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

### Modal 沙箱资源配置 {#size-modal-sandboxes}

使用 `ModalSandboxClientOptions.cpu` 和 `ModalSandboxClientOptions.memory` 为新的 Modal 沙箱请求资源。传入单个值时，按该值请求资源。传入含两项的 `(request, limit)` 元组时，第一项为请求值，第二项为上限。内存值以 MiB 为单位。

```python
from agents.extensions.sandbox import ModalSandboxClientOptions

options = ModalSandboxClientOptions(
    app_name="agents-sandbox",
    cpu=(1.0, 4.0),
    memory=(2048, 8192),
)
```

将 `cpu`、`memory` 或两者保留为 `None`，即可对相应资源使用 Modal 的默认值。所选值会保存在沙箱会话状态中，以便替代沙箱沿用相同的资源配置。

托管沙箱客户端提供各提供商专用的挂载策略。请选择最适合你的存储提供商的后端和挂载策略：

<div class="sandbox-nowrap-first-column-table" markdown="1">

| 后端 | 挂载说明 |
| --- | --- |
| Docker | 对支持的存储条目使用 `DockerVolumeMountStrategy`。对于已挂载到 Docker 主机的存储，请使用[可信的主机路径授权](#upgrade-docker-storage-mounts)。 |
| `ModalSandboxClient` | 支持使用 `ModalCloudBucketMountStrategy` 挂载 `S3Mount`、`R2Mount` 和通过 HMAC 进行身份验证的 `GCSMount` 的云存储桶。可以使用内联凭据或具名的 Modal Secret。 |
| `CloudflareSandboxClient` | 支持使用 `CloudflareBucketMountStrategy` 挂载 `S3Mount`、`R2Mount` 和通过 HMAC 进行身份验证的 `GCSMount` 的存储桶。 |
| `BlaxelSandboxClient` | 将 `BlaxelCloudBucketMountStrategy` 与 `S3Mount`、`R2Mount` 或 `GCSMount` 条目搭配使用，即可挂载云存储桶。还支持通过 `BlaxelDriveMount` 和 `BlaxelDriveMountStrategy` 使用持久化 Blaxel Drives；两者均可从 `agents.extensions.sandbox.blaxel` 导入。 |
| `DaytonaSandboxClient` | 支持使用 `DaytonaCloudBucketMountStrategy` 通过 `rclone` 挂载云存储；请将该策略与 `S3Mount`、`GCSMount`、`R2Mount`、`AzureBlobMount` 和 `BoxMount` 搭配使用。 |
| `E2BSandboxClient` | 支持使用 `E2BCloudBucketMountStrategy` 通过 `rclone` 挂载云存储；请将该策略与 `S3Mount`、`GCSMount`、`R2Mount`、`AzureBlobMount` 和 `BoxMount` 搭配使用。 |
| `VercelSandboxClient` | 将 `VercelCloudBucketMountStrategy` 与 `S3Mount` 条目搭配使用，即可在创建时挂载 S3 和 S3 兼容存储桶。仅支持在创建时挂载，已挂载存储桶的会话无法恢复，且使用内联凭据需要 `allow_s3_credential_exposure=True`。 |
| `DatabricksSandboxClient` | 支持通过 Unity Catalog 卷挂载云存储：[AWS](https://docs.databricks.com/aws/en/connect/unity-catalog/cloud-storage/)、[Azure](https://learn.microsoft.com/en-us/azure/databricks/connect/unity-catalog/cloud-storage/)、[GCP](https://docs.databricks.com/gcp/en/connect/unity-catalog/cloud-storage/) 或 [Cloudflare R2](https://docs.databricks.com/aws/en/connect/unity-catalog/cloud-storage/external-locations-r2)。无需显式指定 SDK 挂载策略。 |

</div>

挂载表列出了各后端支持挂载的存储类型。勾选标记不代表在模型控制的沙箱内运行的挂载辅助程序可以绕过凭据边界，也不意味着所有策略都能在没有凭据的情况下运行。只有当所选辅助程序无需受保护的权限即可运行时，Agents SDK 才会接受未经确认的容器内挂载。如果挂载需要受保护的权限，除非可信的应用代码针对确切的挂载路径明确确认允许暴露该权限，否则 SDK 会在启动沙箱或挂载辅助程序之前拒绝该挂载。

对于支持容器内挂载的后端，无需凭据的 `rclone` 挂载仅限于 S3、GCS、R2 和 Azure Blob。在容器内挂载 Box 需要非交互式身份验证来源，以及与该来源匹配的确认。`FuseMountPattern` 需要对广泛权限作出确认，因为即使没有配置内联凭据，`blobfuse2` 也会查找运行环境中已有的 Azure 权限。同样，`S3FilesMountPattern` 也需要对广泛权限作出确认，因为 `mount.s3files` 会使用运行环境中已有的 IAM 权限。

对于名为 `"data"` 的挂载条目，请保留与所配置权限匹配的确认操作所返回的 `Manifest` 副本：

```python
# Mount-scoped values such as inline access keys.
manifest = manifest.with_in_container_mount_credential_exposure_acknowledged("data")

# Broader authority such as managed or workload identity and external credential files.
manifest = manifest.with_in_container_mount_broad_credential_exposure_acknowledged("data")
```

请逐一传入需要确认的确切挂载路径。如果某个挂载使用两类权限，则需要分别确认。这些确认仅在运行时生效，不会被序列化。它们允许辅助程序接收凭据，但不会将凭据的使用范围限制在挂载路径内。请优先选择外部挂载策略或提供商原生挂载策略；如果无法采用这些策略，请使用仅限沙箱使用、有效期短且权限最小的凭据。

`VercelSandboxClientOptions(allow_s3_credential_exposure=True)` 仍可作为兼容性选项，用于在创建 Vercel 沙箱时通过作用域限于该挂载的内联凭据挂载 S3。此选项不授予凭据所能提供的广泛权限。

下表汇总了各后端可以直接挂载的远程存储条目。

<div class="sandbox-nowrap-first-column-table" markdown="1">

| 后端 | AWS S3 | Cloudflare R2 | GCS | Azure Blob 存储 | Box | S3 Files |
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

如需更多可运行的代码示例，请浏览 [examples/sandbox/](https://github.com/openai/openai-agents-python/tree/main/examples/sandbox)，其中涵盖本地运行、编程、记忆、任务转移和智能体组合等用法；托管沙箱客户端的代码示例请参阅 [examples/sandbox/extensions/](https://github.com/openai/openai-agents-python/tree/main/examples/sandbox/extensions)。

## 外部提供商 {#external-providers}

应用可以通过 `SandboxRunConfig(client=...)` 使用来自单独安装的软件包的沙箱客户端。有关实现约定和可运行的外部包示例，请参阅[沙箱提供商的构建](custom-providers.md)。