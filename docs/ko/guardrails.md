---
search:
  exclude: true
---
# 가드레일

가드레일을 사용하면 사용자 입력과 에이전트 출력을 검사하고 검증할 수 있습니다. 예를 들어 매우 지능적이어서 느리고 비용이 많이 드는 모델을 사용해 고객 요청을 처리하는 에이전트가 있다고 가정해 보겠습니다. 악의적인 사용자가 모델에 수학 숙제를 도와달라고 요청하는 상황은 원하지 않을 것입니다. 따라서 빠르고 저렴한 모델로 가드레일을 실행할 수 있습니다. 가드레일이 악의적인 사용을 감지하면 즉시 오류를 발생시켜 시간과 비용을 절약할 수 있습니다. 차단 실행에서는 고비용 모델이 시작되지 않도록 보장하지만, 병렬 실행에서는 가드레일이 완료되기 전에 고비용 모델이 이미 시작되었을 수 있습니다. 자세한 내용은 아래의 "실행 모드"를 참조하세요.

가드레일에는 두 가지 종류가 있습니다.

1. 입력 가드레일은 최초 사용자 입력을 검사하며, 핸드오프 후의 입력도 검사할 수 있습니다.
2. 출력 가드레일은 최종 에이전트 출력에서 실행됩니다.

## 워크플로 경계 {#workflow-boundaries}

가드레일은 에이전트와 도구에 연결되지만, 워크플로의 동일한 지점에서 모두 실행되는 것은 아닙니다.

