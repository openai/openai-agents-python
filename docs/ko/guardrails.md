---
search:
  exclude: true
---
# 가드레일

가드레일을 사용하면 사용자 입력과 에이전트 출력을 검사하고 검증할 수 있습니다. 예를 들어, 성능이 매우 뛰어나지만 그만큼 느리고 비용이 많이 드는 모델로 고객 요청을 처리하는 에이전트가 있다고 가정해 보겠습니다. 악의적인 사용자가 이 모델에 수학 숙제를 도와달라고 요청하는 것은 원하지 않을 것입니다. 이때 빠르고 저렴한 모델로 가드레일을 실행할 수 있습니다. 가드레일이 악의적인 사용을 감지하면 즉시 오류를 발생시켜 시간과 비용을 절약할 수 있습니다. 차단 실행은 비용이 많이 드는 모델이 시작되지 않도록 보장합니다. 병렬 실행에서는 가드레일이 완료되기 전에 해당 모델이 이미 시작되었을 수 있습니다. 자세한 내용은 아래 "실행 모드"를 참조하세요.

가드레일에는 두 가지 종류가 있습니다.

1. 입력 가드레일은 초기 입력과 재개 전에 스테이징한 새 입력을 검사합니다. 핸드오프 이후에도 검사를 활성화할 수 있습니다.
2. 출력 가드레일은 에이전트가 제안한 답변을 러너가 수락하기 전에 검사합니다.

## 워크플로 경계 {#workflow-boundaries}

