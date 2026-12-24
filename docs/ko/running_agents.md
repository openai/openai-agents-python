---
search:
  exclude: true
---
# 에이전트 실행

[`Runner`][agents.run.Runner] 클래스를 사용해 에이전트를 실행할 수 있습니다. 실행 방법은 세 가지입니다.

1. [`Runner.run()`][agents.run.Runner.run]은 비동기로 실행되며 [`RunResult`][agents.result.RunResult]를 반환합니다.
2. [`Runner.run_sync()`][agents.run.Runner.run_sync]은 내부적으로 `.run()`를 실행하는 동기 메서드입니다.
3. [`Runner.run_streamed()`][agents.run.Runner.run_streamed]은 비동기로 실행되며 [`RunResultStreaming`][agents.result.RunResultStreaming]을 반환합니다. LLM을 스트리밍 모드로 호출하고, 이벤트를 수신하는 즉시 전달합니다.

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

## 러너의 수명 주기 및 구성 {#runner-lifecycle-and-configuration}

### 에이전트 루프 {#the-agent-loop}

위의 세 `Runner` 메서드 중 하나를 호출할 때는 시작 에이전트와 입력을 전달합니다. 입력에는 다음을 사용할 수 있습니다.

-   문자열(사용자 메시지로 처리)
-   OpenAI Responses API 형식의 입력 항목 목록
-   일시 중지되었거나 `cancel(mode="after_turn")`로 중단된 실행을 재개할 때 사용하는 [`RunState`][agents.run_state.RunState]. 이 상태에는 [재개 후 첫 모델 호출에 사용할 입력](results.md#add-input-before-resuming)도 미리 담아 둘 수 있습니다.

기본적으로 러너는 현재 에이전트의 모델을 호출하고, 응답에 따라 다음 작업을 결정합니다.

| 모델 응답 | 러너의 동작 |
| --- | --- |
| 최종 답변 | 출력 가드레일을 확인하고 [결과](results.md#final-output)를 반환합니다. |
| 핸드오프 | 핸드오프를 받은 에이전트로 전환하고 해당 에이전트의 모델을 호출합니다. |
| 도구 호출 | 도구를 호출하거나 [승인](human_in_the_loop.md)을 기다리며 일시 중지합니다. 기본적으로 러너는 도구 실행 결과를 모델에 다시 전달합니다. |
| `end_turn=False`을 사용한 진행 상황 업데이트 | 모델을 다시 호출합니다. [지속적 추론](#persistent-reasoning)을 사용하면 모델이 도구 호출이 없는 메시지를 보낸 뒤에도 작업을 계속할 수 있습니다. |
| 체크포인트 | 실행을 일시 중지하고 [저장했다가 나중에 실행을 재개하는 데 사용할 수 있는 결과](#resume-in-another-process)를 반환합니다. 예를 들어 모델이 추론 제한 시간에 도달하면 이렇게 동작합니다. |

한 턴을 더 진행하면 `max_turns`을 초과하는 경우, 러너는 기본적으로 [`MaxTurnsExceeded`][agents.exceptions.MaxTurnsExceeded] 예외를 발생시킵니다. [완료된 작업을 확인](#inspect-completed-work-after-a-turn-limit)하거나 `max_turns=None`을 전달해 이 제한을 해제할 수 있습니다.

### 스트리밍 {#streaming}

스트리밍을 사용하면 LLM이 실행되는 동안 스트리밍 이벤트도 받을 수 있습니다. 스트림이 끝나면 [`RunResultStreaming`][agents.result.RunResultStreaming]에 새로 생성된 모든 출력을 포함한 전체 실행 정보가 담깁니다. 스트리밍 이벤트를 받으려면 `.stream_events()`를 호출하면 됩니다. 자세한 내용은 [스트리밍 가이드](streaming.md)를 참조하세요.

#### Responses WebSocket 전송 방식(선택 사항인 헬퍼) {#responses-websocket-transport-optional-helper}

OpenAI Responses WebSocket 전송 방식을 활성화해도 기존 `Runner` API를 그대로 사용할 수 있습니다. 연결을 재사용하려면 WebSocket 세션 헬퍼를 사용하는 것이 좋지만, 필수는 아닙니다.

이는 WebSocket을 전송 방식으로 사용하는 Responses API이며, [Realtime API](realtime/guide.md)가 아닙니다.

전송 방식 선택 규칙과 구체적인 모델 객체 또는 사용자 지정 공급자를 사용할 때의 주의 사항은 [모델](models/index.md#responses-websocket-transport)을 참조하세요.

##### 패턴 1: 세션 헬퍼 없이 사용(지원됨) {#pattern-1-no-session-helper-works}

WebSocket 전송 방식만 필요하고 SDK에서 공유 공급자나 세션을 관리할 필요가 없다면 이 패턴을 사용하세요.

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

이 패턴은 한 번만 실행할 때 적합합니다. `Runner.run()` / `Runner.run_streamed()`을 반복해서 호출하면 동일한 `RunConfig` 또는 공급자 인스턴스를 직접 재사용하지 않는 한 실행할 때마다 다시 연결할 수 있습니다.

러너는 `run_config`이 생략되거나 `dict` 기반 구성에서 `model_provider`가 생략된 경우에만 모델 공급자를 소유합니다. 러너는 암시적으로 생성한 공급자를 비스트리밍 실행이 반환된 후 또는 스트리밍 실행이 마무리된 후 닫습니다. 오류가 발생하거나 실행이 취소된 경우에도 마찬가지입니다. `RunConfig` 인스턴스 또는 `model_provider`를 포함하는 `dict`를 전달하면 애플리케이션이 해당 공급자를 소유합니다. 러너는 공급자를 재사용할 수 있도록 열린 상태로 두므로, 애플리케이션에서 최종적으로 해당 공급자의 `aclose()` 메서드를 호출해야 합니다.

##### 패턴 2: `responses_websocket_session()` 사용(여러 턴에서 재사용할 때 권장) {#pattern-2-use-responses_websocket_session-recommended-for-multi-turn-reuse}

여러 실행에서 WebSocket을 지원하는 공급자와 `RunConfig`를 공유하려면 [`responses_websocket_session()`][agents.responses_websocket_session]을 사용하세요. 동일한 `run_config`을 상속하는 중첩된 에이전트 도구 호출도 여기에 포함됩니다.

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

컨텍스트를 종료하기 전에 스트리밍 결과를 끝까지 소비하세요. WebSocket 요청이 처리 중인 상태에서 컨텍스트를 종료하면 공유 연결이 강제로 닫힐 수 있습니다.

서비스는 각 WebSocket 연결에서 한 번에 하나의 응답만 처리하며, 연결 지속 시간은 최대 60분입니다. 헬퍼는 연결을 재사용하지만 이러한 제약을 없애지는 않습니다. 다시 연결한 후에는 `store=False` 및 ZDR 흐름에서 캐시되지 않은 `previous_response_id`를 복구할 수 없습니다. 전체 입력 컨텍스트로 새 체인을 시작하거나 로컬에서 관리하는 세션 상태를 바탕으로 체인을 재구성하세요. 복구 동작에 대한 자세한 내용은 [Responses WebSocket 전송 방식 참고 사항](models/index.md#responses-websocket-transport)을 참조하세요.

추론 시간이 긴 턴에서 WebSocket keepalive 타임아웃이 발생하면 `ping_timeout` 값을 늘리거나 `ping_timeout=None`를 설정해 하트비트 타임아웃을 비활성화하세요. WebSocket의 낮은 지연 시간보다 안정성이 중요한 실행에는 HTTP/SSE 전송 방식을 사용하세요.

### 실행 설정 {#run-config}

`run_config` 매개변수를 사용하면 에이전트 실행에 적용할 전역 설정을 지정할 수 있습니다.

#### 주요 실행 설정 카테고리 {#common-run-config-categories}

`RunConfig`을 사용하면 각 에이전트 정의를 변경하지 않고도 한 번의 실행에 한해 동작을 재정의할 수 있습니다.

##### 모델, 제공자 및 세션 기본값 {#model-provider-and-session-defaults}

-   [`model`][agents.run.RunConfig.model]: 각 에이전트에 설정된 `model`과 관계없이 사용할 전역 LLM 모델을 지정할 수 있습니다.
-   [`model_provider`][agents.run.RunConfig.model_provider]: 모델 이름을 조회하는 데 사용할 모델 제공자입니다. 기본값은 OpenAI입니다.
-   [`model_settings`][agents.run.RunConfig.model_settings]: 에이전트별 설정을 재정의합니다. 예를 들어 전역 `temperature` 또는 `top_p`를 설정할 수 있습니다.
-   [`session_settings`][agents.run.RunConfig.session_settings]: 실행 중에 기록을 가져올 때 세션 수준의 기본값(예: `SessionSettings(limit=...)`)을 재정의합니다.
-   [`session_input_callback`][agents.run.RunConfig.session_input_callback]: 세션을 사용할 때 각 `Runner` 실행 전에 새 사용자 입력을 세션 기록과 병합하는 방식을 지정합니다. 콜백은 동기 또는 비동기 방식으로 동작할 수 있습니다.

##### 가드레일, 핸드오프 및 모델 입력 조정 {#guardrails-handoffs-and-model-input-shaping}

-   [`input_queue`][agents.run.RunConfig.input_queue]을 사용하면 사용자가 [후속 입력을 추가하거나 진행 중인 실행을 바로잡을 수 있습니다](#send-input-to-an-active-run).
-   [`input_guardrails`][agents.run.RunConfig.input_guardrails], [`output_guardrails`][agents.run.RunConfig.output_guardrails]: 모든 실행에 적용할 입력 또는 출력 가드레일 목록
-   [`run_handoff_input_guardrails`][agents.run.RunConfig.run_handoff_input_guardrails] (기본값 `False`): 각 핸드오프가 끝나면 대상 에이전트의 첫 모델 호출 전에 해당 에이전트의 입력 가드레일 처리가 완료될 때까지 기다립니다. 기록 및 실행 재개에 관한 요구 사항은 [핸드오프 이후의 입력 가드레일](guardrails.md#input-guardrails-after-a-handoff)을 참조하세요.
-   [`handoff_input_filter`][agents.run.RunConfig.handoff_input_filter]: 자체 입력 필터가 없는 모든 핸드오프에 적용할 전역 입력 필터입니다. 입력 필터를 사용하면 다음 에이전트에 전달할 입력을 편집할 수 있습니다. 자세한 내용은 [`Handoff.input_filter`][agents.handoffs.Handoff.input_filter] 문서를 참조하세요.
-   [`nest_handoff_history`][agents.run.RunConfig.nest_handoff_history]: 활성화해서 사용할 수 있는 베타 기능입니다. 다음 에이전트를 호출하기 전에 요약할 수 있는 기록을 순서가 유지된 어시스턴트 요약 구간으로 압축하고, 손실 없이 보존해야 하는 메시지 항목은 원래 위치에 그대로 둡니다. 중첩 핸드오프 기능을 안정화하는 동안에는 기본적으로 비활성화됩니다. 활성화하려면 `True`으로 설정하고, 가공하지 않은 대화 기록을 그대로 전달하려면 `False`으로 두세요. 세션, `RunState`, `RunResult.to_input_list()`은 SDK 기본 중첩 기록에 이미 포함된 동일한 메시지 항목을 다시 추가하지 않으면서도, 내용이 같지만 별개인 메시지는 보존합니다. 모든 [Runner 메서드][agents.run.Runner]는 `RunConfig`을 전달하지 않으면 자동으로 생성하므로 빠른 시작 가이드와 코드 예제에서는 이 기능이 기본적으로 꺼진 상태로 유지됩니다. 명시적으로 지정한 [`Handoff.input_filter`][agents.handoffs.Handoff.input_filter] 콜백은 계속해서 이 설정보다 우선합니다. 개별 핸드오프에서는 [`Handoff.nest_handoff_history`][agents.handoffs.Handoff.nest_handoff_history]을 통해 이 설정을 재정의할 수 있습니다.
-   [`handoff_history_mapper`][agents.run.RunConfig.handoff_history_mapper]: `nest_handoff_history`을 활성화할 때 정규화된 대화 기록(기존 기록 + 핸드오프 항목)을 받는 선택적 호출 가능 객체입니다. 다음 에이전트에 전달할 입력 항목 목록을 정확히 반환해야 합니다. 전체 핸드오프 필터를 작성하지 않고도 기본으로 제공되는 순서가 유지된 요약 구간을 이 목록으로 대체할 수 있습니다.
-   [`call_model_input_filter`][agents.run.RunConfig.call_model_input_filter]: 모델 호출 직전에 준비가 완료된 모델 입력(instructions 및 입력 항목)을 편집하는 훅입니다. 예를 들어 기록을 줄이거나 시스템 프롬프트를 삽입할 수 있습니다.
-   [`reasoning_item_id_policy`][agents.run.RunConfig.reasoning_item_id_policy]: 러너가 이전 출력을 다음 턴의 모델 입력으로 변환할 때 추론 항목 ID를 유지할지 생략할지 제어합니다.

##### 트레이싱 및 관측 가능성 {#tracing-and-observability}

-   [`tracing_disabled`][agents.run.RunConfig.tracing_disabled]: 전체 실행에서 [트레이싱](tracing.md)을 비활성화할 수 있습니다.
-   [`tracing`][agents.run.RunConfig.tracing]: [`TracingConfig`][agents.tracing.TracingConfig]를 전달하여 실행별 트레이싱 API 키와 같은 트레이스 내보내기 설정을 재정의할 수 있습니다.
-   [`trace_include_sensitive_data`][agents.run.RunConfig.trace_include_sensitive_data]: LLM 및 도구 호출의 입력과 출력 등 민감할 수 있는 데이터를 트레이스에 포함할지 설정합니다.
-   [`workflow_name`][agents.run.RunConfig.workflow_name], [`trace_id`][agents.run.RunConfig.trace_id], [`group_id`][agents.run.RunConfig.group_id]: 실행의 트레이싱 워크플로 이름, 트레이스 ID, 트레이스 그룹 ID를 설정합니다. 적어도 `workflow_name`은 설정하는 것이 좋습니다. 그룹 ID는 여러 실행의 트레이스를 연결할 수 있는 선택적 필드입니다.
-   [`trace_metadata`][agents.run.RunConfig.trace_metadata]: 모든 트레이스에 포함할 메타데이터

##### 도구 실행, 승인 및 오류 처리 {#tool-execution-approval-and-tool-error-behavior}

-   [`tool_execution`][agents.run.RunConfig.tool_execution]: 동시에 실행할 수 있는 로컬 함수 도구 호출 수를 제한하는 등, 로컬 도구 호출에 대한 SDK 측 실행 동작을 설정합니다.
-   [`tool_not_found_behavior`][agents.run.RunConfig.tool_not_found_behavior]: 모델이 생성한 함수 도구 호출의 도구 이름이 현재 에이전트에서 사용할 수 있는 어떤 함수 도구와도 일치하지 않을 때 러너의 처리 방식을 설정합니다. 기본적으로 `ModelBehaviorError`을 발생시키며, 옵션을 활성화하면 대신 모델이 볼 수 있는 오류 출력을 반환합니다.
-   [`tool_name_collision_policy`][agents.run.RunConfig.tool_name_collision_policy]: 네임스페이스가 없는 함수 도구와 핸드오프의 이름이 충돌할 때 러너의 처리 방식을 설정합니다. 기본값인 `"warn"`는 해결 방법을 안내하는 경고를 기록하고 현재 호출 대상으로 선택된 항목만 노출합니다. `"error"`은 모델을 호출하기 전에 `UserError`을 발생시킵니다. 네임스페이스가 있는 도구와 지연 로딩 도구에 대한 엄격한 검증은 그대로 유지됩니다.
-   [`tool_error_formatter`][agents.run.RunConfig.tool_error_formatter]: 승인 요청 거절이나 옵션을 활성화했을 때 반환되는 도구를 찾을 수 없다는 오류 출력 등, 모델에 표시되는 도구 오류 메시지를 맞춤 설정합니다.

중첩 핸드오프는 옵션을 활성화하여 사용할 수 있는 베타 기능입니다. `RunConfig(nest_handoff_history=True)`을 전달하여 대화 기록의 순서를 유지하는 압축을 활성화하거나, `handoff(..., nest_handoff_history=True)`를 설정하여 특정 핸드오프에만 적용할 수 있습니다. 기본 제공 매퍼는 전체 대화 기록을 하나의 메시지로 압축하는 대신, 내용 손실 없이 보존되는 메시지 항목의 앞뒤에 생성된 어시스턴트 요약 구간을 배치합니다. 가공되지 않은 대화 기록을 유지하려면(기본 동작) 플래그를 설정하지 않거나, 원하는 방식 그대로 대화를 전달하는 `handoff_input_filter`(또는 `handoff_history_mapper`)를 제공하세요. 사용자 지정 매퍼를 작성하지 않고 생성된 요약 구간을 감싸는 텍스트를 변경하려면 [`set_conversation_history_wrappers`][agents.handoffs.set_conversation_history_wrappers]을 호출하세요(기본값을 복원하려면 [`reset_conversation_history_wrappers`][agents.handoffs.reset_conversation_history_wrappers]을 호출하세요).

#### 실행 구성 세부 정보 {#run-config-details}

##### `tool_execution` {#tool_execution}

한 번의 실행에서 로컬 함수 도구의 동시 실행 수를 제한하는 등 로컬 함수 도구에 대한 SDK 측 동작을 구성하려면 `tool_execution`을 사용합니다.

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

`max_function_tool_concurrency=None`은 기본 동작을 유지합니다. 모델이 한 턴에서 여러 함수 도구 호출을 내보내면 SDK는 그중 로컬 함수 도구 호출을 모두 시작합니다. 이 로컬 함수 도구 호출 중 동시에 실행할 수 있는 최대 개수를 제한하려면 정수 값을 설정합니다.

이 설정은 제공업체 측의 [`ModelSettings.parallel_tool_calls`][agents.model_settings.ModelSettings.parallel_tool_calls]와는 별개입니다. `parallel_tool_calls`은 모델이 한 응답에서 여러 도구 호출을 내보낼 수 있는지를 제어합니다. `tool_execution.max_function_tool_concurrency`는 모델이 호출을 내보낸 후 SDK가 로컬 함수 도구 호출을 실행하는 방식을 제어합니다.

`pre_approval_tool_input_guardrails=False`는 기본 승인 절차를 유지합니다. 함수 도구에 승인이 필요하면 실행이 먼저 일시 중지되며, 도구 입력 가드레일은 승인 후 실행 직전에만 적용됩니다. 승인 대기 인터럽션(중단 처리)이 발생하기 전에 함수 도구 입력 가드레일을 적용하려면 이 값을 `True`으로 설정합니다. 승인 전 검사를 통과한 호출에도 승인 후 동일한 입력 가드레일이 다시 적용되므로, 시점에 따라 결과가 달라질 수 있는 검사도 실행 전에 다시 이루어집니다.

##### `tool_not_found_behavior` {#tool_not_found_behavior}

기본적으로 모델이 현재 에이전트에서 사용할 수 있는 어떤 함수 도구와도 일치하지 않는 함수 도구 호출을 생성하면, 러너는 `ModelBehaviorError`을 발생시킵니다.

이 오류가 발생해도 실행을 계속할 수 있게 하려면 `tool_not_found_behavior="return_error_to_model"`를 설정합니다. 이 모드에서 SDK는 이름을 확인할 수 없는 도구 호출에 대해 `function_call_output`을 추가하고 모델을 다시 실행합니다. 그러면 모델은 사용 가능한 도구를 선택하거나 해당 도구를 사용하지 않고 답변할 수 있습니다.

```python
from agents import Agent, RunConfig, Runner

agent = Agent(name="Assistant", tools=[...])

result = await Runner.run(
    agent,
    "Handle this request with the available tools.",
    run_config=RunConfig(tool_not_found_behavior="return_error_to_model"),
)
```

현재 이 옵션은 이름으로 도구를 찾지 못한 함수 도구 호출에만 적용됩니다. 그 외의 잘못된 도구 페이로드는 기존 오류 처리 방식을 따릅니다.

##### `tool_error_formatter` {#tool_error_formatter}

SDK에서 모델에 표시할 도구 오류 출력을 생성할 때, `tool_error_formatter`를 사용해 모델에 반환되는 메시지를 맞춤 설정할 수 있습니다.

포매터는 다음 필드가 포함된 [`ToolErrorFormatterArgs`][agents.run_config.ToolErrorFormatterArgs]를 받습니다.

- `kind`: 오류 카테고리(예: `"approval_rejected"` 또는 `"tool_not_found"`)
- `tool_type`: 도구 런타임(`"function"`, `"computer"`, `"shell"`, `"apply_patch"` 또는 `"custom"`)
- `tool_name`: 도구 이름
- `call_id`: 도구 호출 ID
- `default_message`: 모델에 표시되는 SDK 기본 메시지
- `run_context`: 현재 실행 컨텍스트 래퍼

메시지를 대체하려면 문자열을 반환하고, SDK 기본 메시지를 사용하려면 `None`을 반환합니다.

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

`reasoning_item_id_policy`는 러너가 이전 기록을 이어서 사용할 때(예: `RunResult.to_input_list()`을 사용하거나 세션 기반 실행을 할 때) 추론 항목을 다음 턴의 모델 입력으로 변환하는 방식을 제어합니다.

- `None` 또는 `"preserve"`(기본값): 추론 항목 ID 유지
- `"omit"`: 생성된 다음 턴 입력에서 추론 항목 ID 제거

`"omit"`는 주로 추론 항목에 `id`가 포함되어 있지만 필수 후속 항목(예: `Item 'rs_...' of type 'reasoning' was provided without its required following item.`)이 빠진 채 전송되어 발생하는 유형의 Responses API 400 오류를 완화할 때 선택적으로 사용합니다.

여러 턴에 걸친 에이전트 실행에서 SDK가 이전 출력을 바탕으로 후속 입력을 구성할 때(세션 영속화, 서버에서 관리하는 대화 델타, 스트리밍 및 비스트리밍 후속 턴, 실행 재개 경로 포함), 추론 항목 ID는 유지되지만 공급자가 해당 ID와 그에 대응하는 후속 항목이 함께 전달되도록 요구하는 경우 이런 오류가 발생할 수 있습니다.

`reasoning_item_id_policy="omit"`을 설정하면 추론 내용은 유지하면서 추론 항목의 `id`을 제거합니다. 이렇게 하면 SDK가 생성한 후속 입력이 해당 API 제약 조건을 위반하지 않습니다.

적용 범위:

-   이 정책은 SDK가 후속 입력을 구성할 때 생성하거나 전달하는 추론 항목에만 영향을 줍니다.
-   사용자가 제공한 초기 입력 항목은 수정하지 않습니다.
-   이 정책이 적용된 후에도 `call_model_input_filter`를 사용해 추론 ID를 의도적으로 다시 포함할 수 있습니다.

## 지속적 추론 {#persistent-reasoning}

여러 번 시도해야 할 수 있는 작업에는 [지속적 추론](https://developers.openai.com/api/docs/guides/persistent-reasoning)을 사용하세요. [에이전트 루프](#the-agent-loop)를 사용하면 모델이 도구를 반복해서 호출할 수 있습니다. 지속적 추론을 사용하면 모델이 여러 호출에 걸쳐 시간을 관리할 수 있습니다. 에이전트가 각 변경 사항을 확인할 방법을 제공하고, 언제 작업을 중단해야 하는지 알려 주세요.

| 작업 | 에이전트의 작업 확인 방법 |
| --- | --- |
| API 클라이언트 마이그레이션 | 패키지를 하나씩 업데이트합니다. 해당 패키지의 테스트를 실행한 다음, 전체 테스트 스위트를 실행해 여전히 이전 API를 사용하는 호출 코드를 찾습니다. |
| 결제 버그 수정 | 테스트 사이트에서 오류를 재현합니다. 수정할 때마다 데스크톱 브라우저와 모바일 브라우저에서 결제를 다시 시도합니다. |
| 두 보고서 대조 | ID를 기준으로 레코드를 대조하고 차이가 나는 이유를 조사한 뒤, 여전히 일치하지 않는 항목을 나열합니다. |

시간이 다 되면 러너가 **체크포인트**를 반환할 수 있습니다. 완료되지 않은 실행을 저장해 두면 처음부터 다시 시작하지 않고 에이전트에 시간을 더 줄 수 있습니다. 특정 시각에 알림만 필요하다면 [대기를 예약](human_in_the_loop.md#resume-a-run-on-a-timer)하세요.

지속적 추론은 Responses API에서 베타로 제공됩니다. 예제를 실행하기 전에 [API 키를 설정](quickstart.md#set-an-openai-api-key)하고 [`OPENAI_DEFAULT_MODEL`](models/index.md#default-model)을 `gpt-6.3-astra`과 같은 지원 모델로 설정하세요. Python 클라이언트는 `openai` 3.67.0 버전이나 `ResponseReasoningDeadline`이 포함된 다른 버전을 사용하세요.

`reasoning.experimental.persistent.deadline`를 유일하게 지원되는 값인 `"24h"`로 설정하세요. `reasoning.effort`은 설정하지 마세요. SDK는 호스티드 도구인 `clock`을 추가하고 후속 호출에 사용할 암호화된 추론을 요청합니다. [함께 사용할 수 있는 설정](models/index.md#reasoning-deadlines)을 확인하세요.

### API 클라이언트 마이그레이션 {#migrate-an-api-client}

내보내기 작업은 사용자 목록을 가져오기 위해 `fetch()`을 호출합니다. API가 변경된 후 `fetch()`는 `items`과 `next_cursor`이라는 두 키를 가진 딕셔너리를 반환합니다. 기존 코드는 이제 딕셔너리의 키를 순회하므로 `user["id"]`에서 `TypeError`이 발생합니다.

스크립트는 두 가지 회귀 테스트를 실행하고 실패 결과를 에이전트에 전달합니다. 에이전트는 수정할 때마다 `run_tests` [함수 도구](tools.md#function-tools)를 호출할 수 있습니다. 이 예제의 두 번째 테스트는 오류 없이 사용자를 누락하는 수정안을 찾아냅니다.

| `export_ids`의 동작 | 한 페이지 | 두 페이지 |
| --- | --- | --- |
| `fetch()`을 순회합니다. | `TypeError` | `TypeError` |
| `fetch()["items"]`를 읽습니다. | 통과 | `[101]`을 반환합니다(기댓값: `[101, 102]`). |
| `next_cursor`를 `fetch()`에 전달하는 작업을 커서가 `None`이 될 때까지 반복합니다. | 통과 | 통과 |

에이전트는 첫 시도에서 두 실패를 모두 해결할 수도 있습니다. 두 번째 테스트가 실패한 뒤 러너가 체크포인트를 반환하면, 저장된 실행에는 제안된 코드와 테스트 보고서가 포함됩니다. 에이전트는 이 두 가지를 바탕으로 다음에 무엇을 수정할지 결정할 수 있습니다.

Docker를 시작하고 [Docker 지원](sandbox/clients.md#local-clients)을 포함하여 SDK를 설치합니다. 도구는 네트워킹이 비활성화된 새 컨테이너에서 각 버전을 테스트합니다. 샘플 데이터를 사용하며 프로젝트 파일은 변경하지 않습니다.

```bash
pip install "openai-agents[docker]"
docker pull python:3.14-slim
```

다음 헬퍼를 `export_tests.py`로 저장합니다. 이 헬퍼는 함수의 각 버전을 출력하고 테스트 보고서를 에이전트에 전달합니다. 코드가 같은 페이지를 계속 가져오면 도구는 10초 후 타임아웃을 보고할 수 있습니다. 에이전트는 동일한 추론 제한 시간 내에 다른 수정을 시도할 수 있습니다.

??? example "테스트 헬퍼 및 회귀 테스트(export_tests.py)"

    ```python
    from contextlib import closing

    from docker import from_env  # type: ignore[import-untyped]

    from agents.sandbox import ExecTimeoutError, Manifest
    from agents.sandbox.entries import File
    from agents.sandbox.sandboxes.docker import DockerSandboxClient, DockerSandboxClientOptions

    original = """def export_ids(fetch):
        return [user["id"] for user in fetch()]
    """

    tests = """import unittest
    from export import export_ids


    class ExportTests(unittest.TestCase):
        def test_one_page(self):
            def fetch(cursor=None):
                return {"items": [{"id": 101}], "next_cursor": None}

            self.assertEqual(export_ids(fetch), [101])

        def test_two_pages(self):
            pages = {
                None: {"items": [{"id": 101}], "next_cursor": "abc"},
                "abc": {"items": [{"id": 102}], "next_cursor": None},
            }
            self.assertEqual(export_ids(lambda cursor=None: pages[cursor]), [101, 102])
    """


    async def run_tests(source: str) -> str:
        """Run both tests against the complete source of export.py."""
        manifest = Manifest(
            entries={
                "export.py": File(content=source.encode()),
                "test_export.py": File(content=tests.encode()),
            }
        )
        with closing(from_env()) as docker:
            client = DockerSandboxClient(docker)
            session = await client.create(
                manifest=manifest,
                options=DockerSandboxClientOptions(image="python:3.14-slim", network_mode="none"),
            )
            try:
                async with session:
                    try:
                        result = await session.exec("python -m unittest -v", timeout=10)
                    except ExecTimeoutError:
                        report = "Tests timed out after 10 seconds. Check that the cursor advances."
                    else:
                        output = result.stderr.decode(errors="replace")
                        report = f"Exit code {result.exit_code}\n{output}"
            finally:
                await client.delete(session)
        print(source, report, sep="\n")
        return report
    ```

### 실행 시작 및 제한 시간 1회 연장 {#start-a-run-and-renew-the-deadline-once}

이 예제는 몇 턴 안에 완료될 수 있습니다. 여러 패키지에 걸친 마이그레이션에는 더 많은 시간이 필요할 수 있습니다. 24시간의 제한 시간에는 도구 응답을 기다리는 시간도 포함됩니다. 진행 중인 단계는 제한 시간이 지난 뒤에도 완료될 수 있습니다. 클라이언트나 프록시의 설정 또는 [모델 호출 타임아웃](models/index.md#model-call-timeouts)으로 인해 요청이 더 일찍 종료될 수 있습니다.

모델이 진행 상황만 보고하더라도 각 턴은 `max_turns`(기본값 10) 한도에 포함됩니다. 제한 시간을 연장해도 기존 턴 수와 한도는 그대로 유지됩니다. 실행 시간이 길어지면 비용이 늘어날 수 있습니다.

이 스크립트를 `migration.py`로 저장하고 `export_tests.py`과 같은 디렉터리에 둡니다. 이 스크립트는 모델 턴을 총 12회까지 허용하며 제한 시간은 최대 한 번 연장할 수 있습니다. 체크포인트는 메모리에 보관합니다.

```python
import asyncio

from export_tests import original, run_tests

from agents import Agent, ModelSettings, OpenAIResponsesModel, Runner, RunState
from agents.decorators import tool


async def migration_task() -> str:
    failures = await run_tests(original)
    return f"""Migrate export_ids(fetch) to the new API. fetch(cursor=None) returns
a page with items and next_cursor. Keep every user ID in the original order.
Call run_tests with the full source after each edit. Use the failures to guide
your next change. When both tests pass, summarize the fix. If you get stuck,
report the remaining failure.

Original export.py:
{original}
Test results:
{failures}"""


def make_agent() -> Agent:
    return Agent(
        name="Migration assistant",
        tools=[tool(run_tests)],
        model_settings=ModelSettings(
            reasoning={"experimental": {"persistent": {"deadline": "24h"}}},
        ),
    )


async def migrate():
    task = await migration_task()
    result = await Runner.run(make_agent(), task, max_turns=12)
    if result.checkpoint_reason == "reasoning_deadline_exceeded":
        saved = result.to_state().to_string()

        # Another process can start here with the same agent definition.
        agent = make_agent()
        state = await RunState.from_string(agent, saved)
        if state.has_remaining_turns:
            state.add_input([OpenAIResponsesModel.persistent_reasoning_update()])
            result = await Runner.run(agent, state)
    return result


if __name__ == "__main__":
    result = asyncio.run(migrate())
    if result.checkpoint_reason or result.interruptions:
        saved_state = result.to_state().to_string()
        print("The run paused for review.")
    else:
        print(result.final_output)
```

`python migration.py`를 실행합니다. 첫 번째 보고서에는 오류 두 개가 표시됩니다. 테스트를 통과한 버전 아래에서 `Ran 2 tests`과 `OK`을 확인합니다. 해당 코드를 사용하기 전에 검토합니다. 실행이 다시 일시 중지되거나 제한 시간에 도달했을 때 남은 턴이 없으면 스크립트가 일시 중지 메시지를 출력합니다.

Docker나 API 키 없이, 24시간을 기다리지 않고 갱신을 시험해 보려면 리포지토리 루트에서 [추론 기한 코드 예제](https://github.com/openai/openai-agents-python/blob/main/examples/agent_patterns/reasoning_deadlines.py)를 실행합니다.

```bash
uv run python examples/agent_patterns/reasoning_deadlines.py
```

이 예제는 기한 만료를 시뮬레이션한 뒤 보고서 검토를 재개합니다. 부족분이 30단위라고 출력합니다. 재개하는 대신 일시 중지되는 동작을 확인하려면 예제의 `main()`에 `max_renewals=0`를 전달합니다. 갱신을 몇 번까지 허용할지는 앱에서 결정합니다.

### 다른 프로세스에서의 재개 {#resume-in-another-process}

`result.checkpoint_reason`가 `"reasoning_deadline_exceeded"`이면 모델이 일시 중지된 상태입니다. `result.final_output`은 `None`이고 `result.interruptions`은 비어 있습니다. [스트리밍 실행](streaming.md#streaming-and-reasoning-deadlines)의 경우 먼저 스트림을 끝까지 읽습니다.

1. `result.to_state().to_string()`를 [신뢰할 수 있는 서버 저장소](human_in_the_loop.md#keep-approval-state-on-the-server)에 저장합니다. 세션이나 `previous_response_id`만으로는 턴 수를 복원할 수 없습니다.
2. 하나의 프로세스만 체크포인트를 확보하도록 합니다. 해당 프로세스가 [호환되는 SDK 버전](human_in_the_loop.md#versioning-pending-tasks)을 사용하는지 확인합니다. `RunState.from_string()`과 동일한 에이전트 정의를 사용해 상태를 복원합니다. 에이전트 정의에는 지침, 도구, 기한이 포함됩니다.
3. `state.has_remaining_turns`를 확인합니다. 마지막 턴에서 기한이 만료되었다면 검토를 위해 체크포인트를 보관합니다. 남은 턴이 있다면 요청을 보내기 전에 갱신 시도와 이전 기한을 기록합니다.
4. `state.add_input()`을 사용해 [구성 업데이트][agents.models.openai_responses.OpenAIResponsesModel.persistent_reasoning_update]를 준비합니다. 에이전트에 `"24h"`를 설정하면 기존 기한이 유지됩니다. 이 업데이트는 24시간 연장을 요청합니다.
5. 기존 가드레일, 훅, [세션](sessions/index.md#resuming-interrupted-runs-with-the-same-session)과 함께 상태를 `Runner.run()` 또는 `Runner.run_streamed()`에 전달합니다. 러너는 업데이트를 보내기 전에 [입력 가드레일](guardrails.md#input-guardrails)로 업데이트를 검사합니다. 답변을 표시하기 전에 [새 결과](results.md#final-output)를 확인합니다.

마지막 턴에서 모델이 `end_turn=False`을 사용해 작업을 계속하겠다고 요청하면 러너는 기본적으로 [`MaxTurnsExceeded`][agents.exceptions.MaxTurnsExceeded] 예외를 발생시킵니다.

### 기한 연장 성공 여부 확인 {#check-whether-a-renewal-succeeded}

두 번째 연장을 요청하기 전에 서비스가 기한을 연장했는지 확인합니다. [추론 기한 코드 예제](https://github.com/openai/openai-agents-python/blob/main/examples/agent_patterns/reasoning_deadlines.py)에서는 `result.raw_responses`에서 `reason="updated"`과 이전과 다른 `deadline`가 있는 `reasoning_deadline` 항목을 찾습니다. [압축](models/index.md#advanced-openai-responses-settings) 후 API가 같은 기한이 담긴 `reason="activated"`을 보낼 수 있습니다. 이 경우 기한은 연장되지 않습니다.

요청 시간이 초과되면 확인할 결과가 없을 수 있습니다. 연장 시도는 기록해 두세요. 이전 요청의 처리 결과를 확인하기 전에는 연장을 다시 요청하지 마세요.

!!! warning "도구가 기한이 지난 뒤에 완료되는 경우"

    러너가 체크포인트를 반환하는 경우에만 위의 연장 코드를 사용할 수 있습니다. 기한이 지난 뒤에 도구 결과만 보내면 체크포인트를 받기 전에 API가 HTTP 400을 반환할 수 있습니다. Responses API를 통해 해당 턴을 이어가려면 같은 요청에 도구 결과를 먼저 넣고 그 뒤에 `configuration_update`를 넣어 보내세요. [만료된 기한 처리](https://developers.openai.com/api/docs/guides/persistent-reasoning#handle-an-expired-deadline)를 참조하세요.

## 상태 및 대화 관리 {#state-and-conversation-management}

### 메모리 전략 선택 {#choose-a-memory-strategy}

상태를 다음 턴으로 이어가는 데 흔히 사용하는 방법은 네 가지입니다.

| 전략 | 상태 저장 위치 | 적합한 경우 | 다음 턴에 전달할 내용 |
| --- | --- | --- | --- |
| `result.to_input_list()` | 앱 메모리 | 제공업체와 관계없이 전송할 대화 기록을 직접 선택하는 소규모 채팅 루프 | `result.to_input_list()`에서 가져온 목록과 다음 사용자 메시지 |
| `session` | 자체 스토리지와 SDK | 채팅 상태의 영구 저장, 재개 가능한 실행, 커스텀 저장소 | 동일한 `session` 인스턴스 또는 같은 저장소를 가리키는 다른 인스턴스 |
| `conversation_id` | OpenAI Conversations API | 여러 워커나 서비스에서 공유할 이름이 지정된 서버 측 대화 | 동일한 `conversation_id`과 새 사용자 턴만 전달 |
| `previous_response_id` | OpenAI Responses API | 대화 리소스를 만들지 않고 서버에서 간단히 대화를 이어가는 경우 | `result.last_response_id`와 새 사용자 턴만 전달 |

`result.to_input_list()`과 `session`는 클라이언트에서 관리합니다. `conversation_id`와 `previous_response_id`은 OpenAI에서 관리하며, OpenAI Responses API를 사용할 때만 적용됩니다. 대부분의 애플리케이션에서는 대화마다 하나의 영속성 전략을 선택합니다. 두 계층의 데이터를 의도적으로 조정하는 경우가 아니라면, 클라이언트에서 관리하는 대화 기록과 OpenAI에서 관리하는 상태를 함께 사용할 때 컨텍스트가 중복될 수 있습니다.

!!! note

    같은 실행에서 세션 영속성과 서버 관리형 대화 설정
    (`conversation_id`, `previous_response_id` 또는 `auto_previous_response_id`)을 함께 사용할 수 없습니다.
    호출마다 한 가지 방식을 선택하세요.

### 진행 중인 실행에 입력 전송 {#send-input-to-an-active-run}

사용자가 회의 공지 작성을 요청한 뒤, 에이전트가 공지를 작성하는 도중에 회의 시간을 변경한다고 가정해 보겠습니다. 새 실행을 시작하지 않고도 사용자가 시간을 수정할 수 있도록 [`RunInputQueue`][agents.run_config.RunInputQueue]를 러너에 전달하세요. 추론 상태 영속성을 활성화하지 않아도 `Runner.run()` 또는 `Runner.run_streamed()`와 함께 큐를 사용할 수 있습니다.

| 사용자가 원하는 작업 | 호출할 항목 | 동작 |
| --- | --- | --- |
| 세부 사항 추가 | `updates.add_input("Include Room 2.")` | 현재 요청은 끝까지 진행될 수 있습니다. 러너는 답변을 보낸 뒤에도 다음 모델 호출에서 추가 입력을 전달할 수 있습니다. |
| 오류 수정 | `updates.steer("Start at 7 PM instead.")` | 진행 중인 요청을 안전하게 다시 실행할 수 있으면 러너가 해당 요청을 중단합니다. 그렇지 않으면 수정 사항을 큐에 넣습니다. |
| 현재 턴 이후 중지 | [`result.cancel(mode="after_turn")`](streaming.md#cancel-streaming-after-the-current-turn) | 스트리밍 실행은 현재 턴이 끝난 뒤 중지됩니다. 러너가 가져가지 않은 메시지가 있는지 큐를 확인하세요. |

진행 중인 실행 하나에 사용할 큐를 만드세요. 같은 이벤트 루프에서 실행되는 입력 핸들러는 `Runner.run_streamed()`이 반환되자마자 두 큐 메서드 중 하나를 호출할 수 있습니다. 두 메서드 모두 문자열을 받아 즉시 반환합니다. 이 예제에서는 사용자의 [OpenAI API 키](quickstart.md#set-an-openai-api-key)를 사용합니다.

```python
import asyncio

from agents import Agent, RunInputQueue, Runner


async def main():
    updates = RunInputQueue()
    result = Runner.run_streamed(
        Agent(name="Editor"),
        "Announce that book club starts at 6 PM.",
        run_config={"input_queue": updates},
    )

    # Simulate a correction from the user.
    updates.steer("Start at 7 PM instead.")
    async for _event in result.stream_events():
        pass

    if result.checkpoint_reason or result.interruptions:
        print("The run paused for review.")
    else:
        print(result.final_output)


if __name__ == "__main__":
    asyncio.run(main())
```

여기서는 첫 요청이 시작되기 전에 정정 메시지가 도착하므로, 러너가 두 메시지를 한 턴에 보냅니다. 러너가 요청을 보내면, 이후 스티어링으로 요청이 중단되더라도 `max_turns`에 반영됩니다. 재시도는 같은 턴에 속합니다. 제공업체는 중단된 요청의 토큰 사용량을 보고하지 않고도 요금을 청구할 수 있습니다.

스티어링은 이미 실행을 시작한 도구를 중단하지 않습니다. 호스티드 도구를 사용하거나 대화 상태를 변경할 수 있는 경우, 러너는 같은 작업을 반복하지 않도록 정정 메시지를 큐에 넣을 수 있습니다.

[핸드오프](handoffs.md) 후에는 인계받은 에이전트가 후속 메시지를 볼 수 있습니다. 해당 에이전트의 [입력 가드레일](guardrails.md#input-guardrails-for-live-messages)이 새 메시지를 검사합니다. 중첩된 [도구로 사용되는 에이전트](agents.md#manager-agents-as-tools)는 큐를 상속하지 않습니다.

메시지를 보낼 수 있는 대상을 확인하고 발신자별 전송 빈도를 제한하세요. 큐에는 대기 중인 메시지를 최대 64개까지, UTF-8 텍스트를 총 64 KiB까지 보관할 수 있습니다. 모델 응답을 기다리는 메시지도 한도에 포함됩니다. 메시지를 추가하면 두 한도 중 하나라도 초과하는 경우, 두 메서드 모두 메시지를 추가하거나 요청을 중단하기 전에 `UserError`을 발생시킵니다.

API 키 없이 `add_input()`를 사용해 보려면 저장소 루트에서 [실시간 입력 코드 예제](https://github.com/openai/openai-agents-python/blob/main/examples/agent_patterns/live_input.py)를 실행하세요.

```bash
uv run python examples/agent_patterns/live_input.py
```

이 코드 예제는 첫 답변이 도착할 때 방을 하나 추가합니다. 종료 훅은 두 번 실행됩니다. 앱은 Room 2가 포함된 마지막 답변만 출력합니다.

#### 실행 중지 시 메시지 보존 {#keep-messages-when-a-run-stops}

큐는 애플리케이션 프로세스 내에 유지됩니다. `RunState`은 큐에 남아 있는 메시지를 저장하지 않습니다. 프로세스가 재시작될 수 있다면 사용자 메시지를 큐에 넣기 전에 앱에 저장하세요. 같은 메시지를 두 번 보내지 않도록 에이전트가 이미 받은 메시지를 추적하세요.

최종 답변을 받았더라도 실행이 멈춘 뒤에는 `updates.pending_input`을 확인하세요. 이 메서드는 러너가 아직 큐에서 가져가지 않은 메시지의 복사본을 반환합니다. 예를 들어 에이전트가 마지막 턴에서 답변하고 후속 메시지를 큐에 남겨 둘 수 있습니다. 해당 메시지는 다음 사용자 턴에 사용할 수 있도록 저장하세요.

실행이 일시 중지된 경우, 재개할 때 같은 큐를 전달할 수 있습니다. 메시지를 다른 워커로 넘기려면 실행이 멈춘 뒤 `updates.take_pending_input()`를 호출하세요. 이 메서드는 큐에서 메시지를 제거하고 순서대로 반환합니다. 실행 중에 호출하면 `UserError`이 발생합니다.

추론 시간 제한이 있는 경우에는 `state = result.to_state()`를 호출하고 `state.has_remaining_turns`를 확인하세요. 남은 턴이 있고 시간 제한을 갱신하려면 먼저 `state.add_input([OpenAIResponsesModel.persistent_reasoning_update()])`을 호출하세요. 그런 다음 각 메시지에 대해 [`state.add_input(text)`을 호출하세요](results.md#add-input-before-resuming). `state.pending_input`에 이미 들어 있는 입력은 그대로 유지하세요. 갱신된 상태를 저장할 때까지 메시지를 보관하세요.

승인 시에는 도구 결과로 실행이 종료될 수 있는지 확인하세요. 종료될 수 있다면 턴이 남아 있어도 `state.add_input()`가 `UserError`을 발생시킬 수 있습니다. 메시지는 다음 사용자 턴에 사용할 수 있도록 별도로 보관하세요. 입력을 추가하는 것만으로는 도구가 승인되지 않습니다.

### 대화/채팅 스레드 {#conversationschat-threads}

기본적으로 한 번의 실행은 채팅 대화의 한 턴에 해당합니다. 한 턴에 여러 에이전트와 모델 호출이 관여할 수 있습니다. 예를 들면 다음과 같습니다.

1. 사용자 턴: 사용자가 텍스트를 입력합니다.
2. 러너 실행: 첫 번째 에이전트가 LLM을 호출하고 도구를 실행한 뒤 두 번째 에이전트로 핸드오프합니다. 두 번째 에이전트는 추가 도구를 실행한 뒤 출력을 생성합니다.

에이전트 실행이 끝나면 사용자에게 무엇을 보여 줄지 선택할 수 있습니다. 예를 들어 에이전트가 생성한 모든 새 항목을 보여 주거나 최종 출력만 보여 줄 수 있습니다. 어느 쪽이든 사용자가 후속 질문을 하면 실행 메서드를 다시 호출할 수 있습니다.

#### 수동 대화 관리 {#manual-conversation-management}

[`RunResultBase.to_input_list()`][agents.result.RunResultBase.to_input_list] 메서드로 다음 턴의 입력을 가져와 대화 기록을 수동으로 관리할 수 있습니다.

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

이전 도구 호출은 에이전트가 무엇을 요청했는지 보여 주는 기록으로 취급하세요. `to_input_list()`는 함수 호출의 `id`을 보존할 수 있습니다. Responses API에 해당 항목이 저장되어 있으면 API는 이 ID로 원래 호출을 조회할 수 있습니다. 로컬 복사본에서 `arguments`를 수정해도 저장된 호출은 업데이트되지 않습니다.

예를 들어 도구가 수량이 1인 주문 양식을 표시했다고 가정해 보겠습니다. 사용자가 수량을 3으로 변경하고 양식을 제출했습니다. [새 정보를 추가](https://developers.openai.com/api/docs/guides/keep-prefix-unchanged)할 때는 사용자 메시지로 추가하세요. 이 예제에서는 양식을 표시한 실행에서 가져온 `agent`와 `result`을 사용합니다.

```python
from agents import Runner

history = result.to_input_list()
history.append({"role": "user", "content": "I changed the quantity to 3."})
result = await Runner.run(agent, history)
```

[세션](sessions/index.md)을 사용하는 경우 러너에 새 메시지와 기존에 사용하던 세션만 전달하면 됩니다.

#### 세션을 사용한 자동 대화 관리 {#automatic-conversation-management-with-sessions}

더 간단한 방법은 [세션](sessions/index.md)을 사용해 `.to_input_list()`을 수동으로 호출하지 않고 대화 기록을 자동으로 관리하는 것입니다.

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

세션은 다음 작업을 자동으로 수행합니다.

-   각 실행 전에 대화 기록 조회
-   각 실행 후 새 메시지 저장
-   세션 ID별로 별도의 대화 유지

자세한 내용은 [세션 문서](sessions/index.md)를 참조하세요.


#### 서버에서 관리하는 대화 {#server-managed-conversations}

`to_input_list()` 또는 `Sessions`로 대화 상태를 로컬에서 관리하는 대신 OpenAI의 대화 상태 기능을 사용해 서버에서 관리할 수도 있습니다. 이렇게 하면 이전 메시지를 매번 모두 다시 보내지 않아도 대화 기록을 유지할 수 있습니다. 아래의 두 서버 관리 방식 중 어느 쪽을 사용하든 요청마다 새 턴의 입력만 전달하고 저장해 둔 ID를 재사용하세요. 자세한 내용은 [OpenAI 대화 상태 가이드](https://platform.openai.com/docs/guides/conversation-state?api-mode=responses)를 참조하세요.

OpenAI는 여러 턴에 걸쳐 상태를 추적하는 두 가지 방법을 제공합니다.

##### 1. `conversation_id` 사용 {#1-using-conversation_id}

먼저 OpenAI Conversations API로 대화를 생성한 다음, 이후의 모든 호출에서 해당 대화 ID를 재사용합니다.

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

또 다른 방법은 **응답 체이닝**으로, 각 턴을 직전 턴의 응답 ID에 명시적으로 연결합니다.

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

실행이 승인을 기다리며 일시 중지된 후 [`RunState`][agents.run_state.RunState]에서 재개하면, SDK는 저장된 `conversation_id` / `previous_response_id` / `auto_previous_response_id` 설정을 유지하므로 재개된 턴은 동일한 서버 관리형 대화에서 이어집니다.

`conversation_id`과 `previous_response_id`은 함께 사용할 수 없습니다. 여러 시스템에서 공유할 수 있는 이름이 지정된 대화 리소스가 필요하면 `conversation_id`을 사용합니다. Responses API에서 턴을 이어가는 가장 간단한 방법이 필요하면 `previous_response_id`를 사용합니다.

!!! note

    SDK는 `conversation_locked` 오류가 발생하면 백오프를 적용해 자동으로 재시도합니다. 서버 관리형
    대화에서 실행할 때는 재시도 전에 내부 대화 추적기의 입력 상태를 되돌려
    이미 준비된 동일한 항목을 문제없이 다시 전송할 수 있도록 합니다.

    로컬 세션 기반 실행(`conversation_id`,
    `previous_response_id` 또는 `auto_previous_response_id`과 함께 사용할 수 없음)에서는 재시도 후
    기록에 중복 항목이 생기는 일을 줄이기 위해 최근에 저장한 입력 항목도 가능한 범위에서 롤백합니다.

    이러한 호환성 재시도는 `ModelSettings.retry`를 구성하지 않아도 수행됩니다. 모델 요청에
    더 폭넓은 재시도 동작을 선택적으로 적용하려면 [러너 관리형 재시도](models/index.md#runner-managed-retries)를 참조하세요.

## 훅 및 사용자 지정 {#hooks-and-customization}

### 모델 호출 입력 필터 {#call-model-input-filter}

`call_model_input_filter`를 사용하면 모델을 호출하기 직전에 모델 입력을 수정할 수 있습니다. 이 훅은 현재 에이전트, 컨텍스트, 병합된 입력 항목(세션 기록이 있는 경우 해당 기록 포함)을 받아 새 `ModelInputData`을 반환합니다.

반환값은 [`ModelInputData`][agents.run.ModelInputData] 객체여야 합니다. `input`은 필수 필드이며, 값은 입력 항목의 리스트여야 합니다. 다른 형식으로 반환하면 `UserError`가 발생합니다.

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

이 예제는 다른 유형의 항목이 포함된 기록은 변경하지 않습니다. 도구 호출과 출력이 포함된 기록을 슬라이싱하면 호출은 빠지고 출력만 남을 수 있습니다. 이러한 기록을 필터링할 때는 각 호출과 해당 출력을 함께 유지하고, [필수 추론 항목](https://developers.openai.com/api/docs/guides/reasoning#keeping-reasoning-items-in-context)도 보존하세요.

러너는 준비된 입력 리스트의 복사본을 훅에 전달합니다. 따라서 호출자의 원본 리스트를 직접 변경하지 않고도 항목을 줄이거나 교체하거나 순서를 바꿀 수 있습니다.

세션을 사용하면 `call_model_input_filter`은 세션 기록을 불러와 현재 턴과 병합한 뒤에 실행됩니다. 이보다 앞선 병합 단계 자체를 사용자 지정하려면 [`session_input_callback`][agents.run.RunConfig.session_input_callback]을 사용하세요.

`conversation_id`, `previous_response_id` 또는 `auto_previous_response_id`를 통해 OpenAI 서버에서 관리하는 대화 상태를 사용하면, 훅은 다음 Responses API 호출을 위해 준비된 페이로드에 적용됩니다. 이 페이로드에는 이전 기록 전체가 아니라 새 턴에서 추가된 내용만 들어 있을 수 있습니다. 서버에서 관리하는 대화가 이어질 때는 훅이 반환한 항목만 전송된 것으로 표시됩니다.

민감한 데이터를 가리거나, 긴 기록을 줄이거나, 추가 시스템 지침을 삽입하려면 `run_config`를 통해 실행별로 훅을 설정하세요.

## 오류 및 복구 {#errors-and-recovery}

### 반복 실행 시 이벤트 루프 오류 {#event-loop-errors-in-repeated-runs}

실행 중 `Event loop is closed` 또는 `bound to a different event loop` 오류가 발생하면 HTTP 클라이언트가 다른 이벤트 루프의 연결을 재사용했을 수 있습니다. 서버에서 요청을 이미 처리했을 수 있으므로 재시도하기 전에 처리 결과를 확인하세요.

가능하면 `asyncio.run()`을 한 번만 호출하고, 같은 이벤트 루프에서 각 프롬프트에 `await Runner.run(...)`를 사용하세요.

워커마다 별도의 이벤트 루프가 필요하면 각 루프에서 OpenAI 클라이언트를 생성하고 닫으세요. 이 예제는 HTTP를 사용하며 환경 변수에서 `OPENAI_API_KEY` 값을 읽습니다.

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

동기 워커에서 이 헬퍼를 호출하세요.

```python
def run_worker(prompt):
    return asyncio.run(run_batch([prompt]))
```

비동기 워커에서는 `await run_batch(prompts)`을 사용하세요. 스트리밍을 사용할 때는 클라이언트가 닫히기 전에 스트림을 끝까지 읽으세요.

`RunConfig.model_provider`는 모델 이름을 해석합니다. `OpenAIResponsesModel` 인스턴스를 전달하는 경우, `async with` 블록 안에서 인스턴스를 생성하고 같은 클라이언트를 전달하세요. 프로바이더는 기존 모델의 클라이언트를 교체할 수 없습니다.

### 턴 한도 도달 후 완료된 작업 확인 {#inspect-completed-work-after-a-turn-limit}

모델은 한 턴에서 여러 도구를 호출할 수 있습니다. 에이전트가 응답하기 전에 턴 한도에 도달해도 도구는 작업을 완료할 수 있습니다. 다시 시도하기 전에 어떤 작업이 이미 수행되었는지 확인하세요. 예를 들어, 에이전트가 이메일을 보냈다고 알려주지 않았더라도 도구는 이미 이메일을 보냈을 수 있습니다.

`MaxTurnsExceeded` 예외를 포착하고 `exc.run_data`의 [실행 세부 정보][agents.exceptions.RunErrorDetails]를 확인하세요. `input` 필드에는 실행 입력이 들어 있습니다. `new_items` 목록에는 도구 호출과 그 결과를 비롯해 러너가 수집한 항목이 들어 있습니다. 이 예제에서는 설정해 둔 `agent`를 사용하고, 해당 목록에서 출력값을 수집합니다.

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

[스트리밍 실행](streaming.md)에서는 `result.stream_events()`을 순회하는 `async for` 루프를 감싸 예외를 포착하세요. 예외가 발생한 뒤 `result.new_items`를 확인할 수도 있습니다. [세션](sessions/index.md)을 사용하는 경우 `await session.get_items()`을 호출해 세션에 저장된 기록을 읽으세요. 동일한 항목을 세션에 다시 추가하지 마세요.

에이전트가 턴 한도에 도달했을 때 대체 응답을 반환하려면 [`"max_turns"` 오류 처리기](#error-handlers)를 사용하세요.

### 오류 처리기 {#error-handlers}

모든 `Runner` 진입점은 오류 유형을 키로 사용하는 딕셔너리인 `error_handlers`을 받습니다. 지원되는 키는 `"max_turns"`, `"model_refusal"`, `"invalid_final_output"`입니다. 해당 오류로 실행을 종료하는 대신 원하는 최종 출력을 반환하려면 이 오류 처리기를 사용하세요.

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

모델 메시지가 에이전트의 구조화된 `output_type`에 대한 검증을 통과하지 못하거나 모델이 구조화된 최종 메시지를 반환하지 않을 때는 `"invalid_final_output"`을 사용하세요. 처리기는 애플리케이션에 맞는 대체 출력을 반환할 수 있으며, SDK는 동일한 `output_type`를 기준으로 이를 검증합니다. 이 처리기는 모델 호출을 다시 시도하거나 도구 호출에 따른 부수 효과를 다시 일으키지 않습니다. `None`을 반환하면 오류 복구를 수행하지 않습니다. 대체 출력이 없으면 비어 있지 않은 응답의 검증 실패 시 기존과 같이 `ModelBehaviorError`가 발생하고, 비어 있는 구조화 응답은 기존과 같이 다음 턴에서 처리됩니다.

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

`RunErrorHandlerResult.include_in_history`의 기본값은 `True`입니다. 턴 한도 초과 처리기에서는 이 기본 설정에 따라 생성된 대체 출력을 대화 기록에 추가하고, 설정된 세션에 저장합니다. 대체 출력을 결과 기록이나 세션 저장소에 추가하지 않고 호출자에게 반환하려면 `include_in_history=False`을 설정하세요.

모델이 응답을 거부했을 때 `ModelRefusalError`로 실행을 종료하는 대신 애플리케이션에 맞는 대체 출력을 반환하려면 `"model_refusal"`을 사용하세요.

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

## 내구성 있는 실행을 위한 통합 및 휴먼인더루프 (HITL) {#durable-execution-integrations-and-human-in-the-loop}

도구 승인 시 실행을 일시 중지하고 재개하는 패턴은 전용 [휴먼인더루프 (HITL) 가이드](human_in_the_loop.md)를 먼저 참고하세요. 아래 통합은 장시간 대기, 재시도 또는 프로세스 재시작을 거쳐야 할 수 있는 실행을 내구성 있게 오케스트레이션하기 위한 것입니다.

### Apache Airflow {#apache-airflow}

Agents SDK의 [Apache Airflow](https://airflow.apache.org/) 통합을 사용하면 에이전트를 Airflow 태스크로 실행할 수 있습니다. 에이전트는 Airflow 연결을 통해 데이터 웨어하우스를 쿼리하고 스토리지 버킷에서 파일을 읽을 수 있습니다. 태스크를 재시도할 때는 이미 완료된 모델 호출과 함수 도구 호출의 결과를 재사용할 수 있습니다. 승인이 필요한 도구 호출은 Airflow UI에서 검토할 수 있습니다. 설정 방법과 지원 버전은 [Airflow 통합 가이드](https://airflow.apache.org/docs/apache-airflow-providers-common-ai/stable/frameworks/openai_agents.html)를 참고하세요.

### Dapr {#dapr}

Agents SDK의 [Dapr](https://dapr.io) Diagrid 통합을 사용하면 장애 발생 시 자동으로 복구되고 휴먼인더루프 (HITL) 워크플로를 지원하는 내구성 있는 장기 실행 에이전트를 실행할 수 있습니다. Dapr는 특정 벤더에 종속되지 않는 [CNCF](https://cncf.io) 워크플로 오케스트레이터입니다. Dapr와 OpenAI 에이전트를 함께 사용하는 방법은 [여기](https://docs.diagrid.io/getting-started/quickstarts/ai-agents/?agentframework=openai)에서 확인할 수 있습니다.

### Temporal {#temporal}

Agents SDK의 [Temporal](https://temporal.io/) 통합을 사용하면 휴먼인더루프 (HITL) 태스크를 포함한 내구성 있는 장기 실행 워크플로를 실행할 수 있습니다. Temporal과 Agents SDK가 함께 장기 실행 태스크를 완료하는 모습은 [이 데모 영상](https://www.youtube.com/watch?v=fFBZqzT4DD8)에서 확인할 수 있으며, 자세한 내용은 [문서](https://github.com/temporalio/sdk-python/tree/main/temporalio/contrib/openai_agents)를 참고하세요.

### Restate {#restate}

Agents SDK의 [Restate](https://restate.dev/) 통합을 사용하면 사람의 승인, 핸드오프, 세션 관리를 지원하는 경량의 내구성 있는 에이전트를 실행할 수 있습니다. 이 통합에는 Restate의 단일 바이너리 런타임이 필요하며, 에이전트를 프로세스, 컨테이너 또는 서버리스 함수로 실행할 수 있습니다. 자세한 내용은 [개요](https://www.restate.dev/blog/durable-orchestration-for-ai-agents-with-restate-and-openai-sdk) 또는 [문서](https://docs.restate.dev/ai)를 참고하세요.

### DBOS {#dbos}

Agents SDK의 [DBOS](https://dbos.dev/) 통합을 사용하면 장애가 발생하거나 재시작하더라도 진행 상태를 유지하는 신뢰성 높은 에이전트를 실행할 수 있습니다. 장기 실행 에이전트, 휴먼인더루프 (HITL) 워크플로, 핸드오프를 지원합니다. 동기 메서드와 비동기 메서드를 모두 지원합니다. 이 통합에는 SQLite 또는 Postgres 데이터베이스만 필요합니다. 자세한 내용은 통합 [저장소](https://github.com/dbos-inc/dbos-openai-agents)와 [문서](https://docs.dbos.dev/integrations/openai-agents)를 참고하세요.

## 예외 {#exceptions}

SDK는 특정 상황에서 예외를 발생시킵니다. 전체 목록은 [`agents.exceptions`][]에서 확인할 수 있습니다. 주요 예외는 다음과 같습니다.

-   [`AgentsException`][agents.exceptions.AgentsException]: SDK가 발생시키는 모든 예외의 기본 클래스입니다. 다른 모든 구체적인 예외는 이 클래스에서 파생됩니다.
-   [`MaxTurnsExceeded`][agents.exceptions.MaxTurnsExceeded]: 에이전트 실행이 `Runner.run`, `Runner.run_sync` 또는 `Runner.run_streamed` 메서드에 전달된 `max_turns` 한도를 초과하면 발생하는 예외입니다. 지정된 에이전트 루프 턴 수(LLM 호출 횟수) 내에 에이전트가 태스크를 완료하지 못했음을 나타냅니다. 한도를 해제하려면 `max_turns=None`로 설정하세요.
-   [`ModelTimeoutError`][agents.exceptions.ModelTimeoutError]: 모델 호출 시도가 [`ModelSettings.timeout`][agents.model_settings.ModelSettings.timeout]에 지정된 시간을 초과하면 발생하는 예외입니다. 적용 범위와 재시도 동작은 [모델 호출 시간 제한](models/index.md#model-call-timeouts)을 참고하세요.
-   [`ModelBehaviorError`][agents.exceptions.ModelBehaviorError]: 기본 모델(LLM)이 예상과 다르거나 유효하지 않은 출력을 생성하면 발생하는 예외입니다. 다음과 같은 경우가 해당됩니다.
    -   잘못된 형식의 JSON: 모델이 도구 호출이나 직접 출력에 잘못된 JSON 구조를 제공하는 경우입니다. 특히 특정 `output_type`이 정의되어 있을 때 문제가 됩니다.
    -   예기치 않은 도구 관련 오류: 모델이 예상한 방식으로 도구를 사용하지 못하는 경우입니다.
    -   `OpenAIResponsesModel`와 `AnyLLMModel`의 Responses 경로는 비스트리밍 응답이 실패하거나 불완전하면 이 예외를 발생시킵니다. 예외에는 응답 상태와 확인 가능한 세부 정보가 포함됩니다. [지속적 추론](#persistent-reasoning)을 사용하는 경우, SDK가 출력을 안전하게 재생할 수 있다면 `OpenAIResponsesModel`는 `reasoning_deadline_exceeded`에 대한 체크포인트를 반환할 수 있습니다. 도구 호출이 불완전하거나 `max_output_tokens`과 같은 다른 사유로 응답이 중단된 경우에는 여전히 오류가 발생합니다.
-   [`ToolTimeoutError`][agents.exceptions.ToolTimeoutError]: 함수 도구 호출이 설정된 시간 제한을 초과하고 해당 도구가 `timeout_behavior="raise_exception"`을 사용하는 경우 발생하는 예외입니다.
-   [`UserError`][agents.exceptions.UserError]: SDK를 사용하는 코드를 작성하는 사람이 SDK 사용 중 실수하면 발생하는 예외입니다. 일반적으로 잘못된 코드 구현, 유효하지 않은 구성 또는 SDK API의 잘못된 사용이 원인입니다.
-   [`InputGuardrailTripwireTriggered`][agents.exceptions.InputGuardrailTripwireTriggered], [`OutputGuardrailTripwireTriggered`][agents.exceptions.OutputGuardrailTripwireTriggered]: 입력 가드레일의 조건이 충족되면 `InputGuardrailTripwireTriggered`가 발생하고, 출력 가드레일의 조건이 충족되면 `OutputGuardrailTripwireTriggered`이 발생합니다. 입력 가드레일은 수신 메시지를 처리하기 전에 검사하고, 출력 가드레일은 에이전트의 최종 응답을 전달하기 전에 검사합니다.