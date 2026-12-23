---
search:
  exclude: true
---
# 릴리스 프로세스 및 변경 이력

이 프로젝트는 `0.Y.Z` 형식의 시맨틱 버전 관리를 약간 변형해 사용합니다. 맨 앞의 `0`은 SDK가 아직 빠르게 발전하고 있음을 나타냅니다. 각 버전 구성 요소는 다음과 같이 올립니다.

## 마이너(`Y`) 버전 {#minor-y-versions}

베타로 표시되지 않은 공개 인터페이스에 **호환성이 깨지는 변경**이 있으면 마이너 버전 `Y`을 올립니다. 예를 들어 `0.0.x`에서 `0.1.x`로 올라갈 때 호환성이 깨지는 변경이 포함될 수 있습니다.

호환성이 깨지는 변경을 피하려면 프로젝트에서 버전을 `0.0.x`으로 고정하는 것이 좋습니다.

## 패치(`Z`) 버전 {#patch-z-versions}

호환성을 유지하는 다음 변경에는 패치 버전 `Z`을 올립니다.

- 버그 수정
- 새 기능
- 비공개 인터페이스 변경
- 베타 기능 업데이트

## 호환성이 깨지는 변경 이력 {#breaking-change-changelog}

### 0.28.0 {#0280}

- 이제 SDK에는 `openai` Python 패키지의 `3.48.0` 이상, `4.0.0` 미만 버전이 필요합니다.
- 이제 [음성 파이프라인](voice/pipeline.md#configure-openai-speech-models)은 음성 합성에 기본적으로 `gpt-realtime-2.1-mini`를 사용합니다. 업그레이드할 때 음성과 속도 설정을 확인하세요.
- 이제 [Realtime 세션](realtime/guide.md#input-transcription-settings)은 입력 전사에 기본적으로 `gpt-live-transcribe`을 사용합니다.

### 0.22.0 {#0220}

버전 0.22.0은 여러 기존 API의 실패 처리와 데이터 격리를 강화합니다. 명시적인 클라이언트로 `OpenAIProvider`를 생성하면서 공급자에 `organization` 또는 `project`도 전달하는 애플리케이션은 중복 인자를 제거해야 합니다.

주요 변경 사항:

- 에이전트 수준 출력 가드레일이 실행을 종료하는 함수 도구에서 직접 생성한 최종 출력을 차단하면, SDK는 검증된 필드로 안전하게 재구성할 수 있을 때만 재생에 유효한 호출/출력 쌍을 보존합니다. 세션 기록, `RunState`, 스트리밍 결과 상태에서는 원래 `function_call_output` 페이로드를 고정 텍스트 `"Output withheld by an output guardrail."`로 대체하며, 현재 응답의 가드레일 메타데이터에서도 페이로드를 담은 부분을 지우거나 대체합니다. 현재 응답에 추론이나 그 밖의 지원되지 않는 형식이 포함되어 있으면 SDK는 현재 응답에 해당하는 뒷부분 전체를 폐기합니다. 이전에 승인된 턴과 가드레일 결과는 계속 사용할 수 있습니다. [출력 가드레일](guardrails.md#output-guardrails)을 참고하세요.
- 이제 비스트리밍 OpenAI Responses 호출은 반환된 응답의 최종 상태가 `failed` 또는 `incomplete`이면 `ModelBehaviorError`을 발생시킵니다. 이는 스트리밍의 기존 종료 이벤트 처리 방식과 일치합니다. 이 변경은 `OpenAIResponsesModel` 및 `AnyLLMModel`의 Responses 경로에 적용됩니다. [예외](running_agents.md#exceptions)를 참고하세요.
- 이제 [`OpenAIProvider`][agents.models.openai_provider.OpenAIProvider]는 `openai_client`을 `organization` 또는 `project`와 함께 사용해도 `UserError`을 발생시킵니다. `api_key`, `base_url`, `websocket_base_url`와의 기존 충돌은 그대로입니다. 이러한 값은 명시적으로 전달하는 `AsyncOpenAI` 클라이언트에서 구성하세요. [API 키 및 클라이언트](config.md#api-keys-and-clients)를 참고하세요.
- 이제 각 `RunResult.to_state()` 체크포인트는 독립적인 사용량 스냅샷을 보유합니다. 재개된 실행의 결과는 체크포인트의 누적 사용량에서 시작해 자체 모델 호출 사용량을 더하며, 원본 결과나 같은 수준의 다른 체크포인트는 변경하지 않습니다. 중첩된 `Agent.as_tool()` 재개에서는 재개 후 사용량이 계속해서 실행 중인 바깥쪽 실행에 합산됩니다. [RunState 체크포인트의 사용량](usage.md#usage-in-runstate-checkpoints)을 참고하세요.
- 이제 에이전트 시각화는 `handoff(agent)`으로 등록한 대상의 도구, MCP 서버, 후속 핸드오프를 재귀적으로 펼칩니다. 에이전트의 `handoffs` 목록에 `Agent`을 직접 추가한 경우와 동일하게 처리합니다. [그래프 생성](visualization.md#generating-a-graph)을 참고하세요.
- 이제 `Agent.clone()` 및 `RealtimeAgent.clone()` API 안내에서 기존의 얕은 복사 동작을 정확히 설명합니다. 재정의하지 않은 리스트 속성은 동일한 리스트 객체를 공유합니다. 복제본이 리스트를 독립적으로 소유해야 한다면 새 리스트를 전달하세요. [에이전트 복제 및 복사](agents.md#cloningcopying-agents)를 참고하세요.

### 0.21.0 {#0210}

버전 0.21.0에는 `openai` v3가 필요하며, Agents SDK의 OpenAI HTTP 연동이 HTTPX2로 전환됩니다. 기본 OpenAI 클라이언트를 사용하는 애플리케이션은 클라이언트 설정을 변경할 필요가 없지만, OpenAI HTTP 계층을 커스터마이징하는 애플리케이션은 전송 계층과 연동하는 코드를 마이그레이션해야 할 수 있습니다.

주요 변경 사항:

- 이제 필수 OpenAI 의존성은 `openai>=3.0.0,<4`입니다. 코어 패키지를 새로 설치하면 HTTPX2를 사용하며, 레거시 `httpx`은 더 이상 직접 의존성으로 설치되지 않습니다.
- 이제 기본 OpenAI 공급자, Voice 공급자, Responses WebSocket 지원, 트레이싱 내보내기 도구, 공급자 재시도 처리의 정규화에 HTTPX2를 사용합니다. 기존 Agents SDK 공개 설정과 런타임 동작은 그대로입니다.
- `AsyncOpenAI`에 `http_client=`를 전달하는 애플리케이션은 커스텀 클라이언트, 전송 계층, 인증, 이벤트 훅, 모의 전송 계층, 타임아웃 값, URL, 요청, 응답, 전송 계층의 예외 처리를 `httpx`에서 `httpx2`로 마이그레이션해야 합니다. OpenAI 클라이언트의 기본값을 유지하면서 커스텀 HTTP 옵션을 적용해야 한다면 OpenAI Python SDK의 `DefaultAsyncHttpx2Client`을 사용하는 것이 좋습니다. [`openai` v3에서 커스텀 HTTP 클라이언트 사용](config.md#custom-http-clients-with-openai-v3)을 참고하세요.
- Agents SDK는 임의의 레거시 HTTPX 객체를 HTTPX2로 변환하지 않습니다. OpenAI Python SDK에서 레거시 클라이언트를 임시로 지원하는 호환 경로를 사용하려면 `httpx`을 명시적으로 설치해야 하며, 이 경로는 마이그레이션을 위한 임시 수단으로만 사용해야 합니다.
- 로컬 MCP HTTP 커스터마이징은 계속해서 설치된 MCP 패키지를 따릅니다. MCP Python SDK v1은 레거시 `httpx`을 제공하고 사용하며, MCP Python SDK v2는 `httpx2`를 사용합니다. 일반적인 MCP 연결의 경우 애플리케이션을 변경할 필요가 없습니다. [MCP Python SDK v1 및 v2](mcp.md#mcp-python-sdk-v1-and-v2)를 참고하세요.
- 이제 공개 공급자 중립 테스트 유틸리티로 공급자나 프로세스에 의존하지 않고 에이전트 모델, Sandbox 세션, Realtime 세션, Voice 파이프라인 워크플로를 테스트할 수 있습니다. 사용 예제와 실제 공급자 어댑터 또는 통합 경계를 유지해야 할 시점에 대한 안내는 [테스트](testing.md)를 참고하세요.

### 0.20.0 {#0200}

버전 0.20.0에는 로컬 MCP HTTP 전송 계층을 커스터마이징하는 애플리케이션의 호환성을 깨뜨릴 수 있는 MCP 의존성 마이그레이션이 포함됩니다. 또한 에이전트나 실행에서 모델을 명시적으로 선택하지 않을 때 사용하는 SDK 기본 모델이 변경됩니다.

주요 변경 사항:

- SDK 기본 모델이 `gpt-5.4-mini`에서 `gpt-5.6-luna`으로 변경되었습니다. `reasoning.effort="none"` 및 `verbosity="low"`의 기본 설정은 변경되지 않았습니다.
- 에이전트에 명시한 모델, 실행 수준의 모델 재정의, `OPENAI_DEFAULT_MODEL` 환경 변수는 계속해서 SDK 기본값보다 우선합니다.
- 이제 Realtime 입력 전사 설정에서 `gpt-transcribe`, `gpt-live-transcribe`, `gpt-realtime-whisper`을 인식합니다. 지연 시간이 짧은 `gpt-live-transcribe` 세션에서는 중첩된 `audio.input.transcription` 설정으로 `prompt`, `keywords`, 여러 예상 `languages`를 지정할 수 있습니다. 이 SDK가 고정한 OpenAI 클라이언트 버전은 `gpt-realtime-whisper`에서만 `delay` 지연 시간/정확도 수준을 지원합니다. 오디오 턴이 확정된 후 전사하거나 감지된 언어를 출력하려면 WebSocket을 통해 `gpt-transcribe`을 사용하세요. `audio.input.turn_detection=None`를 명시적으로 설정하면 자동 턴 감지가 비활성화됩니다. [입력 전사 설정](realtime/guide.md#input-transcription-settings)을 참고하세요.
- 이제 Agents SDK에서 생성하는 로컬 MCP 연결은 MCP Python SDK v2를 지원하며, `mcp>=1.19.0,<3`을 통해 v1과의 호환성도 유지합니다. Agents SDK는 일반적인 stdio, SSE, Streamable HTTP 연결을 자동으로 조정합니다. MCP v2가 설치되어 있으면 이러한 연결은 `mcp.Client(mode="auto")`을 사용해 지원되는 최신 프로토콜을 확인하고, 이전 서버에서는 레거시 `initialize` 핸드셰이크로 대체합니다. 의존성 확인 과정에서 MCP v2가 선택되면 커스텀 `httpx.Auth` 객체나 `httpx.AsyncClient` 팩터리를 제공하는 애플리케이션은 해당 값을 `httpx2`로 마이그레이션하거나, v1 HTTP 스택을 유지하도록 `mcp<2`으로 고정해야 합니다. `MCPServerStreamableHttp`의 `params["ignore_initialized_notification_failure"] = True` 옵션도 여전히 v1에서만 사용할 수 있습니다. 마이그레이션 세부 사항은 [MCP Python SDK v1 및 v2](mcp.md#mcp-python-sdk-v1-and-v2)를 참고하세요.
- 이제 샌드박스 마운트 검증은 샌드박스나 마운트 헬퍼에 부수 효과가 발생하기 전에 안전하지 않은 자격 증명 배치를 거부합니다. 신뢰할 수 있는 애플리케이션은 스토리지 기능 테이블을 변경하지 않고도 컨테이너 내부의 정확한 마운트 경로에 대해 마운트 범위 또는 더 넓은 범위의 자격 증명 노출을 명시적으로 허용할 수 있습니다. 이러한 허용은 런타임에만 유효하며, 직렬화된 샌드박스 상태만으로는 자격 증명에 대한 권한이 부여되지 않습니다. 보호된 마운트 경계에서 SDK는 민감 정보를 제거한 새 예외를 반환합니다. 원래 예외의 타입이 SDK에서 인식하는 샌드박스 오류 타입과 정확히 일치하고 허용된 구조화 필드가 검증을 통과하면, 새 예외는 해당 하위 타입과 검증된 안전한 필드를 보존합니다. 인식되는 `MountConfigError`는 SDK가 생성한 안전한 검증 메시지도 유지할 수 있습니다. 그 외의 경우에는 민감 정보를 제거한 새 일반 오류를 반환합니다. 공급자가 제어하거나 달리 승인되지 않은 메시지, 명령 데이터, 참고 정보, 컨텍스트, 원인, 원래 예외의 트레이스백 상태는 보존하지 않습니다. [마운트 및 원격 스토리지](sandbox/clients.md#mounts-and-remote-storage)와 [세션 상태에서 재개](sandbox/guide.md#resume-from-session-state)를 참고하세요.
- 재시도 정책은 재생이 안전한지 판단하는 데 필요한 안정적인 정보를 검사하고, 공급자가 안전하지 않다고 표시한 비스트리밍 요청에 `RetryDecision(approve_unsafe_replay=True)`을 명시적으로 설정할 수 있습니다. 이 승인은 중단, 이미 내보낸 스트리밍 출력, Programmatic Tool Calling과 같은 로컬 부수 효과에 따른 별도의 재생 금지 조건을 우회하지 않습니다. [러너가 관리하는 재시도](models/index.md#runner-managed-retries)를 참고하세요.
- 이제 재개 가능한 `RunState` 객체는 다음 모델 호출 전에 `add_input()`로 영구 보존할 사용자 입력을 준비해 둘 수 있습니다. 준비된 입력은 직렬화 후에도 유지되고 입력 가드레일을 거치며, 로컬 세션과 서버 관리형 대화에서 SDK 입력으로 한 번만 영구 기록됩니다. 안전하지 않은 재생을 명시적으로 승인하면 입력을 공급자에 다시 보내 공급자 측 작업이 반복될 수 있습니다. [재개 전 입력 추가](results.md#add-input-before-resuming)를 참고하세요.
- 런타임 안정성 수정으로 스트리밍과 비스트리밍에서 [출력 가드레일의 세션 저장 동작](guardrails.md#output-guardrails)이 일치하고, 복사하거나 네임스페이스를 적용할 때 `FunctionTool`의 하위 클래스가 보존되며, [지원되지 않는 Chat Completions 오디오 출력](models/index.md#chat-completions-compatibility-options)에 대해 빈 스트림을 조용히 완료하는 대신 명시적인 오류가 발생합니다. `OpenAIResponsesCompactionSession` 래퍼는 취소가 호출자에게 전달되기 전에 [압축 전 기록 복구](sessions/index.md#auto-compaction-can-block-streaming)를 시도하고 완료될 때까지 기다립니다. 이제 [`VoicePipeline`](voice/pipeline.md#results)의 소비자는 실행이 정상적으로 끝난 뒤 발생한 전사 세션 종료 오류를 전달받으며, 앞선 턴에서 오류가 발생했다면 그 오류가 이후의 종료 오류보다 우선합니다. 이제 `RunState`을 왕복 변환해도 로컬 셸 출력, 확인된 컴퓨터 안전 검사, 기본값을 가진 도구 출력 필드, 딕셔너리, 리스트 또는 튜플을 순회하다 만나는 Pydantic 모델이나 데이터 클래스 출력이 보존됩니다. MCP 변환은 자유 형식 객체 스키마와 이미지 출력을 보존하며, 오디오나 리소스 블록과 같은 다른 가공되지 않은 콘텐츠 블록을 유효한 JSON 텍스트로 직렬화합니다. `MCPServerManager`은 겹치는 수명 주기 작업을 순차적으로 처리하고 연결과 정리에 유한한 기본 타임아웃을 적용합니다. 모델 재생 시에는 출력 항목을 입력으로 사용하기 전에 서버 소유의 `created_by` 메타데이터를 제거합니다.

### 0.19.0 {#0190}

이번 마이너 릴리스에는 호환성이 깨지는 변경이 **없습니다**. 마이너 버전이 올라간 것은 OpenAI Responses에 Programmatic Tool Calling이라는 주요 새 기능 영역이 추가되었기 때문입니다.

주요 변경 사항:

- [`ProgrammaticToolCallingTool`][agents.tool.ProgrammaticToolCallingTool]을 추가했습니다. 이 도구를 사용하면 지원되는 OpenAI Responses 모델이 JavaScript를 생성해 Programmatic Tool Calling을 사용할 수 있는 도구를 조율합니다. 도구별 `allowed_callers`, `FunctionTool` 인스턴스의 structured outputs를 지원하며, 러너의 스트리밍, 가드레일, 승인, 세션 및 `RunState`와 연동됩니다. 설정 방법과 제약 사항은 [Programmatic Tool Calling](tools.md#programmatic-tool-calling)을 참고하세요.
- 공개 `agents.decorators` 모듈을 추가하고, 기존 가드레일 데코레이터에 더해 기존 `@function_tool` 데코레이터의 짧은 별칭인 `@tool`를 추가했습니다. 이제 `FunctionTool` 인스턴스는 비동기 호출 가능 객체도 지원합니다.
- 이제 SDK 설정은 에이전트, 실행, 모델, 세션, 샌드박스, 음성 파이프라인에서 타입이 지정된 설정 객체와 딕셔너리를 일관되게 지원하며, 정의되지 않은 설정 항목을 검증합니다.
- 모델, 도구, MCP, Realtime, 세션, 샌드박스 및 트레이싱 전반에서 오류 및 진단 로깅을 강화하여 유용한 디버깅 컨텍스트를 유지하면서 가공되지 않은 민감한 페이로드가 노출되지 않도록 했습니다.
- AnyLLM, LiteLLM, Chat Completions 호환성을 개선하고 모델 재시도 시 세션 기록을 보존하도록 했습니다. 또한 응답이 시작되기 전에 WebSocket 과부하가 발생하는 경우에 대한 공급자 재시도 지침을 추가해, 명시적으로 활성화한 러너 재시도 정책이 허용된 경우 실패한 시도를 재생할 수 있도록 했습니다.
- `VercelCloudBucketMountStrategy`을 통해 [Vercel 샌드박스를 생성할 때만 구성할 수 있는 S3 마운트](sandbox/clients.md#mounts-and-remote-storage)를 추가했습니다. 마운트를 사용하는 세션에서는 버킷 내용이 작업 공간에 영구 저장되지 않으며, 동적 마운트 변경이나 세션 재개는 의도적으로 지원하지 않습니다.

### 0.18.0 {#0180}

이번 마이너 릴리스에는 호환성이 깨지는 변경이 **없습니다**. 마이너 버전이 올라간 것은 실시간 에이전트의 기본 모델을 업데이트했기 때문입니다.

주요 변경 사항:

- 이제 실시간 에이전트는 기본 모델로 `gpt-realtime-2.1`을 사용하므로, 새 Realtime 설정에서 별도 구성 없이 최신 권장 모델을 사용할 수 있습니다.

### 0.17.0 {#0170}

이번 버전에서 샌드박스의 로컬 소스 구체화는 소스 경로가 `Manifest.extra_path_grants`의 허용 범위에 속하지 않는 한 `LocalFile.src`와 `LocalDir.src`을 구체화의 `base_dir` 내부로 제한합니다. `base_dir`은 매니페스트를 적용할 때 SDK 프로세스의 현재 작업 디렉터리입니다. 상대 경로로 지정된 로컬 소스는 이 디렉터리를 기준으로 해석되며, 절대 경로로 지정된 로컬 소스는 이 디렉터리 내부 또는 명시적으로 허용한 경로 아래에 있어야 합니다. 이 변경으로 로컬 아티팩트의 경계 문제가 해결되지만, 기준 디렉터리 외부의 신뢰할 수 있는 호스트 파일이나 디렉터리를 의도적으로 샌드박스 작업 공간에 복사하는 애플리케이션에는 영향이 있을 수 있습니다.

마이그레이션하려면 매니페스트 수준에서 `SandboxPathGrant`로 신뢰할 수 있는 호스트 루트에 대한 접근을 허용하세요. 샌드박스가 해당 파일을 읽기만 하면 되는 경우에는 읽기 전용으로 허용하는 것이 좋습니다.

```python
from pathlib import Path

from agents.sandbox import Manifest, SandboxPathGrant
from agents.sandbox.entries import Dir, LocalDir

# This is an absolute host path outside the SDK process base_dir.
TRUSTED_DOCS_ROOT = Path("/opt/my-app/docs")

manifest = Manifest(
    extra_path_grants=(
        # This host root is outside the SDK process base_dir, so the manifest must grant it.
        SandboxPathGrant(path=str(TRUSTED_DOCS_ROOT), read_only=True),
    ),
    entries={
        # No grant is needed for local sources that stay under the SDK process base_dir.
        "fixtures": LocalDir(src=Path("fixtures"), description="Local test fixtures."),
        # This entry reads from the granted host root and copies it into the sandbox workspace.
        "docs": LocalDir(src=TRUSTED_DOCS_ROOT, description="Trusted local documents."),
        # Dir creates a sandbox workspace directory; it does not read from the host filesystem.
        "output": Dir(description="Generated artifacts."),
    },
)
```

`extra_path_grants`는 신뢰할 수 있는 애플리케이션 설정으로 취급하세요. 애플리케이션에서 호스트 경로를 이미 승인한 경우가 아니라면 모델 출력이나 그 밖의 신뢰할 수 없는 매니페스트 입력으로 허용 경로를 설정하지 마세요.

### 0.16.0 {#0160}

이번 버전에서 SDK 기본 모델이 `gpt-4.1`에서 `gpt-5.4-mini`으로 변경되었습니다. 이 변경은 모델을 명시적으로 설정하지 않는 에이전트와 실행에 적용됩니다. 새 기본 모델은 GPT-5 모델이므로 모델 설정을 별도로 지정하지 않으면 이제 `reasoning.effort="none"`, `verbosity="low"` 등의 GPT-5 기본값이 적용됩니다.

이전 기본 모델 동작을 유지하려면 에이전트나 실행 설정에서 모델을 명시적으로 지정하거나 `OPENAI_DEFAULT_MODEL` 환경 변수를 설정하세요.

```python
agent = Agent(name="Assistant", model="gpt-4.1")
```

주요 변경 사항:

- 이제 `Runner.run`, `Runner.run_sync`, `Runner.run_streamed`에 `max_turns=None`를 전달해 턴 한도를 비활성화할 수 있습니다.
- 이제 샌드박스 작업 공간을 복원할 때 아카이브 루트 바깥을 가리키는 심볼릭 링크가 포함된 tar 아카이브를 거부합니다. 절대 경로를 대상으로 하는 심볼릭 링크도 포함되며, 로컬, Docker 및 공급자 기반 샌드박스 구현에 모두 적용됩니다.

### 0.15.0 {#0150}

이번 버전부터 모델의 응답 거부는 빈 텍스트 출력으로 처리되거나 structured outputs에서 `MaxTurnsExceeded`이 발생할 때까지 실행 루프가 재시도되는 대신, `ModelRefusalError`로 명시적으로 표시됩니다.

이는 거부만 포함된 모델 응답이 `final_output == ""`로 완료될 것으로 예상하던 코드에 영향을 줍니다. 예외를 발생시키지 않고 거부를 처리하려면 `model_refusal` 실행 오류 핸들러를 제공하세요.

```python
result = Runner.run_sync(
    agent,
    input,
    error_handlers={"model_refusal": lambda data: data.error.refusal},
)
```

structured outputs를 사용하는 에이전트의 경우 핸들러는 에이전트의 출력 스키마에 맞는 값을 반환할 수 있으며, SDK는 다른 실행 오류 핸들러의 최종 출력과 동일한 방식으로 이 값을 검증합니다.

### 0.14.0 {#0140}

이번 마이너 릴리스에는 호환성이 깨지는 변경이 **없습니다**. 다만 Sandbox Agents라는 주요 새 베타 기능 영역이 추가되었으며, 로컬, 컨테이너, 호스티드 환경에서 이를 사용하는 데 필요한 런타임, 백엔드, 문서 지원도 함께 추가되었습니다.

주요 변경 사항:

- `SandboxAgent`, `Manifest`, `SandboxRunConfig`을 중심으로 새 베타 샌드박스 런타임 인터페이스를 추가했습니다. 에이전트는 파일, 디렉터리, Git 리포지토리, 마운트, 스냅샷, 재개 기능을 지원하는 영구적인 격리 작업 공간에서 작업할 수 있습니다.
- 로컬 및 컨테이너 환경에서 개발할 수 있도록 `UnixLocalSandboxClient`, `DockerSandboxClient`을 통한 샌드박스 실행 백엔드를 추가했습니다. Python 패키지의 선택적 의존성 extras를 통해 Blaxel, Cloudflare, Daytona, E2B, Modal, Runloop, Vercel과 같은 호스티드 공급자 연동도 추가했습니다.
- 이후 실행에서 이전 실행을 통해 얻은 교훈을 재사용할 수 있도록 샌드박스 메모리 지원을 추가했습니다. 메모리의 점진적 공개, 여러 턴의 그룹화, 구성 가능한 격리 경계를 지원하며, S3 기반 워크플로를 포함한 영구 메모리 코드 예제도 제공합니다.
- 작업 공간 및 재개 모델을 확장했습니다. 로컬 항목과 합성 항목, S3/R2/GCS/Azure Blob Storage/S3 Files용 원격 스토리지 마운트, 이식 가능한 스냅샷, `RunState`, `SandboxSessionState` 또는 저장된 스냅샷을 통한 재개 흐름을 지원합니다.
- `examples/sandbox/`에 다양한 샌드박스 코드 예제와 튜토리얼을 추가했습니다. 스킬, 핸드오프, 메모리를 활용하는 코딩 작업과 공급자별 설정, 코드 리뷰, 데이터룸 질의응답, 웹사이트 복제와 같은 엔드투엔드 워크플로를 다룹니다.
- 코어 런타임과 트레이싱 스택을 확장해 샌드박스를 고려한 세션 준비, 기능 바인딩, 상태 직렬화, 통합 트레이싱, 프롬프트 캐시 키 기본값, 더 안전한 민감 MCP 출력 가림 처리를 지원합니다.

### 0.13.0 {#0130}

이번 마이너 릴리스에는 호환성이 깨지는 변경이 **없습니다**. 다만 주요 Realtime 기본값 업데이트, 새로운 MCP 기능, 런타임 안정성 수정이 포함됩니다.

주요 변경 사항:

- 이제 WebSocket Realtime 기본 모델은 `gpt-realtime-1.5`입니다. 따라서 새 실시간 에이전트 설정에서는 별도 구성 없이 더 최신 모델을 사용합니다.
- 이제 `MCPServer`은 `list_resources()`, `list_resource_templates()`, `read_resource()`을 노출하고, `MCPServerStreamableHttp`는 `session_id`을 노출합니다. 따라서 MCP Streamable HTTP 전송을 사용하는 세션은 다시 연결한 후나 상태 비저장 워커에서도 재개할 수 있습니다.
- 이제 Chat Completions 연동에서 `should_replay_reasoning_content`를 사용해 기존 추론 내용을 다시 보내도록 설정할 수 있습니다. 이를 통해 LiteLLM/DeepSeek와 같은 어댑터에서 공급자별 추론 및 도구 호출의 연속성이 향상됩니다.
- `SQLAlchemySession`의 동시 최초 쓰기, 추론 제거 후 고아 상태의 어시스턴트 메시지 ID가 포함된 압축 요청, `remove_all_tools()`이 MCP 및 추론 항목을 남기는 문제, `FunctionTool` 인스턴스의 배치 실행기에서 발생하는 경쟁 상태 등 여러 런타임 및 세션의 예외 상황을 수정했습니다.

### 0.12.0 {#0120}

이번 마이너 릴리스에는 호환성이 깨지는 변경이 **없습니다**. 추가된 주요 기능은 [릴리스 노트](https://github.com/openai/openai-agents-python/releases/tag/v0.12.0)를 확인하세요.

### 0.11.0 {#0110}

이번 마이너 릴리스에는 호환성이 깨지는 변경이 **없습니다**. 추가된 주요 기능은 [릴리스 노트](https://github.com/openai/openai-agents-python/releases/tag/v0.11.0)를 확인하세요.

### 0.10.0 {#0100}

이번 마이너 릴리스에는 호환성이 깨지는 변경이 **없습니다**. 다만 OpenAI Responses 사용자를 위한 주요 새 기능 영역인 Responses API의 WebSocket 전송 지원이 포함됩니다.

주요 변경 사항:

- OpenAI Responses 모델에 WebSocket 전송 지원 추가(명시적으로 활성화해야 하며, 기본 전송 방식은 계속 HTTP)
- 여러 턴에 걸친 실행에서 공유 WebSocket 지원 공급자와 `RunConfig`을 재사용하기 위한 `responses_websocket_session()` 헬퍼 / `ResponsesWebSocketSession` 추가
- 스트리밍, 도구, 승인 및 후속 턴을 다루는 새 WebSocket 스트리밍 코드 예제(`examples/basic/stream_ws.py`) 추가

### 0.9.0 {#090}

Python 3.9는 3개월 전에 지원 종료(EOL)에 도달했으므로 이번 버전부터 더 이상 지원되지 않습니다. 더 최신 런타임 버전으로 업그레이드하세요.

또한 `Agent#as_tool()` 메서드의 반환값 타입 힌트가 `Tool`에서 `FunctionTool`로 좁아졌습니다. 일반적으로 이 변경이 호환성 문제를 일으키지는 않지만, 코드가 더 넓은 유니온 타입에 의존하는 경우 일부 수정이 필요할 수 있습니다.

### 0.8.0 {#080}

이번 버전에서는 두 가지 런타임 동작 변경으로 인해 마이그레이션이 필요할 수 있습니다.

- **동기** Python 호출 가능 객체를 래핑한 `FunctionTool` 인스턴스는 이제 이벤트 루프 스레드가 아니라 `asyncio.to_thread(...)`을 통해 워커 스레드에서 실행됩니다. 도구 로직이 스레드 로컬 상태나 특정 스레드에 종속된 리소스에 의존한다면 비동기 도구 구현으로 마이그레이션하거나 도구 코드에서 스레드 어피니티를 명시적으로 지정하세요.
- 이제 로컬 MCP 도구의 실패 처리 방식을 구성할 수 있으며, 기본 동작은 전체 실행을 실패 처리하는 대신 모델에 표시되는 오류 출력을 반환할 수 있습니다. 실패 즉시 중단하는 동작에 의존한다면 `mcp_config={"failure_error_function": None}`을 설정하세요. 서버 수준의 `failure_error_function` 값은 에이전트 수준의 설정보다 우선하므로, 명시적인 핸들러를 사용하는 각 로컬 MCP 서버에 `failure_error_function=None`를 설정하세요.

### 0.7.0 {#070}

이번 버전에는 기존 애플리케이션에 영향을 줄 수 있는 몇 가지 동작 변경이 있습니다.

- 이제 중첩 핸드오프 기록은 **명시적으로 활성화**해야 합니다(기본적으로 비활성화됨). v0.6.x의 기본 중첩 동작에 의존한다면 `RunConfig(nest_handoff_history=True)`을 명시적으로 설정하세요.
- `gpt-5.1` / `gpt-5.2`의 기본 `reasoning.effort`이 SDK에서 이전에 기본값으로 지정한 `"low"`에서 `"none"`로 변경되었습니다. 프롬프트나 품질·비용 특성이 `"low"`에 의존했다면 `model_settings`에서 해당 값을 명시적으로 설정하세요.

### 0.6.0 {#060}

이번 버전에서는 기본 핸드오프 기록이 사용자와 어시스턴트의 턴을 별도 메시지로 전달하는 대신 하나의 어시스턴트 메시지로 묶입니다. 따라서 후속 에이전트는 간결하고 예측 가능한 요약을 받습니다.
- 이제 기존의 단일 메시지 핸드오프 기록은 기본적으로 `<CONVERSATION HISTORY>` 블록 앞에 정확한 리터럴 텍스트 `For context, here is the conversation so far between the user and the previous agent:`을 넣어 시작하므로, 후속 에이전트가 요약임을 명확히 알 수 있습니다.

### 0.5.0 {#050}

이번 버전에는 눈에 띄는 호환성 변경은 없지만, 새 기능과 몇 가지 주요 내부 업데이트가 포함됩니다.

- `RealtimeRunner`에 [SIP 프로토콜 연결](https://platform.openai.com/docs/guides/realtime-sip) 처리 지원 추가
- Python 3.14와의 호환성을 위해 `Runner#run_sync`의 내부 로직을 크게 수정

### 0.4.0 {#040}

이번 버전부터 [openai](https://pypi.org/project/openai/) 패키지 v1.x는 더 이상 지원되지 않습니다. 이 SDK와 함께 openai v2.x를 사용하세요.

### 0.3.0 {#030}

이번 버전에서 Realtime API 지원은 gpt-realtime 모델과 해당 API 인터페이스(정식 출시 버전)로 전환됩니다.

### 0.2.0 {#020}

이번 버전에서는 이전에 `Agent`를 인자로 받던 몇몇 곳에서 이제 `AgentBase`을 인자로 받습니다. 예를 들어 MCP 서버의 `list_tools()` 메서드 시그니처가 이에 해당합니다. 이는 타입에만 적용되는 변경으로, 실제로는 계속 `Agent` 객체를 받습니다. 업데이트하려면 `Agent`을 `AgentBase`로 바꾸어 타입 오류만 수정하면 됩니다.

### 0.1.0 {#010}

이번 버전에서 [`MCPServer.list_tools()`][agents.mcp.server.MCPServer]에 `run_context`와 `agent`이라는 두 가지 새 매개변수가 추가되었습니다. `MCPServer`의 하위 클래스에서 재정의한 모든 `MCPServer.list_tools()` 메서드에 이 매개변수들을 추가해야 합니다.