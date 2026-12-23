---
search:
  exclude: true
---
# 에이전트 실행

[`Runner`][agents.run.Runner] 클래스로 에이전트를 실행할 수 있습니다. 다음 세 가지 방법이 있습니다.

1. [`Runner.run()`][agents.run.Runner.run]은 비동기 방식으로 실행되며 [`RunResult`][agents.result.RunResult]를 반환합니다.
2. [`Runner.run_sync()`][agents.run.Runner.run_sync]는 동기 메서드이며, 내부적으로 `.run()`를 실행할 뿐입니다.
3. [`Runner.run_streamed()`][agents.run.Runner.run_streamed]는 비동기 방식으로 실행되며 [`RunResultStreaming`][agents.result.RunResultStreaming]을 반환합니다. LLM을 스트리밍 모드로 호출하고, 이벤트를 수신하는 즉시 전달합니다.

```python
from agents import Agent, Runner


async def main():
    agent = Agent(name="Assistant", instructions="You are a helpful assistant")

    result = await Runner.run(agent, "Write a haiku about recursion in programming.")
    print(result.final_output)
    # Code within the code,
    # Functions calling themselves,
    # Infinite loop's dance
```

자세한 내용은 [결과 가이드](results.md)를 참조하세요.

## 러너 수명 주기 및 구성 {#runner-lifecycle-and-configuration}

### 에이전트 루프 {#the-agent-loop}

위의 세 `Runner` 메서드 중 하나를 호출할 때 시작 에이전트와 입력을 전달합니다. 입력으로는 다음을 사용할 수 있습니다.

