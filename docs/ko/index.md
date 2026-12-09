---
search:
  exclude: true
---
# OpenAI Agents SDK

[OpenAI Agents SDK](https://github.com/openai/openai-agents-python)를 사용하면 추상화를 최소화한 가볍고 사용하기 쉬운 패키지로 에이전트형 AI 앱을 구축할 수 있습니다. 이전의 에이전트 실험 프로젝트인 [Swarm](https://github.com/openai/swarm/tree/main)을 프로덕션 환경에서 사용할 수 있도록 개선한 버전입니다. Agents SDK는 매우 적은 수의 기본 구성 요소로 이루어져 있습니다.

-   **에이전트**: 지침과 도구를 갖춘 LLM
-   **Agents as tools / 핸드오프**: 에이전트가 특정 작업을 다른 에이전트에 위임할 수 있도록 하는 기능
-   **가드레일**: 에이전트의 입력과 출력을 검증할 수 있도록 하는 기능

이러한 기본 구성 요소를 Python과 함께 사용하면 도구와 에이전트 사이의 복잡한 관계를 충분히 표현할 수 있으며, 가파른 학습 곡선 없이 실제 애플리케이션을 구축할 수 있습니다. 기본 제공 [트레이싱](tracing.md)을 사용하여 개별 실행을 디버깅하고, 실패 사례를 반복 가능한 [워크플로 평가](https://developers.openai.com/api/docs/guides/agent-evals)로 전환할 수 있습니다.

## Agents SDK 사용 이유 {#why-use-the-agents-sdk}

SDK는 다음 두 가지 핵심 설계 원칙을 따릅니다.

1. 사용할 가치가 있을 만큼 충분한 기능을 제공하면서도 빠르게 익힐 수 있도록 기본 구성 요소의 수를 최소화합니다.
2. 별도 설정 없이도 원활하게 작동하지만, 동작을 원하는 대로 세밀하게 맞춤 설정할 수 있습니다.

SDK의 주요 기능은 다음과 같습니다.

-   **에이전트**: 지침, 도구, 가드레일, 핸드오프와 작업이 완료될 때까지 계속 실행되는 기본 제공 루프를 갖춘 에이전트를 구축합니다.
-   **샌드박스 에이전트**: 실제 격리된 워크스페이스에서 전문 에이전트를 실행합니다. 샌드박스 에이전트는 매니페스트에 정의된 파일, 샌드박스 클라이언트 선택, 재개 가능한 샌드박스 세션을 지원합니다.
-   **실시간 에이전트**: `gpt-realtime-2.1`, 자동 인터럽션(중단 처리) 감지, 컨텍스트 관리, 가드레일 등을 활용하여 강력한 음성 에이전트를 구축합니다.
-   **음성 에이전트**: 음성 텍스트 변환, 에이전트 워크플로, 텍스트 음성 변환을 결합한 음성 파이프라인을 구축합니다.
-   **파이썬 우선**: 새로운 추상화를 학습할 필요 없이 기본 제공 언어 기능을 사용해 에이전트를 오케스트레이션하고 연결합니다.
-   **Agents as tools / 핸드오프**: 여러 에이전트 간에 작업을 조율하고 위임하는 강력한 메커니즘입니다.
-   **가드레일**: 에이전트 실행과 병렬로 입력 검증 및 안전성 검사를 실행하고, 검사를 통과하지 못하면 즉시 실패 처리합니다.
-   **함수 도구**: 자동 스키마 생성과 Pydantic 기반 검증을 통해 모든 Python 함수를 도구로 변환합니다.
-   **MCP 서버 도구 호출**: 함수 도구와 함께 원격 MCP 도구를 에이전트에 제공하는 기본 제공 통합 기능입니다.
-   **세션**: 에이전트 루프 내에서 작업 컨텍스트를 유지하기 위한 영구 메모리 계층입니다.
-   **휴먼인더루프 (HITL)**: 에이전트 실행 중 사람을 참여시키기 위한 기본 제공 메커니즘입니다.
-   **트레이싱**: 워크플로 전반에서 모델 호출, 도구 호출, 가드레일, 핸드오프를 검사합니다.

## Agents SDK와 Responses API 비교 {#agents-sdk-or-responses-api}

SDK는 OpenAI 모델에 기본적으로 Responses API를 사용하지만, 모델 호출을 더 높은 수준의 런타임으로 래핑합니다.

다음과 같은 경우 Responses API를 직접 사용합니다.

-   루프, 도구 디스패치, 상태 처리를 직접 관리하려는 경우
-   워크플로가 단기간 실행되며 주로 모델의 응답을 반환하는 데 중점을 두는 경우

다음과 같은 경우 Agents SDK를 사용합니다.

-   런타임에서 턴, 도구 실행, 가드레일, 핸드오프 또는 세션을 관리하도록 하려는 경우
-   에이전트가 결과물을 생성하거나 조율된 여러 단계에 걸쳐 작동해야 하는 경우
-   [샌드박스 에이전트](sandbox_agents.md)를 통해 실제 워크스페이스 또는 재개 가능한 실행이 필요한 경우

전체 애플리케이션에서 하나만 선택할 필요는 없습니다. 많은 애플리케이션이 관리형 워크플로에는 SDK를 사용하고, 더 낮은 수준의 경로에는 Responses API를 직접 호출합니다.

## 설치 {#installation}

```bash
pip install openai-agents
```

## Hello world 예제 {#hello-world-example}

```python
from agents import Agent, Runner

agent = Agent(name="Assistant", instructions="You are a helpful assistant")

result = Runner.run_sync(agent, "Write a haiku about recursion in programming.")
print(result.final_output)

# Code within the code,
# Functions calling themselves,
# Infinite loop's dance.
```

(_이를 실행하려면 `OPENAI_API_KEY` 환경 변수를 설정했는지 확인하세요_)

```bash
export OPENAI_API_KEY=sk-...
```

## 시작점 {#start-here}

-   [빠른 시작](quickstart.md)을 통해 첫 번째 텍스트 기반 에이전트를 구축합니다.
-   그런 다음 [에이전트 실행](running_agents.md#choose-a-memory-strategy)에서 턴 간에 상태를 유지할 방식을 결정합니다.
-   작업이 실제 파일, 리포지토리 또는 에이전트별로 격리된 워크스페이스 상태에 의존한다면 [샌드박스 에이전트 빠른 시작](sandbox_agents.md)을 살펴보세요.
-   핸드오프와 관리자 스타일 오케스트레이션 중 어떤 방식을 선택할지 결정하려면 [에이전트 오케스트레이션](multi_agent.md)을 살펴보세요.

## 경로 선택 {#choose-your-path}

수행하려는 작업은 알지만 어떤 페이지에서 설명하는지 모를 때 이 표를 사용하세요.

| 목표 | 시작점 |
| --- | --- |
| 첫 번째 텍스트 에이전트를 구축하고 전체 실행 한 번을 확인 | [빠른 시작](quickstart.md) |
| 함수 도구, 호스티드 툴 또는 agents as tools 추가 | [도구](tools.md) |
| 실제 격리된 워크스페이스에서 코딩, 검토 또는 문서 에이전트 실행 | [샌드박스 에이전트 빠른 시작](sandbox_agents.md) 및 [샌드박스 클라이언트](sandbox/clients.md) |
| 핸드오프와 관리자 스타일 오케스트레이션 중 선택 | [에이전트 오케스트레이션](multi_agent.md) |
| 턴 간에 메모리 유지 | [에이전트 실행](running_agents.md#choose-a-memory-strategy) 및 [세션](sessions/index.md) |
| OpenAI 모델, 웹소켓 전송 또는 OpenAI 외 제공업체 사용 | [모델](models/index.md) |
| 출력, 실행 항목, 인터럽션(중단 처리), 재개 상태 검토 | [결과](results.md) |
| `gpt-realtime-2.1`를 사용하여 지연 시간이 짧은 음성 에이전트 구축 | [실시간 에이전트 빠른 시작](realtime/quickstart.md) 및 [실시간 전송](realtime/transport.md) |
| 음성 텍스트 변환 / 에이전트 / 텍스트 음성 변환 파이프라인 구축 | [음성 파이프라인 빠른 시작](voice/quickstart.md) |