-   **입력 가드레일**은 기본적으로 첫 번째 에이전트에 대해서만 실행됩니다. 또한 [각 핸드오프 후 대상 에이전트의 입력을 검사](#input-guardrails-after-a-handoff)할 수 있습니다.
-   **출력 가드레일**은 최종 출력을 생성하는 에이전트에 대해서만 실행됩니다.
-   **도구 가드레일**은 서버에서 가드레일을 구성한 로컬 MCP 도구를 포함해 가드레일이 적용된 모든 함수 도구 호출에서 실행되며, 입력 가드레일은 실행 전에, 출력 가드레일은 실행 후에 실행됩니다.

관리자, 핸드오프 또는 위임된 전문 에이전트가 포함된 워크플로에서 각 사용자 정의 함수 도구 호출 전후에 검사가 필요하다면 에이전트 수준의 입력 및 출력 가드레일에만 의존하지 말고 도구 가드레일을 사용하세요.

## 입력 가드레일 {#input-guardrails}

가드레일은 외부 분류기를 직접 호출할 수 있으며, 다른 에이전트를 실행할 필요가 없습니다. 네이티브 OpenAI Decisions 클라이언트 예제는 [Decisions API](models/index.md#decisions-api)를 참조하세요.

입력 가드레일은 다음 3단계로 실행됩니다.

1. 먼저 가드레일은 에이전트에 전달된 것과 동일한 입력을 받습니다.
2. 다음으로 가드레일 함수가 실행되어 [`GuardrailFunctionOutput`][agents.guardrail.GuardrailFunctionOutput]을 생성하며, 이는 다시 [`InputGuardrailResult`][agents.guardrail.InputGuardrailResult]로 래핑됩니다.
3. 마지막으로 [`.tripwire_triggered`][agents.guardrail.GuardrailFunctionOutput.tripwire_triggered]가 true인지 확인합니다. true이면 [`InputGuardrailTripwireTriggered`][agents.exceptions.InputGuardrailTripwireTriggered] 예외가 발생하므로 사용자에게 적절히 응답하거나 예외를 처리할 수 있습니다.

### 실행 모드 {#execution-modes}

최초 입력에 대해 가드레일은 두 가지 실행 모드를 지원합니다.

- **병렬 실행**(기본값, `run_in_parallel=True`): 가드레일이 에이전트 실행과 동시에 실행됩니다. 둘이 동시에 시작되므로 지연 시간이 가장 짧습니다. 하지만 가드레일의 트립와이어가 트리거되었을 때는 에이전트가 취소되기 전에 이미 토큰을 소비하고 도구를 실행했을 수 있습니다.

- **차단 실행**(`run_in_parallel=False`): 가드레일이 에이전트가 시작되기 *전에* 실행되어 완료됩니다. 가드레일 트립와이어가 트리거되면 에이전트가 실행되지 않으므로 토큰 소비와 도구 실행을 방지할 수 있습니다. 비용 최적화가 필요하거나 도구 호출로 발생할 수 있는 부작용을 피하고 싶을 때 적합합니다.

러너에 [세션](sessions/index.md)을 전달하면 입력 가드레일이 입력을 거부하더라도 기본적으로 사용자 입력을 저장합니다. 이는 스트리밍 여부와 관계없이 두 모드 모두에 적용됩니다. 나중에 동일한 세션으로 실행하면 거부된 입력이 모델로 전송될 수 있습니다. 해당 입력이 세션 기록에 포함되지 않도록 하려면 애플리케이션에서 이를 검사하고 검사를 통과한 경우에만 러너를 호출하세요.

### 핸드오프 후 입력 가드레일 {#input-guardrails-after-a-handoff}

각 대상 에이전트가 받는 내용을 검사하려면 해당 에이전트에 `input_guardrails`을 연결하고 러너에 `RunConfig(run_handoff_input_guardrails=True)`을 전달하세요. 각 핸드오프 후 러너는 대상 에이전트의 첫 번째 모델 호출을 실행하기 전에 해당 에이전트의 검사가 통과할 때까지 기다리며, 이는 `run_in_parallel=True`로 구성된 가드레일에도 적용됩니다. 러너는 `RunConfig.input_guardrails`을 반복하지 않습니다.

트립와이어는 대상 모델 호출을 중단합니다. 소스 에이전트의 도구, 핸드오프 콜백, 대상 설정은 이미 실행되었을 수 있습니다.

로컬 기록을 사용하면 검사는 핸드오프 및 모델 입력 필터가 실행된 후의 입력 항목을 받습니다. 새로운 `auto_previous_response_id=True` 체인을 사용하면 검사에는 서버로 이미 전송된 도구 결과 등 동일한 실행의 이전 항목도 포함됩니다. 러너는 사용자 정의 모델이 제공한 추가 컨텍스트를 검사할 수 없습니다.

러너는 서버 기록을 가져오지 않습니다. `conversation_id`를 사용하거나, 초기 `previous_response_id`을 제공하거나, 서버 관리 기록을 재개하면 가드레일이 적용된 핸드오프에서 `UserError`이 발생합니다. 이 옵션을 서버 관리 기록 및 `call_model_input_filter`와 함께 사용하면 실행이 시작되기 전에 `UserError`가 발생합니다. 입력 및 기록에 관한 다른 제한 사항은 [`RunConfig.run_handoff_input_guardrails`][agents.run.RunConfig.run_handoff_input_guardrails]을 참조하세요.

승인을 위해 일시 중지되는 실행에서는 로컬 기록을 사용하고 처음부터 그리고 재개할 때마다 이 옵션을 활성화하세요. 재개할 때 이 옵션을 생략하면 러너에서 `UserError`이 발생합니다. 옵션을 활성화한 상태로 동일한 `RunState`을 다시 시도하세요. 대상의 첫 번째 모델 응답이 성공하기 전에 가드레일이 적용된 핸드오프 도중 생성된 체크포인트는 재개할 수 없습니다.

## 출력 가드레일 {#output-guardrails}

출력 가드레일은 다음 3단계로 실행됩니다.

1. 먼저 가드레일은 에이전트가 생성한 출력을 받습니다.
2. 다음으로 가드레일 함수가 실행되어 [`GuardrailFunctionOutput`][agents.guardrail.GuardrailFunctionOutput]을 생성하며, 이는 다시 [`OutputGuardrailResult`][agents.guardrail.OutputGuardrailResult]로 래핑됩니다.
3. 마지막으로 [`.tripwire_triggered`][agents.guardrail.GuardrailFunctionOutput.tripwire_triggered]가 true인지 확인합니다. true이면 [`OutputGuardrailTripwireTriggered`][agents.exceptions.OutputGuardrailTripwireTriggered] 예외가 발생하므로 사용자에게 적절히 응답하거나 예외를 처리할 수 있습니다.

!!! Note

    출력 가드레일은 최종 에이전트 출력에서 실행되도록 설계되었으므로, 에이전트가 *마지막* 에이전트인 경우에만 해당 에이전트의 가드레일이 실행됩니다. 입력 가드레일과 마찬가지로 가드레일은 대개 실제 에이전트와 관련이 있기 때문에 이렇게 동작합니다. 에이전트마다 서로 다른 가드레일을 실행하므로 코드를 같은 위치에 배치하면 가독성에 도움이 됩니다.

    출력 가드레일은 항상 에이전트가 완료된 후 실행되므로 `run_in_parallel` 매개변수를 지원하지 않습니다.

출력 트립와이어와 가드레일 함수가 발생시킨 예외는 세션 동작이 서로 다릅니다. 트립와이어는 최종 출력 후보를 거부합니다. 트립와이어가 작동하면 러너는 구성된 세션에 이미 완료된 도구 호출 및 도구 출력 항목과 해당 호출을 재현하는 데 필요한 추론 컨텍스트를 저장하도록 요청하되, 거부된 최종 출력 후보는 제외합니다. 러너는 스트리밍 및 비스트리밍 실행 모두에 이 트립와이어 규칙을 적용합니다. 가드레일 함수가 트립와이어 결과를 반환하는 대신 예외를 발생시키면 러너는 판정 결과를 알 수 없는 것으로 처리하고, 가드레일 예외를 노출하기 전에 구성된 세션에 완료된 최종 턴 항목을 저장하도록 요청합니다. 해당 세션 쓰기도 실패하면 세션 쓰기 오류가 우선합니다. 스트리밍 실행은 비스트리밍 실행과 동일한 저장 순서를 사용하며 `stream_events()`에서 최종 예외를 발생시킵니다. 출력 가드레일이 실행되는 동안 [`RunResultStreaming.cancel()`][agents.result.RunResultStreaming.cancel]을 즉시 호출하면 진행 중인 가드레일이 취소되고 최종 턴의 세션 쓰기는 시작되지 않습니다.

실행을 종료하는 함수 도구 출력은 에이전트 수준 출력 가드레일이 값을 검사하기 전에 도구가 이미 실행되었으므로 추가 처리가 필요합니다. [`Agent.tool_use_behavior`][agents.agent.Agent.tool_use_behavior]이 해당 도구 결과를 최종 출력으로 사용하고 출력 트립와이어가 이를 거부하는 경우, SDK는 검증된 필드에서 함수 호출과 출력 쌍을 다시 구성할 수 있을 때만 재현에 유효한 쌍을 유지합니다. 유지되는 `function_call_output` 페이로드는 기본 텍스트 `"Output withheld by an output guardrail."`로 대체되며, 원래 도구 출력 페이로드는 세션, `RunState`, 스트리밍 결과 상태 또는 샌드박스 메모리 입력에 유지되지 않습니다. SDK는 재현에 필요한 검증된 함수 호출 메타데이터를 유지하며 여기에는 함수 인수가 포함되므로, 해당 메타데이터에는 거부된 출력에도 나타난 데이터가 포함될 수 있습니다. 현재 응답의 [`OutputGuardrailResult`][agents.guardrail.OutputGuardrailResult] 객체에서도 `agent_output`을 결정된 대체 텍스트로 바꾸고 `output_info`를 비웁니다. 현재 응답의 [`ToolOutputGuardrailResult`][agents.tool_guardrails.ToolOutputGuardrailResult] 객체는 허용 또는 거부 동작 유형을 유지하지만, 페이로드가 포함된 `output_info`와 거부 메시지를 동일한 대체 텍스트로 바꿉니다. 이전에 허용된 턴과 가드레일 결과는 변경되지 않습니다. 응답에 추론이나 SDK에서 안전하게 정제할 수 없는 다른 형태가 포함된 경우, SDK는 거부된 출력 페이로드를 유지하는 대신 현재 응답의 전체 후행 구간을 폐기합니다. 예외를 발생시킨 가드레일 함수는 거부 판정을 반환한 것이 아니므로, 완료된 종료 도구 턴에는 위에서 설명한 예외 저장 동작이 적용됩니다.

애플리케이션에 데이터가 포함되지 않은 다른 대체 텍스트가 필요한 경우 [`RunConfig.output_guardrail_blocked_message`][agents.run.RunConfig.output_guardrail_blocked_message]를 비어 있지 않은 문자열이나 동기 포매터로 설정하세요. 포매터는 SDK 기본값, 가드레일 이름, 에이전트 및 현재 실행 컨텍스트가 포함된 [`OutputGuardrailBlockedMessageArgs`][agents.run.OutputGuardrailBlockedMessageArgs]을 받습니다. 거부된 도구 출력이나 가드레일 `output_info`은 절대 받지 않습니다. 반환된 텍스트는 SDK가 정제된 종료 도구 턴을 유지하는 모든 위치에 저장되고 재현되므로 민감한 데이터를 포함하지 않도록 하고 실행 컨텍스트의 비밀 정보를 복사하지 마세요. 포매터가 예외를 발생시키거나, `None`을 반환하거나, 비어 있거나 문자열이 아닌 값을 반환하거나, awaitable을 생성하면 SDK는 기본 대체 텍스트를 사용합니다. `RunConfig`이 생성될 때 비동기 포매터 함수는 거부됩니다.

```python
from agents import OutputGuardrailBlockedMessageArgs, RunConfig


def blocked_message(args: OutputGuardrailBlockedMessageArgs[dict[str, str]]) -> str:
    return f"Output blocked by policy: {args.guardrail_name}."


run_config = RunConfig(output_guardrail_blocked_message=blocked_message)
```

## 도구 가드레일 {#tool-guardrails}

도구 가드레일은 **`FunctionTool` 인스턴스**를 래핑하고, 해당 도구의 호출을 실행 전후에 검증하거나 차단할 수 있게 합니다. 도구 자체에 구성되며 해당 도구가 호출될 때마다 실행됩니다.

- 입력 도구 가드레일은 도구가 실행되기 전에 실행되며 호출을 건너뛰거나, 출력을 메시지로 바꾸거나, 트립와이어를 발생시킬 수 있습니다.
- 출력 도구 가드레일은 도구가 실행된 후 실행되며 출력을 바꾸거나 트립와이어를 발생시킬 수 있습니다.
- 함수 도구에 승인이 필요한 경우, 입력 도구 가드레일은 일반적으로 승인 후 실행 직전에 실행됩니다. 승인 대기 인터럽션(중단 처리)이 발생하기 전에 이러한 입력 검사를 실행하려면 [`RunConfig.tool_execution`][agents.run.RunConfig.tool_execution]을 [`ToolExecutionConfig(pre_approval_tool_input_guardrails=True)`][agents.run.ToolExecutionConfig]로 설정하세요. 이 승인 전 검사를 통과한 호출도 도구 실행 전에 승인 후 다시 검사됩니다.
- 도구 가드레일은 `FunctionTool` 실행 파이프라인을 사용합니다. `tool` 또는 [`function_tool`][agents.tool.function_tool]로 생성한 사용자 정의 도구에 직접 연결할 수 있습니다. 로컬 MCP 서버에서 `tool_input_guardrails` 및 `tool_output_guardrails`을 설정할 수도 있습니다. SDK는 해당 목록을 그 서버가 노출하는 모든 도구에 연결합니다. 핸드오프는 함수 도구 파이프라인이 아닌 SDK의 핸드오프 파이프라인을 통해 실행되므로 도구 가드레일은 핸드오프 호출 자체에 적용되지 않습니다. 호스티드 도구(`WebSearchTool`, `FileSearchTool`, `HostedMCPTool`, `CodeInterpreterTool`, `ImageGenerationTool`)와 기본 제공 실행 도구(`ComputerTool`, `ShellTool`, `ApplyPatchTool`, `LocalShellTool`)는 이 가드레일 파이프라인을 사용하지 않으며, [`Agent.as_tool()`][agents.agent.Agent.as_tool]은 현재 도구 가드레일 옵션을 직접 노출하지 않습니다. 로컬 MCP 구성에 대해서는 [MCP 서버 도구 가드레일](mcp.md#tool-guardrails)을 참조하세요.

자세한 내용은 아래 코드 스니펫을 참조하세요.

## 트립와이어 {#tripwires}

에이전트 입력이나 출력이 가드레일을 통과하지 못하면 가드레일이 트립와이어로 이를 알릴 수 있습니다. 러너는 즉시 `InputGuardrailTripwireTriggered` 또는 `OutputGuardrailTripwireTriggered` 예외를 발생시키고 에이전트 실행을 중단합니다. 도구 가드레일은 이에 대응하는 `ToolInputGuardrailTripwireTriggered` 및 `ToolOutputGuardrailTripwireTriggered` 예외를 사용합니다.

에이전트 수준 트립와이어에서는 예외의 `guardrail_result`가 트립와이어를 트리거한 가드레일을 식별합니다. 러너가 발생시킨 입력 트립와이어의 경우 `exception.run_data.input_guardrail_results`에는 실행이 중단되기 전에 완료된 모든 입력 가드레일 결과가 포함되며, 여기에는 트립와이어를 트리거한 결과도 포함됩니다. 출력 트립와이어는 `exception.run_data.output_guardrail_results`를 통해 이에 상응하는 누적 결과를 제공합니다.

반면 도구 트립와이어 예외는 트리거한 `guardrail` 및 `output`을 직접 노출합니다. 해당 예외의 `run_data.tool_input_guardrail_results` 및 `run_data.tool_output_guardrail_results` 목록에는 실패 전 완료된 턴에서 누적된 결과가 유지되며, 트리거한 결과는 예외의 `output`를 통해 확인할 수 있습니다. `MaxTurnsExceeded` 같은 러너 관리 하의 다른 실패도 완료된 도구 가드레일 결과를 이 목록에 유지합니다. `stream_events()`이 예외를 발생시킨 후 스트리밍 결과에는 누적된 동일한 에이전트 및 도구 가드레일 결과 목록이 노출됩니다. 러너 관리 실행 경로 외부에서 예외가 발생하면 `run_data`는 `None`일 수 있습니다.

## 가드레일 구현 {#implementing-a-guardrail}

입력을 받고 [`GuardrailFunctionOutput`][agents.guardrail.GuardrailFunctionOutput]을 반환하는 함수를 제공해야 합니다. 이 예제에서는 내부적으로 에이전트를 실행하여 이를 구현합니다.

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
2. 에이전트의 입력과 컨텍스트를 받고 결과를 반환하는 가드레일 함수입니다.
3. 가드레일 결과에 추가 정보를 포함할 수 있습니다.
4. 워크플로를 정의하는 실제 에이전트입니다.

출력 가드레일도 이와 유사합니다.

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

1. 실제 에이전트의 출력 유형입니다.
2. 가드레일의 출력 유형입니다.
3. 에이전트의 출력을 받고 결과를 반환하는 가드레일 함수입니다.
4. 워크플로를 정의하는 실제 에이전트입니다.

마지막으로 도구 가드레일 예제입니다.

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