---
search:
  exclude: true
---
# 핸드오프

핸드오프를 사용하면 에이전트가 다른 에이전트에게 작업을 위임할 수 있습니다. 여러 에이전트가 서로 다른 영역을 전문적으로 처리하는 경우에 특히 유용합니다. 예를 들어 고객 지원 앱에서는 주문 상태, 환불, 자주 묻는 질문 등을 각각 전담하는 에이전트를 둘 수 있습니다.

핸드오프는 LLM에 도구로 표시됩니다. 예를 들어 이름이 `Refund Agent`인 에이전트로 핸드오프하는 도구의 이름은 `transfer_to_refund_agent`입니다.

## 핸드오프 생성 {#creating-a-handoff}

모든 에이전트에는 [`handoffs`][agents.agent.Agent.handoffs] 매개변수가 있습니다. 이 매개변수에는 `Agent`를 직접 전달하거나, 핸드오프를 맞춤 설정하는 `Handoff` 객체를 전달할 수 있습니다.

`Agent` 인스턴스를 직접 전달하면, [`handoff_description`][agents.agent.Agent.handoff_description]이 설정되어 있는 경우 해당 내용이 기본 도구 설명 뒤에 추가됩니다. 전체 `handoff()` 객체를 작성하지 않고도 모델에 해당 핸드오프를 언제 선택해야 하는지 알려 줄 수 있습니다.

Agents SDK에서 제공하는 [`handoff()`][agents.handoffs.handoff] 함수로 핸드오프를 생성할 수 있습니다. 이 함수에서는 제어를 넘겨받을 에이전트를 지정하고, 필요한 경우 기본 설정을 재정의하거나 입력 필터를 지정할 수 있습니다.

### 기본 사용법 {#basic-usage}

다음은 간단한 핸드오프를 생성하는 방법입니다.

```python
from agents import Agent, handoff

billing_agent = Agent(name="Billing agent")
refund_agent = Agent(name="Refund agent")

# (1)!
triage_agent = Agent(name="Triage agent", handoffs=[billing_agent, handoff(refund_agent)])
```

1. `billing_agent`처럼 에이전트를 직접 사용하거나 `handoff()` 함수를 사용할 수 있습니다.

### `handoff()` 함수를 사용한 핸드오프 맞춤 설정 {#customizing-handoffs-via-the-handoff-function}

[`handoff()`][agents.handoffs.handoff] 함수를 사용하면 다음 항목을 설정할 수 있습니다.

- `agent`: 제어를 넘겨받을 에이전트입니다.
- `tool_name_override`: 기본적으로 `Handoff.default_tool_name()` 함수가 사용되며, 이 함수는 `transfer_to_<agent_name>`을 반환합니다. 이 값을 재정의할 수 있습니다.
- `tool_description_override`: `Handoff.default_tool_description()`에서 제공하는 기본 도구 설명을 재정의합니다.
- `on_handoff`: 핸드오프가 호출될 때 실행되는 콜백 함수입니다. 예를 들어 핸드오프가 호출되는 즉시 데이터 가져오기를 시작하는 데 유용합니다. 이 함수는 에이전트 컨텍스트를 받으며, 선택적으로 LLM이 생성한 입력도 받을 수 있습니다. 이때 입력 데이터는 `input_type` 매개변수로 지정합니다.
- `input_type`: 핸드오프 도구 호출 인수의 스키마입니다. 이 매개변수가 설정되어 있으면 파싱된 페이로드가 `on_handoff`에 전달됩니다.
- `input_filter`: 다음 에이전트가 받는 입력을 필터링할 수 있습니다. 자세한 내용은 아래를 참조하세요.
- `is_enabled`: 핸드오프 활성화 여부입니다. 불리언 값 또는 불리언을 반환하는 함수를 지정해 런타임에 핸드오프를 동적으로 활성화하거나 비활성화할 수 있습니다.
- `nest_handoff_history`: RunConfig 수준의 `nest_handoff_history` 설정을 개별 핸드오프에서 재정의하는 선택적 설정입니다. 값이 `None`이면 현재 실행 구성에 정의된 값을 대신 사용합니다.

