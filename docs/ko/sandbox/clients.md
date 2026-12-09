---
search:
  exclude: true
---
# 샌드박스 클라이언트

이 페이지에서 샌드박스 작업을 실행할 위치를 선택할 수 있습니다. 대부분의 경우 `SandboxAgent` 정의는 그대로 유지하고, [`SandboxRunConfig`][agents.run_config.SandboxRunConfig]에서 샌드박스 클라이언트와 클라이언트별 옵션만 변경합니다.

## 선택 가이드 {#decision-guide}

<div class="sandbox-nowrap-first-column-table" markdown="1">

| 목표 | 시작할 항목 | 이유 |
| --- | --- | --- |
| macOS 또는 Linux에서 신뢰할 수 있는 로컬 개발 | `UnixLocalSandboxClient` | 추가 설치가 필요 없으며, 명령이 로컬 호스트 프로세스로 실행됩니다. |
| 기본적인 컨테이너 격리 | `DockerSandboxClient` | 특정 이미지를 사용하는 Docker 내부에서 작업을 실행합니다. |
| 호스티드 실행 또는 프로덕션 수준의 격리 | 호스티드 샌드박스 클라이언트 | 작업 공간 경계를 공급자가 관리하는 환경으로 이동합니다. |

</div>

!!! warning "Unix-local 실행 제한"

    `UnixLocalSandboxClient`는 명령을 로컬 호스트 프로세스로 실행합니다. Linux에서 이 백엔드는 OS 수준의 제한을 추가하지 않습니다. 명령은 호스트 프로세스와 외부 격리에서 허용하는 파일 및 네트워크 리소스에 접근할 수 있습니다. 작업 공간 디렉터리, `HOME` 또는 `cwd`는 이러한 접근을 제한하지 않습니다.

    macOS에서 이 백엔드는 `sandbox-exec`을 사용하여 파일 시스템 제한을 적용합니다. 이러한 제한은 네트워크 격리나 컨테이너와 동일한 수준의 경계를 제공하지 않습니다.

    명령에 30초 제한 시간을 설정하려면 `await session.exec(command, timeout=30)`을 사용합니다. 제한 시간이 만료되면 Unix-local은 명령의 프로세스 그룹을 중지하려고 시도한 후 `ExecTimeoutError`을 발생시킵니다. 코드 또는 `asyncio.wait_for()`이 먼저 호출을 취소하면 명령이 계속 실행되면서 파일을 변경할 수 있습니다.

    신뢰할 수 있는 로컬 개발이나 외부에서 격리된 환경 내에서 Unix-local을 사용하세요. 신뢰할 수 없는 입력의 영향을 받는 명령을 포함하여 신뢰할 수 없는 명령에는 적절히 구성된 Docker 또는 호스티드 샌드박스를 선택하거나 외부 격리를 제공하세요. 워크로드에 맞게 선택한 환경의 권한, 마운트, 자격 증명 및 네트워크 접근을 검토하세요.

## 로컬 클라이언트 {#local-clients}

대부분의 사용자는 다음 두 샌드박스 클라이언트 중 하나로 시작하는 것이 좋습니다.

<div class="sandbox-nowrap-first-column-table" markdown="1">

| 클라이언트 | 설치 | 선택할 상황 | 예제 |
| --- | --- | --- | --- |
| `UnixLocalSandboxClient` | 없음 | macOS 또는 Linux에서 신뢰할 수 있는 로컬 개발을 수행하거나 외부 격리 내에서 실행하는 경우 | [Unix-local 시작 예제](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/unix_local_runner.py) |
| `DockerSandboxClient` | `openai-agents[docker]` | 컨테이너 격리가 필요하거나 대상 환경을 로컬에서 재현하기 위해 특정 이미지를 사용하려는 경우 | [Docker 시작 예제](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/docker/docker_runner.py) |

</div>

Unix-local은 컨테이너 없이 로컬 작업 공간을 제공합니다. 해당 백엔드가 제공하는 격리 경계가 필요하거나 다른 환경과 일치하는 이미지가 필요한 경우 Docker 또는 호스티드 공급자를 선택하세요.