다음 기본 동작은 사용자 요청이 하나인 실행에 적용됩니다. [실행 중 후속 요청](#input-guardrails-for-live-messages)이 들어오면 다른 에이전트에서도 검사가 실행될 수 있습니다.

-   시작 에이전트의 **입력 가드레일**은 초기 입력을 검사합니다. 활성 에이전트의 가드레일은 [재개 전에 추가한 입력](results.md#add-input-before-resuming)을 검사합니다. [각 핸드오프 이후 대상 에이전트의 입력을 검사](#input-guardrails-after-a-handoff)할 수도 있습니다.
-   **출력 가드레일**은 후보 답변을 생성한 에이전트에서 해당 답변을 검사합니다.
-   **도구 가드레일**은 가드레일이 설정된 함수 도구를 호출할 때마다 실행됩니다. 로컬 MCP 도구도 해당 서버에 가드레일이 설정되어 있으면 여기에 포함됩니다. 입력 가드레일은 실행 전에, 출력 가드레일은 실행 후에 동작합니다.

관리자 에이전트, 핸드오프 또는 위임을 받은 전문 에이전트가 포함된 워크플로에서 커스텀 함수 도구를 호출할 때마다 호출 전이나 후 또는 양쪽 모두에서 검사가 필요하다면, 에이전트 수준의 입출력 가드레일에만 의존하지 말고 도구 가드레일을 사용하세요.

## 입력 가드레일 {#input-guardrails}

가드레일은 외부 분류기를 직접 호출할 수 있으며, 다른 에이전트를 실행할 필요는 없습니다. OpenAI Decisions 네이티브 클라이언트 예제는 [Decisions API](models/index.md#decisions-api)를 참조하세요.

입력 가드레일은 3단계로 실행됩니다.

1. 가드레일은 초기 입력, 새 입력 배치 또는 핸드오프 이후 대상 에이전트에 전달될 입력을 받습니다.
2. 가드레일 함수가 실행되어 [`GuardrailFunctionOutput`][agents.guardrail.GuardrailFunctionOutput]을 생성하고, 이 출력은 [`InputGuardrailResult`][agents.guardrail.InputGuardrailResult]로 래핑됩니다.
3. 마지막으로 [`.tripwire_triggered`][agents.guardrail.GuardrailFunctionOutput.tripwire_triggered]가 참인지 확인합니다. 참이면 [`InputGuardrailTripwireTriggered`][agents.exceptions.InputGuardrailTripwireTriggered] 예외가 발생하므로, 사용자에게 적절히 응답하거나 예외를 처리할 수 있습니다.

`RunState.add_input()`를 사용해 재개 전에 새 입력을 스테이징합니다. 러너는 다음 모델 호출 전에 활성 에이전트와 `RunConfig`의 입력 가드레일 검사가 끝날 때까지 기다립니다. [추론 기한 연장](running_agents.md#resume-in-another-process)만 하는 경우 가드레일은 `configuration_update` 하나가 들어 있는 목록을 받습니다. 사용자 메시지가 필요한 가드레일은 이 연장을 차단합니다.

### 실행 모드 {#execution-modes}

초기 입력에 대해 가드레일은 두 가지 실행 모드를 지원합니다.

- **병렬 실행**(기본값, `run_in_parallel=True`): 가드레일은 에이전트와 동시에 실행됩니다. 둘이 동시에 시작하므로 지연 시간이 가장 짧습니다. 그러나 가드레일의 트립와이어가 발동하면 에이전트가 취소되기 전에 이미 토큰을 소비하고 도구를 실행했을 수 있습니다.

- **차단 실행**(`run_in_parallel=False`): 가드레일은 에이전트가 시작되기 **전에** 실행을 완료합니다. 가드레일의 트립와이어가 발동하면 에이전트가 실행되지 않으므로 토큰 소비와 도구 실행을 방지할 수 있습니다. 비용을 최적화하거나 도구 호출의 잠재적 부작용을 피하려는 경우에 적합합니다.

입력 가드레일은 판정을 반환하기 전에 실패할 수 있습니다. 예를 들어 가드레일이 호출하는 서비스에서 HTTP 500을 반환할 수 있습니다. 러너는 클라이언트의 예외를 전파할 수 있습니다. `InputGuardrailTripwireTriggered`만 포착하면 거부는 처리할 수 있지만 이러한 오류는 처리하지 못합니다.

[스트리밍 실행](streaming.md#choose-what-to-show-users)에서는 `result.stream_events()`을 순회하는 `async for` 루프를 감싸 오류를 처리하세요. 병렬 가드레일에서는 검사에 실패하기 전에 텍스트를 받을 수 있습니다. 메인 에이전트가 시작되기 전에 반드시 통과해야 하는 검사에는 `run_in_parallel=False`를 설정하세요. 검사 자체는 여전히 실패할 수 있습니다.

러너에 [세션](sessions/index.md)을 전달하면 입력 가드레일이 초기 사용자 입력을 거부하더라도 기본적으로 해당 입력이 저장됩니다. 이는 두 실행 모드 모두에 적용되며, 스트리밍 여부와도 무관합니다. 이후 같은 세션으로 실행하면 해당 입력이 모델로 전송될 수 있습니다. 세션 기록에 남기지 않으려면 러너를 호출하기 전에 애플리케이션에서 입력을 검사하세요.

`RunState`에 스테이징한 입력의 경우, 러너는 새 배치를 세션에 저장하기 전에 검사합니다. 이 검사에 실패하면 재시도하기 전에 [스테이징된 입력을 검토](results.md#add-input-before-resuming)하세요. 이후 핸드오프 검사는 세션에 배치가 저장된 후에 모델 호출을 차단할 수 있습니다.

### 핸드오프 이후의 입력 가드레일 {#input-guardrails-after-a-handoff}

각 대상 에이전트가 받는 입력을 검사하려면 해당 에이전트에 `input_guardrails`를 연결하고 러너에 `RunConfig(run_handoff_input_guardrails=True)`를 전달하세요. 각 핸드오프 이후 러너는 대상 에이전트의 첫 모델 호출 전에 해당 에이전트의 검사가 통과할 때까지 기다립니다. 이는 `run_in_parallel=True`으로 설정된 가드레일에도 적용됩니다. 이 핸드오프 검사에서는 `RunConfig.input_guardrails`을 반복하지 않습니다.

트립와이어가 발동하면 대상 에이전트의 모델 호출이 중단됩니다. 다만 소스 에이전트의 도구 실행, 핸드오프 콜백 호출, 대상 에이전트의 초기 설정은 이미 이루어졌을 수 있습니다.

로컬 기록을 사용하는 경우, 검사는 핸드오프 필터와 모델 입력 필터가 적용된 후의 입력 항목을 받습니다. 새 `auto_previous_response_id=True` 체인을 사용하는 경우, 이미 서버로 전송된 도구 결과처럼 같은 실행의 이전 항목도 검사에 포함됩니다. 러너는 커스텀 모델이 제공하는 추가 컨텍스트를 검사할 수 없습니다.

러너는 서버 기록을 가져오지 않습니다. `conversation_id`을 사용하거나 초기 `previous_response_id`을 제공하거나 서버에서 관리하는 기록을 재개하면, 가드레일이 설정된 핸드오프에서 `UserError`가 발생합니다. 이 옵션을 서버에서 관리하는 기록 및 `call_model_input_filter`와 함께 사용하면 실행이 시작되기 전에 `UserError`이 발생합니다. 입력 및 기록에 관한 기타 제약 사항은 [`RunConfig.run_handoff_input_guardrails`][agents.run.RunConfig.run_handoff_input_guardrails]를 참조하세요.

승인을 위해 일시 중지되는 실행에서는 로컬 기록을 사용하고, 처음 시작할 때와 재개할 때마다 이 옵션을 활성화하세요. 재개 시 이 옵션을 생략하면 러너가 `UserError`를 발생시킵니다. 옵션을 활성화한 상태로 동일한 `RunState`을 다시 시도하세요. 가드레일이 설정된 핸드오프 중 대상 에이전트의 첫 모델 응답이 성공적으로 반환되기 전에 생성한 체크포인트에서는 실행을 재개할 수 없습니다.

### 실시간 메시지의 입력 가드레일 {#input-guardrails-for-live-messages}

활성 에이전트는 [실시간 메시지](running_agents.md#send-input-to-an-active-run)를 검사합니다. 핸드오프 이후 수신 에이전트가 같은 메시지를 두 번 검사할 수 있습니다.

1. 러너는 활성 에이전트와 `RunConfig`의 입력 가드레일로 새 배치를 검사합니다. `run_handoff_input_guardrails=False`인 경우에도 이 검사는 실행됩니다. 검사에서 배치를 거부하면 실시간 메시지는 큐에 남습니다.
2. [핸드오프 검사](#input-guardrails-after-a-handoff)를 활성화하면 수신 에이전트는 첫 모델 호출 전에 전체 입력도 검사합니다. 이 검사에 실패하면 큐는 이미 비어 있고 세션에는 해당 메시지가 저장되어 있을 수 있습니다.

대체 메시지를 보내기 전에 [메시지가 어디에 있는지 확인](results.md#add-input-before-resuming)하세요.

## 출력 가드레일 {#output-guardrails}

[실시간 입력](running_agents.md#send-input-to-an-active-run)을 사용하면 답변 후 후속 요청이 새 턴을 시작할 수 있습니다. 후보 답변을 생성하는 각 에이전트는 자체 출력 가드레일을 실행합니다. 예를 들어 후속 요청으로 핸드오프가 발생하면 러너는 첫 번째 에이전트의 답변을 검사한 다음 수신 에이전트의 답변을 검사할 수 있습니다.

출력 가드레일은 3단계로 실행됩니다.

1. 먼저 가드레일은 에이전트가 생성한 출력을 받습니다.
2. 가드레일 함수가 실행되어 [`GuardrailFunctionOutput`][agents.guardrail.GuardrailFunctionOutput]을 생성하고, 이 출력은 [`OutputGuardrailResult`][agents.guardrail.OutputGuardrailResult]로 래핑됩니다.
3. 마지막으로 [`.tripwire_triggered`][agents.guardrail.GuardrailFunctionOutput.tripwire_triggered]가 참인지 확인합니다. 참이면 [`OutputGuardrailTripwireTriggered`][agents.exceptions.OutputGuardrailTripwireTriggered] 예외가 발생하므로, 사용자에게 적절히 응답하거나 예외를 처리할 수 있습니다.

!!! Note

    종료 훅과 출력 가드레일은 여러 번 실행될 수 있습니다. [최종 출력](results.md#final-output)을 게시하기 전에 `Runner.run()`이 반환되거나 `result.stream_events()`를 모두 소비할 때까지 기다리세요.

    출력 가드레일은 항상 에이전트 실행이 완료된 후 동작하므로 `run_in_parallel` 매개변수를 지원하지 않습니다.

출력 트립와이어가 발동한 경우와 가드레일 함수가 예외를 발생시킨 경우의 세션 동작은 서로 다릅니다. 트립와이어는 후보 최종 출력을 거부합니다. 트립와이어가 발동하면 러너는 설정된 세션에 거부된 후보 최종 출력을 제외하고, 이미 완료된 도구 호출 및 도구 출력 항목과 해당 호출을 재생하는 데 필요한 추론 컨텍스트를 저장하도록 요청합니다. 러너는 스트리밍 실행과 비스트리밍 실행 모두에 이 트립와이어 규칙을 적용합니다. 가드레일 함수가 트립와이어 결과를 반환하는 대신 예외를 발생시키면, 러너는 판정을 알 수 없는 것으로 처리하고 가드레일 예외를 전파하기 전에 설정된 세션에 완료된 최종 턴 항목을 저장하도록 요청합니다. 세션 저장도 실패하면 세션 저장 오류가 우선합니다. 스트리밍 실행은 비스트리밍 실행과 동일한 저장 순서를 따르며 `stream_events()`에서 최종 예외를 발생시킵니다. 출력 가드레일이 실행되는 동안 [`RunResultStreaming.cancel()`][agents.result.RunResultStreaming.cancel]을 즉시 호출하면 진행 중인 가드레일이 취소되고 최종 턴을 세션에 저장하는 작업은 시작되지 않습니다.

함수 도구의 결과가 최종 출력이 되는 경우에는 에이전트 수준의 출력 가드레일이 값을 검사하기 전에 도구가 이미 실행되므로 추가 처리가 필요합니다. [`Agent.tool_use_behavior`][agents.agent.Agent.tool_use_behavior]에 따라 도구 결과가 최종 출력이 되고 출력 트립와이어가 이를 거부하면, SDK는 검증된 필드로 함수 호출과 출력의 쌍을 재구성할 수 있을 때만 재생 가능한 쌍을 보존합니다. 보존되는 `function_call_output` 페이로드는 기본 텍스트 `"Output withheld by an output guardrail."`으로 대체됩니다. 원래 도구 출력 페이로드는 세션, `RunState`, 스트리밍 결과 상태 또는 샌드박스 메모리 입력에 남지 않습니다. 다만 SDK는 함수 인수를 포함해 재생에 필요한 검증된 함수 호출 메타데이터를 보존하므로, 이 메타데이터에 거부된 출력에도 포함된 데이터가 남을 수 있습니다. 현재 응답의 [`OutputGuardrailResult`][agents.guardrail.OutputGuardrailResult] 객체에서도 `agent_output`을 확정된 대체 텍스트로 바꾸고 `output_info`를 비웁니다. 현재 응답의 [`ToolOutputGuardrailResult`][agents.tool_guardrails.ToolOutputGuardrailResult] 객체는 허용 또는 거부 동작 유형을 유지하되, 페이로드를 담은 `output_info`과 거부 메시지를 동일한 대체 텍스트로 바꿉니다. 이전에 수락된 턴과 가드레일 결과는 그대로 유지됩니다. 응답에 추론이나 SDK가 안전하게 정제할 수 없는 다른 형태의 데이터가 포함되어 있으면, SDK는 거부된 출력 페이로드를 보존하지 않고 현재 응답에 해당하는 뒷부분 전체를 삭제합니다. 예외를 발생시킨 가드레일 함수는 거부 판정을 반환한 것이 아니므로, 도구 결과를 최종 출력으로 사용한 완료된 턴에는 위에서 설명한 예외 발생 시의 저장 동작이 적용됩니다.

애플리케이션에서 데이터를 포함하지 않는 다른 대체 텍스트가 필요하면 [`RunConfig.output_guardrail_blocked_message`][agents.run.RunConfig.output_guardrail_blocked_message]에 비어 있지 않은 문자열이나 동기 포매터를 설정하세요. 포매터는 SDK 기본값, 가드레일 이름, 에이전트, 활성 실행 컨텍스트가 담긴 [`OutputGuardrailBlockedMessageArgs`][agents.run.OutputGuardrailBlockedMessageArgs]를 받습니다. 거부된 도구 출력이나 가드레일의 `output_info`는 전달되지 않습니다. 반환된 텍스트는 SDK가 정제된 최종 도구 턴을 보존하는 모든 위치에서 저장되고 재생되므로, 민감한 데이터를 포함하거나 실행 컨텍스트의 비밀 정보를 복사하지 마세요. 포매터가 예외를 발생시키거나 `None`, 빈 값 또는 문자열이 아닌 값을 반환하거나, 어웨이터블(awaitable)을 생성하면 SDK는 기본 대체 텍스트를 사용합니다. 비동기 포매터 함수는 `RunConfig`을 생성할 때 거부됩니다.

```python
from agents import OutputGuardrailBlockedMessageArgs, RunConfig


def blocked_message(args: OutputGuardrailBlockedMessageArgs[dict[str, str]]) -> str:
    return f"Output blocked by policy: {args.guardrail_name}."


run_config = RunConfig(output_guardrail_blocked_message=blocked_message)
```

## 도구 가드레일 {#tool-guardrails}

도구 가드레일은 **`FunctionTool` 인스턴스**를 감싸며, 도구가 실행되기 전이나 후에 해당 호출을 검증하거나 차단할 수 있게 해 줍니다. 도구 자체에 설정하며, 해당 도구가 호출될 때마다 실행됩니다.

- 입력 도구 가드레일은 도구가 실행되기 전에 동작하며, 호출을 건너뛰거나 출력을 메시지로 대체하거나 트립와이어를 발동시킬 수 있습니다.
- 출력 도구 가드레일은 도구가 실행된 후에 동작하며, 출력을 대체하거나 트립와이어를 발동시킬 수 있습니다.
- 함수 도구에 승인이 필요한 경우 입력 도구 가드레일은 일반적으로 승인 후 실행 직전에 동작합니다. 승인 대기 인터럽션(중단 처리)이 발생하기 전에 입력 검사를 실행하려면 [`RunConfig.tool_execution`][agents.run.RunConfig.tool_execution]을 [`ToolExecutionConfig(pre_approval_tool_input_guardrails=True)`][agents.run.ToolExecutionConfig]로 설정하세요. 이 승인 전 검사를 통과한 호출도 승인 후 도구가 실행되기 전에 다시 검사됩니다.
- 도구 가드레일은 `FunctionTool` 실행 파이프라인을 사용합니다. `tool` 또는 [`function_tool`][agents.tool.function_tool]로 만든 커스텀 도구에 직접 연결할 수 있습니다. 로컬 MCP 서버에 `tool_input_guardrails`과 `tool_output_guardrails`를 설정할 수도 있습니다. 이 경우 SDK는 해당 서버에서 노출하는 모든 도구에 이 목록을 연결합니다. 핸드오프는 함수 도구 파이프라인이 아니라 SDK의 핸드오프 파이프라인을 거치므로 핸드오프 호출 자체에는 도구 가드레일이 적용되지 않습니다. 호스티드 도구(`WebSearchTool`, `FileSearchTool`, `HostedMCPTool`, `CodeInterpreterTool`, `ImageGenerationTool`)와 내장 실행 도구(`ComputerTool`, `ShellTool`, `ApplyPatchTool`, `LocalShellTool`)는 이 가드레일 파이프라인을 사용하지 않으며, [`Agent.as_tool()`][agents.agent.Agent.as_tool]은 현재 도구 가드레일 옵션을 직접 제공하지 않습니다. 로컬 MCP 설정은 [MCP 서버 도구 가드레일](mcp.md#tool-guardrails)을 참조하세요.

자세한 내용은 아래 코드 예제를 참조하세요.

## 트립와이어 {#tripwires}

에이전트의 입력이나 출력이 가드레일 검사를 통과하지 못하면, 가드레일은 트립와이어로 이를 알릴 수 있습니다. 러너는 즉시 `InputGuardrailTripwireTriggered` 또는 `OutputGuardrailTripwireTriggered` 예외를 발생시키고 에이전트 실행을 중단합니다. 도구 가드레일은 이에 해당하는 `ToolInputGuardrailTripwireTriggered`와 `ToolOutputGuardrailTripwireTriggered` 예외를 사용합니다.

에이전트 수준 트립와이어의 경우, 예외의 `guardrail_result`로 트립와이어를 발동시킨 가드레일을 확인할 수 있습니다. 러너가 입력 트립와이어 예외를 발생시킨 경우, `exception.run_data.input_guardrail_results`에는 트립와이어를 발동시킨 결과를 포함해 실행이 중단되기 전에 완료된 모든 입력 가드레일 결과가 들어 있습니다. 출력 트립와이어도 `exception.run_data.output_guardrail_results`을 통해 동일한 방식으로 누적 결과를 제공합니다.

반면 도구 트립와이어 예외는 트립와이어를 발동시킨 `guardrail`과 `output`을 직접 제공합니다. 해당 예외의 `run_data.tool_input_guardrail_results`와 `run_data.tool_output_guardrail_results` 목록에는 실패 전에 완료된 턴에서 누적된 결과가 보존되며, 트립와이어를 발동시킨 결과는 예외의 `output`을 통해 확인할 수 있습니다. `MaxTurnsExceeded`와 같이 러너가 관리하는 다른 실패에서도 이 목록에 완료된 도구 가드레일 결과가 보존됩니다. `stream_events()`에서 예외가 발생한 후에도 스트리밍 결과에서 동일한 에이전트 및 도구 가드레일 누적 결과 목록을 확인할 수 있습니다. 러너가 관리하는 실행 경로 밖에서 예외가 발생하면 `run_data`는 `None`일 수 있습니다.

## 가드레일 구현 {#implementing-a-guardrail}

입력을 받아 [`GuardrailFunctionOutput`][agents.guardrail.GuardrailFunctionOutput]을 반환하는 함수를 제공해야 합니다. 이 예제에서는 내부적으로 에이전트를 실행해 가드레일을 구현합니다.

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

1. 가드레일 함수에서 이 에이전트를 사용합니다.
2. 이 가드레일 함수는 에이전트의 입력과 컨텍스트를 받아 결과를 반환합니다.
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
3. 이 가드레일 함수는 에이전트의 출력을 받아 결과를 반환합니다.
4. 워크플로를 정의하는 실제 에이전트입니다.

마지막으로 도구 가드레일 코드 예제입니다.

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