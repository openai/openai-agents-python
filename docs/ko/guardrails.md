---
search:
  exclude: true
---
# 가드레일

가드레일을 사용하면 사용자 입력과 에이전트 출력을 검사하고 검증할 수 있습니다. 예를 들어, 고객 요청을 처리하기 위해 성능이 매우 뛰어난 모델을 사용하는 에이전트가 있다고 가정해 보겠습니다. 이 모델은 성능이 뛰어난 만큼 느리고 비용이 많이 듭니다. 악의적인 사용자가 이 모델에 수학 숙제를 도와달라고 요청하는 것은 바람직하지 않습니다. 이때 빠르고 저렴한 모델로 가드레일을 실행할 수 있습니다. 가드레일이 악의적인 사용을 감지하면 즉시 오류를 발생시켜 시간과 비용을 절약할 수 있습니다. 차단 실행에서는 비용이 많이 드는 모델이 시작되지 않지만, 병렬 실행에서는 가드레일이 완료되기 전에 모델이 이미 시작되었을 수 있습니다. 자세한 내용은 아래의 "실행 모드"를 참조하세요.

가드레일은 두 종류입니다.

1. 입력 가드레일은 최초 사용자 입력을 검사하며, 핸드오프 이후의 입력도 검사할 수 있습니다.
2. 출력 가드레일은 에이전트의 최종 출력에 대해 실행됩니다.

## 워크플로 경계 {#workflow-boundaries}

가드레일은 에이전트와 도구에 연결되지만, 워크플로에서 실행되는 시점은 각각 다릅니다.