`SandboxPathGrant.host_path`는 Docker에서만 사용할 수 있으며 호스트 경로를 컨테이너 내부의 다른 POSIX 경로에 매핑합니다. Unix-local은 동일 경로에 대한 허용만 지원합니다. 자세한 내용은 [매니페스트 경로 허용](guide.md#manifest)을 참조하세요.

### Unix-local 세션의 호스트 환경 상속 제한 {#limit-host-environment-inheritance-for-unix-local-sessions}

기본적으로 `UnixLocalSandboxClient`는 모든 명령 환경을 호스트 프로세스의 전체 환경에서 시작합니다. 대신 보수적인 호스트 변수 허용 목록만 전달하려면 `inherit_host_environment=False`을 설정하세요.

```python
from agents.sandbox.sandboxes.unix_local import UnixLocalSandboxClient

client = UnixLocalSandboxClient(
    inherit_host_environment=False,
    host_environment_allowlist={"PATH", "LANG", "SSL_CERT_FILE"},
)
```

`inherit_host_environment=False`이고 `host_environment_allowlist`을 생략하면 SDK는 `PATH`, `LANG`, `LC_ALL`, `LC_COLLATE`, `LC_CTYPE`, `LC_MESSAGES`, `LC_MONETARY`, `LC_NUMERIC`, `LC_TIME`, `TZ`, `TERM`, `TMPDIR`, `SSL_CERT_FILE`, `SSL_CERT_DIR`, `REQUESTS_CA_BUNDLE`, `NODE_EXTRA_CA_CERTS`, `UV_PYTHON`, `NO_COLOR`, `FORCE_COLOR` 및 `CI`을 허용합니다. 기본 허용 목록을 대체하려면 사용자 지정 컬렉션을 전달하세요. 사용자 지정 허용 목록에는 `inherit_host_environment=False`가 필요합니다.

`Manifest.environment`의 값은 호스트 필터링 후 적용되며 상속된 값을 재정의합니다. Unix-local 명령은 항상 작업 공간 루트를 `HOME`로 전달받습니다. 상속 정책은 직렬화된 세션 상태가 아니라 현재 클라이언트에 속하므로 `create(...)`와 `resume(...)`에는 해당 작업을 수행하는 클라이언트의 정책이 적용됩니다.

이 옵션은 상속된 환경 변수만 필터링하며 OS 수준의 제한을 추가하지 않습니다. 앞에서 설명한 Unix-local 실행 제한은 계속 적용됩니다.

Unix-local에서 Docker로 전환하려면 에이전트 정의를 그대로 유지하고 실행 구성만 변경하세요.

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

컨테이너 격리가 필요하거나 샌드박스 이미지를 다른 환경에서 사용하는 이미지와 일치시키려는 경우 사용하세요. [examples/sandbox/docker/docker_runner.py](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/docker/docker_runner.py)를 참조하세요.

### Docker 네트워킹 비활성화 {#disable-docker-networking}

Docker 샌드박스의 네트워크 접근을 차단해야 하는 경우 `network_mode="none"`를 설정하세요.

```python
options = DockerSandboxClientOptions(
    image="python:3.14-slim",
    network_mode="none",
)
```

명시적으로 지원되는 유일한 네트워크 모드는 `"none"`입니다. Docker의 기본 동작을 유지하려면 `network_mode`을 생략하세요. 네트워크가 비활성화된 샌드박스는 포트를 노출할 수 없으므로 `network_mode="none"`을 비어 있지 않은 `exposed_ports` 튜플과 함께 사용하면 옵션 검증 중 실패합니다. 이 설정은 샌드박스 세션 상태에 저장되며, 해당 상태를 재개하는 동안 SDK가 대체 컨테이너를 생성해야 하는 경우 다시 적용됩니다.

### Docker 컨테이너 레이블 지정 {#label-docker-containers}

애플리케이션에서 샌드박스 세션용으로 생성된 Docker 컨테이너를 식별하거나 관리해야 하는 경우 `labels`를 설정하세요.

```python
options = DockerSandboxClientOptions(
    image="python:3.14-slim",
    labels={
        "com.example.owner": "agents-sdk",
        "com.example.environment": "development",
    },
)
```

SDK는 컨테이너를 생성할 때 이러한 키-값 쌍을 Docker에 전달하고 [`DockerSandboxSessionState`][agents.sandbox.sandboxes.docker.DockerSandboxSessionState]에 저장합니다. 재개된 세션이 기존 컨테이너에 다시 연결되면 SDK는 유지된 모든 레이블에 예상 값이 그대로 있는지 확인하고, 레이블이 일치하지 않으면 `ValueError`을 발생시킵니다. SDK가 저장된 상태에서 대체 컨테이너를 생성하면 유지된 레이블을 다시 적용합니다.

## 마운트 및 원격 스토리지 {#mounts-and-remote-storage}

마운트 항목은 노출할 스토리지를 설명하고, 마운트 전략은 샌드박스 백엔드가 해당 스토리지를 연결하는 방식을 설명합니다. 기본 제공 마운트 항목과 범용 전략은 `agents.sandbox.entries`에서 가져옵니다. 호스티드 공급자 전략은 `agents.extensions.sandbox` 또는 공급자별 확장 패키지에서 사용할 수 있습니다.

일반적인 마운트 옵션은 다음과 같습니다.

- `mount_path`: 스토리지가 샌드박스에 표시되는 위치입니다. 상대 경로는 매니페스트 루트를 기준으로 해석되고 절대 경로는 그대로 사용됩니다.
- `read_only`: 기본값은 `True`입니다. 샌드박스에서 마운트된 스토리지에 변경 사항을 다시 기록해야 하는 경우에만 `False`을 설정하세요.
- `mount_strategy`: 필수 항목입니다. 마운트 항목과 샌드박스 백엔드에 모두 맞는 전략을 사용하세요.

마운트는 임시 작업 공간 항목으로 취급됩니다. 스냅샷 및 지속성 흐름에서는 마운트된 원격 스토리지를 저장된 작업 공간으로 복사하지 않고 마운트된 경로를 분리하거나 건너뜁니다.

<div class="sandbox-nowrap-first-column-table" markdown="1">

| 전략 또는 패턴 | 사용할 상황 | 참고 |
| --- | --- | --- |
| `InContainerMountStrategy(pattern=RcloneMountPattern(...))` | 호환되는 비 Docker 샌드박스에서 `rclone`을 실행할 수 있는 경우 | S3, GCS, R2, Azure Blob 및 Box를 지원합니다. `RcloneMountPattern`은 `fuse` 모드 또는 `nfs` 모드로 실행할 수 있습니다. |
| `InContainerMountStrategy(pattern=MountpointMountPattern(...))` | 호환되는 비 Docker 샌드박스에 `mount-s3`가 있고 Mountpoint 방식의 S3 또는 S3 호환 접근이 필요한 경우 | `S3Mount` 및 `GCSMount`을 지원합니다. |
| `InContainerMountStrategy(pattern=FuseMountPattern(...))` | 호환되는 비 Docker 샌드박스에 `blobfuse2`와 FUSE 지원이 있는 경우 | `AzureBlobMount`을 지원합니다. |
| `InContainerMountStrategy(pattern=S3FilesMountPattern(...))` | 호환되는 비 Docker 샌드박스에 `mount.s3files`가 있고 기존 S3 Files 마운트 대상에 연결할 수 있는 경우 | `S3FilesMount`을 지원합니다. |
| `DockerVolumeMountStrategy(driver=...)` | 컨테이너가 시작되기 전에 `DockerSandboxClient`가 볼륨 드라이버 기반 마운트를 연결해야 하는 경우 | Docker는 이 전략을 지원하는 유일한 기본 제공 샌드박스 백엔드입니다. `rclone` 드라이버는 `S3Mount`, `GCSMount`, `R2Mount`, `AzureBlobMount` 및 `BoxMount`을 지원합니다. `mountpoint` 드라이버는 `S3Mount` 및 `GCSMount`를 지원합니다. |

</div>

### Docker 스토리지 마운트 업그레이드 {#upgrade-docker-storage-mounts}

v0.25.0에서 Docker와 함께 `InContainerMountStrategy`를 사용했다면 다음 세션을 생성하기 전에 애플리케이션의 마운트 구성을 업데이트하세요. `DockerSandboxClient`은 읽기 전용 마운트를 포함하여 생성 및 재개 시 이 전략을 거부합니다. SDK는 세션을 재개할 때 저장된 샌드박스 상태의 마운트 항목을 사용합니다. 마운트 전략을 변경하려면 업데이트된 매니페스트로 새 세션을 생성하세요.

1. `SandboxRunConfig.manifest` 또는 `SandboxAgent.default_manifest`에서 사용하는 애플리케이션 소유 매니페스트를 업데이트하세요. Docker에서 스토리지에 접근하는 방식과 일치하는 옵션을 선택하세요.
    - **Docker 볼륨 드라이버.** 항목의 `mount_strategy`을 `DockerVolumeMountStrategy`으로 바꾸고, Docker 데몬을 위한 호환 볼륨 드라이버와 해당 스토리지 접근을 구성하세요. 항목의 `mount_path` 및 `read_only` 설정은 유지하세요. 이전 헬퍼 패턴의 스토리지 설정을 해당 마운트 항목 필드 또는 `DockerVolumeMountStrategy.driver_options`으로 이전하세요. 예를 들어 `MountpointMountPattern.options`에서 버킷 접두사를 설정했다면 샌드박스가 버킷의 동일한 부분을 계속 볼 수 있도록 해당 접두사를 이전하세요.
    - **호스트 마운트.** S3 Files 또는 애플리케이션에서 관리하는 다른 스토리지에는 신뢰할 수 있는 호스트 경로 허용을 사용하세요. 샌드박스를 시작하기 전에 애플리케이션 또는 관리자가 Docker 데몬을 실행하는 머신에 스토리지를 마운트해야 합니다. 이전 마운트 항목을 제거하고 신뢰할 수 있는 애플리케이션 구성에서 `SandboxPathGrant`를 `Manifest.extra_path_grants`에 추가하세요. `host_path`을 Docker 호스트에 있는 마운트의 절대 경로로 설정하세요. `path`을 컨테이너 내부의 절대 POSIX 경로로 설정하세요. 대상은 작업 공간 루트 외부에 있어야 하며 루트의 각 상위 경로와 달라야 합니다. 예를 들어 루트가 `/workspace`인 작업 공간에는 `/mnt/data`을 사용하세요. 샌드박스에 읽기 접근만 필요한 경우 `read_only=True`을 설정하세요. 에이전트의 instructions와 이전 마운트 대상을 참조하는 모든 애플리케이션 경로를 업데이트하세요. 자세한 내용은 [매니페스트 경로 허용](guide.md#manifest)을 참조하세요.
2. 업데이트된 매니페스트로 새 세션을 생성하세요. 클라이언트를 직접 사용하는 경우 매니페스트를 `DockerSandboxClient.create()`에 전달하세요. 러너를 사용할 때는 Docker 클라이언트로 새 실행을 시작하고 이전 `session`, `session_state` 및 이전 샌드박스 세션 상태가 포함된 모든 `RunState`를 제외하세요. 저장된 작업 공간 파일을 새 컨테이너로 복원하려면 [작업 공간 스냅샷](guide.md#start-from-a-snapshot)을 사용하세요. 업데이트된 매니페스트가 새 세션의 마운트와 허용을 제공합니다.

## 지원되는 호스티드 플랫폼 {#supported-hosted-platforms}

호스티드 환경이 필요한 경우 일반적으로 동일한 `SandboxAgent` 정의를 그대로 사용하고 [`SandboxRunConfig`][agents.run_config.SandboxRunConfig]에서 샌드박스 클라이언트만 변경합니다.

이 저장소의 체크아웃 대신 배포된 SDK를 사용하는 경우 일치하는 패키지 extra를 통해 샌드박스 클라이언트 종속성을 설치하세요.

공급자별 설정 참고 사항과 저장소에 포함된 확장 예제 링크는 [examples/sandbox/extensions/README.md](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/README.md)를 참조하세요.

<div class="sandbox-nowrap-first-column-table" markdown="1">

| 클라이언트 | 설치 | 예제 |
| --- | --- | --- |
| `BlaxelSandboxClient` | `openai-agents[blaxel]` | [Blaxel 러너](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/blaxel_runner.py) |
| `CloudflareSandboxClient` | `openai-agents[cloudflare]` | [Cloudflare 러너](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/cloudflare_runner.py) |
| `DatabricksSandboxClient` | `databricks-openai[sandbox]` | [Databricks 러너](https://github.com/databricks/databricks-ai-bridge/blob/main/integrations/openai/examples/sandbox_runner.py) |
| `DaytonaSandboxClient` | `openai-agents[daytona]` | [Daytona 러너](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/daytona/daytona_runner.py) |
| `E2BSandboxClient` | `openai-agents[e2b]` | [E2B 러너](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/e2b_runner.py) |
| `ModalSandboxClient` | `openai-agents[modal]` | [Modal 러너](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/modal_runner.py) |
| `VercelSandboxClient` | `openai-agents[vercel]` | [Vercel 러너](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/extensions/vercel_runner.py) |

</div>

### Modal 샌드박스 크기 지정 {#size-modal-sandboxes}

새 Modal 샌드박스의 리소스를 요청하려면 `ModalSandboxClientOptions.cpu`와 `ModalSandboxClientOptions.memory`을 사용하세요. 단일 값은 해당 수량을 요청합니다. 항목이 두 개인 `(request, limit)` 튜플에서는 첫 번째 항목을 요청값으로, 두 번째 항목을 제한값으로 사용합니다. 메모리 값의 단위는 MiB입니다.

```python
from agents.extensions.sandbox import ModalSandboxClientOptions

options = ModalSandboxClientOptions(
    app_name="agents-sandbox",
    cpu=(1.0, 4.0),
    memory=(2048, 8192),
)
```

생략한 각 리소스에 Modal의 기본값을 사용하려면 `cpu`, `memory` 또는 둘 다를 `None`로 두세요. 선택한 값은 샌드박스 세션 상태에 유지되므로 대체 샌드박스에서도 동일한 리소스 구성을 사용합니다.

호스티드 샌드박스 클라이언트는 공급자별 마운트 전략을 제공합니다. 스토리지 공급자에 가장 적합한 백엔드와 마운트 전략을 선택하세요.

<div class="sandbox-nowrap-first-column-table" markdown="1">

| 백엔드 | 마운트 참고 사항 |
| --- | --- |
| Docker | 지원되는 스토리지 항목에 `DockerVolumeMountStrategy`을 사용합니다. Docker 호스트에 마운트된 스토리지에는 [신뢰할 수 있는 호스트 경로 허용](#upgrade-docker-storage-mounts)을 사용하세요. |
| `ModalSandboxClient` | `S3Mount`, `R2Mount` 및 HMAC 인증 `GCSMount`과 함께 `ModalCloudBucketMountStrategy`을 사용하여 클라우드 버킷 마운트를 지원합니다. 인라인 자격 증명 또는 이름이 지정된 Modal Secret을 사용할 수 있습니다. |
| `CloudflareSandboxClient` | `S3Mount`, `R2Mount` 및 HMAC 인증 `GCSMount`과 함께 `CloudflareBucketMountStrategy`를 사용하여 버킷 마운트를 지원합니다. |
| `BlaxelSandboxClient` | `BlaxelCloudBucketMountStrategy`을 `S3Mount`, `R2Mount` 또는 `GCSMount` 항목과 연결하여 클라우드 버킷 마운트를 지원합니다. 또한 `BlaxelDriveMount` 및 `BlaxelDriveMountStrategy`를 사용하는 영구 Blaxel Drive를 지원하며, 둘 다 `agents.extensions.sandbox.blaxel`에서 사용할 수 있습니다. |
| `DaytonaSandboxClient` | `DaytonaCloudBucketMountStrategy`을 사용하여 `rclone`을 통한 클라우드 스토리지 마운트를 지원합니다. `S3Mount`, `GCSMount`, `R2Mount`, `AzureBlobMount` 및 `BoxMount`와 함께 사용하세요. |
| `E2BSandboxClient` | `E2BCloudBucketMountStrategy`을 사용하여 `rclone`을 통한 클라우드 스토리지 마운트를 지원합니다. `S3Mount`, `GCSMount`, `R2Mount`, `AzureBlobMount` 및 `BoxMount`와 함께 사용하세요. |
| `VercelSandboxClient` | `VercelCloudBucketMountStrategy`를 `S3Mount` 항목과 연결하여 생성 시점에만 S3 및 S3 호환 버킷 마운트를 지원합니다. 마운트된 세션은 재개할 수 없으며 인라인 자격 증명에는 `allow_s3_credential_exposure=True`이 필요합니다. |
| `DatabricksSandboxClient` | Unity Catalog Volumes를 통해 클라우드 스토리지 마운트를 지원합니다. [AWS](https://docs.databricks.com/aws/en/connect/unity-catalog/cloud-storage/), [Azure](https://learn.microsoft.com/en-us/azure/databricks/connect/unity-catalog/cloud-storage/), [GCP](https://docs.databricks.com/gcp/en/connect/unity-catalog/cloud-storage/) 또는 [Cloudflare R2](https://docs.databricks.com/aws/en/connect/unity-catalog/cloud-storage/external-locations-r2)를 사용할 수 있으며 명시적인 SDK 마운트 전략은 필요하지 않습니다. |

</div>

마운트 표는 각 백엔드에서 실행할 수 있는 스토리지 유형을 설명합니다. 체크 표시는 모델이 제어하는 샌드박스 내부에서 실행되는 마운트 헬퍼의 자격 증명 경계를 우회하지 않으며, 모든 전략이 자격 증명 없이 작동할 수 있다는 의미도 아닙니다. Agents SDK는 선택한 헬퍼가 보호된 권한 없이 작동할 수 있는 경우에만 별도의 승인 없이 컨테이너 내부 마운트를 허용합니다. 보호된 권한이 필요한 마운트의 경우, 신뢰할 수 있는 애플리케이션 코드가 정확한 마운트 경로의 노출을 명시적으로 승인하지 않으면 샌드박스 또는 마운트 헬퍼를 시작하기 전에 거부합니다.

컨테이너 내부 마운트를 지원하는 백엔드에서 자격 증명이 없는 `rclone` 마운트는 S3, GCS, R2 및 Azure Blob으로 제한됩니다. 컨테이너 내부 Box 마운트에는 비대화형 인증 소스와 해당 소스에 맞는 승인이 필요합니다. `FuseMountPattern`에는 인라인 자격 증명이 구성되지 않은 경우에도 `blobfuse2`이 환경에 존재하는 Azure 권한을 검색하므로 광범위한 승인이 필요합니다. 마찬가지로 `S3FilesMountPattern`에는 `mount.s3files`가 환경에 존재하는 IAM 권한을 사용하므로 광범위한 승인이 필요합니다.

이름이 `"data"`인 마운트 항목의 경우 구성된 권한과 일치하는 승인에서 반환된 복사된 `Manifest`를 유지하세요.

```python
# Mount-scoped values such as inline access keys.
manifest = manifest.with_in_container_mount_credential_exposure_acknowledged("data")

# Broader authority such as managed or workload identity and external credential files.
manifest = manifest.with_in_container_mount_broad_credential_exposure_acknowledged("data")
```

승인이 필요한 모든 정확한 마운트 경로를 전달하세요. 두 권한 클래스를 모두 사용하는 마운트에는 두 승인이 모두 필요합니다. 승인은 런타임에만 적용되고 직렬화되지 않으며, 자격 증명 사용을 마운트된 경로로 제한하지 않은 채 헬퍼가 자격 증명을 받을 수 있게 합니다. 가능한 경우 외부 또는 공급자 네이티브 전략을 우선 사용하고, 그렇지 않으면 샌드박스 범위의 수명이 짧은 최소 권한 자격 증명을 사용하세요.

`VercelSandboxClientOptions(allow_s3_credential_exposure=True)`는 마운트 범위의 인라인 자격 증명을 사용하는 생성 시점 Vercel S3 마운트를 위한 호환성 옵션으로 유지됩니다. 이 옵션은 광범위한 자격 증명 권한을 승인하지 않습니다.

아래 표는 각 백엔드가 직접 마운트할 수 있는 원격 스토리지 항목을 요약합니다.

<div class="sandbox-nowrap-first-column-table" markdown="1">

| 백엔드 | AWS S3 | Cloudflare R2 | GCS | Azure Blob Storage | Box | S3 Files |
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

Databricks 샌드박스는 [ADLS Gen2](https://learn.microsoft.com/en-us/azure/databricks/connect/unity-catalog/cloud-storage/external-locations-adls)의 Unity Catalog를 통해 Azure 스토리지에 접근합니다.

실행 가능한 더 많은 예제는 로컬, 코딩, 메모리, 핸드오프 및 에이전트 구성 패턴을 제공하는 [examples/sandbox/](https://github.com/openai/openai-agents-python/tree/main/examples/sandbox)와 호스티드 샌드박스 클라이언트를 제공하는 [examples/sandbox/extensions/](https://github.com/openai/openai-agents-python/tree/main/examples/sandbox/extensions)에서 확인할 수 있습니다.

## 외부 공급자 {#external-providers}

애플리케이션은 `SandboxRunConfig(client=...)`을 통해 별도로 설치된 패키지의 샌드박스 클라이언트를 제공할 수 있습니다. 작성 규약과 실행 가능한 외부 패키지 예제는 [샌드박스 공급자 빌드](custom-providers.md)를 참조하세요.