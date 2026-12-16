---
search:
  exclude: true
---
# 모델

Agents SDK는 두 가지 방식으로 OpenAI 모델을 기본 지원합니다.

- **권장**: 새로운 [Responses API](https://platform.openai.com/docs/api-reference/responses)로 OpenAI API를 호출하는 [`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel]
- [Chat Completions API](https://platform.openai.com/docs/api-reference/chat)로 OpenAI API를 호출하는 [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel]

## Decisions API {#decisions-api}

에이전트 실행과 함께 분류가 필요한 경우 [OpenAI Decisions API](https://developers.openai.com/api/docs/guides/decisions)를 사용하세요. `AsyncOpenAI.decisions.create()`를 직접 호출한 뒤, 그 답변을 기존 Agents SDK 가드레일, 승인 콜백 또는 모델 선택 단계에서 사용합니다. Decisions는 Agents SDK의 `Model` 인터페이스를 구현하지 않습니다.

네이티브 Decisions 클라이언트를 사용하려면 `openai>=3.26.0,<4`를 설치하세요. Agents SDK의 최소 의존성 버전만 충족한다고 해서 Decisions 리소스를 사용할 수 있는 것은 아닙니다. 커스텀 인증 정보나 기본 URL을 포함해 네이티브 클라이언트를 명시적으로 구성하세요. `set_default_openai_client()` 같은 Agents SDK 기본 설정은 별도로 생성한 `AsyncOpenAI` 인스턴스에 적용되지 않습니다.

[실행 가능한 Decisions 코드 예제](https://github.com/openai/openai-agents-python/tree/main/examples/decisions)는 세 가지 워크플로를 보여 줍니다.

| 워크플로 | 기존 SDK API | 애플리케이션의 책임 |
| --- | --- | --- |
| 최초 요청 검사 | `@input_guardrail(run_in_parallel=False)` | 판정 조건과 임곗값을 정하고, 에이전트가 시작되기 전에 거부 응답을 처리합니다. |
| 함수 도구 콘텐츠 검토 | `@tool_input_guardrail` 또는 호출 가능한 `needs_approval` | 콘텐츠 정책을 정의하고 호출을 거부할지, 사람의 승인을 요청할지 정합니다. |
| 실행 전 모델 선택 | `agent.clone(model=...)` | 선택형 답변을 허용된 모델에 매핑하고, 거부 시 사용할 대체 동작을 정합니다. |

### 이름으로 답변 읽기 {#read-answers-by-name}

Decisions 요청에는 조건 판정형, 선택형, 점수형 질문을 포함할 수 있습니다. 네이티브 응답에는 `answers` 목록이 포함됩니다. 질문 이름을 키로 답변을 찾아 각 답변의 `type`를 확인한 뒤, 유형별 필드를 읽으세요.

```python
from openai import AsyncOpenAI


async def is_support_request(client: AsyncOpenAI, text: str) -> bool:
    decision = await client.decisions.create(
        model="gpt-6-luna",
        input=text,
        questions=[
            {
                "type": "predicate",
                "name": "in_scope",
                "instructions": "Is this a request for help with a software product?",
            }
        ],
    )
    answers = {answer.name: answer for answer in decision.answers}
    answer = answers.get("in_scope")
    if answer is None or answer.type != "predicate":
        return False
    return answer.probability >= 0.8
```

위 임곗값은 예시입니다. 애플리케이션의 라벨링된 예시를 바탕으로 임곗값을 정하세요. 거부는 개별 질문에 적용되므로 같은 응답의 다른 질문에는 답변이 반환될 수 있습니다. 거부, 답변 누락 또는 API 오류를 어떻게 처리할지 워크플로별로 결정하세요. 코드 예제에서는 분류기를 사용할 수 없는 상황을 긍정 답변으로 간주하지 않고 API 오류를 전파합니다.

### 통합 범위 정의 {#define-the-integration-boundary}

입력 가드레일 코드 예제는 단일 텍스트 요청을 받아 검사가 끝날 때까지 에이전트 실행을 차단합니다. 도구 코드 예제는 공지에 전달되는 인수를 평가하고 게시를 시뮬레이션만 합니다. 이 예제의 분류기는 편집 검토 정책을 구현하며 사용자 권한은 판단하지 않습니다. 권한은 신뢰할 수 있는 애플리케이션 코드에서 별도로 확인하고 적용하세요.

호출 가능한 `needs_approval`을 사용하면, 데코레이터가 적용된 함수 도구에서 인수를 검증할 때 변환, 기본값 적용 또는 애플리케이션 정의 검증이 필요한 경우 수동 승인이 요구됩니다. 이 경우 SDK는 조건부 승인 콜백을 호출하지 않습니다. 명시적으로 승인하면 SDK는 해당 콜백을 다시 평가하지 않고 호출을 재개합니다. 도구 입력 가드레일은 별도의 검사이며, 호출 직전에 다시 실행될 수 있습니다. [휴먼인더루프 (HITL)](../human_in_the_loop.md)와 [도구 가드레일](../guardrails.md#tool-guardrails)을 참조하세요.

실행 전 라우팅은 시작 에이전트의 모델을 선택합니다. 핸드오프 시 모델을 자동으로 선택하거나 재개된 실행을 다시 라우팅하지는 않습니다. 분류에 사용할 근거는 직접 제공해야 합니다. 이 텍스트 전용 방법은 서버에 저장된 기록을 조회하거나 임의의 대화 항목과 첨부 파일을 Decisions 입력으로 변환하지 않습니다.

Decisions를 직접 호출하면 러너의 모델 어댑터를 거치지 않습니다. 사용량은 네이티브 응답에서 확인할 수 있으며 `RunResult.context_wrapper.usage`나 Agents SDK 생성 스팬에 자동으로 포함되지 않습니다. 코드 예제와 같이 `async with AsyncOpenAI() as client`로 네이티브 클라이언트의 수명 주기를 관리하세요.

## 모델 구성 선택 {#choosing-a-model-setup}

환경에 맞는 가장 간단한 방법부터 시작하세요.

| 목적 | 권장 방법 | 자세히 알아보기 |
| --- | --- | --- |
| OpenAI 모델만 사용 | 기본 OpenAI 프로바이더와 Responses 모델 경로 사용 | [OpenAI 모델](#openai-models) |
| WebSocket 전송으로 OpenAI Responses API 사용 | Responses 모델 경로를 유지하고 WebSocket 전송 활성화 | [Responses WebSocket 전송](#responses-websocket-transport) |
| OpenAI 호스티드 하위 에이전트 사용 | 실험적 호스티드 멀티 에이전트 모델 사용 | [호스티드 멀티 에이전트](#hosted-multi-agent-experimental) |
| OpenAI 이외의 프로바이더 하나 사용 | 기본 제공 프로바이더 통합 방식부터 사용 | [OpenAI 이외의 모델](#non-openai-models) |
| 에이전트별로 모델 또는 프로바이더 혼용 | 실행별 또는 에이전트별로 프로바이더를 선택하고 기능 차이 검토 | [한 워크플로에서 여러 모델 혼용](#mixing-models-in-one-workflow) 및 [여러 프로바이더의 모델 혼용](#mixing-models-across-providers) |
| OpenAI Responses 고급 요청 설정 조정 | OpenAI Responses 경로에서 `ModelSettings` 사용 | [OpenAI Responses 고급 설정](#advanced-openai-responses-settings) |
| OpenAI 이외의 프로바이더 또는 여러 프로바이더로 라우팅하는 서드파티 어댑터 사용 | 지원되는 베타 어댑터를 비교하고 배포할 프로바이더 경로 검증 | [서드파티 어댑터](#third-party-adapters) |

## OpenAI 모델 {#openai-models}

OpenAI만 사용하는 대부분의 앱에서는 기본 OpenAI 프로바이더에 모델 이름을 문자열로 전달하고 Responses 모델 경로를 유지하는 것이 권장됩니다.

[`Agent`][agents.agent.Agent]에서 모델을 지정하지 않으면, Agents SDK는 비용에 민감한 대규모 에이전트 워크플로를 위해 [`gpt-5.6-luna`](https://developers.openai.com/api/docs/models/gpt-5.6-luna)을 `reasoning.effort="none"` 및 `verbosity="low"`과 함께 기본으로 사용합니다. 최고 수준의 모델 성능이 필요한 애플리케이션은 `model="gpt-6.2-sol"`을 명시적으로 설정하고 워크로드에 적합한 `model_settings`를 선택할 수 있습니다.

저장된 OpenAI 프롬프트로 모델을 선택하거나 모델 설정을 구성했다면 `Agent.model`과 `Agent.model_settings`를 명시적으로 설정하세요. 지침과 실행 입력은 애플리케이션 코드에서 구성하세요. [저장된 프롬프트에서 마이그레이션](../agents.md#prompt-templates)을 참조하세요.

`gpt-6.2-sol` 같은 다른 모델로 전환하려면 다음 두 가지 방법으로 에이전트를 구성할 수 있습니다.

### 기본 모델 {#default-model}

첫째, 커스텀 모델을 설정하지 않은 모든 에이전트에 특정 모델을 일관되게 사용하려면 에이전트를 실행하기 전에 `OPENAI_DEFAULT_MODEL` 환경 변수를 설정하세요.

```bash
export OPENAI_DEFAULT_MODEL=gpt-6.2-sol
python3 my_awesome_agent.py
```

둘째, `RunConfig`으로 실행의 기본 모델을 설정할 수 있습니다. 에이전트에 모델을 설정하지 않으면 해당 실행의 모델이 사용됩니다.

```python
from agents import Agent, RunConfig, Runner

agent = Agent(
    name="Assistant",
    instructions="You're a helpful agent.",
)

result = await Runner.run(
    agent,
    "Hello",
    run_config=RunConfig(model="gpt-6.2-sol"),
)
```

#### GPT-5 모델 {#gpt-5-models}

이 방식으로 `gpt-5.6-sol` 같은 GPT-5 모델을 사용하면 SDK는 기본 `ModelSettings`를 적용합니다. SDK는 대부분의 사용 사례에 가장 적합한 설정을 사용합니다. 기본 모델의 추론 강도를 조정하려면 원하는 `ModelSettings`을 전달하세요.

```python
from openai.types.shared import Reasoning
from agents import Agent, ModelSettings

my_agent = Agent(
    name="My Agent",
    instructions="You're a helpful agent.",
    # If OPENAI_DEFAULT_MODEL=gpt-5.6-sol is set, passing only model_settings works.
    # It's also fine to pass a GPT-5 model name explicitly:
    model="gpt-5.6-sol",
    model_settings=ModelSettings(reasoning=Reasoning(effort="high"), verbosity="low"),
)
```

GPT-5 모델에서 지연 시간을 줄이려면 `reasoning.effort="none"`을 사용하는 것이 좋습니다.

GPT-5.6은 기존 `reasoning` 설정을 통해 추론 모드, 대화 턴 간 추론 컨텍스트 유지, `"max"` 강도 수준도 지원합니다. 이 설정은 Responses API 경로에서 사용할 수 있습니다.

```python
from openai.types.shared import Reasoning
from agents import Agent, ModelSettings

agent = Agent(
    name="Deep research agent",
    model="gpt-5.6-sol",
    model_settings=ModelSettings(
        reasoning=Reasoning(
            mode="pro",
            effort="max",
            context="all_turns",
        ),
    ),
)
```

`reasoning.mode`와 `reasoning.context`는 Responses 전용 설정입니다. Chat Completions는 `reasoning.effort`만 사용하며, 지원되는 강도 수준은 모델과 API에 따라 다릅니다. GPT-5.6에서 `"max"` 강도를 사용하려면 Responses API를 사용하세요. Chat Completions 어댑터는 모드와 컨텍스트를 무시하고 경고를 표시합니다. 이 경고를 오류로 처리하려면 OpenAI 프로바이더에 `strict_feature_validation=True`을 설정하세요.

`context="all_turns"`를 사용할 때는 `previous_response_id`이나 서버 측 Responses API 대화로 대화를 유지하거나, 다음 요청에 이전 추론 항목을 포함하세요. 무상태 `store=False` 호출에서는 응답에 `reasoning.encrypted_content`를 포함하도록 요청한 다음, 해당 추론 항목을 다음 요청의 입력으로 전달하세요.

#### ComputerTool 모델 선택 {#computertool-model-selection}

에이전트에 [`ComputerTool`][agents.tool.ComputerTool]이 포함되어 있으면 실제 Responses 요청에 적용되는 모델이 SDK가 전송할 컴퓨터 도구 페이로드를 결정합니다. 에이전트에서 `model`를 설정하지 않으면 SDK의 일반적인 모델 선택 우선순위가 적용됩니다. 현재 SDK에 내장된 기본 모델인 [`gpt-5.6-luna`](https://developers.openai.com/api/docs/models/gpt-5.6-luna)은 정식 출시된 내장 `computer` 도구를 지원합니다. `OPENAI_DEFAULT_MODEL` 또는 `RunConfig.model`이 이 기본값을 재정의하는 경우 컴퓨터 사용을 지원하는 모델을 선택하세요. 컴퓨터 사용 워크로드에 다른 성능과 비용 특성을 적용하려면 에이전트에 `model`를 설정하세요. 예를 들어 `model="gpt-6.2-sol"`은 GPT-6.2 Sol을 선택합니다. `computer-use-preview`을 명시한 요청에는 기존 `computer_use_preview` 페이로드가 유지됩니다.

[`ComputerTool`][agents.tool.ComputerTool]이 등록되어 있으면 `tool_choice="computer"`, `"computer_use"`, `"computer_use_preview"`은 실제 요청에 적용되는 모델에 맞는 내장 선택자로 정규화됩니다. `ComputerTool`이 등록되어 있지 않으면 이 문자열들은 계속 일반 함수 이름으로 동작합니다.

컴퓨터 도구 페이로드와 프로바이더 팩터리에 대한 자세한 내용은 [도구](../tools.md#computertool-and-the-responses-computer-tool)를 참조하세요.

#### GPT-5 이외의 모델 {#non-gpt-5-models}

GPT-6.2 Sol의 경우 SDK는 기본적으로 텍스트 상세도를 낮게 설정하고 추론 강도는 API가 선택하도록 합니다. 강도를 명시적으로 설정하려면 `ModelSettings(reasoning=Reasoning(effort="low"))`을 전달하세요. GPT-5 및 그 이후의 추론 모델 계열에 속하지 않는 모델에는 SDK가 일반 `ModelSettings`를 사용합니다.

### Responses 전용 도구 기능 {#responses-only-tool-features}

다음 도구 기능은 OpenAI Responses 모델에서만 지원됩니다.

- [`ToolSearchTool`][agents.tool.ToolSearchTool]
- [`tool_namespace()`][agents.tool.tool_namespace]
- `@function_tool(defer_loading=True)` 및 기타 지연 로딩을 지원하는 Responses 도구 인터페이스
- [`ProgrammaticToolCallingTool`][agents.tool.ProgrammaticToolCallingTool], `allowed_callers`, `tool_choice="programmatic_tool_calling"`

이 기능들은 Chat Completions 모델과 Responses 이외의 백엔드에서는 사용할 수 없습니다. 지연 로딩 도구를 사용할 때는 에이전트에 `ToolSearchTool()`을 추가하세요. 네임스페이스 이름만 지정하거나 지연 로딩 전용 함수 이름을 강제하는 대신, 도구 선택에 `auto` 또는 `required`을 사용해 모델이 도구를 로드하도록 하세요. 설정 방법과 현재 제약 사항은 [호스티드 도구 검색](../tools.md#hosted-tool-search)과 [프로그래밍 방식 도구 호출](../tools.md#programmatic-tool-calling)을 참조하세요.

### Responses WebSocket 전송 {#responses-websocket-transport}

기본적으로 OpenAI Responses API 요청은 HTTP 전송을 사용합니다. OpenAI Responses 프로바이더 경로에서는 WebSocket 전송을 활성화할 수 있습니다.

#### 기본 설정 {#basic-setup}

```python
from agents import set_default_openai_responses_transport

set_default_openai_responses_transport("websocket")
```

이 설정은 기본 OpenAI 프로바이더가 모델 이름을 해석해 반환하는 OpenAI Responses 모델에 적용됩니다. 여기에는 `"gpt-6.2-sol"` 같은 문자열 모델 이름도 포함됩니다.

전송 방식은 SDK가 모델 이름을 모델 인스턴스로 해석할 때 선택됩니다. 구체적인 [`Model`][agents.models.interface.Model] 객체를 전달하면 전송 방식은 이미 정해져 있습니다. [`OpenAIResponsesWSModel`][agents.models.openai_responses.OpenAIResponsesWSModel]은 WebSocket을 사용하고, [`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel]은 HTTP를 사용하며, [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel]은 계속 Chat Completions를 사용합니다. `RunConfig(model_provider=...)`를 전달하면 전역 기본값 대신 해당 프로바이더가 전송 방식을 결정합니다.

#### 프로바이더 또는 실행 수준 설정 {#provider-or-run-level-setup}

WebSocket 전송은 프로바이더별 또는 실행별로 구성할 수도 있습니다.

```python
from agents import Agent, OpenAIProvider, RunConfig, Runner

provider = OpenAIProvider(
    use_responses_websocket=True,
    # Optional; if omitted, OPENAI_WEBSOCKET_BASE_URL is used when set.
    websocket_base_url="wss://your-proxy.example/v1",
    # Optional low-level websocket keepalive settings.
    responses_websocket_options={"ping_interval": 20.0, "ping_timeout": 60.0},
)

agent = Agent(name="Assistant")
result = await Runner.run(
    agent,
    "Hello",
    run_config=RunConfig(model_provider=provider),
)
```

SDK의 OpenAI 통합을 통해 라우팅하는 프로바이더는 선택적 에이전트 등록 구성도 받습니다. 이 고급 옵션은 OpenAI 환경에서 하네스 ID와 같은 프로바이더 수준의 등록 메타데이터를 요구할 때 사용합니다.

```python
from agents import (
    Agent,
    OpenAIAgentRegistrationConfig,
    OpenAIProvider,
    RunConfig,
    Runner,
)

provider = OpenAIProvider(
    use_responses_websocket=True,
    agent_registration=OpenAIAgentRegistrationConfig(harness_id="your-harness-id"),
)

agent = Agent(name="Assistant")
result = await Runner.run(
    agent,
    "Hello",
    run_config=RunConfig(model_provider=provider),
)
```

#### `MultiProvider`를 사용한 고급 라우팅 {#advanced-routing-with-multiprovider}

접두사 기반 모델 라우팅이 필요하다면(예: 한 번의 실행에서 `openai/...`과 `any-llm/...` 모델 이름을 함께 사용하는 경우) [`MultiProvider`][agents.MultiProvider]를 사용하고 여기에 `openai_use_responses_websocket=True`를 설정하세요.

`MultiProvider`은 기존의 두 가지 기본 동작을 유지합니다.

- `openai/...`은 OpenAI 프로바이더의 별칭으로 처리되므로 `openai/gpt-6.2-sol`는 모델 `gpt-6.2-sol`으로 라우팅됩니다.
- 알 수 없는 접두사는 그대로 전달되지 않고 `UserError`를 발생시킵니다.

OpenAI 프로바이더가 네임스페이스가 포함된 모델 ID를 그대로 받아야 하는 OpenAI 호환 엔드포인트를 가리키는 경우, 해당 ID를 그대로 전달하도록 명시적으로 설정하세요. WebSocket을 활성화한 구성에서는 `openai_use_responses_websocket=True`도 `MultiProvider`에 유지하세요.

```python
from agents import Agent, MultiProvider, RunConfig, Runner

provider = MultiProvider(
    openai_base_url="https://openrouter.ai/api/v1",
    openai_api_key="...",
    openai_use_responses_websocket=True,
    openai_prefix_mode="model_id",
    unknown_prefix_mode="model_id",
)

agent = Agent(
    name="Assistant",
    instructions="Be concise.",
    model="openai/gpt-6.2-sol",
)

result = await Runner.run(
    agent,
    "Hello",
    run_config=RunConfig(model_provider=provider),
)
```

백엔드에서 `openai/...` 문자열을 그대로 요구하면 `openai_prefix_mode="model_id"`을 사용하세요. 백엔드에서 `openrouter/openai/gpt-6.2-sol` 같은 다른 네임스페이스 포함 모델 ID를 요구하면 `unknown_prefix_mode="model_id"`를 사용하세요. 이러한 옵션은 WebSocket 전송을 사용하지 않는 경우에도 `MultiProvider`에서 동작합니다. 이 코드 예제에서는 이 절에서 설명하는 전송 구성의 일부이므로 WebSocket을 활성화한 상태로 유지합니다. 동일한 옵션은 [`responses_websocket_session()`][agents.responses_websocket_session]에서도 사용할 수 있습니다.

`MultiProvider`을 통해 라우팅할 때 동일한 프로바이더 수준 등록 메타데이터가 필요하면 `openai_agent_registration=OpenAIAgentRegistrationConfig(...)`를 전달하세요. 해당 값은 내부 OpenAI 프로바이더로 전달됩니다.

커스텀 OpenAI 호환 엔드포인트나 프록시를 사용하는 경우, WebSocket 전송에는 호환되는 WebSocket `/responses` 엔드포인트도 필요합니다. 이러한 구성에서는 `websocket_base_url`을 명시적으로 설정해야 할 수 있습니다.

#### 참고 사항 {#notes}

- 이는 WebSocket으로 전송하는 Responses API이며 [Realtime API](../realtime/guide.md)가 아닙니다. Chat Completions에는 적용되지 않습니다. OpenAI 이외의 프로바이더에는 해당 프로바이더가 Responses WebSocket `/responses` 엔드포인트를 지원하는 경우에만 적용됩니다.
- 환경에 `websockets` 패키지가 설치되어 있지 않으면 설치하세요.
- WebSocket 전송을 활성화하면 [`Runner.run_streamed()`][agents.run.Runner.run_streamed]를 바로 사용할 수 있습니다. 여러 턴과 중첩된 Agents-as-tools 호출에서 동일한 WebSocket 연결을 재사용하려면 [`responses_websocket_session()`][agents.responses_websocket_session] 헬퍼를 사용하는 것이 좋습니다. [에이전트 실행](../running_agents.md) 가이드와 [`examples/basic/stream_ws.py`](https://github.com/openai/openai-agents-python/tree/main/examples/basic/stream_ws.py)을 참조하세요.
- 추론 턴이 길거나 네트워크 지연이 급증하는 환경에서는 `responses_websocket_options`로 WebSocket 연결 유지 동작을 조정하세요. 지연된 pong 프레임을 허용하려면 `ping_timeout`을 늘리고, ping은 계속 보내면서 하트비트 타임아웃을 비활성화하려면 `ping_timeout=None`를 설정하세요. WebSocket의 낮은 지연 시간보다 안정성이 중요하면 HTTP/SSE 전송을 사용하세요.
- SDK는 기본적으로 수신 메시지 크기 제한을 비활성화합니다(`max_size=None`). 프록시 뒤에서 오래 실행되는 에이전트 프로세스나 메모리가 제한된 컨테이너에서는 `responses_websocket_options={"max_size": 8 * 1024 * 1024}`을 설정해 메시지당 메모리 사용량을 제한하세요.
- [Responses API WebSocket 서비스](https://developers.openai.com/api/docs/guides/websocket-mode)는 연결당 한 번에 응답 하나를 처리하며 각 연결을 60분으로 제한합니다. 제한에 도달하면 새 연결을 열고, 병렬 실행이 필요하면 여러 연결을 사용하세요.
- 서비스는 연결별 메모리에 가장 최근 응답만 유지합니다. `4xx` 또는 `5xx` 턴이 실패하면 `previous_response_id`가 참조하는 응답이 해당 메모리에서 제거됩니다. 다시 연결한 뒤에도 저장된 응답을 사용할 수 있으면 그 응답에서 이어갈 수 있지만, `store=False` 및 ZDR 흐름에서는 대신 사용할 영구 저장 응답이 없습니다. `previous_response_id=None`로 새 체인을 시작해 전체 입력 컨텍스트를 보내거나, 로컬에서 관리하는 세션 상태로 컨텍스트를 재구성하세요.

### 호스티드 멀티 에이전트(실험적) {#hosted-multi-agent-experimental}

OpenAI Responses API의 호스티드 멀티 에이전트 베타에서는 GPT-5.6 루트 모델이 서버에 호스팅되는 하위 에이전트를 생성하고 조율할 수 있습니다. Agents SDK는 기존 `Runner`를 계속 사용할 수 있습니다. 호스티드 오케스트레이션은 서비스에서 이루어지며, 개발자가 정의한 함수 도구는 애플리케이션에서 실행됩니다.

이 통합은 실험적이며, `response.inject`을 사용해 로컬 함수의 출력을 활성 호스티드 에이전트에 반환할 수 있도록 Responses WebSocket 전송을 사용합니다. `client.beta.responses.connect`를 노출하는 `openai[realtime]` 버전 2.45.0 이상의 빌드가 필요합니다. 인터페이스와 베타 항목 스키마는 정식 출시 전에 변경될 수 있습니다.

#### 모델 구성 {#configure-the-model}

실험적 모듈에서 모델을 가져와 SDK의 `Agent`에 지정하세요.

```python
from agents import Agent
from agents.extensions.experimental.hosted_multi_agent import OpenAIHostedMultiAgentModel

agent = Agent(
    name="Research coordinator",
    instructions="Delegate independent research tasks, then synthesize the findings.",
    model=OpenAIHostedMultiAgentModel(model="gpt-6.2-sol", config={"max_concurrent_subagents": 3}),
)
```

`OpenAIHostedMultiAgentModel`을 생성하면 `multi_agent.enabled`이 활성화되고 WebSocket 헤더 `OpenAI-Beta: responses_multi_agent=v1`가 전송됩니다. `openai_client`을 제공하지 않으면 모델은 기본 OpenAI 클라이언트를 사용합니다. `max_concurrent_subagents`을 생략하면 서비스 기본값이 사용됩니다.

#### 로컬 함수 도구 {#local-function-tools}

모든 호스티드 에이전트는 요청에 구성된 모델과 도구를 공유합니다. 어떤 호스티드 에이전트가 함수를 호출할지는 Responses API가 결정합니다. 일반 SDK 러너는 함수를 로컬에서 실행하고 동일한 호출 ID가 포함된 `function_call_output`를 활성 WebSocket 응답에 삽입합니다. 그러면 서비스가 원래 호출한 호스티드 에이전트의 실행을 재개할 수 있습니다. 함수 실행에는 여전히 러너의 일반 가드레일, 훅, 실패 변환이 적용됩니다. SDK 도구 승인 인터럽션(중단 처리)은 지원되지 않습니다. `needs_approval` 설정이 `False`가 아닌 함수 도구는 요청을 보내기 전에 거부됩니다.

도구가 호출자를 구분해 로그를 기록하거나 권한을 확인해야 하는 경우 `get_hosted_agent_metadata()`를 사용하세요.

```python
from typing import Any

from agents.decorators import tool
from agents.extensions.experimental.hosted_multi_agent import get_hosted_agent_metadata
from agents.tool_context import ToolContext


@tool
def lookup_document(ctx: ToolContext[Any], section: str) -> str:
    metadata = get_hosted_agent_metadata(ctx)
    caller = metadata.agent_name if metadata else "unknown"
    print(f"tool caller: {caller}; call ID: {ctx.tool_call_id}")
    return f"Contents for {section}"
```

호스티드 에이전트 이름은 관측용 메타데이터이며 로컬 라우팅에 사용하는 값이 아닙니다. SDK가 제공한 호출 ID로 출력을 라우팅하세요. 부수 효과를 일으키는 도구에서는 해당 호출 ID를 멱등성 키로 사용하고, 필요한 권한은 도구 실행 전이나 실행 중에 애플리케이션 코드에서 확인하고 적용하세요. 이 모델과 함께 `needs_approval`을 사용하지 마세요. 도구 인수와 출력은 Responses API 경계를 넘어 전달됩니다.

#### 출력 및 스트리밍 동작 {#output-and-streaming-behavior}

`/root`에 속하고 단계가 `final_answer`인 메시지만 일반 최종 메시지가 됩니다. 실험적 어댑터는 상위 수준의 `RunResult`에서 하위 에이전트 메시지와 호스티드 오케스트레이션 기록을 제외합니다. SDK는 이러한 기록을 로컬 함수로 실행하지 않습니다.

가공되지 않은 스트리밍 데이터에는 호스티드 출력 항목과 `response.inject.created` 확인 응답을 비롯해 베타 Responses 이벤트가 계속 노출됩니다. 어댑터는 함수 호출이 준비되면 하나의 활성 프로바이더 응답을 SDK에서 볼 수 있는 논리적 모델 턴으로 나눕니다. 그런 다음 러너가 출력을 생성하면 동일한 프로바이더 응답을 재개합니다. 가공되지 않은 호스티드 항목이나 `ToolContext`에 `get_hosted_agent_metadata()`을 사용하면 해당 항목이나 도구 호출이 어느 호스티드 에이전트에 속하는지 확인할 수 있습니다.

#### SDK 오케스트레이션과의 관계 {#relationship-to-sdk-orchestration}

호스티드 멀티 에이전트는 SDK의 핸드오프 및 Agents-as-tools와 별개입니다.

- 호스티드 멀티 에이전트는 OpenAI 서비스에서 하위 에이전트를 생성합니다. 애플리케이션은 해당 하위 에이전트를 생성하거나 스케줄링하지 않습니다.
- SDK 핸드오프는 현재 활성화된 로컬 SDK `Agent`을 변경합니다. 이 실험적 모델에서는 모든 호스티드 에이전트가 동일한 핸드오프 도구를 받아 실행 주체가 충돌할 수 있으므로 핸드오프가 거부됩니다.
- Agents-as-tools는 계속 사용할 수 있지만, 이를 사용하면 클라이언트 측과 서버 측 오케스트레이션이 중첩됩니다. 그에 따른 지연 시간, 비용, 도구 노출 범위를 신중하게 검토하세요.

#### 현재 제한 사항 {#current-limitations}

실험적 모델은 `reasoning.summary`와 `max_tool_calls`, 그리고 호출자가 제공한 `multi_agent` 또는 `betas` 재정의를 거부합니다. 베타에서는 Responses의 `/compact` 엔드포인트를 지원하지 않습니다. 다만 서비스가 각 호스티드 에이전트의 컨텍스트를 독립적으로 자동 압축하므로 `context_management.compact_threshold`를 명시적으로 사용할 수 있습니다.

`OpenAIHostedMultiAgentModel` 인스턴스 하나는 한 번에 활성 호스티드 응답을 최대 하나만 관리합니다. 로컬 함수 출력을 기다리는 도중 실행을 중단했다면 `await model.close()`을 호출해 해당 WebSocket을 해제하세요. 진행 중인 호스티드 응답을 다른 프로세스나 이벤트 루프에서 복원하는 기능은 현재 지원되지 않습니다.

Responses API 베타의 기본 동작은 [OpenAI 멀티 에이전트 가이드](https://developers.openai.com/api/docs/guides/tools-multi-agent)를 참조하세요. SDK의 비스트리밍 및 스트리밍 사용 방법은 [`examples/agent_patterns/hosted_multi_agent_beta.py`](https://github.com/openai/openai-agents-python/tree/main/examples/agent_patterns/hosted_multi_agent_beta.py)를 참조하세요.

## OpenAI 이외의 모델 {#non-openai-models}

OpenAI 이외의 프로바이더가 필요하면 SDK가 기본으로 제공하는 프로바이더 통합 방식부터 사용하세요. 대부분의 환경에서는 서드파티 어댑터를 추가하지 않아도 이 방식으로 충분합니다. 각 패턴의 코드 예제는 [examples/model_providers](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/)에 있습니다.

### OpenAI 이외의 프로바이더 통합 방법 {#ways-to-integrate-non-openai-providers}

| 방법 | 사용 시점 | 적용 범위 |
| --- | --- | --- |
| [`set_default_openai_client`][agents.set_default_openai_client] | 하나의 OpenAI 호환 엔드포인트를 대부분의 에이전트 또는 모든 에이전트의 기본값으로 사용해야 할 때 | 전역 기본값 |
| [`ModelProvider`][agents.models.interface.ModelProvider] | 하나의 커스텀 프로바이더를 단일 실행에 적용해야 할 때 | 실행별 |
| [`Agent.model`][agents.agent.Agent.model] | 에이전트마다 다른 프로바이더나 구체적인 모델 객체가 필요할 때 | 에이전트별 |
| 서드파티 어댑터 | 기본 제공 방식으로는 지원되지 않는 프로바이더나 라우팅이 필요할 때 | [서드파티 어댑터](#third-party-adapters) 참조 |

다음과 같은 기본 제공 방식으로 다른 LLM 프로바이더를 통합할 수 있습니다.

1. [`set_default_openai_client`][agents.set_default_openai_client]는 `AsyncOpenAI` 인스턴스를 전역 LLM 클라이언트로 사용하려는 경우 유용합니다. LLM 프로바이더에 OpenAI 호환 API 엔드포인트가 있고 `base_url`과 `api_key`를 설정할 수 있을 때 이 방식을 사용합니다. 구성을 변경할 수 있는 코드 예제는 [examples/model_providers/custom_example_global.py](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/custom_example_global.py)를 참조하세요.
2. [`ModelProvider`][agents.models.interface.ModelProvider]는 `Runner.run` 수준에서 설정합니다. 이를 통해 해당 실행의 모든 에이전트에 커스텀 모델 프로바이더를 적용할 수 있습니다. 구성을 변경할 수 있는 코드 예제는 [examples/model_providers/custom_example_provider.py](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/custom_example_provider.py)를 참조하세요.
3. [`Agent.model`][agents.agent.Agent.model]을 사용하면 특정 Agent 인스턴스에 모델을 지정할 수 있습니다. 이렇게 하면 에이전트마다 다른 프로바이더를 조합할 수 있습니다. 구성을 변경할 수 있는 코드 예제는 [examples/model_providers/custom_example_agent.py](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/custom_example_agent.py)를 참조하세요.

`platform.openai.com`에서 발급받은 API 키가 없다면 `set_tracing_disabled()`로 트레이싱을 비활성화하거나 [다른 트레이싱 프로세서](../tracing.md)를 설정하는 것이 좋습니다.

``` python
from agents import Agent, AsyncOpenAI, OpenAIChatCompletionsModel, set_tracing_disabled

set_tracing_disabled(disabled=True)

client = AsyncOpenAI(api_key="Api_Key", base_url="Base URL of Provider")
model = OpenAIChatCompletionsModel(model="Model_Name", openai_client=client)

agent = Agent(name="Helping Agent", instructions="You are a Helping Agent", model=model)
```

!!! note

    많은 LLM 프로바이더가 아직 Responses API를 지원하지 않으므로 이 코드 예제에서는 Chat Completions API와 모델을 사용합니다. 사용하는 LLM 프로바이더가 Responses API를 지원한다면 Responses를 권장합니다.

## 한 워크플로에서 여러 모델 혼용 {#mixing-models-in-one-workflow}

하나의 워크플로에서 에이전트마다 다른 모델을 사용해야 할 수 있습니다. 예를 들어 초기 분류에는 더 작고 빠른 모델을, 복잡한 작업에는 더 크고 성능이 뛰어난 모델을 사용할 수 있습니다. [`Agent`][agents.Agent]를 구성할 때는 다음 방법 중 하나로 특정 모델을 선택할 수 있습니다.

1. 모델 이름을 전달합니다.
2. 임의의 모델 이름과 함께 해당 이름을 Model 인스턴스에 매핑할 수 있는 [`ModelProvider`][agents.models.interface.ModelProvider]를 전달합니다.
3. [`Model`][agents.models.interface.Model] 구현을 직접 제공합니다.

!!! note

    SDK는 [`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel]과 [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel] 두 모델 유형을 모두 지원하지만, 두 유형이 지원하는 기능과 도구가 다르므로 워크플로마다 하나의 모델 유형을 사용하는 것이 좋습니다. 여러 모델 유형을 혼용해야 하는 워크플로라면 사용하는 모든 기능이 두 유형에서 모두 지원되는지 확인하세요.

```python
import asyncio

from agents import Agent, Runner, AsyncOpenAI, OpenAIChatCompletionsModel

spanish_agent = Agent(
    name="Spanish agent",
    instructions="You only speak Spanish.",
    model="gpt-6.2-sol",  # (1)!
)

english_agent = Agent(
    name="English agent",
    instructions="You only speak English",
    model=OpenAIChatCompletionsModel(  # (2)!
        model="gpt-6.2-sol", openai_client=AsyncOpenAI()
    ),
)

triage_agent = Agent(
    name="Triage agent",
    instructions="Handoff to the appropriate agent based on the language of the request.",
    handoffs=[spanish_agent, english_agent],
    model="gpt-6-luna",
)


async def main():
    result = await Runner.run(triage_agent, input="Hola, ¿cómo estás?")
    print(result.final_output)


if __name__ == "__main__":
    asyncio.run(main())
```

1. OpenAI 모델 이름을 직접 설정합니다.
2. [`Model`][agents.models.interface.Model] 구현을 제공합니다.

에이전트에 사용할 모델을 추가로 구성하려면 temperature와 같은 선택적 모델 구성 매개변수를 제공하는 [`ModelSettings`][agents.model_settings.ModelSettings]를 전달할 수 있습니다.

`gpt-6-luna`에서 커스텀 temperature를 사용하려면 추론 강도를 `"none"`으로 설정하세요.

```python
from openai.types.shared import Reasoning
from agents import Agent, ModelSettings

english_agent = Agent(
    name="English agent",
    instructions="You only speak English",
    model="gpt-6-luna",
    model_settings=ModelSettings(temperature=0.1, reasoning=Reasoning(effort="none")),
)
```

## OpenAI Responses 고급 설정 {#advanced-openai-responses-settings}

OpenAI Responses 경로에서 더 세밀한 제어가 필요하면 `ModelSettings`부터 사용하세요.

### 주요 고급 `ModelSettings` 옵션 {#common-advanced-modelsettings-options}

OpenAI Responses API를 사용할 때 여러 요청 필드가 이미 `ModelSettings`에 직접 제공되므로 해당 필드에는 `extra_args`을 사용할 필요가 없습니다.

- `parallel_tool_calls`: 같은 턴에서 여러 도구 호출을 허용하거나 금지합니다.
- `truncation`: `"auto"`을 설정하면 컨텍스트 한도를 초과할 경우 Responses API가 실패하는 대신 가장 오래된 대화 항목부터 제거할 수 있습니다.
- `store`: 생성된 응답을 나중에 조회할 수 있도록 서버에 저장할지 제어합니다. 응답 ID를 사용하는 후속 워크플로와 `store=False`일 때 로컬 입력을 대신 사용해야 할 수 있는 세션 압축 흐름에 영향을 줍니다.
- `context_management`: `compact_threshold`를 사용하는 Responses 압축과 같은 서버 측 컨텍스트 처리를 구성합니다.
- `prompt_cache_retention`: 이전 모델 계열의 연장 보존을 구성합니다. 예를 들어
  `"24h"`을 사용할 수 있습니다.
- `prompt_cache_options`: 암시적 프롬프트 캐싱과 명시적 프롬프트 캐싱 중 하나를 선택합니다. 명시적 캐싱을 지원하는 GPT-5.6 이상 모델에서는 캐시 TTL을 `"30m"`로 설정할 수 있습니다.
- `response_include`: `web_search_call.action.sources`, `file_search_call.results`, `reasoning.encrypted_content`와 같이 더 풍부한 응답 페이로드를 요청합니다.
- `top_logprobs`: 확률이 가장 높은 토큰들의 로그 확률을 요청하려면 추론을 비활성화할 수 있는 모델을 선택하고 `reasoning={"effort": "none"}`을 설정합니다. SDK는 `message.output_text.logprobs`도 자동으로 추가합니다.
- `retry`: 모델 호출에 러너 관리형 재시도 설정을 활성화합니다. [러너 관리형 재시도](#runner-managed-retries)를 참조하세요.

```python
from agents import Agent, ModelSettings

research_agent = Agent(
    name="Research agent",
    model="gpt-6.1-terra",
    model_settings=ModelSettings(
        parallel_tool_calls=False,
        truncation="auto",
        store=True,
        context_management=[{"type": "compaction", "compact_threshold": 200000}],
        prompt_cache_options={"mode": "explicit", "ttl": "30m"},
        response_include=["web_search_call.action.sources"],
        reasoning={"effort": "none"},
        top_logprobs=5,
    ),
)
```

명시적 프롬프트 캐싱을 사용하려면 재사용할 접두부가 끝나는 콘텐츠 부분에 중단점을 추가하세요. Responses와 Chat Completions 요청에는 동일한 `ModelSettings.prompt_cache_options` 필드가 그대로 전달되며, Chat Completions 변환기는 텍스트, 이미지, 오디오, 파일 콘텐츠 부분의 중단점을 보존합니다.

```python
from agents import Runner

result = await Runner.run(
    research_agent,
    [
        {
            "role": "user",
            "content": [
                {
                    "type": "input_text",
                    "text": "Reusable background material...",
                    "prompt_cache_breakpoint": {"mode": "explicit"},
                },
                {
                    "type": "input_text",
                    "text": "Analyze the latest question.",
                },
            ],
        }
    ],
)
```

기존 보존 제어 방식을 사용하는 이전 모델 계열에서는 `prompt_cache_retention`을 계속 사용할 수 있습니다.
`ModelSettings`을 직접 지정할 때 `extra_args` 안에 동일한 키를 설정하지 마세요.

`store=False`을 설정하면 Responses API는 나중에 서버 측에서 조회할 수 있도록 해당 응답을 저장하지 않습니다. 이는 무상태 또는 제로 데이터 보존 방식의 흐름에 유용하지만, 응답 ID를 재사용하는 기능은 로컬에서 관리하는 상태를 대신 사용해야 합니다. 예를 들어 [`OpenAIResponsesCompactionSession`][agents.memory.openai_responses_compaction_session.OpenAIResponsesCompactionSession]은 마지막 응답이 저장되지 않았으면 기본 `"auto"` 압축 경로를 입력 기반 압축으로 전환합니다. [세션 가이드](../sessions/index.md#openai-responses-compaction-sessions)를 참조하세요.

서버 측 압축은 [`OpenAIResponsesCompactionSession`][agents.memory.openai_responses_compaction_session.OpenAIResponsesCompactionSession]과 다릅니다. `context_management=[{"type": "compaction", "compact_threshold": ...}]`는 각 Responses API 요청과 함께 전송되며, 구성된 컨텍스트가 임곗값을 넘으면 API가 응답의 일부로 압축 항목을 내보낼 수 있습니다. `OpenAIResponsesCompactionSession`는 턴 사이에 독립된 `responses.compact` 엔드포인트를 호출하고 로컬 세션 기록을 다시 작성합니다.

### `extra_args` 전달 {#passing-extra_args}

프로바이더 전용 요청 필드나 SDK가 아직 최상위 수준에 노출하지 않는 최신 요청 필드가 필요한 경우 `extra_args`을 사용하세요.

OpenAI 모델을 사용할 때는 `extra_args`를 통해 선택적 매개변수(예: `user`, `service_tier`)를 Responses API와 Chat Completions API에 모두 전달할 수 있습니다. 지원되는 모델에서 [빠른 모드](https://developers.openai.com/api/docs/guides/fast-mode)를 사용하려면 `extra_args={"service_tier": "fast"}`를 설정하세요. `"priority"`도 여전히 같은 효과를 냅니다. 동일한 요청 필드를 `ModelSettings`의 직접 필드로 중복 설정하지 마세요.

```python
from openai.types.shared import Reasoning
from agents import Agent, ModelSettings

english_agent = Agent(
    name="English agent",
    instructions="You only speak English",
    model="gpt-6-luna",
    model_settings=ModelSettings(
        temperature=0.1,
        reasoning=Reasoning(effort="none"),
        extra_args={"service_tier": "flex", "user": "user_12345"},
    ),
)
```

[백그라운드 모드](https://developers.openai.com/api/docs/guides/background)를 사용하려면 Responses API를 직접 호출하세요. `OpenAIResponsesModel`는 `extra_args={"background": True}`을 전달하지만, `Runner.run()`은 완료 여부를 폴링하지 않습니다. API가 `queued` 또는 `in_progress`를 반환하면 요청이 계속 처리되는 중에도 실행이 빈 `final_output`을 반환할 수 있습니다.

이미 백그라운드 응답을 시작했고 실행이 [`result.last_response_id`][agents.result.RunResultBase.last_response_id]를 반환했다면, 다른 요청을 제출하기 전에 응답 상태를 확인하세요. 동일한 `AsyncOpenAI` 클라이언트로 `await client.responses.retrieve(result.last_response_id)`을 호출하세요. 응답을 조회해도 에이전트 실행이 재개되지는 않습니다.

## 모델 호출 타임아웃 {#model-call-timeouts}

모델 호출 시도마다 시간 제한을 적용하려면 [`ModelSettings.timeout`][agents.model_settings.ModelSettings.timeout]를 양수인 초 단위 값으로 설정하세요. 이 타임아웃은 스트리밍 및 비스트리밍 호출 모두에 적용되며, 전송 대기 시간을 포함한 전체 호출 시도에 적용됩니다. 에이전트 실행 전체, 함수 도구 실행 또는 재시도 백오프의 시간은 제한하지 않습니다.

```python
from agents import Agent, ModelSettings

agent = Agent(
    name="Assistant",
    model_settings=ModelSettings(timeout=30.0),
)
```

호출 시도가 제한 시간을 초과하면 SDK는 해당 시도를 취소하고 정리가 끝날 때까지 기다린 뒤 [`ModelTimeoutError`][agents.exceptions.ModelTimeoutError]를 발생시킵니다. 러너 관리형 재시도가 활성화되어 있으면 SDK는 `context.normalized.is_timeout`을 `True`로 설정해 타임아웃 실패를 재시도 정책에 전달합니다. 예를 들어 `retry_policies.network_error()`은 이 분류와 일치합니다. 허용된 재시도마다 새 타임아웃이 적용됩니다. SDK는 재시도 전에 여전히 일반적인 [재실행 안전 규칙](#safety-boundaries)을 적용합니다.

## 러너 관리형 재시도 {#runner-managed-retries}

실패한 모델 호출을 러너가 재시도하도록 하려면 `ModelSettings(retry=...)`에 정책을 설정하세요. 이 정책은 런타임에만 적용됩니다. [재시도가 안전할](#safety-boundaries) 경우 러너는 이전 턴의 도구를 다시 실행하지 않고 해당 호출을 반복할 수 있습니다.

[OpenAI Python 클라이언트](https://github.com/openai/openai-python#retries)도 기본적으로 요청 한도 초과 오류(429)를 비롯한 일부 HTTP 요청을 재시도합니다. 무상태 모델 호출의 첫 번째 시도에서는 러너가 오류를 받기 전에 클라이언트가 재시도할 수 있습니다. 이러한 요청은 `ModelRetrySettings.max_retries`에 포함되지 않습니다.

이러한 오류에 대한 재시도를 러너에서만 제어하려면 모델에 전달하는 `AsyncOpenAI` 또는 `AsyncAzureOpenAI` 클라이언트에서 `max_retries=0`을 설정하세요. 아래 코드 예제에서는 `retry_policies.retry_after()`를 사용하여 서버가 요청한 대기 시간을 따르고, 대기 시간이 지정되지 않은 응답에는 백오프를 적용합니다.

Responses WebSocket 전송에서 `retry_policies.provider_suggested()`는 응답 전 과부하 프레임과 코드가 없는 `server_error` 프레임을 재시도 권고로 인식합니다. 이 동작만으로 재시도가 활성화되지는 않습니다. 여전히 `ModelRetrySettings`이 필요하며 일반적인 재실행 안전 검사도 적용됩니다. 응답 이벤트가 하나라도 이미 도착했다면 SDK는 그 요청을 재실행하지 않습니다.

```python
from agents import Agent, ModelRetrySettings, ModelSettings, retry_policies

agent = Agent(
    name="Assistant",
    model="gpt-6.2-sol",
    model_settings=ModelSettings(
        retry=ModelRetrySettings(
            max_retries=4,
            backoff={
                "initial_delay": 0.5,
                "max_delay": 5.0,
                "multiplier": 2.0,
                "jitter": True,
            },
            policy=retry_policies.any(
                retry_policies.provider_suggested(),
                retry_policies.retry_after(),
                retry_policies.network_error(),
                retry_policies.http_status([408, 409, 429, 500, 502, 503, 504]),
            ),
        )
    ),
)
```

`ModelRetrySettings`에는 세 가지 필드가 있습니다.

<div class="field-table" markdown="1">

| 필드 | 유형 | 참고 사항 |
| --- | --- | --- |
| `max_retries` | `int | None` | 최초 요청 이후 허용되는 재시도 횟수입니다. |
| `backoff` | `ModelRetryBackoffSettings | dict | None` | 정책이 대기 시간을 명시적으로 반환하지 않고 재시도를 결정할 때 적용하는 기본 대기 전략입니다. `backoff.max_delay`은 이렇게 계산된 백오프 대기 시간에만 상한을 적용합니다. 정책이 명시적으로 반환한 대기 시간이나 retry-after 힌트에는 상한을 적용하지 않습니다. |
| `policy` | `RetryPolicy | None` | 재시도 여부를 결정하는 콜백입니다. 이 필드는 런타임 전용이며 직렬화되지 않습니다. |

</div>

재시도 정책에는 다음 정보를 담은 [`RetryPolicyContext`][agents.retry.RetryPolicyContext]가 전달됩니다.

- 시도 횟수를 고려한 결정을 내리는 데 사용할 수 있는 `attempt`과 `max_retries`
- 스트리밍과 비스트리밍 동작을 구분하는 데 사용할 수 있는 `stream`
- 가공되지 않은 정보를 직접 검사할 수 있는 `error`
- `status_code`, `retry_after`, `error_code`, `is_network_error`, `is_timeout`, `is_abort`과 같은 `normalized` 정보
- 내부 모델 어댑터에서 재시도 지침을 제공할 수 있는 경우의 `provider_advice`
- 정책 실행 전에 확정된 재실행 안전성 정보인 `response_started`, `replay_safety`, `stateful_request`. `replay_safety`는 `"safe"`, `"unsafe"`, `"unknown"` 중 하나이며, 요청이 `previous_response_id` 또는 `conversation_id`을 사용하면 `stateful_request`은 참입니다.

정책은 다음 중 하나를 반환할 수 있습니다.

- 단순한 재시도 결정을 위한 `True` / `False`
- 대기 시간을 재정의하거나, 진단 사유를 첨부하거나, 안전하지 않은 재실행을 제한된 범위에서 명시적으로 승인하기 위한 [`RetryDecision`][agents.retry.RetryDecision]

SDK는 `retry_policies`에서 바로 사용할 수 있는 헬퍼를 제공합니다.

| 헬퍼 | 동작 |
| --- | --- |
| `retry_policies.never()` | 항상 재시도하지 않습니다. |
| `retry_policies.provider_suggested()` | 프로바이더가 재시도 지침을 제공하면 이를 따릅니다. |
| `retry_policies.network_error()` | 일시적인 전송 실패와 타임아웃 실패에 일치합니다. |
| `retry_policies.http_status([...])` | 지정된 HTTP 상태 코드에 일치합니다. |
| `retry_policies.retry_after()` | retry-after 힌트가 있을 때만 해당 대기 시간을 사용해 재시도합니다. 이 헬퍼는 retry-after 값을 정책에서 명시한 대기 시간으로 처리하므로 `backoff.max_delay`이 상한을 적용하지 않습니다. |
| `retry_policies.any(...)` | 중첩된 정책 중 하나라도 재시도를 허용하면 재시도합니다. |
| `retry_policies.all(...)` | 중첩된 모든 정책이 재시도를 허용할 때만 재시도합니다. |

정책을 조합할 때는 `provider_suggested()`을 기본 요소로 사용하는 것이 가장 안전합니다. 프로바이더가 재실행을 거부할 경우와 안전하다고 승인할 경우를 구분할 수 있다면 그 판단을 그대로 유지하기 때문입니다.

##### 안전 경계 {#safety-boundaries}

다음 실패는 재시도하지 않습니다.

- 중단 오류
- 재실행이 안전하지 않은 방식으로 출력이 이미 시작된 스트리밍 실행
- 프로그래밍 방식 도구 호출 요청을 비롯해 로컬 부수 효과에 대한 별도의 재실행 거부가 있는 요청. 단, 프로바이더가 별도로 재실행이 안전하다고 표시한 경우는 제외합니다.

프로바이더에서 안전하지 않다고 표시한 실패도 기본적으로 차단됩니다. 로컬 부수 효과에 대한 별도의 거부가 없는 비스트리밍 요청이라면 애플리케이션은 `RetryDecision(retry=True, approve_unsafe_replay=True)`를 반환해 프로바이더 측 재실행 위험을 감수할 수 있습니다. 승인하기 전에 `context.response_started`, `context.replay_safety`, `context.stateful_request`를 확인하고, 프로바이더 측 작업을 반복해도 괜찮은 경우에만 승인하세요. 일반 `RetryDecision(retry=True)`은 재실행 보호를 우회할 수 없으며, `approve_unsafe_replay=True`은 스트리밍 재시도나 로컬 부수 효과를 승인할 수 없습니다.

`previous_response_id` 또는 `conversation_id`를 사용하는 상태 유지형 후속 요청은 재실행 안전성이 확인되지 않으면 재시도를 차단합니다. 이러한 요청에는 `network_error()` 또는 `http_status([500])`처럼 프로바이더의 판단을 사용하지 않는 조건만으로는 충분하지 않습니다. 일반적으로 `retry_policies.provider_suggested()`를 통해 프로바이더가 재실행이 안전하다고 승인한 경우를 정책에 포함하세요. 또는 위에서 설명한 대로 프로바이더가 안전하지 않다고 표시한 비스트리밍 실패를 명시적으로 승인하세요.

##### 러너와 에이전트 설정의 병합 동작 {#runner-and-agent-merge-behavior}

러너 수준과 에이전트 수준의 `ModelSettings` 사이에서 `retry`은 깊은 병합 방식으로 결합됩니다.

- 에이전트는 `retry.max_retries`만 재정의하고 러너의 `policy`을 그대로 상속할 수 있습니다.
- 에이전트는 `retry.backoff`의 일부만 재정의하고 러너의 다른 동급 백오프 필드는 유지할 수 있습니다.
- `policy`은 런타임 전용이므로 직렬화된 `ModelSettings`에는 `max_retries`과 `backoff`은 유지되지만 콜백 자체는 포함되지 않습니다.

더 자세한 코드 예제는 [`examples/basic/retry.py`](https://github.com/openai/openai-agents-python/tree/main/examples/basic/retry.py)와 [어댑터를 사용하는 재시도 코드 예제](https://github.com/openai/openai-agents-python/tree/main/examples/basic/retry_litellm.py)를 참조하세요.

## OpenAI 이외의 프로바이더 문제 해결 {#troubleshooting-non-openai-providers}

### 트레이싱 클라이언트 401 오류 {#tracing-client-error-401}

트레이싱 관련 오류가 발생하는 이유는 트레이스가 OpenAI 서버에 업로드되는데 OpenAI API 키가 없기 때문입니다. 다음 세 가지 방법으로 해결할 수 있습니다.

1. 트레이싱을 완전히 비활성화합니다: [`set_tracing_disabled(True)`][agents.set_tracing_disabled].
2. 트레이싱용 OpenAI 키를 설정합니다: [`set_tracing_export_api_key(...)`][agents.set_tracing_export_api_key]. 이 API 키는 트레이스 업로드에만 사용되며 [platform.openai.com](https://platform.openai.com/)에서 발급받아야 합니다.
3. OpenAI 이외의 트레이스 프로세서를 사용합니다. [트레이싱 문서](../tracing.md#custom-tracing-processors)를 참조하세요.

### Responses API 지원 {#responses-api-support}

SDK는 기본적으로 Responses API를 사용하지만, 다른 많은 LLM 프로바이더는 아직 이를 지원하지 않습니다. 이로 인해 404 오류나 유사한 문제가 발생할 수 있습니다. 다음 두 가지 방법으로 해결할 수 있습니다.

1. [`set_default_openai_api("chat_completions")`][agents.set_default_openai_api]를 호출하세요. 이 방법은 `OPENAI_API_KEY`과 `OPENAI_BASE_URL`을 환경 변수로 설정하는 경우에 사용할 수 있습니다.
2. [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel]을 사용하세요. 코드 예제는 [여기](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/)에서 확인할 수 있습니다.

### Chat Completions 호환성 옵션 {#chat-completions-compatibility-options}

Chat Completions 실행을 시작할 때는 `conversation_id`와 `previous_response_id`을 생략하고 `auto_previous_response_id=False`을 유지하세요. 그렇지 않으면 러너가 대응하는 호출 없이 도구 결과를 보낼 수 있습니다. 실행을 재개할 때는 이러한 기본값이 `RunState`에 저장된 설정을 변경하지 않습니다.

[실행 간에 기록을 유지](../running_agents.md#choose-a-memory-strategy)하려면 세션을 사용하거나 다음 사용자 메시지와 함께 `result.to_input_list()`을 전달하세요. `call_model_input_filter`에서 데이터를 가리는 경우 러너가 이전 항목을 포함할 때마다 해당 항목을 확인하세요.

OpenAI Chat Completions 어댑터는 명시적인 대화 ID, 응답 ID 또는 기존 `prompt` 구성을 무시할 때 경고를 표시합니다. 텍스트가 없는 도구 결과를 대체할 때도 경고를 표시합니다. 이러한 경우에 오류를 발생시키려면 `strict_feature_validation=True`을 설정하세요. `auto_previous_response_id=True`만 설정한 경우 새 실행에는 검증할 응답 ID가 없습니다.

```python
from agents import Agent, OpenAIProvider, RunConfig, Runner

provider = OpenAIProvider(
    use_responses=False,
    strict_feature_validation=True,
)

agent = Agent(name="Assistant")
result = await Runner.run(
    agent,
    "Hello",
    run_config=RunConfig(model_provider=provider),
)
```

[`MultiProvider`][agents.MultiProvider]를 사용하는 경우에는 대신 `openai_strict_feature_validation=True`를 전달하세요.

OpenAI Chat Completions API는 오디오 출력을 반환할 수 있지만, [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel]은 현재 오디오 출력을 Agents SDK 실행 항목으로 변환하지 않습니다. 비스트리밍 메시지나 스트리밍 델타에 오디오 출력이 포함되면 어댑터는 부분 결과나 빈 결과를 반환하는 대신 `AgentsException("Audio is not currently supported")`을 발생시킵니다. SDK에서 관리하는 오디오 워크플로에는 [실시간 에이전트](../realtime/guide.md) 또는 [음성 에이전트](../voice/quickstart.md)를 사용하세요.

스트리밍 또는 비스트리밍 Chat Completions 응답이 어시스턴트 텍스트, 도구 호출, 거부 응답을 생성하지 않은 채 `finish_reason="length"`로 끝나면 어댑터는 [`ModelBehaviorError`][agents.exceptions.ModelBehaviorError]를 발생시킵니다. SDK는 이 빈 결과를 콘텐츠 정책에 따른 거부가 아니라 토큰 또는 추론 예산 소진으로 처리하므로 모델 거부 처리기는 실행되지 않습니다.

일부 제공자는 텍스트, 거부 또는 도구 호출 없이 `finish_reason="content_filter:<reason>"`을 반환합니다. 이러한 응답을 거부로 인식하려면 `OpenAIChatCompletionsModel`에서 `recognize_extended_content_filter=True`를 설정합니다. 누락된 메시지가 있는 단독 `content_filter`도 처리하며 버퍼링된 스트림을 포함한 스트리밍에도 적용됩니다. 기본적으로 어댑터는 빈 메시지 또는 빈 스트림이 있는 단독 `content_filter`에 대해서만 거부를 생성합니다.

SDK가 함수 호출을 내보내기 전에 전체 인수를 수신할 때까지 기다리도록 하려면 `buffer_streamed_tool_calls=True`를 설정하세요. 그러면 SDK는 Chat Completions 스트림이 끝날 때 호출을 내보냅니다.

```python
from agents import OpenAIProvider

provider = OpenAIProvider(
    use_responses=False,
    buffer_streamed_tool_calls=True,
)
```

[`MultiProvider`][agents.MultiProvider]를 사용하는 경우 `openai_buffer_streamed_tool_calls=True`을 사용하세요.

SDK는 각 도구 호출의 `index`를 사용해 인수 조각을 올바른 호출에 연결합니다. 프로바이더가 인덱스를 생략하면 SDK가 서로 다른 호출의 인수를 합칠 수 있습니다. 버퍼링을 활성화하면 대신 해당 응답을 거부할 수 있습니다. 프로바이더가 스트리밍 없이 완전한 호출을 반환한다면 동일한 모델에 `await Runner.run(agent, prompt)`을 사용하세요.

### 이후 턴에서 도구 결과 누락 {#missing-tool-results-on-later-turns}

Chat Completions 요청에서 저장된 도구 결과가 누락되면 `await session.get_items()`를 사용해 `function_call` 항목의 `call_id` 값을 비교하세요. 서로 다른 턴의 호출이 같은 ID를 공유하면 러너가 이전 결과를 누락하고 최신 호출을 잘못된 사용자 메시지에 연결해 보낼 수 있습니다.

프로바이더 또는 게이트웨이는 대화에서 새 호출마다 고유 ID를 부여하고 동일한 호출을 재실행할 때는 원래 ID를 유지해야 합니다. 프로바이더나 게이트웨이를 업데이트해도 기존 세션 기록은 변경되지 않습니다.

### structured outputs 지원 {#structured-outputs-support}

일부 모델 프로바이더는 [structured outputs](https://platform.openai.com/docs/guides/structured-outputs)를 지원하지 않습니다. 이로 인해 다음과 같은 오류가 발생할 수 있습니다.

```

BadRequestError: Error code: 400 - {'error': {'message': "'response_format.type' : value is not one of the allowed values ['text','json_object']", 'type': 'invalid_request_error'}}

```

이는 일부 모델 프로바이더의 제약입니다. JSON 출력은 지원하지만 출력에 사용할 `json_schema`을 지정할 수 없습니다. 이 문제를 해결하고 있지만, 형식이 잘못된 JSON 때문에 앱이 자주 중단될 수 있으므로 JSON 스키마 출력을 지원하는 프로바이더를 사용하는 것이 좋습니다.

## 여러 프로바이더의 모델 혼용 {#mixing-models-across-providers}

모델 프로바이더별 기능 차이를 파악하지 않으면 오류가 발생할 수 있습니다. 예를 들어 OpenAI는 structured outputs, 멀티모달 입력, 호스티드 파일 검색과 웹 검색을 지원하지만, 다른 많은 프로바이더는 이러한 기능을 지원하지 않습니다. 다음 제한 사항에 유의하세요.

- `tools`을 지원하지 않는 프로바이더에 해당 값을 보내지 마세요.
- 텍스트 전용 모델을 호출하기 전에 멀티모달 입력을 걸러내세요.
- 구조화된 JSON 출력을 지원하지 않는 프로바이더는 때때로 유효하지 않은 JSON을 생성한다는 점에 유의하세요.

## 서드파티 어댑터 {#third-party-adapters}

SDK의 기본 제공 프로바이더 통합 방식으로 충분하지 않을 때만 서드파티 어댑터를 사용하세요. 이 SDK에서 OpenAI 모델만 사용한다면 Any-LLM이나 LiteLLM 대신 기본 제공 [`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] 경로를 권장합니다. 서드파티 어댑터는 OpenAI 모델과 OpenAI 이외의 모델을 함께 사용해야 하거나, 어댑터에서만 제공하는 프로바이더 지원 범위 또는 라우팅 기능이 필요할 때 사용합니다. 어댑터는 SDK와 업스트림 모델 프로바이더 사이에 호환성 계층을 추가하므로, 지원 기능과 요청 처리 방식이 프로바이더마다 다를 수 있습니다. 현재 SDK에서는 Any-LLM과 LiteLLM을 동작이 보장되지 않는 베타 어댑터 통합으로 제공합니다.

### Any-LLM {#any-llm}

Any-LLM의 프로바이더 지원 범위나 라우팅이 필요한 경우를 위해 Any-LLM 통합을 동작이 보장되지 않는 베타 기능으로 제공합니다.

업스트림 프로바이더 경로에 따라 Any-LLM은 Responses API, Chat Completions 호환 API 또는 프로바이더별 호환성 계층을 사용할 수 있습니다.

Any-LLM이 필요하면 `openai-agents[any-llm]`을 설치한 다음 [`examples/model_providers/any_llm_auto.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/any_llm_auto.py) 또는 [`examples/model_providers/any_llm_provider.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/any_llm_provider.py)를 참고해 시작하세요. [`MultiProvider`][agents.MultiProvider]에 `any-llm/...` 모델 이름을 사용하거나, `AnyLLMModel`를 직접 인스턴스화하거나, 실행 범위에서 `AnyLLMProvider`을 사용할 수 있습니다. 모델의 API 인터페이스를 명시적으로 고정해야 한다면 `AnyLLMModel`를 생성할 때 `api="responses"` 또는 `api="chat_completions"`을 전달하세요.

Any-LLM의 Chat Completions 경로에서 [`ModelSettings.extra_body`][agents.model_settings.ModelSettings.extra_body]는 중첩된 `extra_body` 인수로 유지됩니다. Agents SDK는 이 매핑을 Any-LLM의 최상위 호출 인수에 병합하지 않으므로, 프로바이더별 요청 본문 필드는 `extra_body` 매핑 안에 유지하세요.

Any-LLM은 서드파티 어댑터 계층이므로 프로바이더 의존성과 지원되지 않는 기능은 SDK가 아니라 업스트림에서 결정됩니다. 업스트림 프로바이더가 사용량 지표를 반환하면 해당 지표는 자동으로 전달됩니다. 다만 스트리밍 Chat Completions 백엔드가 사용량 청크를 내보내려면 `ModelSettings(include_usage=True)`이 필요할 수 있습니다. structured outputs, 도구 호출, 사용량 보고 또는 Responses 전용 동작에 의존하는 경우 실제로 배포할 프로바이더 백엔드를 검증하세요.

### LiteLLM {#litellm}

LiteLLM 전용 프로바이더 지원이나 라우팅이 필요한 경우를 위해 LiteLLM 통합을 동작이 보장되지 않는 베타 기능으로 제공합니다.

LiteLLM이 필요하면 `openai-agents[litellm]`를 설치한 다음 [`examples/model_providers/litellm_auto.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/litellm_auto.py) 또는 [`examples/model_providers/litellm_provider.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/litellm_provider.py)를 참고해 시작하세요. `litellm/...` 모델 이름을 사용하거나 [`LitellmModel`][agents.extensions.models.litellm_model.LitellmModel]을 직접 인스턴스화할 수 있습니다.

LiteLLM 어댑터를 통해 사용하는 일부 제공업체는 기본적으로 SDK 사용량 메트릭을 채우지 않습니다. 사용량 보고가 필요하면 `ModelSettings(include_usage=True)`를 전달합니다. structured outputs, 도구 호출, 사용량 보고 또는 어댑터별 라우팅 동작에 의존하는 경우에는 실제로 배포할 제공업체 백엔드를 검증합니다.

LiteLLM이 응답 객체에 대해 Pydantic 직렬화 경고를 표시하는 경우, LiteLLM 어댑터를 가져오기 전에 SDK의 호환성 패치를 활성화할 수 있습니다.

```bash
export OPENAI_AGENTS_ENABLE_LITELLM_SERIALIZER_PATCH=true
```

이 패치는 기본적으로 비활성화되어 있으며 값이 `1` 또는 `true`인 경우에만 활성화됩니다. LiteLLM의 비공개 로깅 헬퍼를 래핑하여 특정 유형의 응답 직렬화 경고를 억제하므로, 범용 직렬화 설정이 아니라 특정 문제를 위한 우회책으로 사용하세요. 비공개 LiteLLM API에 의존하므로 LiteLLM을 업그레이드할 때 다시 검증하고, 업스트림에서 경고가 더 이상 발생하지 않으면 환경 변수를 제거하세요.