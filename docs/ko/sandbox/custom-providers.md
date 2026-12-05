---
search:
  exclude: true
---
# 샌드박스 제공자 만들기

자체 Python 패키지로 샌드박스 클라이언트를 배포할 수 있습니다. 애플리케이션은 클라이언트를 임포트하고 인스턴스를 `SandboxRunConfig(client=...)`에 전달합니다. SDK가 패키지를 임포트하거나 `agents.extensions.sandbox`에 추가하거나 Python 진입점을 통해 패키지를 검색할 필요는 없습니다.

이 가이드에서는 모델 제공자가 아닌 샌드박스 실행 제공자를 다룹니다. 외부 `Runner`가 여전히 모델 턴, 승인, 핸드오프, 실행 기록을 관리합니다. 클라이언트와 세션은 실행 환경을 구현합니다.

## 실제로 동작하는 외부 패키지로 시작하기 {#start-with-a-working-external-package}

[외부 제공자 코드 예제](https://github.com/openai/openai-agents-python/tree/main/examples/sandbox/external_provider)는 자체 `pyproject.toml`, 임포트용 패키지, 실행 가능한 데모를 갖춘 별도로 설치 가능한 배포 패키지입니다. SDK의 `DockerSandboxClient`를 구성 요소로 사용하여 `ExampleDockerClient`를 구현합니다. 이 예제는 실제 Docker 실행 환경을 통해 패키징 방식과 클라이언트의 역할 범위를 보여 줍니다. 새로운 컨테이너 엔진이나 공개된 서드파티 서비스는 아닙니다.

예제 패키지를 설치한 후 애플리케이션 코드에서 클라이언트를 생성합니다.

```python
import docker
from example_docker_provider import ExampleDockerClient, ExampleDockerOptions

from agents import RunConfig
from agents.sandbox import SandboxRunConfig
from agents.sandbox.sandboxes.docker import DockerSandboxClient

connection = docker.from_env()
client = ExampleDockerClient(DockerSandboxClient(connection))
run_config = RunConfig(
    sandbox=SandboxRunConfig(
        client=client,
        options=ExampleDockerOptions(image="python:3.14-slim"),
    ),
)
# Pass run_config to Runner.run(...).
# Close connection after all runs using this client have finished.
```

[데모](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/external_provider/src/example_docker_provider/demo.py)는 `try`/`finally`를 사용한 연결의 전체 수명 주기를 보여 줍니다. `ScriptedModel`과 함께 실제 컨테이너를 사용하므로 데모에 모델 API 키나 모델 요청이 필요하지 않습니다. 러너는 샌드박스 세션을 생성하고 정리합니다. 애플리케이션이 생성한 Docker 연결은 애플리케이션이 닫습니다.

이 예제에는 타입이 지정된 `ExampleDockerOptions` 인스턴스가 필요합니다. `SandboxRunConfig`에 전달된 딕셔너리 형식의 옵션은 클라이언트의 백엔드 ID에 따라 파싱되며, 이 예제에서도 백엔드 ID는 `docker`로 유지됩니다. 어댑터는 세션을 생성하기 전에 이렇게 파싱된 Docker 옵션을 거부합니다. 또한 자체 옵션 모델에서 알 수 없는 필드도 거부합니다. 어댑터는 허용된 설정을 그대로 유지하거나 위임하기 전에 지원하지 않는 입력을 거부해야 합니다. 특히 격리를 제어하는 설정에서 이 원칙이 중요합니다. Docker 네트워킹 및 기타 고급 옵션에는 `DockerSandboxClient`를 직접 사용하세요.

기존 백엔드가 이미 필요한 런타임을 구현하고 있다면 컴포지션을 사용하세요. 위임 대상의 `SandboxSession`을 변경 없이 반환하고, 직렬화와 재개도 동일한 백엔드에 위임하세요. 이 예제에서는 기반 세션이 여전히 Docker 세션이므로 `backend_id = "docker"`와 Docker의 상태 타입을 유지합니다. 독립적인 영구 저장 상태 형식을 도입하거나 추가적인 격리를 제공한다고 주장하지 않습니다.

## 새로운 실행 런타임 구현 {#implement-a-new-execution-runtime}

마이크로 VM 서비스와 같은 다른 런타임을 위한 백엔드에는 자체 클라이언트와 세션 구현이 필요합니다. 관련 인터페이스는 `agents.sandbox.session`에서 내보냅니다.

| 인터페이스 | 역할 |
| --- | --- |
| `BaseSandboxClient` | 세션을 생성, 재개, 삭제하고 백엔드 상태를 직렬화 및 역직렬화합니다. |
| `BaseSandboxClientOptions` | 제공자별 생성 옵션을 검증하고 타입이 지정된 JSON 파싱을 지원합니다. |
| `BaseSandboxSession` | 명령을 실행하고, 파일에 접근하고, 런타임 수명 주기를 관리하고, 작업 공간의 내용을 영구 저장하거나 복원합니다. |
| `SandboxSessionState` | 재개에 필요한 제공자 식별 정보와 작업 공간 상태를 나타냅니다. |
| `SandboxSession` | SDK의 계측 기능과 의존성 수명 주기 관리 기능으로 백엔드 세션을 감쌉니다. |

클라이언트에 `create`, `resume`, `delete`, `deserialize_session_state`를 구현하세요. 완전히 새로운 런타임에는 고유하고 안정적인 `backend_id`를 지정하세요. 러너는 저장된 샌드박스 상태를 복원할 때 이 식별자를 확인합니다. 자격 증명, SDK 연결, 신뢰할 수 있는 실행 파일 선택에 관한 정보는 모델에 노출되는 옵션이나 직렬화된 상태에 넣지 말고 활성 클라이언트에서 관리하세요.

`create` 메서드는 `manifest`, `snapshot` 및 개발자가 정의한 `options` 객체를 받습니다. 입력을 아무런 알림 없이 무시하지 말고 각 입력의 의미를 유지하세요. 가능하면 리소스를 할당하기 전에 지원하지 않는 옵션이 있는지 검증하고, 생성에 실패하면 리소스를 정리하세요. 백엔드 세션을 그대로 반환하지 말고 계측 기능이 적용된 `SandboxSession`을 반환하세요. 기존 클라이언트는 기본 클라이언트의 `_wrap_session` 훅을 사용하여 의존성 복제와 계측 기능을 유지합니다. 기존 클라이언트에 위임하는 어댑터는 반환된 래퍼를 다시 감싸지 말고 그대로 재사용해야 합니다.

새로운 `BaseSandboxSession` 하위 클래스는 명령, 파일, 상태 및 아카이브 관련 추상 메서드인 `_exec_internal`, `read`, `write`, `running`, `persist_workspace`, `hydrate_workspace`를 구현해야 합니다. 추상 메서드를 모두 구현하는 것만으로는 정상적으로 동작하는 백엔드를 만들 수 없습니다. 세션은 런타임에 적합한 시작 및 종료 훅도 구현하고, 활성화된 기능과 상속받은 헬퍼에서 사용하는 명령을 지원하며, 파일 시스템과 프로세스의 경계를 강제해야 합니다. 어떤 작업을 상속받을지 결정하기 전에 [세션 구현](https://github.com/openai/openai-agents-python/blob/main/src/agents/sandbox/session/base_sandbox_session.py) 자체를 살펴보고, 구현하려는 백엔드와 유사한 기존 백엔드도 참조하세요.

기본 클래스에 선언된 훅 중 이름이 밑줄로 시작하는 훅을 사용하면 해당 구현에 의존하게 됩니다. 패키지에서 지원하는 SDK 버전을 고정하고 테스트하세요. 다른 백엔드의 비공개 헬퍼를 복사하지 마세요. 또한 해당 백엔드의 명령 실행기만 변경하면 새 런타임에서도 파일 시스템, 영속성 또는 격리 동작이 동일할 것이라고 가정하지 마세요. 특히 VM 백엔드의 경우 로컬 백엔드에서 상속받은 호스트 파일 시스템 접근 기능의 신뢰 경계를 별도로 평가해야 합니다.

백엔드에서 지원하는 기능을 명시하세요. 지원하지 않는 PTY 세션, 사용자, 노출 포트, 마운트 또는 매니페스트 항목은 대체 수단으로 호스트에서 실행하지 말고 명시적으로 거부하세요. 제공자에서 발생한 오류를 SDK의 샌드박스 오류 타입으로 변환하세요. 이때 유용한 오류 코드와 재시도 가능 여부는 유지하되, 자격 증명이나 가공되지 않은 민감한 응답을 노출하지 않도록 하세요.

## 타입 임포트 시 등록 {#registration-happens-when-types-are-imported}

클라이언트 선택과 직렬화된 타입의 등록은 별개의 작업입니다.

- 애플리케이션은 `SandboxRunConfig`에 인스턴스를 전달하여 클라이언트를 선택합니다. 전역 클라이언트 팩토리나 진입점 검색 단계는 없습니다.
- `BaseSandboxClientOptions`의 하위 클래스는 Python에서 해당 클래스를 정의할 때 `type`의 기본값이 비어 있지 않으면 그 값을 기반으로 자동 등록됩니다.
- `SandboxSessionState`의 하위 클래스는 `type` 필드에 `Literal` 어노테이션이 있고 기본값이 비어 있지 않은 문자열이면 자동 등록됩니다.

새로운 런타임의 경우 자체 패키지에서 관리하는 안정적인 타입 식별자를 정의하세요. 다음 선언은 타입 등록 메커니즘을 보여 주며, 실행 가능한 백엔드를 구현하지는 않습니다.

```python
from typing import Literal

from agents.sandbox.session import BaseSandboxClientOptions, SandboxSessionState


class AcmeOptions(BaseSandboxClientOptions):
    type: Literal["acme_microvm"] = "acme_microvm"
    image: str


class AcmeState(SandboxSessionState):
    type: Literal["acme_microvm"] = "acme_microvm"
    provider_session_id: str
```

재개 작업을 수행하는 워커를 포함하여 이러한 타입의 직렬화된 값을 파싱하는 모든 프로세스에서 해당 클래스를 임포트하세요. 예를 들어 외부 예제 패키지를 임포트하면 `BaseSandboxClientOptions.parse({"type": "example_docker", "image": "python:3.14-slim"})`의 반환값은 `ExampleDockerOptions` 인스턴스입니다. 배포 패키지를 설치하는 것만으로는 이러한 임포트가 실행되지 않습니다. 레지스트리를 직접 수정하지 마세요. SDK나 다른 패키지의 타입과 충돌하지 않는 식별자를 선택하세요. 충돌 처리에 의존하여 패키지의 식별 정보를 검증하지 마세요.

외부 Docker 예제에는 새로운 옵션 타입만 필요합니다. 세션 상태는 위임 대상이 임포트하여 처리할 수 있는 `DockerSandboxSessionState`로 유지됩니다. 패키지의 배포 이름, 임포트 이름, 옵션 타입, 실행 백엔드 ID는 각각 용도가 다르므로 서로 일치할 필요가 없습니다.

## 수명 주기 및 재개 동작 유지 {#preserve-lifecycle-and-resume-semantics}

애플리케이션이 `client=` 인수를 제공하면 러너가 생성하거나 재개하는 세션의 소유권은 러너에 있습니다. 러너는 세션을 시작하고, 세션의 기능을 사용하고, 정리 과정에서 스냅샷 기반 작업 공간의 내용을 영구 저장하고, 백엔드의 정리 로직을 호출합니다. 클라이언트는 호출자가 소유한 리소스를 삭제하지 않으면서 자신이 소유한 리소스를 해제해야 합니다. 정리 작업은 시작이 일부만 완료된 상태에서도, 여러 번 호출되는 경우에도 정상적으로 처리되어야 합니다.

애플리케이션이 `session=` 인수로 활성 세션을 제공하면 해당 세션의 소유권은 애플리케이션에 있습니다. 러너는 세션을 사용할 수 있지만 전체 수명 주기를 관리하지는 않습니다. 호출자가 세션을 닫는 방법과 활성 제공자 연결을 닫는 방법을 문서화하세요. 두 가지 사용 패턴은 [세션 수명 주기](guide.md#sandbox-lifecycle)를 참조하세요.

제공자의 세션 상태와 작업 공간 스냅샷은 서로 다릅니다. 상태는 재개할 수 있는 실행 환경을 식별하거나 설명합니다. 스냅샷에는 새로운 환경을 초기화하는 데 사용할 수 있는 작업 공간 데이터가 포함됩니다. 재개 시에는 가능하면 기존 환경에 다시 연결하거나, 백엔드에서 스냅샷 복원을 지원하는 경우 저장된 스냅샷으로 환경을 재구성해야 합니다. 주입되거나 재개된 작업 공간을 새 환경 생성용 입력으로 덮어쓰지 마세요.

백엔드 세션을 복원할 때는 클라이언트의 직렬화/역직렬화 경로를 사용하세요. 범용 `SandboxSessionState.parse` 메서드는 등록된 타입을 선택합니다. 원격 세션을 인증하거나 호스트 경로, 자격 증명, 마운트 접근 또는 네트워크 정책을 승인하지는 않습니다. 영구 저장된 권한 부여 정보와 마운트 권한을 처리하는 SDK의 방식을 유지하고, 필요한 경우 신뢰할 수 있는 애플리케이션 설정을 통해 권한을 다시 연결하도록 하세요. 패키지 업그레이드 후에도 유지되는 직렬화 필드를 문서화하고, 지원 대상인 기존 저장 상태를 계속 사용할 수 있는지 테스트하세요.

명령마다 VM을 사용하는 경우 다음 명령에서도 유지되는 파일이 무엇인지, 게스트 환경에 설치한 패키지가 유지되는지, 백그라운드 프로세스가 계속 실행될 수 있는지 명시하세요. 웜 VM 이미지와 SDK 작업 공간 스냅샷은 서로 대체할 수 없습니다.

## 통합 패키징 및 테스트 {#package-and-test-the-integration}

제공자 코드는 자체 임포트 네임스페이스에 두고, `openai-agents` 및 필요한 런타임 클라이언트 라이브러리를 패키지 의존성으로 선언하세요. 예제에서 선언한 의존성은 `openai-agents[docker]>=0.24.0,<0.25.0`입니다. 이는 예제의 호환 버전 범위이며, 모든 제공자가 테스트 없이 해당 범위의 모든 버전에서 동작한다는 보장은 아닙니다. `agents` 네임스페이스에 패키지를 배포하지 마세요. 또한 단순히 클라이언트를 노출하기 위해 SDK 포크를 요구하지 마세요.

제공자를 배포하기 전에 다음 작업을 수행하세요.

1. 배포 패키지를 빌드하여 깨끗한 환경에 설치하세요. 소스 디렉터리 외부에서 패키지를 임포트하고 `SandboxRunConfig(client=...)`를 사용하는 애플리케이션을 실행하세요.
2. 새 인터프리터에서 패키지를 임포트한 후 옵션 파싱과 상태 직렬화를 테스트하세요. 정상적인 왕복 변환뿐만 아니라 지원하지 않는 입력과 형식이 잘못된 입력도 테스트하세요.
3. `ScriptedModel`을 사용하여 공개 `Runner` 경로를 테스트하세요. 클라이언트가 소유하는 새 세션, 애플리케이션이 소유하는 활성 세션, 영구 저장된 상태에서의 Runner 재개를 모두 확인하세요. 성공, 도구 오류, 시간 초과, 취소, 시작이 일부만 완료된 경우에 리소스가 정리되는지 검증하세요.
4. 작업 공간 스냅샷 복원과 지원되는 파일 작업을 테스트하세요. 오케스트레이션을 결정론적으로 검증하려면 프레임워크의 모의 객체나 SDK에서 제공하는 스크립트형 테스트 헬퍼를 사용하되, 제공자의 동작을 검증하는 실제 런타임 테스트도 유지하세요.
5. 지원하는 각 런타임과 플랫폼 조합에서 실제 격리, 파일 시스템, 네트워크 및 프로세스 테스트를 실행하세요. 모의 객체를 사용한 테스트로는 이러한 속성을 검증할 수 없습니다. 위임 방식의 어댑터라면 기반 런타임의 동작 규약을 그대로 사용하고 어댑터가 해당 규약을 유지하는지 테스트하세요.

예제의 README에는 설치 및 데모 실행 명령이 포함되어 있습니다. 이 예제에서는 새로운 VM 구현, 보안 정책, 런타임별 호환성 보장을 의도적으로 제공자 개발자의 몫으로 남겨 두었습니다.