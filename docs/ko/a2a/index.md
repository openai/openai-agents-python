---
search:
  exclude: true
---
# Agent2Agent (A2A)

[Agent2Agent (A2A)](https://a2a-protocol.org/v1.0.0/topics/what-is-a2a/)를 사용하면 독립적으로 배포된 에이전트가 메시지를 주고받고, 작업 진행 상황을 추적하고, 결과를 전달할 수 있습니다. 예를 들어 구매 에이전트는 창고 에이전트가 어떤 모델, 도구, 프레임워크를 사용하는지 몰라도 재고 수량을 확인해 달라고 요청할 수 있습니다.

| 하려는 작업 | 시작할 문서 |
| --- | --- |
| Python 또는 도구에서 기존 A2A 서비스 호출 | [클라이언트](client.md) |
| A2A 클라이언트가 Agents SDK 에이전트를 사용할 수 있도록 공개 | [실행기](executor.md) |

클라이언트와 실행기는 각각 독립적으로 사용할 수 있습니다. 두 가지를 함께 사용해 보려면 [창고 서비스](executor.md#quickstart)를 시작하고 [클라이언트 조회 예제](client.md#quickstart)를 실행하세요. 이 예제는 스크립트로 동작하는 모델을 사용하므로 OpenAI API 키가 필요하지 않습니다.

## A2A 사용 사례 {#when-to-use-a2a}

누가 작업을 제어하는지에 따라 구성 요소를 연결하는 방식을 선택하세요.

| 목표 | 통합 방식 |
| --- | --- |
| 같은 애플리케이션 내의 다른 에이전트에 실행 제어권 넘기기 | [핸드오프](../handoffs.md) |
| 관리자 에이전트가 전문 에이전트를 호출하고 그 결과를 자신의 응답에 활용하도록 하기 | [Agents as tools](../multi_agent.md) |
| 에이전트가 서버의 도구와 리소스에 액세스할 수 있도록 하기 | [Model Context Protocol (MCP)](../mcp.md) |
| 작업 수행 방식을 자체적으로 결정하는 독립 서비스에 작업 위임 | A2A |

이러한 방식은 함께 사용할 수 있습니다. 구매 에이전트는 A2A 메시지를 보내는 함수 도구를 호출할 수 있습니다. 창고 에이전트는 MCP 도구를 사용해 재고 데이터베이스를 조회할 수 있습니다. [A2A와 MCP](https://a2a-protocol.org/v1.0.0/topics/a2a-and-mcp/)를 참조하세요.

## 확장 설치 {#install-the-extension}

```bash
pip install 'openai-agents[a2a]'
```

이 확장에는 [공식 A2A Python SDK](https://github.com/a2aproject/a2a-python)가 포함되어 있습니다. Agents SDK 통합 기능은 `agents.extensions.a2a`에서, `Message` 및 `Task` 같은 프로토콜 타입은 `a2a.types`에서 가져옵니다.

## 요청 처리 방식 {#how-a-request-works}

```text
Purchasing application                     Warehouse service
A2AClient                                  A2A request handler
    |----- Fetch Agent Card --------------------->|
    |<---- Skills and supported interfaces -------|
    |----- SendMessage("blue mugs") ------------->|-- A2AExecutor
    |                                             |       |
    |                                             |   Runner.run()
    |<---- Completed task with stock report ------|<------+
```

창고 서비스는 구조화된 결과가 담긴 작업을 반환합니다. 다른 서비스는 메시지로 즉시 응답하거나 추가 입력을 요청할 수 있습니다. [A2A 핵심 개념](https://a2a-protocol.org/v1.0.0/topics/key-concepts/)에서는 각 단계에서 주고받는 객체를 설명합니다.

| 프로토콜 개념 | 창고 조회에서의 의미 |
| --- | --- |
| 에이전트 카드 | 창고 서비스의 스킬, 엔드포인트, 지원 형식을 설명합니다. 애플리케이션이 신뢰할 엔드포인트를 선택합니다. |
| 메시지와 파트 | 메시지는 하나 이상의 파트로 구성됩니다. 요청에는 텍스트 파트가 포함됩니다. 응답에는 구조화된 데이터가 포함될 수 있습니다. |
| 작업 | ID와 상태가 있는 작업 단위입니다. 호출자가 ID를 받을 때 재고 재집계가 아직 진행 중일 수 있습니다. |
| 아티팩트 | 작업이 생성한 결과입니다. 재고 보고서에는 상품과 가용 수량이 담긴 JSON 데이터 파트가 포함됩니다. |
| 컨텍스트 | 관련 상호작용을 하나로 묶습니다. 두 재고 조회는 각기 다른 작업 ID를 가지면서도 동일한 `context_id`를 공유할 수 있습니다. |

다음에 수행할 작업을 결정하려면 [작업 수명 주기](https://a2a-protocol.org/v1.0.0/topics/life-of-a-task/)를 확인하세요. 예를 들어 동일한 작업에서 [입력 요청에 응답](client.md#respond-to-an-input-request)하거나, 첫 번째 작업이 완료된 후 [같은 대화에서 다른 작업을 시작](client.md#continue-a-conversation)할 수 있습니다.

## 지원되는 프로토콜 기능 {#supported-protocol-features}

[클라이언트](../ref/extensions/a2a/client.md)는 **JSON-RPC 기반 A2A 1.0**을 사용합니다. 에이전트 카드의 유효성을 검사하며 `SendMessage`, `GetTask`, `CancelTask`을 지원합니다. 폴링을 통해 업데이트를 확인할 수 있습니다. 스트리밍 구독, 푸시 알림, 필수 확장, 테넌트별 인터페이스 또는 기타 바인딩이 필요하다면 공식 A2A Python SDK를 직접 사용하세요.

[실행기](../ref/extensions/a2a/executor.md)는 에이전트 하나를 공식 SDK의 요청 핸들러에 연결합니다. 핸들러는 프로토콜 요청을 처리하고 공개 작업을 관리합니다. 실행기는 에이전트를 실행하며 핸들러의 이벤트 스트림에 [진행 상황과 아티팩트를 게시](executor.md#publish-progress-and-artifacts)할 수 있습니다. 인증, 인가, 비공개 실행 상태는 애플리케이션에서 관리합니다.

전체 작업 연산과 전송 형식은 [A2A 1.0 명세](https://a2a-protocol.org/v1.0.0/specification/)를 참조하세요.