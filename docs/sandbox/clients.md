# Sandbox clients

Use this page to choose where sandbox work should run. In most cases, the `SandboxAgent` definition stays the same while the sandbox client and client-specific options change in [`SandboxRunConfig`][agents.run_config.SandboxRunConfig].

## Decision guide

<div class="sandbox-nowrap-first-column-table" markdown="1">

| Goal | Start with | Why |
| --- | --- | --- |
| Trusted local development on macOS or Linux | `UnixLocalSandboxClient` | No extra install; commands run as local host processes. |
| Basic container isolation | `DockerSandboxClient` | Runs work inside Docker with a specific image. |
| Hosted execution or production-style isolation | A hosted sandbox client | Moves the workspace boundary to a provider-managed environment. |

</div>

!!! warning "Unix-local execution limits"

    `UnixLocalSandboxClient` runs commands as local host processes. On Linux, this backend adds no OS-level confinement: commands can access files and network resources permitted by the host process and any external isolation. A workspace directory, `HOME`, or `cwd` does not restrict that access.

    On macOS, this backend uses `sandbox-exec` to apply filesystem restrictions. Those restrictions do not provide network isolation or the same boundary as a container.

    To set a 30-second timeout for a command, use `await session.exec(command, timeout=30)`. When that timeout expires, Unix-local tries to stop the command's process group and raises `ExecTimeoutError`. If your code or `asyncio.wait_for()` cancels the call first, the command can keep running and changing files.

    Use Unix-local for trusted local development or within an externally isolated environment. For untrusted commands, including commands influenced by untrusted inputs, choose an appropriately configured Docker or hosted sandbox, or provide external isolation. Review the selected environment's permissions, mounts, credentials, and network access for your workload.

## Local clients

For most users, start with one of these two sandbox clients:

<div class="sandbox-nowrap-first-column-table" markdown="1">

| Client | Install | Choose it when | Example |
| --- | --- | --- | --- |
| `UnixLocalSandboxClient` | none | Trusted local development on macOS or Linux, or execution within external isolation. | [Unix-local starter](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/unix_local_runner.py) |
| `DockerSandboxClient` | `openai-agents[docker]` | You want container isolation or a specific image to reproduce a target environment locally. | [Docker starter](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/docker/docker_runner.py) |

</div>

Unix-local provides a local workspace without requiring a container. Choose Docker or a hosted provider when you need an isolation boundary supplied by that backend or an image that matches another environment.