-   **입력 가드레일**은 기본적으로 첫 번째 에이전트에서만 실행됩니다. [각 핸드오프 이후 대상 에이전트의 입력을 검사](#input-guardrails-after-a-handoff)할 수도 있습니다.
-   **출력 가드레일**은 최종 출력을 생성하는 에이전트에서만 실행됩니다.
-   **도구 가드레일**은 가드레일이 설정된 함수 도구가 호출될 때마다 실행됩니다. 서버에서 가드레일을 구성한 로컬 MCP 도구도 여기에 포함됩니다. 입력 가드레일은 도구 실행 전에, 출력 가드레일은 도구 실행 후에 실행됩니다.

매니저, 핸드오프 또는 작업을 위임받은 전문 에이전트가 포함된 워크플로에서 각 커스텀 함수 도구 호출 전이나 후 또는 양쪽 모두에 검사가 필요하다면, 에이전트 수준의 입력·출력 가드레일에만 의존하지 말고 도구 가드레일을 사용하세요.

## 입력 가드레일 {#input-guardrails}

가드레일은 외부 분류기를 직접 호출할 수 있으며, 다른 에이전트를 실행할 필요는 없습니다. OpenAI Decisions 클라이언트를 직접 사용하는 예제는 [Decisions API](models/index.md#decisions-api)를 참조하세요.

입력 가드레일은 다음 3단계로 실행됩니다.

1. 먼저 가드레일은 에이전트에 전달된 것과 동일한 입력을 받습니다.
2. 다음으로 가드레일 함수가 실행되어 [`GuardrailFunctionOutput`][agents.guardrail.GuardrailFunctionOutput]을 생성하고, 이 값은 [`InputGuardrailResult`][agents.guardrail.InputGuardrailResult]로 래핑됩니다.
3. 마지막으로 [`.tripwire_triggered`][agents.guardrail.GuardrailFunctionOutput.tripwire_triggered]가 참인지 확인합니다. 참이면 [`InputGuardrailTripwireTriggered`][agents.exceptions.InputGuardrailTripwireTriggered] 예외가 발생하므로 사용자에게 적절히 응답하거나 예외를 처리할 수 있습니다.

### 실행 모드 {#execution-modes}

최초 입력에 대해 가드레일은 두 가지 실행 모드를 지원합니다.

- **병렬 실행**(기본값, `run_in_parallel=True`): 가드레일과 에이전트가 동시에 실행됩니다. 둘이 동시에 시작하므로 지연 시간이 가장 짧습니다. 다만 가드레일의 트립와이어가 발동하면 에이전트가 취소되기 전에 이미 토큰을 소비하고 도구를 실행했을 수 있습니다.

- **차단 실행**(`run_in_parallel=False`): 가드레일은 에이전트가 시작되기 *전에* 실행을 완료합니다. 가드레일의 트립와이어가 발동하면 에이전트가 실행되지 않으므로 토큰 소비와 도구 실행을 방지할 수 있습니다. 비용을 최적화하거나 도구 호출로 인한 잠재적 부작용을 피해야 할 때 적합합니다.

입력 가드레일은 판정을 반환하기 전에 실패할 수 있습니다. 예를 들어, 가드레일이 호출하는 서비스가 HTTP 500을 반환할 수 있습니다. 러너는 클라이언트에서 발생한 예외를 전파할 수 있습니다. `InputGuardrailTripwireTriggered`만 포착하면 거부는 처리할 수 있지만 이 오류는 처리할 수 없습니다.

[스트리밍 실행](streaming.md#choose-what-to-show-users)에서는 `result.stream_events()`을 순회하는 `async for` 루프를 감싸 오류를 처리하세요. 가드레일이 병렬로 실행되면 검사에 실패하기 전에 텍스트를 받을 수 있습니다. 메인 에이전트가 시작되기 전에 반드시 통과해야 하는 검사에는 `run_in_parallel=False`를 설정하세요. 검사 자체는 여전히 실패할 수 있습니다.

러너에 [세션](sessions/index.md)을 전달하면 입력 가드레일이 사용자 입력을 거부하더라도 기본적으로 해당 입력이 세션에 저장됩니다. 이는 두 실행 모드 모두에서 스트리밍 사용 여부와 관계없이 적용됩니다. 이후 같은 세션을 사용하는 실행에서 거부된 입력이 모델로 전송될 수 있습니다. 해당 입력을 세션 기록에 남기지 않으려면 애플리케이션에서 검사하고, 검사를 통과한 경우에만 러너를 호출하세요.

### 핸드오프 이후의 입력 가드레일 {#input-guardrails-after-a-handoff}

각 대상 에이전트가 받는 입력을 검사하려면 해당 에이전트에 `input_guardrails`을 연결하고 러너에 `RunConfig(run_handoff_input_guardrails=True)`을 전달하세요. 핸드오프가 발생할 때마다 러너는 대상 에이전트의 검사가 통과하기를 기다린 뒤 해당 에이전트의 첫 모델 호출을 수행합니다. `run_in_parallel=True`로 구성된 가드레일에도 이 동작이 적용됩니다. 러너는 `RunConfig.input_guardrails`을 반복하지 않습니다.

트립와이어가 발동하면 대상 에이전트의 모델 호출이 차단됩니다. 소스 에이전트의 도구, 핸드오프 콜백, 대상 에이전트의 설정 작업은 이미 실행되었을 수 있습니다.

로컬 기록을 사용하면 핸드오프 필터와 모델 입력 필터가 적용된 이후의 입력 항목이 검사에 전달됩니다. 새 `auto_previous_response_id=True` 체인에서는 서버에 이미 전송된 도구 결과 등 같은 실행의 앞선 항목도 검사에 포함됩니다. 러너는 커스텀 모델이 제공하는 추가 컨텍스트를 검사할 수 없습니다.

러너는 서버 기록을 가져오지 않습니다. `conversation_id`을 사용하거나, 초기 `previous_response_id`을 제공하거나, 서버에서 관리하는 기록을 재개하면 가드레일이 적용된 핸드오프에서 `UserError`가 발생합니다. 이 옵션을 서버에서 관리하는 기록 및 `call_model_input_filter`과 함께 사용하면 실행이 시작되기 전에 `UserError`가 발생합니다. 입력과 기록에 관한 기타 제한 사항은 [`RunConfig.run_handoff_input_guardrails`][agents.run.RunConfig.run_handoff_input_guardrails]을 참조하세요.

승인을 기다리기 위해 일시 중지되는 실행에서는 로컬 기록을 사용하고, 실행을 시작할 때부터 이 옵션을 활성화한 다음 실행을 재개할 때마다 활성화하세요. 재개 시 이 옵션을 생략하면 러너에서 `UserError`이 발생합니다. 옵션을 활성화한 상태로 동일한 `RunState`를 다시 시도하세요. 가드레일이 적용된 핸드오프 중 대상 에이전트가 첫 모델 응답을 성공적으로 받기 전에 생성된 체크포인트에서는 실행을 재개할 수 없습니다.

## 출력 가드레일 {#output-guardrails}

출력 가드레일은 다음 3단계로 실행됩니다.

1. 먼저 가드레일은 에이전트가 생성한 출력을 받습니다.
2. 다음으로 가드레일 함수가 실행되어 [`GuardrailFunctionOutput`][agents.guardrail.GuardrailFunctionOutput]을 생성하고, 이 값은 [`OutputGuardrailResult`][agents.guardrail.OutputGuardrailResult]로 래핑됩니다.
3. 마지막으로 [`.tripwire_triggered`][agents.guardrail.GuardrailFunctionOutput.tripwire_triggered]가 참인지 확인합니다. 참이면 [`OutputGuardrailTripwireTriggered`][agents.exceptions.OutputGuardrailTripwireTriggered] 예외가 발생하므로 사용자에게 적절히 응답하거나 예외를 처리할 수 있습니다.

!!! 참고

    출력 가드레일은 에이전트의 최종 출력을 검사하기 위한 것이므로, 해당 에이전트가 *마지막* 에이전트인 경우에만 실행됩니다. 입력 가드레일과 마찬가지로, 가드레일은 대개 해당 에이전트에 맞게 구성되며 에이전트마다 서로 다른 가드레일을 실행할 수 있습니다. 따라서 관련 코드를 같은 곳에 두면 읽기 쉽습니다.

    출력 가드레일은 항상 에이전트 실행이 완료된 후에 실행되므로 `run_in_parallel` 매개변수를 지원하지 않습니다.

출력 트립와이어가 발동할 때와 가드레일 함수가 예외를 발생시킬 때는 세션 동작이 다릅니다. 트립와이어는 최종 출력 후보를 거부합니다. 트립와이어가 발동하면 러너는 구성된 세션에 이미 완료된 도구 호출 및 도구 출력 항목을 저장하도록 요청합니다. 이때 해당 호출을 재생하는 데 필요한 추론 컨텍스트도 함께 저장하지만, 거부된 최종 출력 후보는 제외합니다. 러너는 스트리밍 실행과 비스트리밍 실행 모두에 이 트립와이어 규칙을 적용합니다. 가드레일 함수가 트립와이어 결과를 반환하는 대신 예외를 발생시키면, 러너는 판정을 알 수 없는 것으로 처리합니다. 그런 다음 구성된 세션에 최종 턴에서 완료된 항목을 저장하도록 요청한 후 가드레일 예외를 전달합니다. 세션 쓰기 작업도 실패하면 세션 쓰기 오류가 우선합니다. 스트리밍 실행은 비스트리밍 실행과 동일한 순서로 저장을 처리하며, `stream_events()`에서 최종 예외가 발생합니다. 출력 가드레일이 실행 중일 때 [`RunResultStreaming.cancel()`][agents.result.RunResultStreaming.cancel]을 호출해 즉시 취소하면 진행 중인 가드레일이 취소되고 최종 턴의 세션 쓰기는 시작되지 않습니다.

함수 도구의 결과가 최종 출력인 경우에는 에이전트 수준의 출력 가드레일이 값을 검사하기 전에 도구가 이미 실행되었으므로 추가 처리가 필요합니다. [`Agent.tool_use_behavior`][agents.agent.Agent.tool_use_behavior]에 따라 도구 결과가 최종 출력이 되고 출력 트립와이어가 이를 거부하면, SDK는 검증된 필드만으로 함수 호출과 출력 쌍을 재구성할 수 있는 경우에만 재생 가능한 쌍을 보존합니다. 보존되는 `function_call_output` 페이로드는 기본 텍스트 `"Output withheld by an output guardrail."`로 대체됩니다. 원래 도구 출력 페이로드는 세션, `RunState`, 스트리밍 결과 상태 또는 샌드박스 메모리 입력에 남지 않습니다. 다만 SDK는 함수 인수를 포함해 재생에 필요한 검증된 함수 호출 메타데이터를 보존하므로, 이 메타데이터에 거부된 출력에도 있었던 데이터가 포함될 수 있습니다. 현재 응답의 [`OutputGuardrailResult`][agents.guardrail.OutputGuardrailResult] 객체도 `agent_output`를 확정된 대체 문구로 바꾸고 `output_info`을 지웁니다. 현재 응답의 [`ToolOutputGuardrailResult`][agents.tool_guardrails.ToolOutputGuardrailResult] 객체는 허용 또는 거부 동작 유형을 유지하되, 페이로드가 포함된 `output_info`과 거부 메시지를 동일한 대체 문구로 바꿉니다. 이전에 허용된 턴과 가드레일 결과는 변경되지 않습니다. 응답에 추론 내용이 있거나 SDK가 안전하게 정제할 수 없는 형식이 포함되어 있으면, SDK는 거부된 출력 페이로드를 남기는 대신 현재 응답에 해당하는 후속 항목 전체를 삭제합니다. 가드레일 함수에서 예외가 발생한 경우에는 거부 판정이 반환되지 않은 것이므로, 함수 도구 결과로 종료된 턴도 위에서 설명한 예외 발생 시의 저장 동작을 따릅니다.

애플리케이션에서 데이터가 포함되지 않은 다른 대체 문구가 필요하면 [`RunConfig.output_guardrail_blocked_message`][agents.run.RunConfig.output_guardrail_blocked_message]에 비어 있지 않은 문자열이나 동기 포매터를 설정하세요. 포매터는 SDK 기본값, 가드레일 이름, 에이전트, 현재 실행 컨텍스트가 포함된 [`OutputGuardrailBlockedMessageArgs`][agents.run.OutputGuardrailBlockedMessageArgs]를 받습니다. 거부된 도구 출력이나 가드레일의 `output_info`은 포매터에 전달되지 않습니다. 반환된 텍스트는 SDK가 정제된 최종 도구 턴을 보존하는 모든 곳에서 저장되고 재생되므로, 민감한 데이터를 포함하지 말고 실행 컨텍스트의 비밀 정보를 복사하지 마세요. 포매터에서 예외가 발생하거나, `None` 또는 빈 문자열이나 문자열이 아닌 값을 반환하거나, 어웨이터블(awaitable)을 생성하면 SDK는 기본 대체 문구를 사용합니다. 비동기 포매터 함수는 `RunConfig`을 생성할 때 거부됩니다.

```python
from agents import OutputGuardrailBlockedMessageArgs, RunConfig


def blocked_message(args: OutputGuardrailBlockedMessageArgs[dict[str, str]]) -> str:
    return f"Output blocked by policy: {args.guardrail_name}."


run_config = RunConfig(output_guardrail_blocked_message=blocked_message)
```

## 도구 가드레일 {#tool-guardrails}

도구 가드레일은 **`FunctionTool` 인스턴스**를 감싸 도구 실행 전후에 호출을 검증하거나 차단할 수 있게 합니다. 가드레일은 도구 자체에 구성되며 해당 도구가 호출될 때마다 실행됩니다.

- 도구 입력 가드레일은 도구가 실행되기 전에 동작하며, 호출을 건너뛰거나 출력을 메시지로 대체하거나 트립와이어를 발동시킬 수 있습니다.
- 도구 출력 가드레일은 도구가 실행된 후에 동작하며, 출력을 대체하거나 트립와이어를 발동시킬 수 있습니다.
- 함수 도구에 승인이 필요한 경우, 도구 입력 가드레일은 일반적으로 승인 후 도구 실행 직전에 동작합니다. 승인 대기 인터럽션(중단 처리)이 발생하기 전에 입력 검사를 실행하려면 [`RunConfig.tool_execution`][agents.run.RunConfig.tool_execution]에 [`ToolExecutionConfig(pre_approval_tool_input_guardrails=True)`][agents.run.ToolExecutionConfig]를 설정하세요. 사전 승인 검사를 통과한 호출도 승인 후 도구가 실행되기 전에 다시 검사됩니다.
- 도구 가드레일은 `FunctionTool` 실행 파이프라인을 사용합니다. `tool` 또는 [`function_tool`][agents.tool.function_tool]로 만든 커스텀 도구에 직접 연결할 수 있습니다. 로컬 MCP 서버에 `tool_input_guardrails`과 `tool_output_guardrails`을 설정할 수도 있습니다. 그러면 SDK가 해당 서버에서 제공하는 모든 도구에 이 목록을 연결합니다. 핸드오프는 함수 도구 파이프라인이 아닌 SDK의 핸드오프 파이프라인에서 실행되므로 도구 가드레일은 핸드오프 호출 자체에는 적용되지 않습니다. 호스티드 도구(`WebSearchTool`, `FileSearchTool`, `HostedMCPTool`, `CodeInterpreterTool`, `ImageGenerationTool`)와 기본 제공 실행 도구(`ComputerTool`, `ShellTool`, `ApplyPatchTool`, `LocalShellTool`)는 이 가드레일 파이프라인을 사용하지 않으며, 현재 [`Agent.as_tool()`][agents.agent.Agent.as_tool]은 도구 가드레일 옵션을 직접 제공하지 않습니다. 로컬 MCP 구성은 [MCP 서버 도구 가드레일](mcp.md#tool-guardrails)을 참조하세요.

자세한 내용은 아래 코드 예제를 참조하세요.

## 트립와이어 {#tripwires}

에이전트 입력이나 출력이 가드레일 검사를 통과하지 못하면 가드레일은 트립와이어를 발동시켜 이를 알릴 수 있습니다. 러너는 즉시 `InputGuardrailTripwireTriggered` 또는 `OutputGuardrailTripwireTriggered` 예외를 발생시키고 에이전트 실행을 중단합니다. 도구 가드레일은 이에 대응하는 `ToolInputGuardrailTripwireTriggered` 및 `ToolOutputGuardrailTripwireTriggered` 예외를 사용합니다.

에이전트 수준 트립와이어의 경우, 예외의 `guardrail_result`에서 트립와이어를 발동시킨 가드레일을 확인할 수 있습니다. 러너가 입력 트립와이어 예외를 발생시키면 `exception.run_data.input_guardrail_results`에는 트립와이어를 발동시킨 결과를 포함해 실행이 중단되기 전에 완료된 모든 입력 가드레일 결과가 들어 있습니다. 출력 트립와이어도 `exception.run_data.output_guardrail_results`을 통해 같은 방식으로 누적된 결과를 제공합니다.

반면 도구 트립와이어 예외는 트립와이어를 발동시킨 `guardrail`와 `output`을 직접 제공합니다. 예외의 `run_data.tool_input_guardrail_results` 및 `run_data.tool_output_guardrail_results` 목록은 실패 전에 완료된 턴에서 누적된 결과를 보존합니다. 트립와이어를 발동시킨 결과는 예외의 `output`에서 확인할 수 있습니다. `MaxTurnsExceeded`처럼 러너가 관리하는 다른 실패에서도 완료된 도구 가드레일 결과는 이 목록에 보존됩니다. `stream_events()`에서 예외가 발생한 후에는 스트리밍 결과에서도 동일한 에이전트 및 도구 가드레일 누적 결과 목록을 확인할 수 있습니다. 러너가 관리하는 실행 경로 밖에서 예외가 발생하면 `run_data`은 `None`일 수 있습니다.

## 가드레일 구현 {#implementing-a-guardrail}

입력을 받아 [`GuardrailFunctionOutput`][agents.guardrail.GuardrailFunctionOutput]을 반환하는 함수를 제공해야 합니다. 이 예제에서는 함수 내부에서 에이전트를 실행합니다.

```python
from pydantic import BaseModel
from agents import (
    Agent,
    GuardrailFunctionOutput,
    InputGuardrailTripwireTriggered,
    RunContextWrapper,
    Runner,
    TResponseInputItem,
)
from agents.decorators import input_guardrail


class MathHomeworkOutput(BaseModel):
    is_math_homework: bool
    reasoning: str


guardrail_agent = Agent(  # (1)!
    name="Guardrail check",
    instructions="Check if the user is asking you to do their math homework.",
    output_type=MathHomeworkOutput,
)


@input_guardrail
async def math_guardrail(  # (2)!
    ctx: RunContextWrapper[None], agent: Agent, input: str | list[TResponseInputItem]
) -> GuardrailFunctionOutput:
    result = await Runner.run(guardrail_agent, input, context=ctx.context)

    return GuardrailFunctionOutput(
        output_info=result.final_output,  # (3)!
        tripwire_triggered=result.final_output.is_math_homework,
    )


agent = Agent(  # (4)!
    name="Customer support agent",
    instructions="You are a customer support agent. You help customers with their questions.",
    input_guardrails=[math_guardrail],
)


async def main():
    # This should trip the guardrail
    try:
        await Runner.run(agent, "Hello, can you help me solve for x: 2x + 3 = 11?")
        print("Guardrail didn't trip - this is unexpected")

    except InputGuardrailTripwireTriggered:
        print("Math homework guardrail tripped")
```

1. 이 에이전트를 가드레일 함수에서 사용합니다.
2. 에이전트의 입력과 컨텍스트를 받아 결과를 반환하는 가드레일 함수입니다.
3. 가드레일 결과에 추가 정보를 포함할 수 있습니다.
4. 워크플로를 정의하는 실제 에이전트입니다.

출력 가드레일도 비슷합니다.

```python
from pydantic import BaseModel
from agents import (
    Agent,
    GuardrailFunctionOutput,
    OutputGuardrailTripwireTriggered,
    RunContextWrapper,
    Runner,
)
from agents.decorators import output_guardrail


class MessageOutput(BaseModel):  # (1)!
    response: str


class MathOutput(BaseModel):  # (2)!
    reasoning: str
    is_math: bool


guardrail_agent = Agent(
    name="Guardrail check",
    instructions="Check if the output includes any math.",
    output_type=MathOutput,
)


@output_guardrail
async def math_guardrail(  # (3)!
    ctx: RunContextWrapper, agent: Agent, output: MessageOutput
) -> GuardrailFunctionOutput:
    result = await Runner.run(guardrail_agent, output.response, context=ctx.context)

    return GuardrailFunctionOutput(
        output_info=result.final_output,
        tripwire_triggered=result.final_output.is_math,
    )


agent = Agent(  # (4)!
    name="Customer support agent",
    instructions="You are a customer support agent. You help customers with their questions.",
    output_guardrails=[math_guardrail],
    output_type=MessageOutput,
)


async def main():
    # This should trip the guardrail
    try:
        await Runner.run(agent, "Hello, can you help me solve for x: 2x + 3 = 11?")
        print("Guardrail didn't trip - this is unexpected")

    except OutputGuardrailTripwireTriggered:
        print("Math output guardrail tripped")
```

1. 실제 에이전트의 출력 타입입니다.
2. 가드레일의 출력 타입입니다.
3. 에이전트의 출력을 받아 결과를 반환하는 가드레일 함수입니다.
4. 워크플로를 정의하는 실제 에이전트입니다.

마지막으로, 다음은 도구 가드레일의 코드 예제입니다.

```python
import json
from agents import (
    Agent,
    Runner,
    ToolGuardrailFunctionOutput,
)
from agents.decorators import tool, tool_input_guardrail, tool_output_guardrail


@tool_input_guardrail
def block_secrets(data):
    args = json.loads(data.context.tool_arguments or "{}")
    if "sk-" in json.dumps(args):
        return ToolGuardrailFunctionOutput.reject_content(
            "Remove secrets before calling this tool."
        )
    return ToolGuardrailFunctionOutput.allow()


@tool_output_guardrail
def redact_output(data):
    text = str(data.output or "")
    if "sk-" in text:
        return ToolGuardrailFunctionOutput.reject_content("Output contained sensitive data.")
    return ToolGuardrailFunctionOutput.allow()


@tool(
    tool_input_guardrails=[block_secrets],
    tool_output_guardrails=[redact_output],
)
def classify_text(text: str) -> str:
    """Classify text for internal routing."""
    return f"length:{len(text)}"


agent = Agent(name="Classifier", tools=[classify_text])
result = Runner.run_sync(agent, "hello world")
print(result.final_output)
```