[`handoff()`][agents.handoffs.handoff] 헬퍼는 항상 전달받은 특정 `agent`에 제어를 넘깁니다. 대상이 여러 개라면 대상마다 핸드오프를 하나씩 등록하고 모델이 그중에서 선택하도록 하세요. 호출 시점에 자체 핸드오프 코드에서 반환할 에이전트를 결정해야 하는 경우에만 사용자 정의 [`Handoff`][agents.handoffs.Handoff]를 사용하세요.

```python
from agents import Agent, handoff, RunContextWrapper


def on_handoff(ctx: RunContextWrapper[None]):
    print("Handoff called")


agent = Agent(name="My agent")

handoff_obj = handoff(
    agent=agent,
    on_handoff=on_handoff,
    tool_name_override="custom_handoff_tool",
    tool_description_override="Custom description",
)
```

## 핸드오프 입력 {#handoff-inputs}

상황에 따라 LLM이 핸드오프를 호출할 때 데이터를 함께 제공하도록 할 수 있습니다. 예를 들어 '에스컬레이션 에이전트'로 핸드오프할 때 모델이 사유를 제공하도록 하고, 이를 로그에 기록할 수 있습니다.

```python
from pydantic import BaseModel

from agents import Agent, handoff, RunContextWrapper


class EscalationData(BaseModel):
    reason: str


async def on_handoff(ctx: RunContextWrapper[None], input_data: EscalationData):
    print(f"Escalation agent called with reason: {input_data.reason}")


agent = Agent(name="Escalation agent")

handoff_obj = handoff(
    agent=agent,
    on_handoff=on_handoff,
    input_type=EscalationData,
)
```

`input_type`은 핸드오프 도구 호출 자체의 인수를 정의합니다. SDK는 이 스키마를 핸드오프 도구의 `parameters`로 모델에 제공하고, 반환된 JSON을 로컬에서 검증한 다음, 파싱된 값을 `on_handoff`에 전달합니다.

`is_enabled`는 SDK가 사용 가능한 핸드오프를 준비할 때, 즉 모델이 핸드오프 인수를 반환하기 전에 평가됩니다. 따라서 인수를 받는 핸드오프에서 해당 인수 값이 허용되는지는 확인할 수 없습니다. 권한 확인이 파싱된 필드에 따라 달라진다면, 애플리케이션에 부수 효과가 발생하기 전에 `on_handoff`의 시작 부분에서 확인하세요. 권한 확인에 실패하면 정상적으로 반환하지 말고 예외를 발생시키세요. `on_handoff`이 정상적으로 반환하면 SDK는 제어 이전을 계속 진행합니다. 도구 입력 가드레일은 함수 도구에 적용되며 핸드오프에는 적용되지 않습니다.

이 입력은 다음 에이전트의 기본 입력을 대체하거나 다른 대상을 선택하지 않습니다. [`handoff()`][agents.handoffs.handoff] 헬퍼는 여전히 이 헬퍼로 감싼 특정 에이전트에 제어를 넘깁니다. 또한 [`input_filter`][agents.handoffs.Handoff.input_filter] 또는 중첩 핸드오프 기록 설정으로 변경하지 않는 한, 제어를 넘겨받는 에이전트는 기존 대화 기록을 볼 수 있습니다.

`input_type`는 [`RunContextWrapper.context`][agents.run_context.RunContextWrapper.context]와도 별개입니다. 애플리케이션에서 이미 사용할 수 있는 상태나 종속성에는 사용하지 말고, 모델이 핸드오프 시점에 결정하는 메타데이터에 `input_type`을 사용하세요.

### `input_type` 사용 시점 {#when-to-use-input_type}