`SandboxPathGrant.host_path` is Docker-only and maps a host path to a different POSIX path inside the container. Unix-local supports only same-path grants. See [Manifest path grants](guide.md#manifest) for details.

### Limit host environment inheritance for Unix-local sessions

By default, `UnixLocalSandboxClient` starts every command environment from the complete host process environment. Set `inherit_host_environment=False` to pass only a conservative allowlist of host variables instead:

```python
from agents.sandbox.sandboxes.unix_local import UnixLocalSandboxClient

client = UnixLocalSandboxClient(
    inherit_host_environment=False,
    host_environment_allowlist={"PATH", "LANG", "SSL_CERT_FILE"},
)
```

When `inherit_host_environment=False` and `host_environment_allowlist` is omitted, the SDK allows `PATH`, `LANG`, `LC_ALL`, `LC_COLLATE`, `LC_CTYPE`, `LC_MESSAGES`, `LC_MONETARY`, `LC_NUMERIC`, `LC_TIME`, `TZ`, `TERM`, `TMPDIR`, `SSL_CERT_FILE`, `SSL_CERT_DIR`, `REQUESTS_CA_BUNDLE`, `NODE_EXTRA_CA_CERTS`, `UV_PYTHON`, `NO_COLOR`, `FORCE_COLOR`, and `CI`. Pass a custom collection to replace that default allowlist. A custom allowlist requires `inherit_host_environment=False`.

Values from `Manifest.environment` are applied after host filtering and override inherited values. Unix-local commands always receive the workspace root as `HOME`. The inheritance policy belongs to the current client rather than serialized session state, so `create(...)` and `resume(...)` apply the policy of the client that performs that operation.

This option filters inherited environment variables only; it does not add OS-level confinement. The Unix-local execution limits above still apply.

To switch from Unix-local to Docker, keep the agent definition the same and change only the run config:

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

Use this when you want container isolation or want the sandbox image to match the image used in another environment. See [examples/sandbox/docker/docker_runner.py](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/docker/docker_runner.py).

### Empty Docker command output on Windows

On Windows, a Docker connection over a named pipe can return empty output from `pty_exec_start(tty=False)` even when the command ran. The built-in sandbox shell uses this path. Check for file changes or other effects before retrying a command.

For a short, noninteractive command chosen by your application, call `session.exec()` on an existing Docker session prepared for your agent. Pass the agent's `run_as` identity. For example, this fixed command prints the session's workspace root:

```python
result = await session.exec("pwd", shell=False, user=agent.run_as)
print(result.stdout, result.stderr, result.exit_code)
```

Direct calls to `session.exec()` use the session's workspace root, which can differ from the shell tool's working directory. They bypass the tool's approvals and output limits. Only run commands your application chooses and authorizes.

### Disable Docker networking

Set `network_mode="none"` when a Docker sandbox must not have network access:

```python
options = DockerSandboxClientOptions(
    image="python:3.14-slim",
    network_mode="none",
)
```

The only supported explicit network mode is `"none"`; omit `network_mode` to preserve Docker's default behavior. A network-disabled sandbox cannot expose ports, so combining `network_mode="none"` with a non-empty `exposed_ports` tuple fails during option validation. The setting is stored in sandbox session state and reapplied if the SDK must create a replacement container while resuming that state.

### Label Docker containers

Set `labels` when an application needs to identify or manage the Docker containers created for sandbox sessions:

```python
options = DockerSandboxClientOptions(
    image="python:3.14-slim",
    labels={
        "com.example.owner": "agents-sdk",
        "com.example.environment": "development",
    },
)
```

The SDK passes these key-value pairs to Docker when it creates the container and stores them in [`DockerSandboxSessionState`][agents.sandbox.sandboxes.docker.DockerSandboxSessionState]. When a resumed session reconnects to an existing container, the SDK verifies that every persisted label still has the expected value and raises `ValueError` if the labels do not match. When the SDK creates a replacement container from the saved state, it reapplies the persisted labels.

## Mounts and remote storage

Mount entries describe what storage to expose; mount strategies describe how a sandbox backend attaches that storage. Import the built-in mount entries and generic strategies from `agents.sandbox.entries`. Hosted-provider strategies are available from `agents.extensions.sandbox` or the provider-specific extension package.

Common mount options:

- `mount_path`: where the storage appears in the sandbox. Relative paths are resolved under the manifest root; absolute paths are used as-is.
- `read_only`: defaults to `True`. Set `False` only when the sandbox should write back to the mounted storage.
- `mount_strategy`: required. Use a strategy that matches both the mount entry and the sandbox backend.

Mounts are treated as ephemeral workspace entries. Snapshot and persistence flows detach or skip mounted paths instead of copying mounted remote storage into the saved workspace.

<div class="sandbox-nowrap-first-column-table" markdown="1">

| Strategy or pattern | Use it when | Notes |
| --- | --- | --- |
| `InContainerMountStrategy(pattern=RcloneMountPattern(...))` | A compatible non-Docker sandbox can run `rclone`. | Supports S3, GCS, R2, Azure Blob, and Box. `RcloneMountPattern` can run in `fuse` mode or `nfs` mode. |
| `InContainerMountStrategy(pattern=MountpointMountPattern(...))` | A compatible non-Docker sandbox has `mount-s3` and needs Mountpoint-style S3 or S3-compatible access. | Supports `S3Mount` and `GCSMount`. |
| `InContainerMountStrategy(pattern=FuseMountPattern(...))` | A compatible non-Docker sandbox has `blobfuse2` and FUSE support. | Supports `AzureBlobMount`. |
| `InContainerMountStrategy(pattern=S3FilesMountPattern(...))` | A compatible non-Docker sandbox has `mount.s3files` and can reach an existing S3 Files mount target. | Supports `S3FilesMount`. |
| `DockerVolumeMountStrategy(driver=...)` | `DockerSandboxClient` should attach a volume-driver-backed mount before the container starts. | Docker is the only built-in sandbox backend that supports this strategy. The `rclone` driver supports `S3Mount`, `GCSMount`, `R2Mount`, `AzureBlobMount`, and `BoxMount`. The `mountpoint` driver supports `S3Mount` and `GCSMount`. |

</div>

### Upgrade Docker storage mounts

If you used `InContainerMountStrategy` with Docker in v0.25.0, update your application's mount configuration before creating the next session. `DockerSandboxClient` rejects this strategy during both creation and resume, including for read-only mounts. When the SDK resumes a session, it uses the mount entries from the saved sandbox state. To change the mount strategy, create a fresh session with the updated manifest.

1. Update the application-owned manifest used by `SandboxRunConfig.manifest` or `SandboxAgent.default_manifest`. Choose the option that matches how Docker will access the storage.
    - **Docker volume driver.** Replace the entry's `mount_strategy` with `DockerVolumeMountStrategy` and configure a compatible volume driver and its storage access for the Docker daemon. Preserve the entry's `mount_path` and `read_only` settings. Transfer storage settings from the old helper pattern to the corresponding mount entry fields or `DockerVolumeMountStrategy.driver_options`. For example, if you set a bucket prefix in `MountpointMountPattern.options`, carry that prefix over so the sandbox continues to see the same portion of the bucket.
    - **Host mount.** For S3 Files or other application-managed storage, use a trusted host-path grant. Have your application or an administrator mount the storage on the machine running the Docker daemon before starting the sandbox. Remove the old mount entry and add a `SandboxPathGrant` to `Manifest.extra_path_grants` from trusted application configuration. Set `host_path` to the absolute path of the mount on the Docker host. Set `path` to an absolute POSIX path inside the container. The target must be outside the workspace root and distinct from each of the root's ancestor paths. For example, use `/mnt/data` for a workspace rooted at `/workspace`. Set `read_only=True` when the sandbox only needs read access. Update the agent's instructions and any application paths that refer to the previous mount target. See [Manifest path grants](guide.md#manifest) for details.
2. Create a fresh session with the updated manifest. For direct client use, pass the manifest to `DockerSandboxClient.create()`. When using the runner, start a fresh run with the Docker client and leave out the previous `session`, `session_state`, and any `RunState` that contains the previous sandbox session state. To restore saved workspace files into the new container, use [a workspace snapshot](guide.md#start-from-a-snapshot). The updated manifest supplies the mounts and grants for the new session.

## Supported hosted platforms

When you need a hosted environment, the same `SandboxAgent` definition usually carries over and only the sandbox client changes in [`SandboxRunConfig`][agents.run_config.SandboxRunConfig].

If you are using the published SDK instead of this repository checkout, install sandbox-client dependencies through the matching package extra.

For provider-specific setup notes and links for the checked-in extension examples, see [examples/sandbox/extensions/README.md](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/README.md).

<div class="sandbox-nowrap-first-column-table" markdown="1">

| Client | Install | Example |
| --- | --- | --- |
| `BlaxelSandboxClient` | `openai-agents[blaxel]` | [Blaxel runner](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/blaxel_runner.py) |
| `CloudflareSandboxClient` | `openai-agents[cloudflare]` | [Cloudflare runner](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/cloudflare_runner.py) |
| `DatabricksSandboxClient` | `databricks-openai[sandbox]` | [Databricks runner](https://github.com/databricks/databricks-ai-bridge/blob/main/integrations/openai/examples/sandbox_runner.py) |
| `DaytonaSandboxClient` | `openai-agents[daytona]` | [Daytona runner](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/daytona/daytona_runner.py) |
| `E2BSandboxClient` | `openai-agents[e2b]` | [E2B runner](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/e2b_runner.py) |
| `ModalSandboxClient` | `openai-agents[modal]` | [Modal runner](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/modal_runner.py) |
| `VercelSandboxClient` | `openai-agents[vercel]` | [Vercel runner](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/vercel_runner.py) |

</div>

### Size Modal sandboxes

Use `ModalSandboxClientOptions.cpu` and `ModalSandboxClientOptions.memory` to request resources for a new Modal sandbox. A single value requests that amount. A two-item `(request, limit)` tuple uses the first item as the request and the second item as the limit. Memory values are in MiB.

```python
from agents.extensions.sandbox import ModalSandboxClientOptions

options = ModalSandboxClientOptions(
    app_name="agents-sandbox",
    cpu=(1.0, 4.0),
    memory=(2048, 8192),
)
```

Leave `cpu`, `memory`, or both as `None` to use Modal's default for each omitted resource. The selected values are preserved in sandbox session state so replacement sandboxes use the same resource configuration.

Hosted sandbox clients expose provider-specific mount strategies. Choose the backend and mount strategy that best fit your storage provider:

<div class="sandbox-nowrap-first-column-table" markdown="1">

| Backend | Mount notes |
| --- | --- |
| Docker | Uses `DockerVolumeMountStrategy` for supported storage entries. For storage mounted on the Docker host, use a [trusted host-path grant](#upgrade-docker-storage-mounts). |
| `ModalSandboxClient` | Supports cloud bucket mounts by using `ModalCloudBucketMountStrategy` with `S3Mount`, `R2Mount`, and HMAC-authenticated `GCSMount`. You can use inline credentials or a named Modal Secret. |
| `CloudflareSandboxClient` | Supports bucket mounts by using `CloudflareBucketMountStrategy` with `S3Mount`, `R2Mount`, and HMAC-authenticated `GCSMount`. |
| `BlaxelSandboxClient` | Supports cloud bucket mounts by pairing `BlaxelCloudBucketMountStrategy` with an `S3Mount`, `R2Mount`, or `GCSMount` entry. Also supports persistent Blaxel Drives with `BlaxelDriveMount` and `BlaxelDriveMountStrategy`, both available from `agents.extensions.sandbox.blaxel`. |
| `DaytonaSandboxClient` | Supports mounting cloud storage through `rclone` by using `DaytonaCloudBucketMountStrategy`; use it with `S3Mount`, `GCSMount`, `R2Mount`, `AzureBlobMount`, and `BoxMount`. |
| `E2BSandboxClient` | Supports mounting cloud storage through `rclone` by using `E2BCloudBucketMountStrategy`; use it with `S3Mount`, `GCSMount`, `R2Mount`, `AzureBlobMount`, and `BoxMount`. |
| `VercelSandboxClient` | Supports create-time-only S3 and S3-compatible bucket mounts by pairing `VercelCloudBucketMountStrategy` with an `S3Mount` entry; mounted sessions cannot be resumed, and inline credentials require `allow_s3_credential_exposure=True`. |
| `DatabricksSandboxClient` | Cloud storage mounting is supported through Unity Catalog Volumes: [AWS](https://docs.databricks.com/aws/en/connect/unity-catalog/cloud-storage/), [Azure](https://learn.microsoft.com/en-us/azure/databricks/connect/unity-catalog/cloud-storage/), [GCP](https://docs.databricks.com/gcp/en/connect/unity-catalog/cloud-storage/), or [Cloudflare R2](https://docs.databricks.com/aws/en/connect/unity-catalog/cloud-storage/external-locations-r2), and does not require an explicit SDK mount strategy. |

</div>

The mount tables describe which storage types each backend can execute. A check mark does not bypass the credential boundary for a mount helper that runs inside a model-controlled sandbox, and it does not mean that every strategy can operate without credentials. The Agents SDK accepts an in-container mount without an acknowledgement only when the selected helper can operate without protected authority. It rejects a mount that requires protected authority before starting the sandbox or mount helper unless trusted application code explicitly acknowledges the exposure for the exact mount path.

For backends that support in-container mounts, credentialless `rclone` mounts are limited to S3, GCS, R2, and Azure Blob. An in-container Box mount requires a non-interactive authentication source and the acknowledgement that matches that source. `FuseMountPattern` requires broad acknowledgement because `blobfuse2` discovers ambient Azure authority, even when no inline credential is configured. `S3FilesMountPattern` likewise requires broad acknowledgement because `mount.s3files` uses ambient IAM authority.

For a mount entry named `"data"`, retain the copied `Manifest` returned by the acknowledgement that matches the configured authority:

```python
# Mount-scoped values such as inline access keys.
manifest = manifest.with_in_container_mount_credential_exposure_acknowledged("data")

# Broader authority such as managed or workload identity and external credential files.
manifest = manifest.with_in_container_mount_broad_credential_exposure_acknowledged("data")
```

Pass every exact mount path that needs the acknowledgement. A mount that uses both authority classes requires both acknowledgements. The acknowledgements are runtime-only, are not serialized, and permit the helper to receive credentials without confining credential use to the mounted path. Prefer an external or provider-native strategy when available, and otherwise use sandbox-scoped, short-lived, least-privilege credentials.

`VercelSandboxClientOptions(allow_s3_credential_exposure=True)` remains a compatibility option for create-time Vercel S3 mounts with inline mount-scoped credentials. It does not authorize broad credential authority.

The table below summarizes which remote storage entries each backend can mount directly.

<div class="sandbox-nowrap-first-column-table" markdown="1">

| Backend | AWS S3 | Cloudflare R2 | GCS | Azure Blob Storage | Box | S3 Files |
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

Databricks sandboxes reach Azure storage through Unity Catalog on [ADLS Gen2](https://learn.microsoft.com/en-us/azure/databricks/connect/unity-catalog/cloud-storage/external-locations-adls).

For more runnable examples, browse [examples/sandbox/](https://github.com/openai/openai-agents-python/tree/main/examples/sandbox) for local, coding, memory, handoff, and agent-composition patterns, and [examples/sandbox/extensions/](https://github.com/openai/openai-agents-python/tree/main/examples/sandbox/extensions) for hosted sandbox clients.

### Blaxel Drives

For persistent storage, use `BlaxelDriveMount` with `BlaxelDriveMountStrategy`. Drives are writable by default. Set `drive_read_only=True` on the mount to require read-only access. If the client can't enforce that mode, setup fails.

Only a newly created sandbox whose identity the SDK can verify can acquire new Drive attachments. For an existing sandbox, the Drive, subdirectory, target path and access mode must already match. The SDK leaves borrowed attachments in place during cleanup. If creation encounters an existing name, reuse requires a manifest containing only Drive entries, without account provisioning or workspace snapshots. Choose an unused sandbox name for other configurations.

## External providers

Applications can supply a sandbox client from a separately installed package through `SandboxRunConfig(client=...)`. See [Build a sandbox provider](custom-providers.md) for the authoring contract and a runnable external-package example.
