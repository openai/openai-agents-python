---
search:
  exclude: true
---
# 모델

대부분의 에이전트에는 기본 OpenAI 제공업체와 Responses API로 시작하세요. [기본 모델](#default-model)을 사용하려면 `model`을 생략하세요. 특정 에이전트에 사용할 모델을 선택하려면 [`Agent`][agents.agent.Agent]에 모델 이름을 전달하세요.

```python
from agents import Agent

assistant = Agent(name="Assistant")
researcher = Agent(name="Researcher", model="gpt-6.2-sol")
```

## 모델 구성 선택 {#choosing-a-model-setup}

| 목표 | 시작점 |
| --- | --- |
| 개별 에이전트, 실행 또는 애플리케이션에 사용할 모델 설정 | [OpenAI 모델](#openai-models) |
| 다른 제공업체에 연결 | [OpenAI 이외의 모델](#non-openai-models) 및 [타사 어댑터](#third-party-adapters) |
| 에이전트마다 다른 모델 사용 | [하나의 워크플로에서 여러 모델 사용](#mixing-models-in-one-workflow) |
| 여러 Responses API 호출에서 연결 재사용 | [Responses WebSocket 전송](#responses-websocket-transport) |
| OpenAI 인프라에서 하위 에이전트 실행 | [호스티드 멀티 에이전트](#hosted-multi-agent-experimental) |
| 추론을 조정하거나 모델에 작업을 검증할 시간 추가 | [OpenAI Responses 고급 설정](#advanced-openai-responses-settings) 및 [지속적 추론](../running_agents.md#persistent-reasoning) |
| 모델 호출 시간 제한 또는 실패 시 재시도 | [모델 호출 타임아웃](#model-call-timeouts) 및 [러너 관리형 재시도](#runner-managed-retries) |

## OpenAI 모델 {#openai-models}

SDK는 기본적으로 OpenAI 모델 이름을 [Responses API](https://platform.openai.com/docs/api-reference/responses)를 사용하는 [`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel]로 해석합니다. 애플리케이션에 [Chat Completions API](https://platform.openai.com/docs/api-reference/chat)가 필요한 경우 [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel]을 사용하거나 [`set_default_openai_api("chat_completions")`][agents.set_default_openai_api]를 호출하세요.

### 기본 모델 {#default-model}

기본 OpenAI 제공업체를 사용하는 경우, SDK는 다음 설정을 순서대로 확인하고 값이 있는 첫 번째 설정을 사용합니다.

1. **전체 실행의 경우**, `RunConfig.model`가 해당 실행 내 모든 에이전트의 모델을 재정의합니다.
2. **개별 에이전트의 경우**, `Agent.model`이 해당 에이전트의 모델을 설정합니다.
3. **애플리케이션의 경우**, `OPENAI_DEFAULT_MODEL`이 실행과 에이전트 어느 쪽에도 모델이 지정되지 않았을 때 사용할 기본값을 설정합니다.

세 설정을 모두 지정하지 않으면 SDK는 [`gpt-5.6-luna`](https://developers.openai.com/api/docs/models/gpt-5.6-luna)에 `reasoning.effort="none"` 및 `verbosity="low"`을 적용하여 사용합니다.

애플리케이션 기본값을 변경하려면 애플리케이션을 시작하기 전에 환경 변수를 설정하세요.

```bash
export OPENAI_DEFAULT_MODEL=gpt-6.2-sol
python3 my_awesome_agent.py
```

한 번의 실행에 한해 에이전트의 모델을 재정의하려면 `RunConfig`을 `Runner.run()`에 전달하세요. 이 예제에서 해당 실행은 `gpt-6.2-sol`을 사용하며, 이후 실행에서는 에이전트가 원래 모델을 그대로 사용합니다.

```python
from agents import Agent, RunConfig, Runner

agent = Agent(name="Assistant", model="gpt-5.6-luna")

result = await Runner.run(
    agent,
    "Hello",
    run_config=RunConfig(model="gpt-6.2-sol"),
)
```

이전에 저장된 OpenAI 프롬프트로 모델을 선택하거나 모델 설정을 구성했다면 `Agent.model`와 `Agent.model_settings`를 명시적으로 설정하세요. 애플리케이션 코드에서 지침과 실행 입력을 구성하세요. [저장된 프롬프트에서 마이그레이션](../agents.md#prompt-templates)을 참조하세요.

<a id="gpt-5-models"></a>
<a id="non-gpt-5-models"></a>

### 추론 및 응답 상세도 {#reasoning-and-verbosity}

선택한 모델의 기본값부터 사용하세요. 예를 들어 SDK는 [GPT-6.2 Sol](https://developers.openai.com/api/docs/models/gpt-6.2-sol)의 텍스트 상세도를 낮게 설정하고 추론 강도는 API에 맡깁니다. SDK는 자체 기본 모델에 `effort="none"`을 사용하지만, GPT-6.2 Sol은 이 값을 거부합니다.

추론 시간을 줄이려면 모델이 지원하는 더 낮은 추론 강도를 사용해 보세요. [`ModelSettings`][agents.model_settings.ModelSettings]을 사용하여 추론 강도와 텍스트 상세도를 독립적으로 조정할 수 있습니다.

```python
from openai.types.shared import Reasoning
from agents import Agent, ModelSettings

agent = Agent(
    name="Assistant",
    model="gpt-6.2-sol",
    model_settings=ModelSettings(reasoning=Reasoning(effort="low"), verbosity="low"),
)
```

각 모델과 API가 지원하는 추론 강도 수준은 [추론 가이드](https://developers.openai.com/api/docs/guides/reasoning)에서 확인하세요. 여러 턴에 걸친 모델의 추론 방식을 더 세밀하게 제어하려면 [추론 모드 및 컨텍스트](#reasoning-mode-and-context)를 참조하세요.

### ComputerTool 모델 선택 {#computertool-model-selection}

브라우저 작업에서 스크린샷을 해석하고 수행할 동작을 선택하려면 [GPT-6.1 Terra](https://developers.openai.com/api/docs/models/gpt-6.1-terra)를 사용해 보세요. 에이전트에 `model="gpt-6.1-terra"`을 설정하고 [`ComputerTool`][agents.tool.ComputerTool]을 등록하세요.

[내장 기본 모델](#default-model)인 [`gpt-5.6-luna`](https://developers.openai.com/api/docs/models/gpt-5.6-luna)도 컴퓨터 사용을 지원합니다.

SDK가 전송하는 페이로드는 Responses 요청의 모델에 따라 달라집니다. GPT-6.1 Terra와 GPT-5.6 Luna는 내장 `computer` 도구를 사용합니다. `computer-use-preview`를 명시한 요청은 이전 `computer_use_preview` 페이로드를 그대로 사용합니다.

[`ComputerTool`][agents.tool.ComputerTool]이 등록되어 있으면 `tool_choice="computer"`, `"computer_use"`, `"computer_use_preview"`을 요청에 실제로 적용되는 모델에 맞는 내장 선택자로 정규화합니다. `ComputerTool`이 등록되어 있지 않으면 이 문자열은 계속해서 일반 함수 이름으로 동작합니다.

컴퓨터 도구 페이로드와 제공업체 팩터리에 대한 자세한 내용은 [도구](../tools.md#computertool-and-the-responses-computer-tool)를 참조하세요.

### Responses 전용 도구 기능 {#responses-only-tool-features}

다음 도구 기능은 OpenAI Responses 모델에서만 지원됩니다.

- [`ToolSearchTool`][agents.tool.ToolSearchTool]
- [`tool_namespace()`][agents.tool.tool_namespace]
- `@function_tool(defer_loading=True)` 및 기타 지연 로딩을 지원하는 Responses 도구 인터페이스
- [`ProgrammaticToolCallingTool`][agents.tool.ProgrammaticToolCallingTool], `allowed_callers`, `tool_choice="programmatic_tool_calling"`

Chat Completions 모델과 Responses 이외의 백엔드는 이러한 기능을 거부합니다. 지연 로딩 도구를 사용할 때는 에이전트에 `ToolSearchTool()`를 추가하세요. 네임스페이스 이름만 지정하거나 지연 로딩 전용 함수 이름을 강제하는 대신, 도구 선택을 `auto` 또는 `required`로 설정하여 모델이 도구를 로드하도록 하세요. 설정 방법과 현재 제약 사항은 [호스티드 도구 검색](../tools.md#hosted-tool-search)과 [프로그래밍 방식 도구 호출](../tools.md#programmatic-tool-calling)을 참조하세요.

### Responses WebSocket 전송 {#responses-websocket-transport}

OpenAI Responses API 요청은 기본적으로 HTTP 전송을 사용합니다. OpenAI Responses 제공업체 경로를 사용할 때는 WebSocket 전송을 활성화할 수 있습니다.

#### 기본 설정 {#basic-setup}

```python
from agents import set_default_openai_responses_transport

set_default_openai_responses_transport("websocket")
```

이 설정은 기본 OpenAI 제공업체가 모델 이름(`"gpt-6.2-sol"`과 같은 문자열 모델 이름 포함)을 해석하여 얻는 OpenAI Responses 모델에 적용됩니다.

SDK는 모델 이름을 모델 인스턴스로 해석할 때 전송 방식을 선택합니다. 구체적인 [`Model`][agents.models.interface.Model] 객체를 전달하면 전송 방식은 이미 정해져 있습니다. [`OpenAIResponsesWSModel`][agents.models.openai_responses.OpenAIResponsesWSModel]은 WebSocket을 사용하고, [`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel]은 HTTP를 사용하며, [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel]은 Chat Completions를 그대로 사용합니다. `RunConfig(model_provider=...)`을 전달하면 전역 기본값 대신 해당 제공업체가 전송 방식을 선택합니다.

#### 제공업체 또는 실행 수준 설정 {#provider-or-run-level-setup}

WebSocket 전송을 제공업체별 또는 실행별로 구성할 수도 있습니다.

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

SDK의 OpenAI 통합을 통해 요청을 라우팅하는 제공업체에는 선택적으로 에이전트 등록 구성을 지정할 수도 있습니다. 이 고급 옵션은 OpenAI 구성에서 하네스 ID와 같은 제공업체 수준 등록 메타데이터를 요구하는 경우에 사용합니다.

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

접두사 기반 모델 라우팅이 필요한 경우(예: 한 실행에서 `openai/...`와 `any-llm/...` 모델 이름을 함께 사용)에는 [`MultiProvider`][agents.MultiProvider]를 사용하고 거기에 `openai_use_responses_websocket=True`을 설정하세요.

`MultiProvider`는 기존 기본 동작 두 가지를 유지합니다.

- `openai/...`은 OpenAI 제공업체의 별칭으로 처리되므로 `openai/gpt-6.2-sol`은 `gpt-6.2-sol` 모델로 라우팅됩니다.
- 알 수 없는 접두사는 그대로 전달되지 않고 `UserError`을 발생시킵니다.

OpenAI 제공업체가 네임스페이스가 포함된 모델 ID를 그대로 받는 OpenAI 호환 엔드포인트를 가리키도록 구성할 때는, ID를 그대로 전달하는 동작을 명시적으로 활성화하세요. WebSocket을 활성화한 구성에서는 `openai_use_responses_websocket=True`도 `MultiProvider`에 유지하세요.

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

백엔드가 `openai/...` 문자열을 그대로 받는 경우에는 `openai_prefix_mode="model_id"`을 사용하세요. 백엔드가 `openrouter/openai/gpt-6.2-sol`와 같이 네임스페이스가 포함된 다른 모델 ID를 받는 경우에는 `unknown_prefix_mode="model_id"`을 사용하세요. 이 옵션은 WebSocket을 사용하지 않을 때도 `MultiProvider`에서 작동합니다. 이 예제에서는 이 섹션에서 설명하는 전송 구성의 일부이므로 WebSocket을 활성화한 상태로 둡니다. [`responses_websocket_session()`][agents.responses_websocket_session]에서도 같은 옵션을 사용할 수 있습니다.

`MultiProvider`를 통해 라우팅하면서 동일한 제공업체 수준 등록 메타데이터가 필요한 경우에는 `openai_agent_registration=OpenAIAgentRegistrationConfig(...)`을 전달하세요. 그러면 기반 OpenAI 제공업체로 전달됩니다.

사용자 지정 OpenAI 호환 엔드포인트나 프록시를 사용하는 경우 WebSocket 전송에는 호환되는 WebSocket `/responses` 엔드포인트도 필요합니다. 이러한 구성에서는 `websocket_base_url`를 명시적으로 설정해야 할 수 있습니다.

#### 참고 사항 {#notes}

- 이는 WebSocket으로 전송되는 Responses API이며 [Realtime API](../realtime/guide.md)가 아닙니다. Chat Completions에는 적용되지 않습니다. OpenAI 이외의 제공업체에는 Responses WebSocket `/responses` 엔드포인트를 지원하는 경우에만 적용됩니다.
- 환경에 `websockets` 패키지가 아직 없다면 설치하세요.
- WebSocket 전송을 활성화한 직후 [`Runner.run_streamed()`][agents.run.Runner.run_streamed]를 사용할 수 있습니다. 여러 턴과 중첩된 도구로서의 에이전트 호출에서 동일한 WebSocket 연결을 재사용하려는 멀티턴 워크플로에는 [`responses_websocket_session()`][agents.responses_websocket_session] 헬퍼를 권장합니다. [에이전트 실행](../running_agents.md) 가이드와 [`examples/basic/stream_ws.py`](https://github.com/openai/openai-agents-python/tree/main/examples/basic/stream_ws.py)을 참조하세요.
- 추론 턴이 길거나 네트워크 지연이 급증하는 환경에서는 `responses_websocket_options`로 WebSocket 연결 유지 동작을 조정하세요. 지연된 pong 프레임을 허용하려면 `ping_timeout`를 늘리세요. ping은 계속 보내면서 하트비트 타임아웃만 비활성화하려면 `ping_timeout=None`을 설정하세요. WebSocket의 낮은 지연 시간보다 안정성이 중요하다면 HTTP/SSE 전송을 우선 사용하세요.
- SDK는 기본적으로 수신 메시지 크기 제한(`max_size=None`)을 비활성화합니다. 프록시 뒤나 메모리가 제한된 컨테이너에서 에이전트 프로세스를 오래 실행한다면 `responses_websocket_options={"max_size": 8 * 1024 * 1024}`를 설정하여 메시지당 메모리 사용량을 제한하세요.
- [Responses API WebSocket 서비스](https://developers.openai.com/api/docs/guides/websocket-mode)는 연결마다 한 번에 하나의 응답을 처리하며, 각 연결은 최대 60분 동안 유지됩니다. 제한 시간이 지나면 새 연결을 여세요. 실행을 병렬로 처리해야 한다면 여러 연결을 사용하세요.
- 서비스는 연결별 로컬 메모리에 가장 최근 응답만 유지합니다. `4xx` 또는 `5xx` 턴이 실패하면 `previous_response_id`이 참조한 응답이 해당 메모리에서 제거됩니다. 다시 연결한 후에도 저장된 응답이 있으면 이어갈 수 있지만, `store=False`와 ZDR 흐름에는 영속적으로 저장된 대체 데이터가 없습니다. `previous_response_id=None`으로 새 체인을 시작해 전체 입력 컨텍스트를 보내거나, 로컬에서 관리하는 세션 상태를 바탕으로 컨텍스트를 재구성하세요.

### 호스티드 멀티 에이전트(실험적 기능) {#hosted-multi-agent-experimental}

[Responses API 멀티 에이전트 베타](https://developers.openai.com/api/docs/guides/responses-multi-agent)에서는 지원되는 모델이 OpenAI 인프라에서 하위 에이전트를 생성하고 조율할 수 있습니다. 에이전트 실행에는 계속 `Runner`을 사용하며, 직접 정의한 함수 도구는 애플리케이션이 실행합니다.

이 통합은 실험적이며, 로컬 함수 출력을 `response.inject`로 활성 호스티드 에이전트에 반환할 수 있도록 Responses WebSocket 전송을 사용합니다. `client.beta.responses.connect`를 노출하는 버전 2.45.0 이상의 `openai[realtime]` 빌드가 필요합니다. 정식 출시 전에 인터페이스와 베타 항목 스키마가 변경될 수 있습니다.

#### 모델 구성 {#configure-the-model}

실험적 모듈에서 모델을 가져와 SDK의 `Agent`에 할당합니다.

```python
from agents import Agent
from agents.extensions.experimental.hosted_multi_agent import OpenAIHostedMultiAgentModel

agent = Agent(
    name="Research coordinator",
    instructions="Delegate independent research tasks, then synthesize the findings.",
    model=OpenAIHostedMultiAgentModel(model="gpt-6.2-sol", config={"max_concurrent_subagents": 3}),
)
```

`OpenAIHostedMultiAgentModel`을 생성하면 `multi_agent.enabled`이 활성화되고 `OpenAI-Beta: responses_multi_agent=v1` WebSocket 헤더가 전송됩니다. `openai_client`를 제공하지 않으면 모델은 기본 OpenAI 클라이언트를 사용합니다. `max_concurrent_subagents`을 생략하면 서비스의 기본값을 사용합니다.

#### 로컬 함수 도구 {#local-function-tools}

모든 호스티드 에이전트는 요청에 구성된 모델과 도구를 공유합니다. 어떤 호스티드 에이전트가 함수를 호출할지는 Responses API가 결정합니다. 일반 SDK 러너는 함수를 로컬에서 실행하고, 동일한 호출 ID가 있는 `function_call_output`을 활성 WebSocket 응답에 삽입합니다. 그러면 서비스가 해당 함수를 호출한 호스티드 에이전트의 작업을 재개할 수 있습니다. 함수 실행에는 러너의 일반 가드레일, 훅, 실패 변환이 계속 적용됩니다. SDK 도구 승인 인터럽션(중단 처리)은 지원되지 않습니다. `needs_approval` 설정이 `False`이 아닌 함수 도구는 요청이 전송되기 전에 거부됩니다.

도구에서 호출자를 구분하여 로깅하거나 권한을 확인해야 할 때는 `get_hosted_agent_metadata()`를 사용하세요.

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

호스티드 에이전트 이름은 관측용 메타데이터이며 로컬 라우팅 수단이 아닙니다. SDK가 제공하는 호출 ID로 출력을 라우팅하세요. 부수 효과가 있는 도구에는 해당 호출 ID를 멱등성 키로 사용하고, 도구 실행 전이나 실행 중에 애플리케이션 코드에서 필요한 권한을 확인하세요. 이 모델에는 `needs_approval`를 사용하지 마세요. 도구 인수와 출력은 Responses API 경계를 넘나듭니다.

#### 출력 및 스트리밍 동작 {#output-and-streaming-behavior}

`/root`에 귀속되고 단계가 `final_answer`인 메시지만 일반 최종 메시지가 됩니다. 실험적 어댑터는 상위 수준의 `RunResult`에서 하위 에이전트 메시지와 호스티드 오케스트레이션 레코드를 걸러냅니다. SDK는 이 레코드를 로컬 함수로 실행하지 않습니다.

저수준 스트리밍에서는 호스티드 출력 항목과 `response.inject.created` 확인 응답을 포함한 베타 Responses 이벤트가 계속 노출됩니다. 함수 호출을 실행할 준비가 되면 어댑터는 하나의 활성 제공업체 응답을 SDK에 표시되는 논리적 모델 턴으로 나눕니다. 러너가 출력을 생성하면 같은 제공업체 응답을 이어서 처리합니다. 저수준 호스티드 항목 또는 `ToolContext`에 `get_hosted_agent_metadata()`을 사용하면 해당 항목이나 도구 호출이 어느 호스티드 에이전트에 귀속되는지 확인할 수 있습니다.

#### SDK 오케스트레이션과의 관계 {#relationship-to-sdk-orchestration}

호스티드 멀티 에이전트는 SDK 핸드오프 및 Agents-as-tools와 별개입니다.

- 호스티드 멀티 에이전트는 OpenAI 서비스에서 하위 에이전트를 생성합니다. 애플리케이션은 이러한 하위 에이전트를 직접 생성하거나 스케줄링하지 않습니다.
- SDK 핸드오프는 활성 상태인 로컬 SDK `Agent`를 변경합니다. 이 실험적 모델에서는 모든 호스티드 에이전트가 동일한 핸드오프 도구를 전달받아 제어권 충돌이 발생할 수 있으므로 핸드오프를 거부합니다.
- Agents-as-tools는 계속 사용할 수 있지만, 이를 사용하면 클라이언트 측과 서버 측 오케스트레이션이 중첩됩니다. 추가 지연 시간과 비용, 노출되는 도구의 범위를 신중하게 평가하세요.

#### 현재 제한 사항 {#current-limitations}

이 실험적 모델은 `reasoning.summary`, `max_tool_calls`, 그리고 호출자가 제공한 `multi_agent` 또는 `betas` 재정의를 거부합니다. 베타에서는 Responses `/compact` 엔드포인트를 지원하지 않습니다. 다만 서비스가 각 호스티드 에이전트의 컨텍스트를 독립적으로 자동 압축하므로 `context_management.compact_threshold`을 명시적으로 사용할 수 있습니다.

`OpenAIHostedMultiAgentModel` 인스턴스 하나는 한 번에 최대 하나의 활성 호스티드 응답을 소유합니다. 로컬 함수 출력을 기다리는 동안 실행을 중단했다면 `await model.close()`을 호출하여 WebSocket을 해제하세요. 진행 중인 호스티드 응답을 다른 프로세스나 이벤트 루프에서 복원하는 기능은 현재 지원되지 않습니다.

기반 Responses API 베타 동작은 [OpenAI 멀티 에이전트 가이드](https://developers.openai.com/api/docs/guides/tools-multi-agent)를 참조하세요. SDK의 비스트리밍 및 스트리밍 사용법은 [`examples/agent_patterns/hosted_multi_agent_beta.py`](https://github.com/openai/openai-agents-python/tree/main/examples/agent_patterns/hosted_multi_agent_beta.py)을 참조하세요.

## OpenAI 이외의 모델 {#non-openai-models}

OpenAI 이외의 제공업체가 필요한 경우 SDK의 내장 제공업체 통합 기능으로 시작하세요. 많은 경우 타사 어댑터를 추가하지 않아도 이 기능으로 충분합니다. 각 구성 방식의 코드 예제는 [examples/model_providers](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/)에 있습니다.

### OpenAI 이외의 제공업체 통합 방식 {#ways-to-integrate-non-openai-providers}

| 접근 방식 | 적합한 경우 | 적용 범위 |
| --- | --- | --- |
| [`set_default_openai_client`][agents.set_default_openai_client] | 하나의 OpenAI 호환 엔드포인트를 대부분 또는 모든 에이전트에서 기본으로 사용해야 하는 경우 | 전역 기본값 |
| [`ModelProvider`][agents.models.interface.ModelProvider] | 한 번의 실행에 하나의 사용자 지정 제공업체를 적용해야 하는 경우 | 실행별 |
| [`Agent.model`][agents.agent.Agent.model] | 에이전트마다 다른 제공업체 또는 구체적인 모델 객체가 필요한 경우 | 에이전트별 |
| 타사 어댑터 | 내장 방식에서 지원하지 않는 제공업체나 라우팅 기능이 필요한 경우 | [타사 어댑터](#third-party-adapters) 참조 |

다음 내장 방식을 사용하여 다른 LLM 제공업체를 통합할 수 있습니다.

1. [`set_default_openai_client`][agents.set_default_openai_client]는 `AsyncOpenAI` 인스턴스를 전역 LLM 클라이언트로 사용하려는 경우에 유용합니다. LLM 제공업체가 OpenAI 호환 API 엔드포인트를 제공하고 `base_url`과 `api_key`을 설정할 수 있는 경우에 사용합니다. 설정을 변경할 수 있는 예제는 [examples/model_providers/custom_example_global.py](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/custom_example_global.py)를 참조하세요.
2. [`ModelProvider`][agents.models.interface.ModelProvider]는 `Runner.run` 수준에서 설정합니다. 이를 통해 한 실행에 속한 모든 에이전트에 사용자 지정 모델 제공업체를 적용할 수 있습니다. 설정을 변경할 수 있는 예제는 [examples/model_providers/custom_example_provider.py](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/custom_example_provider.py)를 참조하세요.
3. [`Agent.model`][agents.agent.Agent.model]을 사용하면 특정 에이전트 인스턴스에 모델을 지정할 수 있습니다. 이를 통해 에이전트마다 다른 제공업체를 선택하여 함께 사용할 수 있습니다. 설정을 변경할 수 있는 예제는 [examples/model_providers/custom_example_agent.py](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/custom_example_agent.py)를 참조하세요.

제공업체가 [실시간 입력](../running_agents.md#send-input-to-an-active-run)을 받는 경우, [`Model.get_live_input_mode()`][agents.models.interface.Model.get_live_input_mode]는 러너에 입력을 언제 전달할지 알려 줍니다. 기본값인 `"steer"`을 사용하면 러너가 도구 및 대화 설정을 확인한 뒤 요청을 중단할 수 있습니다. 요청을 취소한 뒤에도 원격 작업이 계속 실행될 수 있다면 `"queue"`를 반환하세요. 도구 결과와 같이 제공업체에 먼저 필요한 다른 입력이 있을 때는 `"defer"`를 반환하세요.

`platform.openai.com`에서 발급한 API 키가 없는 경우 `set_tracing_disabled()`로 트레이싱을 비활성화하거나 [다른 트레이싱 프로세서](../tracing.md)를 설정하는 것이 좋습니다.

``` python
from agents import Agent, AsyncOpenAI, OpenAIChatCompletionsModel, set_tracing_disabled

set_tracing_disabled(disabled=True)

client = AsyncOpenAI(api_key="Api_Key", base_url="Base URL of Provider")
model = OpenAIChatCompletionsModel(model="Model_Name", openai_client=client)

agent = Agent(name="Helping Agent", instructions="You are a Helping Agent", model=model)
```

!!! note

    많은 LLM 제공업체가 아직 Responses API를 지원하지 않기 때문에 이 예제에서는 Chat Completions API/모델을 사용합니다. 사용하는 LLM 제공업체가 Responses API를 지원한다면 Responses를 권장합니다.

### 진행 상황 보고 또는 실행 일시 중지 {#report-progress-or-pause-a-run}

사용자 지정 [`Model`][agents.models.interface.Model]을 구현하는 경우, 진행 상황 메시지를 보낸 뒤 다음 턴을 요청하려면 [`ModelResponse`][agents.items.ModelResponse]에 `end_turn=False`를 설정하세요. 다음 모델 호출 전에 실행을 일시 중지하려면 애플리케이션에서 처리할 수 있는 사유를 `checkpoint_reason`에 설정하세요. 출력을 재현할 수 있고 실행을 기다리는 작업이 없을 때만 체크포인트를 반환하세요.

스트림에서는 마지막 이벤트를 검증한 뒤 [`Model.with_turn_decision()`][agents.models.interface.Model.with_turn_decision]가 반환한 복사본을 yield하세요. 러너는 어댑터의 결정을 따릅니다. 가공되지 않은 이벤트에서 이름이 같은 필드가 있더라도 실행을 제어하지 않습니다.

## 타사 어댑터 {#third-party-adapters}

SDK의 내장 제공업체 통합 기능으로 충분하지 않을 때만 타사 어댑터를 사용하세요. 이 SDK에서 OpenAI 모델만 사용한다면 Any-LLM이나 LiteLLM 대신 내장 [`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] 경로를 우선 사용하세요. 타사 어댑터는 OpenAI 모델과 다른 제공업체의 모델을 함께 사용해야 하거나 어댑터에서만 지원하는 제공업체 또는 라우팅이 필요한 경우에 적합합니다. 어댑터는 SDK와 상위 모델 제공업체 사이에 호환성 계층을 하나 더 추가하므로, 지원하는 기능과 요청 처리 방식은 제공업체에 따라 달라질 수 있습니다. SDK는 현재 Any-LLM과 LiteLLM 통합을 베타로 제공하며, 완전한 호환성을 보장하지 않습니다.

### Any-LLM {#any-llm}

Any-LLM이 지원하는 제공업체나 라우팅 기능이 필요한 경우에 사용할 수 있도록 Any-LLM을 베타로 지원합니다. 완전한 호환성은 보장하지 않습니다.

상위 제공업체 경로에 따라 Any-LLM은 Responses API, Chat Completions 호환 API 또는 제공업체별 호환성 계층을 사용할 수 있습니다.

Any-LLM 어댑터에는 Python 3.11 이상이 필요합니다. Python 3.10에서는 pip가 기본 SDK를 설치하지만 `any-llm` extra의 종속성은 설치하지 않습니다.

Any-LLM이 필요하다면 `openai-agents[any-llm]`를 설치한 뒤 [`examples/model_providers/any_llm_auto.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/any_llm_auto.py) 또는 [`examples/model_providers/any_llm_provider.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/any_llm_provider.py)부터 살펴보세요. [`MultiProvider`][agents.MultiProvider]에 `any-llm/...` 모델 이름을 사용할 수 있으며, `AnyLLMModel`을 직접 인스턴스화하거나 실행 범위에서 `AnyLLMProvider`을 사용할 수도 있습니다. 모델 인터페이스를 명시적으로 고정해야 한다면 `AnyLLMModel`를 생성할 때 `api="responses"` 또는 `api="chat_completions"`을 전달하세요.

Any-LLM의 Chat Completions 경로에서 [`ModelSettings.extra_body`][agents.model_settings.ModelSettings.extra_body]는 중첩된 `extra_body` 인수로 유지됩니다. Agents SDK는 이 매핑을 Any-LLM 호출의 최상위 인수에 병합하지 않으므로, 제공업체별 요청 본문 필드는 `extra_body` 매핑 안에 유지하세요.

Any-LLM은 타사 어댑터 계층이므로 제공업체 종속성과 지원하지 않는 기능은 SDK가 아닌 상위 구성 요소에 따라 결정됩니다. 상위 제공업체가 사용량 지표를 반환하면 자동으로 전달되지만, Chat Completions 스트리밍 백엔드에서는 사용량 청크를 내보내기 위해 `ModelSettings(include_usage=True)`이 필요할 수 있습니다. structured outputs, 도구 호출, 사용량 보고 또는 Responses 전용 동작에 의존하는 경우 실제 배포에 사용할 제공업체 백엔드에서 검증하세요.

### LiteLLM {#litellm}

LiteLLM이 지원하는 제공업체나 라우팅 기능이 필요한 경우에 사용할 수 있도록 LiteLLM을 베타로 지원합니다. 완전한 호환성은 보장하지 않습니다.

LiteLLM이 필요하다면 `openai-agents[litellm]`를 설치한 뒤 [`examples/model_providers/litellm_auto.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/litellm_auto.py) 또는 [`examples/model_providers/litellm_provider.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/litellm_provider.py)부터 살펴보세요. `litellm/...` 모델 이름을 사용하거나 [`LitellmModel`][agents.extensions.models.litellm_model.LitellmModel]을 직접 인스턴스화할 수 있습니다.

LiteLLM 어댑터를 통해 액세스하는 일부 제공업체는 기본적으로 SDK 사용량 지표를 채우지 않습니다. 사용량 보고가 필요하다면 `ModelSettings(include_usage=True)`를 전달하세요. structured outputs, 도구 호출 또는 어댑터별 라우팅 동작에 의존하는 경우 실제 배포에 사용할 제공업체 백엔드에서 검증하세요.

LiteLLM이 응답 객체에 대해 Pydantic 직렬화 경고를 내보내면 LiteLLM 어댑터를 가져오기 전에 SDK 호환성 패치를 활성화할 수 있습니다.

```bash
export OPENAI_AGENTS_ENABLE_LITELLM_SERIALIZER_PATCH=true
```

패치는 기본적으로 비활성화되어 있으며, 값이 `1` 또는 `true`일 때만 활성화됩니다. 이 패치는 LiteLLM의 비공개 로깅 헬퍼를 래핑하여 특정 유형의 응답 직렬화 경고를 억제하므로, 일반적인 직렬화 설정이 아니라 특정 문제를 해결하기 위한 우회 방법으로 사용하세요. 비공개 LiteLLM API에 의존하므로 LiteLLM을 업그레이드할 때 다시 검증하고, LiteLLM에서 해당 경고가 더 이상 발생하지 않으면 환경 변수를 제거하세요.

## 하나의 워크플로에서 여러 모델 사용 {#mixing-models-in-one-workflow}

분류 에이전트는 빠른 모델을 사용하고 복잡한 요청을 더 뛰어난 모델을 사용하는 에이전트에 넘길 수 있습니다. 각 에이전트에 `model`을 설정하고 `RunConfig.model`은 설정하지 않아야 러너가 각 에이전트에 지정된 모델을 사용합니다.

요청에 따라 시작 모델을 선택하려면 [Decisions API를 사용한 선택적 분류](#decisions-api)를 참조하세요.

기본 제공업체를 사용하려면 모델 이름을 전달하고, 워크플로의 모델 이름을 해석할 제공업체를 지정하려면 `RunConfig.model_provider`에 [`ModelProvider`][agents.models.interface.ModelProvider]를 설정하세요. [`Model`][agents.models.interface.Model] 인스턴스를 에이전트에 직접 전달할 수도 있습니다.

아래 예제는 모델을 지정하는 두 가지 방법을 보여 주기 위해 Responses와 Chat Completions를 모두 사용합니다. 대부분의 워크플로에서는 여러 에이전트에 동일한 API를 사용하세요. 여러 API를 함께 사용한다면 두 API 모두 워크플로에 필요한 도구와 기능을 지원하는지 확인하세요.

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

1.  OpenAI 모델 이름을 직접 설정합니다.
2.  [`Model`][agents.models.interface.Model] 구현을 제공합니다.

각 에이전트를 별도로 조정할 수도 있습니다. 예를 들어 `gpt-6-luna`과 함께 사용자 지정 temperature를 사용하려면 추론 강도를 `"none"`로 설정하세요.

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

### 여러 제공업체의 모델을 함께 사용 {#mixing-models-across-providers}

에이전트 간에 대화 기록과 도구를 전달하기 전에 각 제공업체가 무엇을 지원하는지 확인하세요. 지원하지 않는 도구는 제외하고 텍스트 전용 모델에는 멀티모달 입력을 걸러 내세요. 제공업체가 구조화된 출력 스키마를 강제할 수 없는 경우에는 출력을 검증하세요.

## OpenAI Responses 고급 설정 {#advanced-openai-responses-settings}

### 추론 모드 및 컨텍스트 {#reasoning-mode-and-context}

어려운 작업에는 `reasoning.mode="pro"`를 사용하여 지원되는 모델이 답변에 더 많은 시간을 쓰도록 할 수 있습니다. 모델이 이전 턴의 추론을 사용할 수 있는지 제어하려면 `reasoning.context`을 사용하세요. 각 설정의 지원 여부는 개별적으로 확인하세요. 예를 들어 다음 조합은 Responses API의 GPT-5.6 Sol에서 작동합니다.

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

이 세 설정 중 Chat Completions 어댑터는 `reasoning.effort`만 전달합니다. `mode`과 `context`는 무시하고 경고를 표시합니다. 경고 대신 오류를 발생시키려면 OpenAI 제공업체에서 `strict_feature_validation=True`을 설정하세요.

`context="all_turns"`을 사용할 때는 `previous_response_id` 또는 서버 측 Responses API 대화를 사용하거나, 다음 요청에 이전 추론 항목을 포함하여 대화를 유지하세요. 상태 비저장 `store=False` 호출에서는 응답에 `reasoning.encrypted_content`를 포함하도록 요청한 다음, 해당 추론 항목을 다음 요청의 입력에 포함하세요.

### 추론 기한 {#reasoning-deadlines}

[지속적 추론](../running_agents.md#persistent-reasoning)을 사용하면 모델이 여러 호출에 걸쳐 작업을 검토할 시간을 확보할 수 있습니다. 요청 한 건에 모델이 사용하는 추론량을 제어하려면 대신 `reasoning.effort`를 설정하세요. 두 설정을 함께 사용할 수는 없습니다.

최상위 에이전트에는 표준 OpenAI Responses 모델을 사용하세요. 상위 에이전트는 [도구로 사용되는 에이전트](../agents.md#manager-agents-as-tools)의 체크포인트에서 실행을 재개할 수 없습니다. 해당 에이전트를 별도로 실행하거나 하위 에이전트의 기한을 설정하지 마세요. 기한을 설정한 최상위 에이전트도 일반 도구는 계속 호출할 수 있습니다.

`truncation`은 설정하지 마세요. SDK는 `clock` 네임스페이스를 호스티드 도구용으로 예약합니다. 지속적 추론은 Chat Completions, `conversation_id`, `OpenAIConversationsSession`, [호스티드 멀티 에이전트](#hosted-multi-agent-experimental)를 지원하지 않습니다. 로컬 기록을 사용하거나 `previous_response_id`과 함께 [저장된 응답을 연결](../results.md#server-managed-continuation)할 수 있습니다.

승인된 도구의 실행을 재개하기 전에 워커의 기한 설정을 확인하세요. 기한 체크포인트 이후 또는 갱신이 사전 설정된 상태에서는 [`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] 인스턴스를 사용하면 SDK가 도구를 실행하기 전에 설정을 확인할 수 있습니다. 모델 이름이나 기본 모델을 사용하는 경우에는 도구가 먼저 실행될 수 있습니다. 그 후 SDK가 누락된 설정을 보고하면 설정을 수정하고 업데이트된 `RunState`에서 재개하여 도구 결과를 유지하세요.

### 자주 사용하는 고급 `ModelSettings` 옵션 {#common-advanced-modelsettings-options}

OpenAI Responses API를 사용할 때는 여러 요청 필드에 대응하는 필드가 이미 `ModelSettings`에 있으므로 이러한 필드에는 `extra_args`를 사용할 필요가 없습니다.

- `parallel_tool_calls`: 동일한 턴에 여러 도구를 호출하도록 허용하거나 금지합니다.
- `truncation`: 컨텍스트 한도를 초과할 때 실패하는 대신 Responses API가 가장 오래된 대화 항목부터 제거하도록 하려면 `"auto"`을 설정합니다.
- `store`: 나중에 조회할 수 있도록 생성된 응답을 서버 측에 저장할지 제어합니다. 응답 ID에 의존하는 후속 워크플로와 `store=False`일 때 로컬 입력을 대신 사용해야 할 수 있는 세션 압축 흐름에서 중요합니다.
- `context_management`: `compact_threshold`를 사용한 Responses 압축 등 서버 측 컨텍스트 처리를 구성합니다.
- `prompt_cache_retention`: 이전 모델 제품군의 연장 보존을 구성합니다. 예를 들어 `"24h"`와 함께 사용합니다.
- `prompt_cache_options`: 암시적 또는 명시적 프롬프트 캐싱을 선택합니다. 명시적 캐싱을 지원하는 GPT-5.6 이상 모델에서는 캐시 TTL을 `"30m"`으로 설정할 수 있습니다.
- `response_include`: `web_search_call.action.sources`, `file_search_call.results`, `reasoning.encrypted_content`과 같이 더 많은 정보를 담은 응답 페이로드를 요청합니다.
- `top_logprobs`: 확률이 높은 토큰의 로그 확률을 요청하려면 추론을 비활성화할 수 있는 모델을 선택하고 `reasoning={"effort": "none"}`를 설정합니다. SDK는 `message.output_text.logprobs`도 자동으로 추가합니다.
- `retry`: 모델 호출에 러너 관리형 재시도 설정을 적용합니다. [러너 관리형 재시도](#runner-managed-retries)를 참조하세요.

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

명시적 프롬프트 캐싱을 사용할 때는 재사용 가능한 접두사가 끝나는 콘텐츠 부분에 중단점을 추가하세요. Responses와 Chat Completions 요청에는 동일한 `ModelSettings.prompt_cache_options` 필드가 그대로 전달되며, Chat Completions 변환기는 텍스트, 이미지, 오디오, 파일 콘텐츠 부분의 중단점을 유지합니다.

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

기존 보존 제어 방식을 사용하는 이전 모델 제품군에는
`prompt_cache_retention`을 계속 사용할 수 있습니다. `ModelSettings`을 직접 설정하면서
`extra_args`에 동일한 키를 설정하지 마세요.

`store=False`를 설정하면 Responses API는 나중에 서버 측에서 조회할 수 있도록 해당 응답을 보관하지 않습니다. 이는 상태 비저장 또는 데이터 보존 없음 방식의 흐름에 유용합니다. 다만 응답 ID를 재사용하는 기능은 대신 로컬에서 관리하는 상태에 의존해야 합니다. 예를 들어 [`OpenAIResponsesCompactionSession`][agents.memory.openai_responses_compaction_session.OpenAIResponsesCompactionSession]은 마지막 응답이 저장되지 않았을 때 기본 `"auto"` 압축 경로를 입력 기반 압축으로 전환합니다. [세션 가이드](../sessions/index.md#openai-responses-compaction-sessions)를 참조하세요.

서버 측 압축은 [`OpenAIResponsesCompactionSession`][agents.memory.openai_responses_compaction_session.OpenAIResponsesCompactionSession]과 다릅니다. `context_management=[{"type": "compaction", "compact_threshold": ...}]`은 각 Responses API 요청과 함께 전송되며, 렌더링된 컨텍스트가 임계값을 넘으면 API가 응답의 일부로 압축 항목을 내보낼 수 있습니다. `OpenAIResponsesCompactionSession`는 턴 사이에 독립 `responses.compact` 엔드포인트를 호출하고 로컬 세션 기록을 다시 작성합니다.

### `extra_args` 전달 {#passing-extra_args}

SDK가 아직 최상위 수준에 노출하지 않는 제공업체별 요청 필드나 최신 요청 필드가 필요할 때는 `extra_args`을 사용하세요.

OpenAI 모델을 사용할 때 `extra_args`을 통해 Responses API와 Chat Completions API 모두에 선택적 매개변수(예: `user`, `service_tier`)를 전달할 수 있습니다. 지원되는 모델에서 [고속 모드](https://developers.openai.com/api/docs/guides/fast-mode)를 사용하려면 `extra_args={"service_tier": "fast"}`을 설정하세요. `"priority"`도 여전히 같은 효과가 있습니다. 같은 요청 필드를 `ModelSettings`의 전용 필드로도 설정하지 마세요.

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

[백그라운드 모드](https://developers.openai.com/api/docs/guides/background)의 경우 Responses API를 직접 사용하세요. `OpenAIResponsesModel`는 `extra_args={"background": True}`를 전달하지만 `Runner.run()`은 폴링으로 완료 여부를 확인하지 않습니다. API에서 `queued` 또는 `in_progress`을 반환하면 요청이 아직 진행 중인 상태에서 실행이 빈 `final_output`을 반환할 수 있습니다.

이미 백그라운드 응답을 시작하고 실행에서 [`result.last_response_id`][agents.result.RunResultBase.last_response_id]을 반환했다면 다른 요청을 제출하기 전에 응답 상태를 확인하세요. 동일한 `AsyncOpenAI` 클라이언트로 `await client.responses.retrieve(result.last_response_id)`를 호출하세요. 응답을 조회해도 에이전트 실행은 재개되지 않습니다.

## 모델 호출 타임아웃 {#model-call-timeouts}

[`ModelSettings.timeout`][agents.model_settings.ModelSettings.timeout]에 양수로 초 단위 시간을 설정하면 모델 호출의 각 시도에 시간 제한을 둘 수 있습니다. 타임아웃은 스트리밍 호출과 비스트리밍 호출 모두에 적용되며, 전송 대기 시간을 포함한 전체 시도에 적용됩니다. 전체 에이전트 실행, 함수 도구 실행 또는 재시도 백오프 시간은 제한하지 않습니다.

```python
from agents import Agent, ModelSettings

agent = Agent(
    name="Assistant",
    model_settings=ModelSettings(timeout=30.0),
)
```

시도가 제한 시간을 초과하면 SDK는 해당 시도를 취소하고 정리 작업이 끝날 때까지 기다린 뒤 [`ModelTimeoutError`][agents.exceptions.ModelTimeoutError]를 발생시킵니다. 러너 관리형 재시도가 활성화된 경우 SDK는 `context.normalized.is_timeout`를 `True`으로 설정하여 타임아웃 실패를 재시도 정책에 전달합니다. 예를 들어 `retry_policies.network_error()`은 이 분류와 일치합니다. 허용된 재시도에는 시도별 타임아웃이 새로 적용됩니다. SDK는 재시도 전에 일반적인 [재실행 안전 규칙](#safety-boundaries)을 계속 적용합니다.

## 러너 관리형 재시도 {#runner-managed-retries}

실패한 모델 호출을 러너가 재시도하도록 하려면 `ModelSettings(retry=...)`에 정책을 설정하세요. 정책은 런타임에만 적용됩니다. [안전하게 재시도할 수 있는 경우](#safety-boundaries), 러너는 이전 턴의 도구를 다시 실행하지 않고 해당 호출을 반복할 수 있습니다.

[OpenAI Python 클라이언트](https://github.com/openai/openai-python#retries)도 기본적으로 요청 한도 오류(429)를 포함한 일부 HTTP 요청을 재시도합니다. 상태 비저장 모델 호출의 첫 번째 시도에서는 러너가 오류를 확인하기 전에 클라이언트가 재시도할 수 있습니다. 이러한 요청은 `ModelRetrySettings.max_retries`에 포함되지 않습니다.

이러한 오류의 재시도를 러너만 제어하도록 하려면 모델에 전달하는 `AsyncOpenAI` 또는 `AsyncAzureOpenAI` 클라이언트에 `max_retries=0`을 설정하세요. 아래 예제에서는 `retry_policies.retry_after()`을 사용하여 서버가 요청한 지연 시간을 따르고, 지연 시간이 없는 응답에는 백오프를 적용합니다.

Responses WebSocket 전송에서 `retry_policies.provider_suggested()`는 응답 전 과부하 프레임과 코드가 없는 `server_error` 프레임을 재시도 권고로 인식합니다. 이것만으로 재시도가 활성화되지는 않습니다. `ModelRetrySettings`이 필요하며 일반적인 재실행 안전 검사도 계속 적용됩니다. 응답 이벤트가 하나라도 이미 도착했다면 SDK는 요청을 재실행하지 않습니다.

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
| `max_retries` | `int | None` | 최초 요청 이후 허용되는 재시도 횟수 |
| `backoff` | `ModelRetryBackoffSettings | dict | None` | 정책이 명시적인 지연 시간을 반환하지 않고 재시도할 때 사용하는 기본 지연 전략입니다. `backoff.max_delay`는 이렇게 계산된 백오프 지연에만 상한을 적용합니다. 정책이 반환한 명시적 지연이나 retry-after 힌트에는 상한을 적용하지 않습니다. |
| `policy` | `RetryPolicy | None` | 재시도 여부를 결정하는 콜백입니다. 이 필드는 런타임 전용이며 직렬화되지 않습니다. |

</div>

재시도 정책은 다음 정보를 포함하는 [`RetryPolicyContext`][agents.retry.RetryPolicyContext]를 받습니다.

- 시도 횟수에 따라 결정을 내리는 데 사용할 수 있는 `attempt` 및 `max_retries`
- 스트리밍과 비스트리밍 동작을 구분하는 데 사용할 수 있는 `stream`
- 가공되지 않은 데이터를 검사하는 데 사용할 수 있는 `error`
- `status_code`, `retry_after`, `error_code`, `is_network_error`, `is_timeout`, `is_abort`과 같은 `normalized` 정보
- 기반 모델 어댑터가 재시도 지침을 제공할 수 있을 때 전달되는 `provider_advice`
- 정책 실행 전에 수집된, 재실행 안전 여부를 나타내는 고정 정보인 `response_started`, `replay_safety`, `stateful_request`. `replay_safety`은 `"safe"`, `"unsafe"`, `"unknown"` 중 하나입니다. 요청에서 `previous_response_id` 또는 `conversation_id`을 사용하면 `stateful_request`는 참입니다.

정책은 다음 중 하나를 반환할 수 있습니다.

- 단순히 재시도 여부를 결정하는 `True` / `False`
- 지연 시간을 재정의하거나 진단용 사유를 첨부하거나 범위가 엄격히 제한된 안전하지 않은 재실행을 명시적으로 승인하기 위한 [`RetryDecision`][agents.retry.RetryDecision]

SDK는 `retry_policies`에서 바로 사용할 수 있는 헬퍼를 내보냅니다.

| 헬퍼 | 동작 |
| --- | --- |
| `retry_policies.never()` | 항상 재시도를 하지 않습니다. |
| `retry_policies.provider_suggested()` | 제공업체의 재시도 권고가 있으면 따릅니다. |
| `retry_policies.network_error()` | 일시적인 전송 실패 및 타임아웃 실패와 일치합니다. |
| `retry_policies.http_status([...])` | 지정된 HTTP 상태 코드와 일치합니다. |
| `retry_policies.retry_after()` | retry-after 힌트가 있는 경우에만 해당 지연 시간을 사용하여 재시도합니다. 이 헬퍼는 retry-after 값을 명시적 정책 지연으로 처리하므로 `backoff.max_delay`이 상한을 적용하지 않습니다. |
| `retry_policies.any(...)` | 중첩된 정책 중 하나라도 재시도를 허용하면 재시도합니다. |
| `retry_policies.all(...)` | 중첩된 모든 정책이 재시도를 허용할 때만 재시도합니다. |

정책을 조합할 때는 `provider_suggested()`을 첫 구성 요소로 사용하는 것이 가장 안전합니다. 제공업체가 재실행 거부와 안전한 재실행 승인을 구분할 수 있는 경우, 그 결정을 그대로 반영하기 때문입니다.

### 안전 경계 {#safety-boundaries}

다음 실패는 재시도하지 않습니다.

- 작업 중단 오류
- 출력이 이미 시작되어 재실행이 안전하지 않은 스트리밍 실행의 실패
- 프로그래밍 방식 도구 호출 요청을 포함하여 로컬 부수 효과로 인해 별도의 재실행 금지가 적용되는 요청의 실패. 단, 제공업체가 독립적으로 재실행을 안전하다고 표시한 경우는 제외합니다.

제공업체가 안전하지 않다고 표시한 실패도 기본적으로 차단됩니다. 로컬 부수 효과로 인한 별도의 재실행 금지가 없는 비스트리밍 요청의 경우, 애플리케이션은 `RetryDecision(retry=True, approve_unsafe_replay=True)`을 반환하여 제공업체 측 재실행 위험을 수용할 수 있습니다. 승인하기 전에 `context.response_started`, `context.replay_safety`, `context.stateful_request`를 확인하고, 제공업체 측 작업을 반복해도 되는 경우에만 승인하세요. 일반 `RetryDecision(retry=True)`는 재실행 보호를 우회하지 않으며, `approve_unsafe_replay=True`으로는 스트리밍 재시도나 로컬 부수 효과가 있는 재실행을 승인할 수 없습니다.

`previous_response_id` 또는 `conversation_id`을 사용하는 상태 유지 후속 요청에서는 안전한 재실행 여부를 알 수 없으면 재시도를 차단합니다. 이러한 요청에는 `network_error()` 또는 `http_status([500])`과 같은 제공업체 외부의 조건식만으로는 충분하지 않습니다. 일반적으로 `retry_policies.provider_suggested()`을 통해 안전하게 재실행해도 된다는 제공업체의 승인을 포함하거나, 위에서 설명한 대로 제공업체가 안전하지 않다고 표시한 비스트리밍 실패를 명시적으로 승인하세요.

### 러너와 에이전트 설정의 병합 동작 {#runner-and-agent-merge-behavior}

`retry`와 `retry.backoff`은 필드별로 병합됩니다. `RunConfig.model_settings`에서 값이 `None`가 아닌 각 필드는 `Agent.model_settings`의 같은 필드보다 우선합니다. 대응하는 실행 수준 필드가 설정되지 않은 경우에는 에이전트의 필드 설정이 계속 적용됩니다.

- 에이전트별 재시도 한도를 유지하면서 재시도 정책을 공유하려면 `RunConfig.model_settings.retry`에 `policy`을 설정하고 그 안의 `max_retries`는 설정하지 마세요. 각 에이전트에 `max_retries`을 설정하세요.
- 실행 수준에서 `max_retries=0`을 명시적으로 설정하면 에이전트에 양수의 재시도 한도가 설정되어 있어도 러너 관리형 재시도가 비활성화됩니다.
- 에이전트가 `backoff.initial_delay=0`를 설정하고 `RunConfig`에서 `backoff.max_delay=0.2`만 설정하면, 병합된 백오프는 두 값을 모두 사용합니다.
- `policy`는 런타임 전용이므로, 직렬화된 `ModelSettings`은 `max_retries`과 `backoff`을 유지하지만 콜백 자체는 생략합니다.

더 자세한 예제는 [`examples/basic/retry.py`](https://github.com/openai/openai-agents-python/tree/main/examples/basic/retry.py)와 [어댑터 기반 재시도 예제](https://github.com/openai/openai-agents-python/tree/main/examples/basic/retry_litellm.py)를 참조하세요.

## OpenAI 이외의 제공업체 문제 해결 {#troubleshooting-non-openai-providers}

### 트레이싱 클라이언트 401 오류 {#tracing-client-error-401}

트레이싱 관련 오류가 발생한다면, 트레이스는 OpenAI 서버에 업로드되는데 OpenAI API 키가 없기 때문입니다. 다음 세 가지 방법으로 해결할 수 있습니다.

1. 트레이싱을 완전히 비활성화합니다: [`set_tracing_disabled(True)`][agents.set_tracing_disabled].
2. 트레이싱용 OpenAI 키를 설정합니다: [`set_tracing_export_api_key(...)`][agents.set_tracing_export_api_key]. 이 API 키는 트레이스 업로드에만 사용되며 [platform.openai.com](https://platform.openai.com/)에서 발급받아야 합니다.
3. OpenAI 이외의 트레이스 프로세서를 사용합니다. [트레이싱 문서](../tracing.md#custom-tracing-processors)를 참조하세요.

### Responses API 지원 {#responses-api-support}

SDK는 기본적으로 Responses API를 사용하지만, 다른 많은 LLM 제공업체는 아직 이를 지원하지 않습니다. 그 결과 404 등의 문제가 발생할 수 있습니다. 다음 두 가지 방법으로 해결할 수 있습니다.

1. [`set_default_openai_api("chat_completions")`][agents.set_default_openai_api]를 호출합니다. 환경 변수로 `OPENAI_API_KEY`과 `OPENAI_BASE_URL`를 설정하고 있는 경우 이 방법이 작동합니다.
2. [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel]을 사용합니다. [여기](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/)에서 코드 예제를 확인할 수 있습니다.

### Chat Completions 호환성 옵션 {#chat-completions-compatibility-options}

Chat Completions 실행을 시작할 때는 `conversation_id`과 `previous_response_id`을 생략하고 `auto_previous_response_id=False`은 그대로 두세요. 그렇지 않으면 러너가 대응하는 호출 없이 도구 결과를 보낼 수 있습니다. 실행을 재개할 때도 이러한 기본값은 `RunState`에 저장된 설정을 변경하지 않습니다.

[실행 간 기록을 유지](../running_agents.md#choose-a-memory-strategy)하려면 세션을 사용하거나 다음 사용자 메시지와 함께 `result.to_input_list()`을 전달하세요. `call_model_input_filter`에서 데이터를 가리는 경우 러너가 이전 항목을 포함할 때마다 해당 항목을 확인하세요.

OpenAI Chat Completions 어댑터는 명시적인 대화 ID, 응답 ID 또는 기존 `prompt` 구성을 무시할 때 경고를 표시합니다. 텍스트가 없는 도구 결과를 대체할 때도 경고를 표시합니다. 이러한 경우 오류를 발생시키려면 `strict_feature_validation=True`을 설정하세요. `auto_previous_response_id=True`만으로 새로 시작한 실행에는 검증할 응답 ID가 없습니다.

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

[`MultiProvider`][agents.MultiProvider]를 사용한다면 대신 `openai_strict_feature_validation=True`을 전달하세요.

OpenAI Chat Completions API는 오디오 출력을 반환할 수 있지만, [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel]은 현재 오디오 출력을 Agents SDK 실행 항목으로 변환하지 않습니다. 비스트리밍 메시지나 스트리밍 델타에 오디오 출력이 포함되어 있으면 어댑터는 부분 결과나 빈 결과를 반환하는 대신 `AgentsException("Audio is not currently supported")`을 발생시킵니다. SDK가 관리하는 오디오 워크플로에는 [실시간 에이전트](../realtime/guide.md) 또는 [음성 에이전트](../voice/quickstart.md)를 사용하세요.

스트리밍 또는 비스트리밍 Chat Completions 응답이 어시스턴트 텍스트, 도구 호출, 거부 응답 중 어느 것도 생성하지 못한 채 `finish_reason="length"`로 끝나면, 어댑터는 [`ModelBehaviorError`][agents.exceptions.ModelBehaviorError]를 발생시킵니다. SDK는 이 빈 결과를 콘텐츠 정책에 따른 거부가 아니라 토큰 또는 추론 예산 소진으로 처리하므로 모델 거부 핸들러는 실행되지 않습니다.

일부 제공업체는 텍스트, 거부 응답, 도구 호출 없이 `finish_reason="content_filter:<reason>"`을 반환합니다. 이러한 응답을 거부로 인식하려면 `OpenAIChatCompletionsModel`에 `recognize_extended_content_filter=True`를 설정하세요. 이 설정은 메시지 없이 `content_filter`만 반환된 경우도 처리하며, 버퍼링된 스트림을 포함한 스트리밍에 적용됩니다. 기본적으로 어댑터는 빈 메시지와 함께 `content_filter`만 반환되거나 스트림이 비어 있을 때만 거부 응답을 생성합니다.

모든 인수를 받을 때까지 SDK가 함수 호출을 내보내지 않도록 하려면 `buffer_streamed_tool_calls=True`을 설정하세요. 그러면 SDK는 Chat Completions 스트림이 종료될 때 호출을 내보냅니다.

```python
from agents import OpenAIProvider

provider = OpenAIProvider(
    use_responses=False,
    buffer_streamed_tool_calls=True,
)
```

[`MultiProvider`][agents.MultiProvider]의 경우 `openai_buffer_streamed_tool_calls=True`을 사용하세요.

SDK는 각 도구 호출의 `index`를 사용하여 인수 조각을 올바른 호출에 연결합니다. 제공업체가 인덱스를 생략하면 SDK가 서로 다른 호출의 인수를 합칠 수 있습니다. 버퍼링이 활성화되어 있으면 대신 응답을 거부할 수 있습니다. 제공업체가 스트리밍 없이 완전한 호출을 반환한다면 같은 모델에 `await Runner.run(agent, prompt)`을 사용하세요.

### 후속 턴의 도구 결과 누락 {#missing-tool-results-on-later-turns}

Chat Completions 요청에서 저장된 도구 결과가 누락되면 `await session.get_items()`을 사용하여 `function_call` 항목의 `call_id` 값을 비교하세요. 여러 턴에 걸쳐 서로 다른 호출이 같은 ID를 공유하면 러너가 이전 결과를 누락하고 최신 호출을 잘못된 사용자 메시지 아래에 넣어 보낼 수 있습니다.

제공업체 또는 게이트웨이는 대화의 새 호출마다 고유 ID를 할당하고, 동일한 호출을 재실행할 때는 원래 ID를 유지해야 합니다. 제공업체나 게이트웨이를 업데이트해도 기존 세션 기록은 변경되지 않습니다.

### structured outputs 지원 {#structured-outputs-support}

일부 모델 제공업체는 [structured outputs](https://platform.openai.com/docs/guides/structured-outputs)를 지원하지 않습니다. 이로 인해 다음과 같은 오류가 발생할 수 있습니다.

```

BadRequestError: Error code: 400 - {'error': {'message': "'response_format.type' : value is not one of the allowed values ['text','json_object']", 'type': 'invalid_request_error'}}

```

이는 일부 모델 제공업체의 제약입니다. JSON 출력은 지원하지만 출력에 사용할 `json_schema`를 지정할 수 없습니다. 이 문제를 해결하고 있지만, 그전까지는 JSON 스키마 출력을 지원하는 제공업체를 사용하는 것이 좋습니다. 그렇지 않으면 잘못된 형식의 JSON으로 인해 애플리케이션이 자주 실패할 수 있습니다.

## Decisions API(선택 사항) {#decisions-api}

애플리케이션에서 모델을 선택하기 전에 요청을 분류해야 한다면 [OpenAI Decisions API](https://developers.openai.com/api/docs/guides/decisions)를 별도로 호출할 수 있습니다. 예를 들어 [모델 라우터](https://github.com/openai/openai-agents-python/blob/main/examples/decisions/model_router.py)는 분류 결과를 허용된 모델 이름에 매핑한 다음 `agent.clone(model=...)`를 러너에 전달합니다. 분류기가 답변을 거부할 때 사용할 대체 방식은 애플리케이션에서 선택합니다.

Decisions는 SDK의 `Model` 인터페이스를 구현하지 않습니다. 애플리케이션에서 `AsyncOpenAI.decisions.create()`을 직접 호출하세요. [실행 가능한 코드 예제](https://github.com/openai/openai-agents-python/tree/main/examples/decisions)에서는 결과를 사용할 수 있는 다른 두 곳도 보여 줍니다.

- **에이전트가 시작되기 전**에는 [차단형 입력 가드레일](https://github.com/openai/openai-agents-python/blob/main/examples/decisions/classify.py)이 `@input_guardrail(run_in_parallel=False)`을 사용하여 텍스트 요청이 허용 범위 내에 있는지 확인합니다.
- **함수 도구가 실행되기 전**에는 [콘텐츠 검토 검사](https://github.com/openai/openai-agents-python/blob/main/examples/decisions/tool_risk_gate.py)가 `@tool_input_guardrail`를 사용하여 호출을 거부하거나 `needs_approval` 콜백을 사용하여 사람의 승인을 요청합니다.

사용자 지정 자격 증명이나 기본 URL은 직접 생성한 클라이언트에 구성하세요. `set_default_openai_client()`은 별도의 `AsyncOpenAI` 인스턴스를 구성하지 않습니다. 코드 예제에서는 `async with AsyncOpenAI() as client`으로 사용 후 클라이언트를 닫습니다.

### 이름으로 답변 조회 {#read-answers-by-name}

Decisions 요청에는 참·거짓 판정, 선택, 점수 질문을 포함할 수 있습니다. 질문 이름으로 각 답변을 조회하고, 유형별 필드를 읽기 전에 해당 답변의 `type`를 확인하세요. 예를 들어 다음 검사는 확률이 `0.8` 이상인 참·거짓 판정 답변을 요구합니다.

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

애플리케이션의 라벨이 지정된 예시를 사용하여 임계값을 선택하세요. 거부는 질문 하나에만 적용됩니다. 같은 응답에 속한 다른 질문에는 여전히 답변이 반환될 수 있습니다. 이 검사는 답변이 거부되었거나 누락된 경우 `False`을 반환하고, API 오류는 그대로 전파합니다.

### 통합 범위 정의 {#define-the-integration-boundary}

- **라우팅**은 시작 에이전트에만 적용됩니다. 예제는 핸드오프에서 모델을 선택하거나 재개된 실행의 경로를 다시 지정하지 않습니다. 텍스트 전용 예제는 사용자가 제공한 입력만 사용합니다. 서버에 보관된 기록을 가져오거나 첨부 파일을 변환하지 않습니다.
- **콘텐츠 검토**는 공지 인수를 확인하고 게시를 시뮬레이션합니다. 사용자 권한은 신뢰할 수 있는 애플리케이션 코드에서 별도로 적용하세요.
- **조건부 승인**은 호출 가능한 `needs_approval`을 사용합니다. 이 콜백이 지정된 데코레이터 적용 함수 도구에 인수 변환, 기본값 적용 또는 애플리케이션에서 정의한 검증이 필요한 경우, SDK는 콜백을 건너뛰고 수동 승인을 요구합니다. 명시적인 승인 후에는 SDK가 콜백을 다시 평가하지 않고 호출을 재개합니다. 도구 입력 가드레일은 호출 전에 다시 실행될 수 있습니다. [휴먼인더루프 (HITL)](../human_in_the_loop.md)와 [도구 가드레일](../guardrails.md#tool-guardrails)을 참조하세요.
- Decisions를 직접 호출한 경우 **사용량**은 API가 반환한 응답에서 확인할 수 있습니다. 러너는 해당 사용량을 `RunResult.context_wrapper.usage`이나 Agents SDK 생성 스팬에 자동으로 포함하지 않습니다.