핸드오프에 `reason`, `language`, `priority` 또는 `summary`과 같은 소량의 모델 생성 메타데이터가 필요할 때 `input_type`을 사용하세요. 예를 들어 분류 에이전트는 `{ "reason": "duplicate_charge", "priority": "high" }`을 포함하여 환불 에이전트로 핸드오프할 수 있으며, `on_handoff`는 환불 에이전트가 제어를 넘겨받기 전에 이 메타데이터를 로그에 남기거나 저장할 수 있습니다.

목적이 다르다면 다른 방식을 선택하세요.

- 기존 애플리케이션 상태와 종속성은 [`RunContextWrapper.context`][agents.run_context.RunContextWrapper.context]에 넣으세요. [컨텍스트 가이드](context.md)를 참조하세요.
- 제어를 넘겨받는 에이전트에 표시되는 기록을 변경하려면 [`input_filter`][agents.handoffs.Handoff.input_filter], [`RunConfig.nest_handoff_history`][agents.run.RunConfig.nest_handoff_history] 또는 [`RunConfig.handoff_history_mapper`][agents.run.RunConfig.handoff_history_mapper]를 사용하세요.
- 선택할 수 있는 전문 에이전트가 여러 개라면 대상마다 핸드오프를 하나씩 등록하세요. `input_type`는 선택된 핸드오프에 메타데이터를 추가할 수 있지만, 대상 간 라우팅을 수행하지는 않습니다.
- 대화의 제어권을 넘기지 않고 중첩된 전문 에이전트에 구조화된 입력을 전달하려면 [`Agent.as_tool(parameters=...)`][agents.agent.Agent.as_tool]을 사용하는 것이 좋습니다. [도구](tools.md#structured-input-for-tool-agents)를 참조하세요.

## 입력 필터 {#input-filters}

핸드오프가 발생하면 새 에이전트가 대화를 이어받아 이전 대화 기록 전체를 볼 수 있습니다. 이 동작을 변경하려면 [`input_filter`][agents.handoffs.Handoff.input_filter]를 설정하세요. 입력 필터는 기존 입력을 [`HandoffInputData`][agents.handoffs.HandoffInputData] 형태로 받아 새로운 `HandoffInputData`을 반환해야 하는 함수입니다.

[`HandoffInputData`][agents.handoffs.HandoffInputData]에는 다음 항목이 포함됩니다.

- `input_history`: `Runner.run(...)`이 시작되기 전의 입력 기록
- `pre_handoff_items`: 핸드오프가 호출된 에이전트 턴 이전에 생성된 항목
- `new_items`: 핸드오프 호출 항목과 출력 항목을 포함하여 현재 턴에 생성된 항목
- `input_items`: `new_items` 대신 다음 에이전트에 전달할 선택적 항목. 이를 사용하면 스트리밍과 세션 기록에 필요한 `new_items`을 그대로 유지하면서 모델 입력을 필터링할 수 있습니다.
- `run_context`: 핸드오프가 호출된 시점에 활성 상태였던 [`RunContextWrapper`][agents.run_context.RunContextWrapper]

중첩 핸드오프 기록은 옵트인 베타 기능으로 제공되며, 기능이 안정화될 때까지 기본적으로 비활성화되어 있습니다. [`RunConfig.nest_handoff_history`][agents.run.RunConfig.nest_handoff_history]를 활성화하면 러너는 요약할 수 있는 기록을 원래 순서에 따른 어시스턴트 요약 구간으로 압축하고, 손실 없이 보존해야 하는 메시지 항목은 원래 위치에 유지합니다. 생성된 각 요약 구간에는 `<CONVERSATION HISTORY>` 래퍼가 적용됩니다. 이후 핸드오프에서는 앞서 생성된 구간을 평탄화한 후 순서에 맞게 대화 기록을 다시 구성합니다. 세션, `RunState`, `RunResult.to_input_list()`는 SDK의 기본 기록으로 옮겨진 개별 메시지를 추적해 같은 메시지 항목이 두 번 추가되지 않도록 합니다. 내용이 같더라도 별도로 발생한 메시지는 그대로 보존됩니다. [`RunConfig.handoff_history_mapper`][agents.run.RunConfig.handoff_history_mapper]로 자체 매핑 함수를 제공하면, 기본 구간 분할 방식을 사용하는 대신 다음 에이전트에 전달할 입력 항목의 정확한 목록을 반환할 수 있습니다. 이 옵트인 설정은 핸드오프의 `input_filter`와 현재 실행의 `RunConfig.handoff_input_filter`가 모두 설정되지 않은 경우에만 적용됩니다. 따라서 이 저장소의 코드 예제를 포함해 이미 페이로드를 맞춤 설정하는 기존 코드는 변경 없이 현재 동작을 유지합니다. [`handoff(...)`][agents.handoffs.handoff]에 `nest_handoff_history=True` 또는 `False`을 전달하여 개별 핸드오프의 중첩 동작을 재정의할 수 있습니다. 이렇게 하면 [`Handoff.nest_handoff_history`][agents.handoffs.Handoff.nest_handoff_history]가 설정됩니다. 생성된 요약 구간의 래퍼 텍스트만 변경하려면 에이전트를 실행하기 전에 [`set_conversation_history_wrappers`][agents.handoffs.set_conversation_history_wrappers]을 호출하세요. 이후 실행에서 기본 래퍼를 복원해야 하는 경우 해당 실행 전에 [`reset_conversation_history_wrappers`][agents.handoffs.reset_conversation_history_wrappers]을 호출하세요.

중첩 핸드오프 기록은 대화 기록의 표현 방식을 변경할 뿐, 민감한 데이터를 가리지 않습니다. 해당 구조화된 도구 항목이 더 이상 별도로 전달되지 않더라도, 도구 호출 인수와 도구 출력은 생성된 어시스턴트 요약에 남아 있을 수 있습니다. 제어를 넘겨받는 에이전트와 그 모델 제공자 모두를 전달된 기록의 수신자로 간주하세요.

클라이언트 관리형 기록에서는 명시적인 [`input_filter`][agents.handoffs.Handoff.input_filter] 또는 [`RunConfig.handoff_input_filter`][agents.run.RunConfig.handoff_input_filter]를 사용하여 제어를 넘겨받는 에이전트에 표시할 내용을 선별하거나 가리세요. 사용자 정의 필터에서 `nest_handoff_history`도 호출한다면, 호출하기 전에 `input_history`, `pre_handoff_items`, `new_items`에서 민감한 내용을 제거하세요. 이 헬퍼는 이 세 필드로 중첩 기록을 구성하며 기존 `input_items` 재정의는 무시합니다. 따라서 `input_items`만 필터링하면 제외한 도구 내용이 생성된 요약에 남을 수 있습니다.

필터에서 세션 기록을 위해 원래의 `new_items`을 보존해야 한다면, 대신 `nest_handoff_history`을 호출한 뒤 반환된 `input_history`에서 민감한 내용을 제거하고 중첩 결과를 반환할 수 있습니다. 중첩 처리 후 `input_items`만 비우거나 교체해도 `input_history`에 이미 포함된 내용은 제거되지 않습니다.

서버 관리형 대화(`conversation_id`, `previous_response_id` 또는 `auto_previous_response_id`)는 핸드오프 입력 필터를 지원하지 않습니다. 제어를 넘겨받는 에이전트가 해당 서버 관리형 기록을 상속하면 안 되는 경우에는 입력을 명시적으로 선별하여 별도로 실행하세요. 해당 실행에서는 기존 `conversation_id` 또는 `previous_response_id`를 재사용하지 마세요.

핸드오프와 현재 활성 [`RunConfig.handoff_input_filter`][agents.run.RunConfig.handoff_input_filter]에 모두 필터가 정의되어 있으면, 해당 핸드오프에는 개별 핸드오프의 [`input_filter`][agents.handoffs.Handoff.input_filter]가 우선 적용됩니다.

!!! note

    핸드오프는 단일 실행 안에서 이루어집니다. 시작 에이전트의 입력 가드레일은 최초 요청을 검사합니다. 실행 도중에 입력을 추가하면 현재 활성 에이전트의 입력 가드레일이 이를 검사합니다. 각 대상 에이전트의 첫 번째 모델 호출 전에 [해당 에이전트의 입력을 검사](guardrails.md#input-guardrails-after-a-handoff)하려면 `RunConfig(run_handoff_input_guardrails=True)`를 설정하세요. 각 에이전트의 출력 가드레일은 해당 에이전트가 제시하는 답변을 검사합니다. 사용자 정의 함수 도구의 호출을 각각 검사하려면 도구 가드레일을 사용하세요.

기록에서 모든 도구 호출을 제거하는 등 자주 쓰이는 패턴은 [`agents.extensions.handoff_filters`][]에 구현되어 있습니다.

```python
from agents import Agent, handoff
from agents.extensions import handoff_filters

agent = Agent(name="FAQ agent")

handoff_obj = handoff(
    agent=agent,
    input_filter=handoff_filters.remove_all_tools,  # (1)!
)
```

1. 이렇게 하면 `FAQ agent`가 호출될 때 기록에서 모든 도구 관련 항목이 자동으로 제거됩니다.

`remove_all_tools`는 구조화된 도구 항목을 제거합니다. 일반 메시지나 중첩 기록 요약에 이미 복사된 도구 인수나 결과는 가리지 않습니다. 이러한 메시지 내용을 제거하거나 가려야 한다면 사용자 정의 입력 필터를 사용하세요.

모델이 같은 응답에서 함수를 호출하고 핸드오프하면 `remove_all_tools`이 완료된 호출과 그 결과를 누락시킬 수 있습니다. 이후 실행이 승인을 기다리며 일시 중지되면 `RunState.from_json()`이 이를 복원하지 못할 수 있습니다.

앱이 기록을 관리하고 두 항목을 모두 저장할 수 있다면, 핸드오프에 필터를 적용하지 말고 중첩 기록을 비활성화한 상태로 유지하세요. 이후 실행을 포함하여 제어를 넘겨받는 에이전트에 보내는 모든 요청에 [`call_model_input_filter`](running_agents.md#call-model-input-filter)을 사용하세요. 일치하는 `call_id`가 있는 호출과 결과, 그리고 해당 호출에 연결된 모든 추론 항목을 제외하세요. 저장된 실행, 세션 기록 및 스트림 이벤트에는 이러한 항목이 남아 있을 수 있습니다.

`Runner.run_streamed`을 사용하면 `remove_all_tools`이 실행되기 전에 러너가 `tool_called`과 `handoff_requested`를 내보낼 수 있습니다. 필터가 `new_items`에서 출력 항목을 제거하므로, 대응하는 `tool_output` 및 `handoff_occured` 이벤트 없이 해당 호출만 표시될 수 있습니다. 현재 활성 에이전트를 추적하려면 `agent_updated_stream_event`의 `new_agent`을 읽으세요.

## 권장 프롬프트 {#recommended-prompts}

LLM이 핸드오프를 올바르게 이해하도록 에이전트의 프롬프트에 핸드오프에 관한 정보를 포함하는 것이 좋습니다. [`agents.extensions.handoff_prompt.RECOMMENDED_PROMPT_PREFIX`][]에서 권장 접두사를 확인하거나, [`agents.extensions.handoff_prompt.prompt_with_handoff_instructions`][]을 호출해 프롬프트에 권장 정보를 자동으로 추가할 수 있습니다.

```python
from agents import Agent
from agents.extensions.handoff_prompt import RECOMMENDED_PROMPT_PREFIX

billing_agent = Agent(
    name="Billing agent",
    instructions=f"""{RECOMMENDED_PROMPT_PREFIX}
    <Fill in the rest of your prompt here>.""",
)
```