-   문자열(사용자 메시지로 처리)
-   OpenAI Responses API 형식의 입력 항목 목록 또는
-   일시 중지되었거나 `cancel(mode="after_turn")`로 중단된 실행을 재개할 때 사용하는 [`RunState`][agents.run_state.RunState]. 이 상태에는 [재개 후 첫 모델 호출에 전달할 입력을 미리 추가](results.md#add-input-before-resuming)할 수도 있습니다.

그러면 러너는 다음 루프를 실행합니다.

1. 현재 입력으로 현재 에이전트의 LLM을 호출합니다.
2. LLM이 출력을 생성합니다.
    1. 러너가 LLM 출력을 최종 출력으로 분류하면 루프를 종료하고 결과를 반환합니다.
    2. LLM이 핸드오프를 요청하면 현재 에이전트와 입력을 업데이트하고 루프를 다시 실행합니다.
    3. LLM이 도구 호출을 생성하면 해당 도구 호출을 실행하고, 결과를 추가한 뒤 루프를 다시 실행합니다.
3. 다음 턴을 실행하면 `max_turns`을 초과하는 경우, 러너는 [`MaxTurnsExceeded`][agents.exceptions.MaxTurnsExceeded] 예외를 발생시킵니다. [완료된 작업을 확인](#inspect-completed-work-after-a-turn-limit)하거나 `max_turns=None`를 전달해 이 제한을 해제할 수 있습니다.

!!! note

    LLM이 원하는 유형의 텍스트 출력을 생성하고 도구 호출이 없으면 해당 출력을 "최종 출력"으로 간주합니다.

### 스트리밍 {#streaming}

스트리밍을 사용하면 LLM이 실행되는 동안 스트리밍 이벤트도 받을 수 있습니다. 스트림이 완료되면 [`RunResultStreaming`][agents.result.RunResultStreaming]에 새로 생성된 모든 출력을 포함하여 실행에 관한 전체 정보가 담깁니다. 스트리밍 이벤트를 받으려면 `.stream_events()`를 호출하세요. 자세한 내용은 [스트리밍 가이드](streaming.md)를 참조하세요.

#### Responses WebSocket 전송(선택적 헬퍼) {#responses-websocket-transport-optional-helper}

OpenAI Responses WebSocket 전송을 활성화해도 기존 `Runner` API를 계속 사용할 수 있습니다. 연결을 재사용하려면 WebSocket 세션 헬퍼를 권장하지만, 필수는 아닙니다.

이는 WebSocket으로 전송하는 Responses API이며, [Realtime API](realtime/guide.md)가 아닙니다.

구체적인 모델 객체 또는 사용자 지정 제공자를 사용할 때 적용되는 전송 방식 선택 규칙과 주의 사항은 [모델](models/index.md#responses-websocket-transport)을 참조하세요.

##### 패턴 1: 세션 헬퍼 없이 사용 {#pattern-1-no-session-helper-works}

WebSocket 전송만 필요하고 SDK가 공유 제공자나 세션을 관리할 필요가 없을 때 이 패턴을 사용하세요.

```python
import asyncio

from agents import Agent, Runner, set_default_openai_responses_transport


async def main():
    set_default_openai_responses_transport("websocket")

    agent = Agent(name="Assistant", instructions="Be concise.")
    result = Runner.run_streamed(agent, "Summarize recursion in one sentence.")

    async for event in result.stream_events():
        if event.type == "raw_response_event":
            continue
        print(event.type)


asyncio.run(main())
```

이 패턴은 단일 실행에 적합합니다. `Runner.run()` / `Runner.run_streamed()`을 반복 호출하면, 동일한 `RunConfig` / 제공자 인스턴스를 직접 재사용하지 않는 한 실행마다 다시 연결될 수 있습니다.

러너가 모델 제공자를 소유하는 경우는 `run_config`가 생략되었거나 `dict` 기반 구성에 `model_provider`이 지정되지 않았을 때뿐입니다. 러너는 이렇게 암시적으로 생성된 제공자를 비스트리밍 실행이 반환된 후 또는 스트리밍 실행이 마무리된 후에 닫습니다. 오류가 발생하거나 실행이 취소된 경우에도 마찬가지입니다. `RunConfig` 인스턴스를 전달하거나 `model_provider`가 포함된 `dict`을 전달하면 애플리케이션이 해당 제공자를 소유합니다. 러너는 재사용할 수 있도록 제공자를 열어 두므로, 애플리케이션에서 사용을 마친 뒤 `aclose()` 메서드를 호출해야 합니다.

##### 패턴 2: `responses_websocket_session()` 사용(여러 턴에서 재사용할 때 권장) {#pattern-2-use-responses_websocket_session-recommended-for-multi-turn-reuse}

여러 실행에서 WebSocket을 지원하는 제공자와 `RunConfig`을 공유하려면 [`responses_websocket_session()`][agents.responses_websocket_session]을 사용하세요. 여기에는 동일한 `run_config`를 상속하는 중첩된 에이전트 도구 호출도 포함됩니다.

```python
import asyncio

from agents import Agent, responses_websocket_session


async def main():
    agent = Agent(name="Assistant", instructions="Be concise.")

    async with responses_websocket_session(
        responses_websocket_options={"ping_interval": 20.0, "ping_timeout": 60.0},
    ) as ws:
        first = ws.run_streamed(agent, "Say hello in one short sentence.")
        async for _event in first.stream_events():
            pass

        second = ws.run_streamed(
            agent,
            "Now say goodbye.",
            previous_response_id=first.last_response_id,
        )
        async for _event in second.stream_events():
            pass


asyncio.run(main())
```

컨텍스트를 벗어나기 전에 스트리밍 결과를 모두 읽으세요. WebSocket 요청이 아직 진행 중일 때 컨텍스트를 벗어나면 공유 연결이 강제로 닫힐 수 있습니다.

서비스는 각 WebSocket 연결에서 한 번에 응답 하나를 처리하며, 연결 유지 시간은 최대 60분입니다. 헬퍼는 연결을 재사용하지만 이러한 제약을 없애지는 않습니다. 재연결 후 `store=False` 및 ZDR 흐름에서는 캐시되지 않은 `previous_response_id`을 복구할 수 없습니다. 전체 입력 컨텍스트로 새 체인을 시작하거나 로컬에서 관리하는 세션 상태로 체인을 다시 구성하세요. 전체 복구 동작은 [Responses WebSocket 전송 참고 사항](models/index.md#responses-websocket-transport)을 참조하세요.

추론 턴이 길어 WebSocket 연결 유지 시간 초과가 발생하면 `ping_timeout`를 늘리거나 `ping_timeout=None`을 설정하여 하트비트 시간 초과를 비활성화하세요. WebSocket의 낮은 지연 시간보다 안정성이 중요한 실행에는 HTTP/SSE 전송을 사용하세요.

### 실행 구성 {#run-config}

`run_config` 매개변수로 에이전트 실행에 적용할 전역 설정을 구성할 수 있습니다.

#### 일반적인 실행 구성 카테고리 {#common-run-config-categories}

각 에이전트의 정의를 변경하지 않고 단일 실행의 동작을 재정의하려면 `RunConfig`를 사용하세요.

##### 모델, 제공자 및 세션 기본값 {#model-provider-and-session-defaults}

-   [`model`][agents.run.RunConfig.model]: 각 에이전트의 `model` 설정과 관계없이 실행 전체에 사용할 LLM 모델을 지정할 수 있습니다.
-   [`model_provider`][agents.run.RunConfig.model_provider]: 모델 이름을 조회하는 모델 제공자입니다. 기본값은 OpenAI입니다.
-   [`model_settings`][agents.run.RunConfig.model_settings]: 에이전트별 설정을 재정의합니다. 예를 들어 실행 전체에 적용할 `temperature` 또는 `top_p`을 설정할 수 있습니다.
-   [`session_settings`][agents.run.RunConfig.session_settings]: 실행 중 기록을 가져올 때 세션 수준 기본값(예: `SessionSettings(limit=...)`)을 재정의합니다.
-   [`session_input_callback`][agents.run.RunConfig.session_input_callback]: 세션을 사용할 때 각 `Runner` 실행에 앞서 새 사용자 입력을 세션 기록과 병합하는 방식을 사용자 지정합니다. 콜백은 동기 또는 비동기 방식으로 동작할 수 있습니다.

##### 가드레일, 핸드오프 및 모델 입력 조정 {#guardrails-handoffs-and-model-input-shaping}

-   [`input_guardrails`][agents.run.RunConfig.input_guardrails], [`output_guardrails`][agents.run.RunConfig.output_guardrails]: 모든 실행에 적용할 입력 또는 출력 가드레일 목록입니다.
-   [`run_handoff_input_guardrails`][agents.run.RunConfig.run_handoff_input_guardrails](기본값: `False`): 각 핸드오프 후 대상 에이전트의 첫 모델 호출에 앞서 해당 에이전트의 입력 가드레일이 완료될 때까지 기다립니다. 기록 및 재개 관련 요구 사항은 [핸드오프 후 입력 가드레일](guardrails.md#input-guardrails-after-a-handoff)을 참조하세요.
-   [`handoff_input_filter`][agents.run.RunConfig.handoff_input_filter]: 자체 입력 필터가 없는 모든 핸드오프에 적용되는 전역 입력 필터입니다. 입력 필터를 사용하면 새 에이전트에 전달할 입력을 편집할 수 있습니다. 자세한 내용은 [`Handoff.input_filter`][agents.handoffs.Handoff.input_filter] 문서를 참조하세요.
-   [`nest_handoff_history`][agents.run.RunConfig.nest_handoff_history]: 요약할 수 있는 기록을 순서가 유지된 어시스턴트 요약 구간으로 압축하되, 손실 없이 보존하는 메시지 항목은 원래 위치에 둔 채 다음 에이전트를 호출하는 옵트인 베타 기능입니다. 중첩 핸드오프를 안정화하는 동안에는 기본적으로 비활성화됩니다. 활성화하려면 `True`으로 설정하고, 가공하지 않은 대화 기록을 그대로 전달하려면 `False`를 유지하세요. 세션, `RunState` 및 `RunResult.to_input_list()`은 SDK의 기본 중첩 기록에 이미 포함된 동일한 메시지 항목을 중복 추가하지 않지만, 내용이 같더라도 별개로 발생한 메시지는 각각 보존합니다. 모든 [러너 메서드][agents.run.Runner]는 `RunConfig`을 전달하지 않으면 자동으로 생성합니다. 따라서 빠른 시작과 예제에서는 기본값인 비활성 상태가 유지되며, 명시적으로 지정한 [`Handoff.input_filter`][agents.handoffs.Handoff.input_filter] 콜백이 계속 우선합니다. 개별 핸드오프에서는 [`Handoff.nest_handoff_history`][agents.handoffs.Handoff.nest_handoff_history]로 이 설정을 재정의할 수 있습니다.
-   [`handoff_history_mapper`][agents.run.RunConfig.handoff_history_mapper]: `nest_handoff_history`을 활성화할 때마다 정규화된 대화 기록(기록 + 핸드오프 항목)을 받는 선택적 호출 가능 객체입니다. 전체 핸드오프 필터를 작성하지 않고도 기본 제공되는 순서가 지정된 요약 구간을 대체할 수 있도록, 다음 에이전트에 전달할 입력 항목 목록을 그대로 반환해야 합니다.
-   [`call_model_input_filter`][agents.run.RunConfig.call_model_input_filter]: 모델을 호출하기 직전에 준비가 완료된 모델 입력(instructions 및 입력 항목)을 편집하는 훅입니다. 예를 들어 기록을 잘라내거나 시스템 프롬프트를 삽입할 수 있습니다.
-   [`reasoning_item_id_policy`][agents.run.RunConfig.reasoning_item_id_policy]: 러너가 이전 출력을 다음 턴의 모델 입력으로 변환할 때 추론 항목 ID를 보존할지 생략할지 제어합니다.

##### 트레이싱 및 관측 가능성 {#tracing-and-observability}

-   [`tracing_disabled`][agents.run.RunConfig.tracing_disabled]: 전체 실행에 대해 [트레이싱](tracing.md)을 비활성화할 수 있습니다.
-   [`tracing`][agents.run.RunConfig.tracing]: [`TracingConfig`][agents.tracing.TracingConfig]을 전달하여 실행별 트레이싱 API 키와 같은 트레이스 내보내기 설정을 재정의합니다.
-   [`trace_include_sensitive_data`][agents.run.RunConfig.trace_include_sensitive_data]: LLM 및 도구 호출의 입력과 출력처럼 민감할 수 있는 데이터를 트레이스에 포함할지 설정합니다.
-   [`workflow_name`][agents.run.RunConfig.workflow_name], [`trace_id`][agents.run.RunConfig.trace_id], [`group_id`][agents.run.RunConfig.group_id]: 실행의 트레이싱 워크플로 이름, 트레이스 ID 및 트레이스 그룹 ID를 설정합니다. 최소한 `workflow_name`을 설정하는 것이 좋습니다. 그룹 ID는 여러 실행의 트레이스를 연결할 수 있는 선택적 필드입니다.
-   [`trace_metadata`][agents.run.RunConfig.trace_metadata]: 모든 트레이스에 포함할 메타데이터입니다.

##### 도구 실행, 승인 및 도구 오류 동작 {#tool-execution-approval-and-tool-error-behavior}

-   [`tool_execution`][agents.run.RunConfig.tool_execution]: 한 번에 실행할 수 있는 로컬 함수 도구 호출 수를 제한하는 등 로컬 도구 호출에 대한 SDK 측 실행 동작을 구성합니다.
-   [`tool_not_found_behavior`][agents.run.RunConfig.tool_not_found_behavior]: 모델이 현재 에이전트에서 사용할 수 있는 함수 도구 이름과 일치하지 않는 이름으로 함수 도구 호출을 생성할 때 러너가 이를 처리하는 방식을 구성합니다. 기본적으로 `ModelBehaviorError`를 발생시키지만, 옵션을 활성화해 대신 모델에 오류 출력을 반환할 수 있습니다.
-   [`tool_name_collision_policy`][agents.run.RunConfig.tool_name_collision_policy]: 네임스페이스가 없는 함수 도구와 핸드오프의 이름이 충돌할 때 러너가 이를 처리하는 방식을 구성합니다. 기본값인 `"warn"`은 해결 방법을 안내하는 경고를 기록하고, 현재 호출 대상으로 선택된 항목만 노출합니다. `"error"`은 모델이 호출되기 전에 `UserError`를 발생시킵니다. 네임스페이스가 있는 도구와 지연 로딩 도구에 적용되는 엄격한 검증은 변경되지 않습니다.
-   [`tool_error_formatter`][agents.run.RunConfig.tool_error_formatter]: 승인 거부나 옵션을 활성화했을 때의 도구 조회 실패 출력 등 모델에 전달되는 도구 오류 메시지를 사용자 지정합니다.

중첩 핸드오프는 옵트인 베타로 제공됩니다. 대화 기록의 순서를 유지하면서 압축하려면 `RunConfig(nest_handoff_history=True)`을 전달하세요. 특정 핸드오프에만 적용하려면 `handoff(..., nest_handoff_history=True)`를 설정하세요. 기본 제공 매퍼는 전체 대화 기록을 하나의 메시지로 압축하는 대신, 손실 없이 보존하는 메시지 항목 사이에 생성된 어시스턴트 요약 구간을 배치합니다. 대화 기록을 가공하지 않고 그대로 유지하려면(기본 동작) 플래그를 설정하지 않거나, 필요한 방식으로 대화를 전달하는 `handoff_input_filter`(또는 `handoff_history_mapper`)을 제공하세요. 사용자 지정 매퍼를 작성하지 않고 생성된 요약 구간을 감싸는 텍스트를 변경하려면 [`set_conversation_history_wrappers`][agents.handoffs.set_conversation_history_wrappers]를 호출하세요. 기본값으로 복원하려면 [`reset_conversation_history_wrappers`][agents.handoffs.reset_conversation_history_wrappers]을 호출하세요.

#### 실행 구성 세부 정보 {#run-config-details}

##### `tool_execution` {#tool_execution}

실행에서 로컬 함수 도구의 동시 실행 수를 제한하는 등 로컬 함수 도구의 SDK 측 동작을 구성하려면 `tool_execution`을 사용하세요.

```python
from agents import Agent, RunConfig, Runner, ToolExecutionConfig

agent = Agent(name="Assistant", tools=[...])

result = await Runner.run(
    agent,
    "Run the required tool calls.",
    run_config=RunConfig(
        tool_execution=ToolExecutionConfig(
            max_function_tool_concurrency=2,
            pre_approval_tool_input_guardrails=True,
        ),
    ),
)
```

`max_function_tool_concurrency=None`는 기본 동작을 유지합니다. 모델이 한 턴에 함수 도구 호출을 여러 개 생성하면 SDK는 생성된 로컬 함수 도구 호출을 모두 시작합니다. 정수 값을 설정하면 동시에 실행되는 로컬 함수 도구 호출 수를 제한할 수 있습니다.

이는 제공자 측의 [`ModelSettings.parallel_tool_calls`][agents.model_settings.ModelSettings.parallel_tool_calls]과는 별개입니다. `parallel_tool_calls`은 모델이 한 응답에서 여러 도구 호출을 생성할 수 있는지 제어합니다. `tool_execution.max_function_tool_concurrency`는 모델이 로컬 함수 도구 호출을 생성한 뒤 SDK가 이를 실행하는 방식을 제어합니다.

`pre_approval_tool_input_guardrails=False`은 기본 승인 흐름을 유지합니다. 함수 도구에 승인이 필요하면 실행이 먼저 일시 중지되며, 도구 입력 가드레일은 승인이 완료된 후 도구가 실행되기 직전에만 실행됩니다. 승인 대기 인터럽션(중단 처리)이 발생하기 전에 함수 도구 입력 가드레일을 실행하려면 `True`로 설정하세요. 승인 전 검사를 통과한 호출에도 승인 후 동일한 입력 가드레일이 다시 적용되므로, 시점에 따라 결과가 달라질 수 있는 검사도 실행 전에 다시 수행됩니다.

##### `tool_not_found_behavior` {#tool_not_found_behavior}

기본적으로 모델이 현재 에이전트에서 사용할 수 있는 함수 도구와 일치하지 않는 함수 도구 호출을 생성하면 러너는 `ModelBehaviorError`을 발생시킵니다.

실행을 복구할 수 있도록 하려면 `tool_not_found_behavior="return_error_to_model"`을 설정하세요. 이 모드에서 SDK는 도구를 찾지 못한 호출에 대해 `function_call_output`을 추가하고 모델을 다시 실행합니다. 그러면 모델은 사용 가능한 도구를 선택하거나 해당 도구를 사용하지 않고 답변할 수 있습니다.

```python
from agents import Agent, RunConfig, Runner

agent = Agent(name="Assistant", tools=[...])

result = await Runner.run(
    agent,
    "Handle this request with the available tools.",
    run_config=RunConfig(tool_not_found_behavior="return_error_to_model"),
)
```

이 옵션은 현재 이름 조회에 실패한 함수 도구 호출에만 적용됩니다. 그 외의 잘못된 도구 페이로드에는 기존 오류 처리 동작이 계속 적용됩니다.

##### `tool_error_formatter` {#tool_error_formatter}

SDK가 모델에 전달하는 도구 오류 출력을 생성할 때 반환할 메시지를 사용자 지정하려면 `tool_error_formatter`을 사용하세요.

포매터는 다음 필드가 포함된 [`ToolErrorFormatterArgs`][agents.run_config.ToolErrorFormatterArgs]를 받습니다.

-   `kind`: `"approval_rejected"` 또는 `"tool_not_found"`와 같은 오류 카테고리
-   `tool_type`: 도구 런타임(`"function"`, `"computer"`, `"shell"`, `"apply_patch"` 또는 `"custom"`)
-   `tool_name`: 도구 이름
-   `call_id`: 도구 호출 ID
-   `default_message`: SDK가 기본적으로 모델에 전달하는 메시지
-   `run_context`: 현재 실행 컨텍스트 래퍼

메시지를 바꾸려면 문자열을 반환하고, SDK 기본값을 사용하려면 `None`를 반환하세요.

```python
from agents import Agent, RunConfig, Runner, ToolErrorFormatterArgs


def format_rejection(args: ToolErrorFormatterArgs[None]) -> str | None:
    if args.kind == "approval_rejected":
        return (
            f"Tool call '{args.tool_name}' was rejected by a human reviewer. "
            "Ask for confirmation or propose a safer alternative."
        )
    if args.kind == "tool_not_found":
        return f"Tool '{args.tool_name}' is not available. Choose one of the listed tools."
    return None


agent = Agent(name="Assistant")
result = Runner.run_sync(
    agent,
    "Please delete the production database.",
    run_config=RunConfig(tool_error_formatter=format_rejection),
)
```

##### `reasoning_item_id_policy` {#reasoning_item_id_policy}

`reasoning_item_id_policy`은 러너가 기록을 다음 턴으로 넘길 때(예: `RunResult.to_input_list()` 또는 세션 기반 실행을 사용할 때) 추론 항목을 다음 턴의 모델 입력으로 변환하는 방식을 제어합니다.

-   `None` 또는 `"preserve"`(기본값): 추론 항목 ID를 유지합니다.
-   `"omit"`: 다음 턴에 전달할 입력에서 추론 항목 ID를 제거합니다.

`"omit"`는 주로 추론 항목에 `id`이 포함되어 있지만 그 뒤에 필수 항목(예: `Item 'rs_...' of type 'reasoning' was provided without its required following item.`)이 없어 발생하는 Responses API 400 오류를 완화하기 위해 선택적으로 사용합니다.

여러 턴에 걸쳐 에이전트를 실행할 때 SDK가 이전 출력으로 후속 입력을 구성하는 과정에서(세션 영속 저장, 서버 관리형 대화의 변경분, 스트리밍 또는 비스트리밍 후속 턴, 실행 재개 경로 포함) 이러한 오류가 발생할 수 있습니다. 추론 항목 ID가 보존되고 제공자가 해당 ID를 대응하는 후속 항목과 함께 유지하도록 요구하는 경우입니다.

`reasoning_item_id_policy="omit"`를 설정하면 추론 내용은 유지하면서 추론 항목의 `id`만 제거합니다. 이렇게 하면 SDK가 생성하는 후속 입력에 해당 API 제약이 적용되어 오류가 발생하는 것을 피할 수 있습니다.

적용 범위 참고 사항:

-   SDK가 후속 입력을 구성할 때 생성하거나 전달하는 추론 항목에만 적용됩니다.
-   사용자가 제공한 초기 입력 항목은 변경하지 않습니다.
-   `call_model_input_filter`은 이 정책이 적용된 후에도 의도적으로 추론 ID를 다시 추가할 수 있습니다.

## 상태 및 대화 관리 {#state-and-conversation-management}

### 메모리 전략 선택 {#choose-a-memory-strategy}

상태를 다음 턴으로 전달하는 방법에는 일반적으로 다음 네 가지가 있습니다.

| 전략 | 상태 저장 위치 | 적합한 용도 | 다음 턴에 전달할 내용 |
| --- | --- | --- | --- |
| `result.to_input_list()` | 애플리케이션 메모리 | 제공자에 관계없이 전송할 기록을 직접 선택하는 소규모 채팅 루프 | `result.to_input_list()`에서 얻은 목록과 다음 사용자 메시지 |
| `session` | 자체 저장소 및 SDK | 영속적인 채팅 상태, 재개 가능한 실행, 사용자 지정 저장소 | 동일한 `session` 인스턴스 또는 동일한 저장소를 가리키는 다른 인스턴스 |
| `conversation_id` | OpenAI Conversations API | 여러 작업자 또는 서비스에서 공유할 수 있는 이름이 지정된 서버 측 대화 | 동일한 `conversation_id` 및 새 사용자 턴만 |
| `previous_response_id` | OpenAI Responses API | 대화 리소스를 생성하지 않는 경량 서버 관리형 이어가기 | `result.last_response_id` 및 새 사용자 턴만 |

`result.to_input_list()` 및 `session`은 클라이언트에서 관리합니다. `conversation_id` 및 `previous_response_id`는 OpenAI에서 관리하며 OpenAI Responses API를 사용할 때만 적용됩니다. 대부분의 애플리케이션에서는 대화마다 하나의 영속 저장 전략을 선택하세요. 클라이언트 관리형 기록과 OpenAI 관리형 상태를 함께 사용하면 두 계층의 데이터를 의도적으로 조정하지 않는 한 컨텍스트가 중복될 수 있습니다.

!!! note

    동일한 실행에서 세션 영속 저장을 서버 관리형 대화 설정
    (`conversation_id`, `previous_response_id` 또는 `auto_previous_response_id`)과
    함께 사용할 수 없습니다. 호출마다 한 가지 방식을 선택하세요.

### 대화 및 채팅 스레드 {#conversationschat-threads}

실행 메서드를 호출하면 하나 이상의 에이전트가 실행될 수 있으므로 LLM도 한 번 이상 호출될 수 있지만, 채팅 대화에서는 이를 하나의 논리적 턴으로 간주합니다. 예를 들면 다음과 같습니다.

1. 사용자 턴: 사용자가 텍스트를 입력합니다.
2. 러너 실행: 첫 번째 에이전트가 LLM을 호출하고 도구를 실행한 뒤 두 번째 에이전트로 핸드오프합니다. 두 번째 에이전트는 추가 도구를 실행한 후 출력을 생성합니다.

에이전트 실행이 끝나면 사용자에게 무엇을 표시할지 선택할 수 있습니다. 예를 들어 에이전트가 생성한 모든 새 항목을 표시하거나 최종 출력만 표시할 수 있습니다. 어느 쪽이든 사용자가 후속 질문을 하면 실행 메서드를 다시 호출할 수 있습니다.

#### 수동 대화 관리 {#manual-conversation-management}

[`RunResultBase.to_input_list()`][agents.result.RunResultBase.to_input_list] 메서드로 다음 턴에 사용할 입력을 가져와 대화 기록을 수동으로 관리할 수 있습니다.

```python
from agents import Agent, Runner, trace


async def main():
    agent = Agent(name="Assistant", instructions="Reply very concisely.")

    thread_id = "thread_123"  # Example thread ID
    with trace(workflow_name="Conversation", group_id=thread_id):
        # First turn
        result = await Runner.run(agent, "What city is the Golden Gate Bridge in?")
        print(result.final_output)
        # San Francisco

        # Second turn
        new_input = result.to_input_list() + [{"role": "user", "content": "What state is it in?"}]
        result = await Runner.run(agent, new_input)
        print(result.final_output)
        # California
```

이전 도구 호출은 에이전트가 요청한 내용을 담은 기록으로 취급하세요. `to_input_list()`는 함수 호출의 `id`를 보존할 수 있습니다. Responses API가 해당 항목을 저장했다면 이 ID를 사용하여 기존 호출을 가져올 수 있습니다. 로컬 사본에서 `arguments`을 편집해도 저장된 호출은 업데이트되지 않습니다.

예를 들어 도구가 수량이 1인 주문 양식을 표시했다고 가정해 보겠습니다. 사용자는 수량을 3으로 변경하고 양식을 제출했습니다. [새 정보를 사용자 메시지로 추가](https://developers.openai.com/api/docs/guides/keep-prefix-unchanged)하세요. 이 예제에서는 양식을 표시한 실행의 `agent` 및 `result`을 사용합니다.

```python
from agents import Runner

history = result.to_input_list()
history.append({"role": "user", "content": "I changed the quantity to 3."})
result = await Runner.run(agent, history)
```

[세션](sessions/index.md)을 사용하는 경우 새 메시지와 동일한 세션만 러너에 전달하세요.

#### 세션을 통한 자동 대화 관리 {#automatic-conversation-management-with-sessions}

더 간단한 방식을 원한다면 [`.to_input_list()`]를 수동으로 호출하지 않고 [세션](sessions/index.md)으로 대화 기록을 자동 관리할 수 있습니다.

```python
from agents import Agent, Runner, SQLiteSession, trace


async def main():
    agent = Agent(name="Assistant", instructions="Reply very concisely.")

    # Create session instance
    session = SQLiteSession("conversation_123")

    thread_id = "thread_123"  # Example thread ID
    with trace(workflow_name="Conversation", group_id=thread_id):
        # First turn
        result = await Runner.run(agent, "What city is the Golden Gate Bridge in?", session=session)
        print(result.final_output)
        # San Francisco

        # Second turn - agent automatically remembers previous context
        result = await Runner.run(agent, "What state is it in?", session=session)
        print(result.final_output)
        # California
```

세션은 다음을 자동으로 처리합니다.

-   각 실행 전 대화 기록 조회
-   각 실행 후 새 메시지 저장
-   서로 다른 세션 ID의 대화를 별도로 유지

자세한 내용은 [세션 문서](sessions/index.md)를 참조하세요.


#### 서버 관리형 대화 {#server-managed-conversations}

상태를 `to_input_list()` 또는 `Sessions`로 로컬에서 처리하는 대신, OpenAI의 대화 상태 기능을 사용하여 서버 측에서 관리할 수도 있습니다. 이렇게 하면 이전 메시지를 모두 수동으로 다시 전송하지 않고도 대화 기록을 보존할 수 있습니다. 아래 두 서버 관리형 방식 중 어느 것을 사용하든 각 요청에는 새 턴의 입력만 전달하고 저장해 둔 ID를 재사용하세요. 자세한 내용은 [OpenAI 대화 상태 가이드](https://platform.openai.com/docs/guides/conversation-state?api-mode=responses)를 참조하세요.

OpenAI는 여러 턴에 걸쳐 상태를 추적하는 두 가지 방법을 제공합니다.

##### 1. `conversation_id` 사용 {#1-using-conversation_id}

먼저 OpenAI Conversations API로 대화를 생성한 뒤 이후 모든 호출에서 해당 ID를 재사용합니다.

```python
from agents import Agent, Runner
from openai import AsyncOpenAI

client = AsyncOpenAI()


async def main():
    agent = Agent(name="Assistant", instructions="Reply very concisely.")

    # Create a server-managed conversation
    conversation = await client.conversations.create()
    conv_id = conversation.id

    while True:
        user_input = input("You: ")
        result = await Runner.run(agent, user_input, conversation_id=conv_id)
        print(f"Assistant: {result.final_output}")
```

##### 2. `previous_response_id` 사용 {#2-using-previous_response_id}

또 다른 옵션은 **응답 연결**입니다. 각 턴을 이전 턴의 응답 ID에 명시적으로 연결합니다.

```python
from agents import Agent, Runner


async def main():
    agent = Agent(name="Assistant", instructions="Reply very concisely.")

    previous_response_id = None

    while True:
        user_input = input("You: ")

        # Setting auto_previous_response_id=True enables response chaining automatically
        # for the first turn, even when there's no actual previous response ID yet.
        result = await Runner.run(
            agent,
            user_input,
            previous_response_id=previous_response_id,
            auto_previous_response_id=True,
        )
        previous_response_id = result.last_response_id
        print(f"Assistant: {result.final_output}")
```

실행이 승인을 위해 일시 중지된 후 [`RunState`][agents.run_state.RunState]에서 재개하면, SDK는 저장된 `conversation_id` / `previous_response_id` / `auto_previous_response_id` 설정을 유지하므로 재개한 턴이 동일한 서버 관리형 대화에서 이어집니다.

`conversation_id`과 `previous_response_id`는 함께 사용할 수 없습니다. 여러 시스템에서 공유할 수 있는 이름이 지정된 대화 리소스가 필요하면 `conversation_id`을 사용하세요. Responses API에서 다음 턴을 이어가는 가장 가벼운 기본 구성 요소가 필요하면 `previous_response_id`을 사용하세요.

!!! note

    SDK는 `conversation_locked` 오류가 발생하면 백오프를 적용하여 자동으로 재시도합니다. 서버 관리형
    대화 실행에서는 재시도에 앞서 내부 대화 추적기의 입력을 이전 상태로 되돌려,
    준비된 동일한 항목을 문제없이 다시 전송할 수 있도록 합니다.

    로컬 세션 기반 실행(`conversation_id`, `previous_response_id` 또는 `auto_previous_response_id`와
    함께 사용할 수 없음)에서도 SDK는 재시도 후 기록 항목의 중복을 줄이기 위해
    최근에 저장한 입력 항목을 가능한 범위에서 롤백합니다.

    이 호환성 재시도는 `ModelSettings.retry`을 구성하지 않아도 수행됩니다. 모델 요청에 적용하는
    더 광범위한 옵트인 재시도 동작은 [러너 관리형 재시도](models/index.md#runner-managed-retries)를 참조하세요.

## 훅 및 사용자 지정 {#hooks-and-customization}

### 모델 호출 입력 필터 {#call-model-input-filter}

모델 호출 직전에 모델 입력을 편집하려면 `call_model_input_filter`을 사용하세요. 이 훅은 현재 에이전트, 컨텍스트, 결합된 입력 항목(세션 기록이 있는 경우 해당 기록 포함)을 받고 새 `ModelInputData`을 반환합니다.

반환값은 [`ModelInputData`][agents.run.ModelInputData] 객체여야 합니다. `input` 필드는 필수이며 입력 항목의 목록이어야 합니다. 다른 형식을 반환하면 `UserError`이 발생합니다.

```python
from agents import Agent, Runner, RunConfig
from agents.run import CallModelData, ModelInputData


def drop_old_messages(data: CallModelData[None]) -> ModelInputData:
    # Trim only histories made of user and assistant messages.
    items = data.model_data.input
    if all(
        item.get("type") in (None, "message") and item.get("role") in ("user", "assistant")
        for item in items
    ):
        items = items[-5:]
    return ModelInputData(input=items, instructions=data.model_data.instructions)


agent = Agent(name="Assistant", instructions="Answer concisely.")
result = Runner.run_sync(
    agent,
    "Explain quines",
    run_config=RunConfig(call_model_input_filter=drop_old_messages),
)
```

이 예제는 다른 유형의 항목이 포함된 기록은 변경하지 않습니다. 도구 호출과 출력이 포함된 기록을 잘라내면 호출은 빠지고 출력만 남을 수 있습니다. 이러한 기록을 필터링할 때는 각 호출을 해당 출력과 함께 유지하고, [필수 추론 항목](https://developers.openai.com/api/docs/guides/reasoning#keeping-reasoning-items-in-context)을 보존하세요.

러너는 준비된 입력 목록의 사본을 훅에 전달합니다. 따라서 호출자가 전달한 원본 목록을 직접 변경하지 않고도 입력을 잘라내거나, 바꾸거나, 순서를 변경할 수 있습니다.

세션을 사용하는 경우 `call_model_input_filter`는 세션 기록을 불러와 현재 턴과 병합한 뒤 실행됩니다. 앞선 병합 단계 자체를 사용자 지정하려면 [`session_input_callback`][agents.run.RunConfig.session_input_callback]을 사용하세요.

`conversation_id`, `previous_response_id` 또는 `auto_previous_response_id`을 사용해 OpenAI 서버에서 대화 상태를 관리하는 경우, 훅은 다음 Responses API 호출을 위해 준비된 페이로드에 적용됩니다. 이 페이로드에는 이전 기록 전체가 재현되는 대신 새 턴의 변경분만 들어 있을 수 있습니다. 서버에서 관리하는 이 이어가기 방식에서는 반환한 항목만 전송된 것으로 표시됩니다.

민감한 데이터를 가리거나, 긴 기록을 잘라내거나, 추가 시스템 지침을 삽입하려면 `run_config`로 실행별 훅을 설정하세요.

## 오류 및 복구 {#errors-and-recovery}

### 반복 실행 시 이벤트 루프 오류 {#event-loop-errors-in-repeated-runs}

실행이 `Event loop is closed` 또는 `bound to a different event loop`로 실패하면 HTTP 클라이언트가 다른 루프에서 사용한 연결을 재사용했을 수 있습니다. 서버는 이미 요청을 처리했을 수 있으므로 재시도하기 전에 결과를 확인하세요.

가능하면 `asyncio.run()`을 한 번 호출하고, 그 루프에서 각 프롬프트에 `await Runner.run(...)`을 사용하세요.

작업자마다 별도의 루프가 필요하다면 각 루프에서 OpenAI 클라이언트를 생성하고 닫으세요. 이 예제에서는 HTTP를 사용하고 환경에서 `OPENAI_API_KEY`를 읽습니다.

```python
import asyncio

from openai import AsyncOpenAI

from agents import Agent, RunConfig, Runner
from agents.models.openai_provider import OpenAIProvider


async def run_batch(prompts):
    async with AsyncOpenAI() as client:
        config = RunConfig(
            model_provider=OpenAIProvider(openai_client=client, use_responses_websocket=False)
        )
        agent = Agent(name="Assistant")
        outputs = []
        for prompt in prompts:
            result = await Runner.run(agent, prompt, run_config=config)
            outputs.append(result.final_output)
        return outputs


if __name__ == "__main__":
    print(asyncio.run(run_batch(["Hello", "Goodbye"])))
```

동기 작업자에서 헬퍼를 호출합니다.

```python
def run_worker(prompt):
    return asyncio.run(run_batch([prompt]))
```

비동기 작업자에서는 `await run_batch(prompts)`을 사용하세요. 스트리밍을 사용할 때는 클라이언트를 닫기 전에 스트림을 끝까지 읽으세요.

`RunConfig.model_provider`는 모델 이름을 해석합니다. `OpenAIResponsesModel` 인스턴스를 전달하려면 `async with` 블록 안에서 생성하고 동일한 클라이언트를 전달하세요. 제공자는 기존 모델의 클라이언트를 교체할 수 없습니다.

### 턴 제한 도달 후 완료된 작업 확인 {#inspect-completed-work-after-a-turn-limit}

모델은 한 턴에서 여러 도구를 요청할 수 있습니다. 에이전트가 답변하기 전에 턴을 모두 소진하더라도 도구 실행은 완료될 수 있습니다. 재시도하기 전에 이미 수행된 작업을 확인하세요. 예를 들어 에이전트가 전송을 확인해 주지 않았더라도 도구가 이미 이메일을 보냈을 수 있습니다.

`MaxTurnsExceeded`을 포착하고 `exc.run_data`의 [실행 세부 정보][agents.exceptions.RunErrorDetails]를 확인하세요. `input` 필드에는 실행에 사용된 입력이 들어 있습니다. `new_items` 목록에는 도구 호출과 결과를 비롯하여 러너가 수집한 항목이 포함됩니다. 이 예제에서는 구성한 `agent`을 사용하고 해당 목록에서 출력을 수집합니다.

```python
from agents import MaxTurnsExceeded, Runner, ToolCallOutputItem

try:
    result = await Runner.run(agent, "Look up the order status.", max_turns=1)
except MaxTurnsExceeded as exc:
    if exc.run_data is None:
        raise
    tool_outputs = [
        item.output for item in exc.run_data.new_items if isinstance(item, ToolCallOutputItem)
    ]
```

[스트리밍 실행](streaming.md)에서는 `result.stream_events()`을 순회하는 `async for` 루프를 감싸 예외를 포착하세요. 예외가 발생한 후 `result.new_items`를 확인할 수도 있습니다. [세션](sessions/index.md)을 사용하는 경우 `await session.get_items()`를 호출하여 세션에 저장된 기록을 읽으세요. 동일한 항목을 세션에 다시 추가하지 마세요.

에이전트가 턴을 모두 소진했을 때 대체 답변을 반환하려면 [`"max_turns"` 오류 핸들러](#error-handlers)를 사용하세요.

### 오류 핸들러 {#error-handlers}

모든 `Runner` 진입점은 오류 유형을 키로 사용하는 딕셔너리인 `error_handlers`을 받습니다. 지원되는 키는 `"max_turns"`, `"model_refusal"`, `"invalid_final_output"`입니다. 해당 오류로 실행을 종료하는 대신 원하는 최종 출력을 반환하려면 이러한 키를 사용하세요.

```python
from agents import (
    Agent,
    RunErrorHandlerInput,
    RunErrorHandlerResult,
    Runner,
)

agent = Agent(name="Assistant", instructions="Be concise.")


def on_max_turns(_data: RunErrorHandlerInput[None]) -> RunErrorHandlerResult:
    return RunErrorHandlerResult(
        final_output="I couldn't finish within the turn limit. Please narrow the request.",
        include_in_history=False,
    )


result = Runner.run_sync(
    agent,
    "Analyze this long transcript",
    max_turns=3,
    error_handlers={"max_turns": on_max_turns},
)
print(result.final_output)
```

모델 메시지가 에이전트의 구조화된 `output_type`에 대한 검증을 통과하지 못하거나 모델이 구조화된 최종 메시지를 반환하지 않을 때는 `"invalid_final_output"`를 사용하세요. 핸들러는 애플리케이션에 맞는 대체 출력을 반환할 수 있으며, SDK는 동일한 `output_type`를 기준으로 이를 검증합니다. 모델 호출을 재시도하거나 도구가 일으킨 부수 효과를 다시 발생시키지는 않습니다. `None`를 반환하면 복구하지 않습니다. 대체 출력이 없으면 내용이 있는 응답의 검증 실패 시 기존과 같이 `ModelBehaviorError`이 발생하며, 빈 구조화 응답은 기존의 다음 턴 동작을 따릅니다.

```python
from pydantic import BaseModel

from agents import Agent, ModelBehaviorError, RunErrorHandlerInput, Runner


class Recipe(BaseModel):
    ingredients: list[str]
    recovered_from_invalid_output: bool = False


def on_invalid_final_output(data: RunErrorHandlerInput[None]) -> Recipe:
    assert isinstance(data.error, ModelBehaviorError)
    return Recipe(ingredients=[], recovered_from_invalid_output=True)


agent = Agent(
    name="Recipe assistant",
    instructions="Return a structured recipe.",
    output_type=Recipe,
)

result = Runner.run_sync(
    agent,
    "Plan tonight's dinner.",
    error_handlers={"invalid_final_output": on_invalid_final_output},
)
print(result.final_output)
```

`RunErrorHandlerResult.include_in_history`의 기본값은 `True`입니다. 최대 턴 수 초과 핸들러에서는 이 기본값을 사용하면 생성한 대체 출력이 대화 기록에 추가되고 구성된 세션에도 저장됩니다. 대체 출력을 호출자에게만 반환하고 결과 기록이나 세션 저장소에는 추가하지 않으려면 `include_in_history=False`를 설정하세요.

모델이 응답을 거부할 때 `ModelRefusalError`로 실행을 종료하는 대신 애플리케이션에 맞는 대체 출력을 반환하려면 `"model_refusal"`을 사용하세요.

```python
from pydantic import BaseModel

from agents import Agent, ModelRefusalError, RunErrorHandlerInput, Runner


class Recipe(BaseModel):
    ingredients: list[str]
    refusal_reason: str | None = None


def on_model_refusal(data: RunErrorHandlerInput[None]) -> Recipe:
    assert isinstance(data.error, ModelRefusalError)
    return Recipe(ingredients=[], refusal_reason=data.error.refusal)


agent = Agent(
    name="Recipe assistant",
    instructions="Return a structured recipe.",
    output_type=Recipe,
)

result = Runner.run_sync(
    agent,
    "Make me something unsafe.",
    error_handlers={"model_refusal": on_model_refusal},
)
print(result.final_output)
```

## 내구성 있는 실행 통합 및 휴먼인더루프 (HITL) {#durable-execution-integrations-and-human-in-the-loop}

도구 승인에 따른 일시 중지 및 재개 패턴은 [휴먼인더루프 (HITL) 가이드](human_in_the_loop.md)부터 참조하세요. 아래 통합은 실행이 장시간 대기하거나 재시도 또는 프로세스 재시작을 거쳐야 할 때 내구성 있는 오케스트레이션을 지원합니다.

### Apache Airflow {#apache-airflow}

Agents SDK의 [Apache Airflow](https://airflow.apache.org/) 통합을 사용하면 에이전트를 Airflow 태스크로 실행할 수 있습니다. 에이전트는 Airflow 연결을 통해 데이터 웨어하우스를 쿼리하고 스토리지 버킷에서 파일을 읽을 수 있습니다. 재시도 시 태스크는 완료된 모델 호출과 함수 도구 호출의 결과를 재사용할 수 있습니다. 승인이 필요한 도구 호출은 Airflow UI에서 검토할 수 있습니다. 설정 방법과 지원 버전은 [Airflow 통합 가이드](https://airflow.apache.org/docs/apache-airflow-providers-common-ai/stable/frameworks/openai_agents.html)를 참조하세요.

### Dapr {#dapr}

Agents SDK의 [Dapr](https://dapr.io) Diagrid 통합을 사용하면 장애에서 자동으로 복구하고 휴먼인더루프 (HITL) 워크플로를 지원하는, 내구성 있는 장기 실행 에이전트를 실행할 수 있습니다. Dapr는 특정 공급업체에 종속되지 않는 [CNCF](https://www.cncf.io)가 아닌 [CNCF](https://cncf.io) 워크플로 오케스트레이터입니다. [Dapr 및 OpenAI 에이전트 시작하기](https://docs.diagrid.io/getting-started/quickstarts/ai-agents/?agentframework=openai)를 참조하세요.

### Temporal {#temporal}

Agents SDK의 [Temporal](https://temporal.io/) 통합을 사용하면 휴먼인더루프 (HITL) 태스크를 포함하는, 내구성 있는 장기 실행 워크플로를 실행할 수 있습니다. [이 동영상](https://www.youtube.com/watch?v=fFBZqzT4DD8)에서 Temporal과 Agents SDK로 장기 실행 태스크를 완료하는 데모를 보거나 [문서](https://github.com/temporalio/sdk-python/tree/main/temporalio/contrib/openai_agents)를 참조하세요. 

### Restate {#restate}

Agents SDK의 [Restate](https://restate.dev/) 통합을 사용하면 사람의 승인, 핸드오프, 세션 관리를 비롯하여 가볍고 내구성 있는 오케스트레이션을 구현할 수 있습니다. 이 통합은 단일 바이너리로 제공되는 Restate 런타임을 의존성으로 요구하며, 에이전트를 프로세스나 컨테이너 또는 서버리스 함수로 실행할 수 있습니다. 자세한 내용은 [개요](https://www.restate.dev/blog/durable-orchestration-for-ai-agents-with-restate-and-openai-sdk) 또는 [문서](https://docs.restate.dev/ai)를 참조하세요.

### DBOS {#dbos}

Agents SDK의 [DBOS](https://dbos.dev/) 통합을 사용하면 장애가 발생하거나 프로세스가 다시 시작되어도 진행 상태가 보존되는 안정적인 에이전트를 실행할 수 있습니다. 장기 실행 워크플로, 휴먼인더루프 (HITL), 핸드오프 및 세션 관리를 지원합니다. 동기 및 비동기 메서드를 모두 지원합니다. 이 통합에는 SQLite 또는 Postgres 데이터베이스만 필요합니다. 자세한 내용은 통합 [리포지토리](https://github.com/dbos-inc/dbos-openai-agents)와 [문서](https://docs.dbos.dev/integrations/openai-agents)를 참조하세요.

## 예외 {#exceptions}

SDK는 특정 상황에서 예외를 발생시킵니다. 전체 목록은 [`agents.exceptions`][]에서 확인할 수 있습니다. 주요 예외는 다음과 같습니다.

-   [`AgentsException`][agents.exceptions.AgentsException]: SDK에서 발생하는 모든 예외의 기본 클래스입니다. 더 구체적인 예외가 모두 상속하는 공통 유형입니다.
-   [`MaxTurnsExceeded`][agents.exceptions.MaxTurnsExceeded]: 에이전트 실행이 `Runner.run`, `Runner.run_sync` 또는 `Runner.run_streamed` 메서드에 전달한 `max_turns` 제한을 초과하면 이 예외가 발생합니다. 지정된 에이전트 루프 턴 수(LLM 호출 수) 안에 에이전트가 작업을 완료하지 못했음을 나타냅니다. 제한을 해제하려면 `max_turns=None`를 설정하세요.
-   [`ModelTimeoutError`][agents.exceptions.ModelTimeoutError]: 모델 호출 시도가 [`ModelSettings.timeout`][agents.model_settings.ModelSettings.timeout]을 초과하면 이 예외가 발생합니다. 적용 범위와 재시도 동작은 [모델 호출 시간 초과](models/index.md#model-call-timeouts)를 참조하세요.
-   [`ModelBehaviorError`][agents.exceptions.ModelBehaviorError]: 기반 모델(LLM)이 예상치 못하거나 유효하지 않은 출력을 생성하면 이 예외가 발생합니다. 다음과 같은 경우가 포함됩니다.
    -   잘못된 JSON 형식: 모델이 도구 호출 또는 직접 출력에 잘못된 JSON 구조를 제공하는 경우입니다. 특히 특정 `output_type`을 정의했을 때 발생할 수 있습니다.
    -   예기치 않은 도구 관련 실패: 모델이 도구를 예상대로 사용하지 못하는 경우
    -   비스트리밍 Responses 호출 실패 또는 미완료: 반환된 응답의 최종 상태가 `failed` 또는 `incomplete`이면 `OpenAIResponsesModel` 및 `AnyLLMModel`의 Responses 경로에서 이 예외를 발생시킵니다. 이 예외는 최종 상태를 명시하며, 확인할 수 있는 오류 또는 미완료 세부 정보를 응답에서 가져와 포함합니다.
-   [`ToolTimeoutError`][agents.exceptions.ToolTimeoutError]: 함수 도구 호출이 설정된 제한 시간을 초과하고 해당 도구가 `timeout_behavior="raise_exception"`를 사용하는 경우 이 예외가 발생합니다.
-   [`UserError`][agents.exceptions.UserError]: SDK를 사용하는 코드를 작성할 때 실수하면 이 예외가 발생합니다. 일반적으로 잘못된 코드 구현, 유효하지 않은 구성 또는 SDK API의 잘못된 사용으로 인해 발생합니다.
-   [`InputGuardrailTripwireTriggered`][agents.exceptions.InputGuardrailTripwireTriggered], [`OutputGuardrailTripwireTriggered`][agents.exceptions.OutputGuardrailTripwireTriggered]: 입력 가드레일의 조건이 충족되면 `InputGuardrailTripwireTriggered`이, 출력 가드레일의 조건이 충족되면 `OutputGuardrailTripwireTriggered`가 발생합니다. 입력 가드레일은 수신한 메시지를 처리하기 전에 검사하고, 출력 가드레일은 에이전트의 최종 응답을 전달하기 전에 검사합니다.