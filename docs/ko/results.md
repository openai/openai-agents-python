---
search:
  exclude: true
---
# 결과

`Runner.run` 메서드를 호출하면 다음 두 결과 유형 중 하나를 받습니다.

- `Runner.run(...)` 또는 `Runner.run_sync(...)`의 결과: [`RunResult`][agents.result.RunResult]
- `Runner.run_streamed(...)`의 결과: [`RunResultStreaming`][agents.result.RunResultStreaming]

두 유형 모두 [`RunResultBase`][agents.result.RunResultBase]을 상속합니다. 이 기본 클래스는 `final_output`, `new_items`, `last_agent`, `raw_responses`, `to_state()` 등 공통 결과 API를 제공합니다.

`RunResultStreaming`는 [`stream_events()`][agents.result.RunResultStreaming.stream_events], [`current_agent`][agents.result.RunResultStreaming.current_agent], [`is_complete`][agents.result.RunResultStreaming.is_complete], [`cancel(...)`][agents.result.RunResultStreaming.cancel] 등 스트리밍 전용 제어 기능을 추가로 제공합니다.

## 용도에 맞는 결과 API 선택 {#choose-the-right-result-surface}

대부분의 애플리케이션에서는 다음 결과 속성이나 헬퍼 중 몇 가지만 있으면 됩니다.

| 필요한 정보 | 사용할 API |
| --- | --- |
| 단일 실행의 최종 출력 | `final_output` |
| 전체 로컬 대화 기록을 담은, 재사용 가능한 다음 턴 입력 목록 | `to_input_list()` |
| 에이전트, 도구, 핸드오프, 승인 메타데이터가 포함된 상세 실행 항목 | `new_items` |
| 일반적으로 다음 사용자 턴을 처리할 에이전트 | `last_agent` |
| `previous_response_id`을 사용한 OpenAI Responses API 응답 연결 | `last_response_id` |
| 모델이 일시 중지된 이유와 실행을 재개하는 방법 | [`checkpoint_reason`][agents.result.RunResultBase.checkpoint_reason] 및 `to_state()` |
| 대기 중인 승인과 재개 가능한 스냅샷 | `interruptions` 및 `to_state()` |
| 현재 중첩 `Agent.as_tool()` 호출의 메타데이터 | `agent_tool_invocation` |
| 원시 모델 호출 데이터 또는 가드레일 진단 정보 | `raw_responses` 및 가드레일 결과 배열 |

## 최종 출력 {#final-output}

[`final_output`][agents.result.RunResultBase.final_output] 속성에는 마지막으로 실행된 에이전트의 최종 출력이 들어 있습니다. 값은 다음 중 하나입니다.

- 마지막 에이전트에 `output_type`가 정의되지 않은 경우: `str`
- 모델이 최종 답변을 생성했고 마지막 에이전트에 출력 타입이 정의된 경우: `last_agent.output_type` 타입의 객체
- 체크포인트나 도구 승인 등으로 인해 최종 출력이 생성되기 전에 실행이 멈춘 경우: `None`

`stop_on_first_tool`를 사용하는 경우처럼 [도구 사용 동작](agents.md#tool-use-behavior)에 따라 도구 결과로 실행이 끝나면 SDK는 `output_type`을 사용해 답변을 파싱하는 모델 단계를 건너뜁니다. 사용자 지정 `output_type`을 사용한다면 `final_output`을 해당 타입으로 취급하기 전에 도구 결과를 직접 검증하세요.

출력 가드레일은 실행이 끝나기 전에 동작합니다. 출력 가드레일이 Pydantic 모델을 기대한다면 도구가 검증된 모델 인스턴스를 반환하도록 하세요. 도구 오류 시에는 대신 문자열이 반환될 수 있으므로, 가드레일에서 모델 필드를 읽기 전에 출력 타입을 확인하세요. `final_output_as()`는 값을 파싱하거나 변환하지 않습니다.

!!! note

    `final_output`의 타입은 `Any`입니다. 핸드오프에 따라 실행을 마치는 에이전트가 달라질 수 있으므로, SDK는 가능한 모든 출력 타입을 정적으로 알 수 없습니다.

스트리밍 실행에서는 먼저 [`stream_events()`](streaming.md#choose-what-to-show-users)의 소비를 마치세요. 답변을 표시하기 전에 실행이 멈춘 이유를 확인하세요.

| 확인한 상태 | 수행할 작업 |
| --- | --- |
| `result.checkpoint_reason == "reasoning_deadline_exceeded"` | `result.to_state()`를 저장하세요. 모델이 일시 중지되었으며 `interruptions`는 비어 있습니다. 남은 턴이 있고 에이전트가 계속 진행하기를 원한다면 [기한을 갱신하세요](running_agents.md#resume-in-another-process). |
| `result.interruptions`에 도구 호출이 있음 | [호출을 검토하고](#interruptions-and-run-state) 저장된 상태에서 각 호출을 승인하거나 거부하세요. |
| 에이전트가 답변을 내고 실행을 마침 | `result.final_output`을 사용하세요. 앞선 메시지에는 진행 중인 작업에 관한 설명이 들어 있을 수 있습니다. |

사용자 지정 모델은 다른 체크포인트 사유를 제공할 수 있습니다. 모델의 재개 지침을 따르세요. 취소한 후에는 다음 턴을 시작하기 전에 [실행이 어디에서 멈췄는지 확인하세요](streaming.md#cancel-streaming-after-the-current-turn).

## 채팅에 표시할 메시지 선택 {#choose-which-messages-to-show-in-chat}

사용자 질문 하나로 여러 실행이 시작될 수 있습니다. 라우터는 튜터를 선택하기 위해 `math`을 반환할 수 있습니다. 튜터는 두 번째 실행에서 질문에 답합니다. 각 실행에는 자체 `final_output`가 있습니다. `assistant` 역할이나 메시지의 `phase`만으로는 어떤 출력을 채팅에 표시할지 알 수 없습니다.

사용자에게 표시할 채팅 내역은 앱에서 관리하세요. 이 예제에서는 두 실행이 [서버 관리형 대화](running_agents.md#server-managed-conversations)를 공유합니다. 튜터의 대화 기록에 질문과 라우팅 결정이 이미 있으므로, 두 번째 실행에서는 새 지시만 보냅니다.

```python
import asyncio

from openai import AsyncOpenAI

from agents import Agent, Runner

router = Agent(
    name="Router",
    instructions="Choose a tutor for the latest question. Reply with only 'math' or 'writing'.",
)
tutors = {
    "math": Agent(name="Math tutor", instructions="Explain the calculation."),
    "writing": Agent(name="Writing tutor", instructions="Help the user improve their prose."),
}


async def main():
    async with AsyncOpenAI() as client:
        conversation = await client.conversations.create()

    question = "How many minutes are in two hours?"
    route = await Runner.run(router, question, conversation_id=conversation.id)
    tutor = tutors.get(route.final_output)
    if tutor is None:
        raise ValueError("Expected a tutor name")

    answer = await Runner.run(
        tutor,
        [{"role": "developer", "content": "Answer the latest user question."}],
        conversation_id=conversation.id,
    )
    if not isinstance(answer.final_output, str):
        raise ValueError("Expected a text answer")

    visible_chat = [
        {"role": "user", "content": question},
        {"role": "assistant", "content": answer.final_output},
    ]
    print(visible_chat)


if __name__ == "__main__":
    asyncio.run(main())
```

질문과 `visible_chat`에서 가져온 튜터의 답변을 앱에 저장하세요. 사용자가 채팅을 다시 열면 이 메시지를 불러오세요. 다음 턴에서는 대화 ID를 재사용하고 새 질문만 보내세요. `to_input_list()`을 보내면 서버에 이미 있는 항목을 다시 보내게 됩니다.

## 입력, 다음 턴 기록, 새 항목 {#input-next-turn-history-and-new-items}

각 속성과 헬퍼는 서로 다른 정보를 제공합니다.

| 속성 또는 헬퍼 | 포함된 내용 | 적합한 용도 |
| --- | --- | --- |
| [`input`][agents.result.RunResultBase.input] | 현재 실행 구간의 기본 입력입니다. 핸드오프 입력 필터가 기록을 재작성했다면, 이후 실행에 실제로 사용된 필터링된 입력을 반영합니다. | 실행에 실제로 사용된 입력 감사 |
| [`to_input_list()`][agents.result.RunResultBase.to_input_list] | 실행을 입력 항목 형식으로 보여 줍니다. 기본값인 `mode="preserve_all"`은 `new_items`에서 변환된 기록을 유지하되, SDK 기본 중첩 핸드오프 기록으로 이미 옮겨진 바로 그 세션 항목은 다시 추가하지 않습니다. 핸드오프 필터링으로 모델 기록이 재작성되면 `mode="normalized"`은 표준 후속 입력을 우선합니다. | 수동 채팅 루프, 클라이언트 관리형 대화 상태, 일반 항목 형식의 기록 검사 |
| [`new_items`][agents.result.RunResultBase.new_items] | 에이전트, 도구, 핸드오프, 승인 메타데이터가 포함된 상세 [`RunItem`][agents.items.RunItem] 래퍼입니다. | 로그, UI, 감사, 디버깅 |
| [`raw_responses`][agents.result.RunResultBase.raw_responses] | 실행 중 각 모델 호출에서 얻은 원시 [`ModelResponse`][agents.items.ModelResponse] 객체입니다. | 제공업체 수준의 진단 또는 원시 응답 검사 |

실제로는 다음과 같이 사용합니다.

- 실행을 일반 입력 항목 형식으로 보려면 `to_input_list()`을 사용하세요.
- 핸드오프 필터링이나 중첩 핸드오프 기록 재작성 후 다음 `Runner.run(..., input=...)` 호출에 사용할 표준 로컬 입력이 필요하면 `to_input_list(mode="normalized")`를 사용하세요.
- SDK에서 기록을 불러오고 저장하도록 하려면 [`session=...`](sessions/index.md)을 사용하세요.
- `conversation_id` 또는 `previous_response_id`로 OpenAI 서버 관리형 상태를 사용하는 경우, 일반적으로 `to_input_list()`를 다시 보내는 대신 저장된 ID를 재사용하고 새 사용자 입력만 전달하세요.
- 로그, UI 또는 감사에 변환된 전체 기록이 필요하면 기본 `to_input_list()` 모드 또는 `new_items`을 사용하세요.

SDK 기본 중첩 핸드오프 기록에 메시지 항목이 변경 없이 보존되면, 세션과 `RunState`, `to_input_list()`은 내용이 같은 항목을 중복 제거하는 대신 해당 기록에 속한 개별 항목을 정확히 추적합니다. 내용이 같아도 별도로 발생한 메시지는 각각 유지되며, 이미 해당 기록에 속한 바로 그 항목만 다시 추가되지 않습니다.

모델 출력을 재사용 가능한 입력으로 변환할 때는 `to_input_list()`, [`ModelResponse.to_input_items()`][agents.items.ModelResponse.to_input_items], 그리고 개별 [`RunItemBase.to_input_item()`][agents.items.RunItemBase.to_input_item] 호출이 제공업체의 출력 전용 `created_by` 메타데이터를 제거합니다. 여기에는 중첩 `shell_call_output` 청크의 `created_by`도 포함됩니다. 변환 과정에서는 해당 매핑을 새로 구성하며, 원래의 원시 항목은 변경하지 않습니다.

JavaScript SDK와 달리 Python에서는 실행 중 새로 생성된 모델 형식의 항목만 담는 별도의 `output` 속성을 제공하지 않습니다. SDK 메타데이터가 필요하면 `new_items`을 사용하고, 원시 모델 페이로드가 필요하면 `raw_responses`를 확인하세요.

컴퓨터 도구 항목을 대화 입력으로 다시 제출할 때는 원시 Responses 페이로드 형식이 사용됩니다. 프리뷰 모델의 `computer_call` 항목은 단일 `action`를 유지하고, `gpt-5.5` 컴퓨터 호출은 배치 형태의 `actions[]`을 유지할 수 있습니다. [`to_input_list()`][agents.result.RunResultBase.to_input_list]과 [`RunState`][agents.run_state.RunState]은 모델이 생성한 형식을 그대로 유지합니다. 따라서 프리뷰와 정식 출시(GA) 컴퓨터 도구 호출 모두에서 항목을 대화 입력으로 수동 재제출하거나, 실행을 일시 중지하고 재개하거나, 저장된 대화 기록을 사용하는 흐름이 계속 동작합니다. 로컬 실행 결과는 여전히 `new_items`에서 `computer_call_output` 항목으로 표시됩니다.

### 새 항목 {#new-items}

[`new_items`][agents.result.RunResultBase.new_items]은 실행 중 발생한 일을 가장 상세하게 보여 줍니다. 일반적인 항목 유형은 다음과 같습니다.

- [라이브 큐](running_agents.md#send-input-to-an-active-run)에서 받거나 모델 호출 전에 `RunState.pending_input`에서 받아 러너가 수락한 입력: [`InputItem`][agents.items.InputItem]
- 어시스턴트 메시지: [`MessageOutputItem`][agents.items.MessageOutputItem]
- 추론 기한 및 호스티드 시계 호출 등 SDK가 재사용을 위해 보관하는 제공업체 출력: [`ProviderItem`][agents.items.ProviderItem]
- 추론 항목: [`ReasoningItem`][agents.items.ReasoningItem]
- Responses 도구 검색 요청 및 로드된 도구 검색 결과: [`ToolSearchCallItem`][agents.items.ToolSearchCallItem] 및 [`ToolSearchOutputItem`][agents.items.ToolSearchOutputItem]
- 도구 호출 및 호출 결과: [`ToolCallItem`][agents.items.ToolCallItem] 및 [`ToolCallOutputItem`][agents.items.ToolCallOutputItem]
- 승인을 기다리며 일시 중지된 도구 호출: [`ToolApprovalItem`][agents.items.ToolApprovalItem]
- 호스티드 MCP 승인 및 도구 카탈로그: [`MCPApprovalRequestItem`][agents.items.MCPApprovalRequestItem], [`MCPApprovalResponseItem`][agents.items.MCPApprovalResponseItem], [`MCPListToolsItem`][agents.items.MCPListToolsItem]
- 핸드오프 요청 및 완료된 이관: [`HandoffCallItem`][agents.items.HandoffCallItem] 및 [`HandoffOutputItem`][agents.items.HandoffOutputItem]

항목이 어느 에이전트에 속하는지, 도구 출력이 무엇인지, 또는 핸드오프나 승인이 어디에서 이루어졌는지 알아야 할 때는 `to_input_list()` 대신 `new_items`을 사용하세요.

호스티드 도구 검색을 사용할 때는 모델이 생성한 검색 요청을 보려면 `ToolSearchCallItem.raw_item`을, 해당 턴에 로드된 네임스페이스, 함수 또는 호스티드 MCP 서버를 보려면 `ToolSearchOutputItem.raw_item`을 확인하세요.

프로그래밍 방식 도구 호출(Programmatic Tool Calling)에서는 생성된 `program`이 `ToolCallItem`이며, 해당 프로그램에 속한 일반 하위 도구 호출도 `ToolCallItem` 항목으로 표시됩니다. 이에 대응하는 `program_output`는 `ToolCallOutputItem`입니다. 프로그램에 속한 호스티드 MCP `mcp_approval_request` 및 `mcp_list_tools` 항목은 예외로, 각각 `MCPApprovalRequestItem` 및 `MCPListToolsItem` 항목이 됩니다.

원시 항목은 타입이 지정된 Responses 객체 또는 매핑일 수 있습니다. 특히 프로그램에 속한 셸 및 패치 적용 호출은 매핑을 사용합니다. 매핑도 안전하게 처리할 수 있는 검사 패턴을 사용하세요.

```python
from collections.abc import Mapping


def raw_field(item, name):
    raw_item = item.raw_item
    if isinstance(raw_item, Mapping):
        return raw_item.get(name)
    return getattr(raw_item, name, None)


raw_type = raw_field(item, "type")
caller = raw_field(item, "caller")
caller_id = (
    caller.get("caller_id") if isinstance(caller, Mapping) else getattr(caller, "caller_id", None)
)
```

프로그램에 속한 하위 호출의 경우, `caller`의 `type` 필드 값은 `program`이며, `caller_id`은 상위 프로그램 호출을 식별합니다.

## 대화 계속 및 재개 {#continue-or-resume-the-conversation}

### 다음 턴의 에이전트 {#next-turn-agent}

[`last_agent`][agents.result.RunResultBase.last_agent]에는 마지막으로 실행된 에이전트가 들어 있습니다. 핸드오프가 있었다면 다음 사용자 턴에서 이 에이전트를 다시 사용하는 것이 적합한 경우가 많습니다.

스트리밍 모드에서는 실행이 진행되면서 [`RunResultStreaming.current_agent`][agents.result.RunResultStreaming.current_agent]가 갱신되므로 스트림이 끝나기 전에도 핸드오프를 확인할 수 있습니다.

### 인터럽션(중단 처리) 및 실행 상태 {#interruptions-and-run-state}

도구에 승인이 필요하면 대기 중인 승인이 [`RunResult.interruptions`][agents.result.RunResult.interruptions] 또는 [`RunResultStreaming.interruptions`][agents.result.RunResultStreaming.interruptions]에 표시됩니다. 여기에는 직접 호출되는 도구, 핸드오프 이후 사용되는 도구 또는 중첩 [`Agent.as_tool()`][agents.agent.Agent.as_tool] 실행에서 요청된 승인이 포함될 수 있습니다.

[`to_state()`][agents.result.RunResult.to_state]를 호출해 재개 가능한 [`RunState`][agents.run_state.RunState]를 캡처하고, 대기 중인 항목을 승인하거나 거부한 후 `Runner.run(...)` 또는 `Runner.run_streamed(...)`로 재개하세요.

[`ToolCallOutputItem`][agents.items.ToolCallOutputItem]의 출력이 Pydantic 모델이나 데이터 클래스인 경우, `RunState`는 해당 출력을 구조화된 데이터로 직렬화합니다. `RunState`는 딕셔너리, 리스트, 튜플도 순회하면서 그 안의 Pydantic 모델이나 데이터 클래스를 변환합니다. 튜플은 JSON으로 직렬화한 뒤 역직렬화하면 리스트로 복원됩니다. JSON과 호환되지 않는 다른 값은 문자열 표현으로 대체될 수 있으므로, 직렬화 후에도 정확한 사용자 지정 타입을 유지해야 한다면 명시적으로 JSON 호환 데이터를 반환하세요.

```python
from agents import Agent, Runner

agent = Agent(name="Assistant", instructions="Use tools when needed.")
result = await Runner.run(agent, "Delete temp files that are no longer needed.")

if result.interruptions:
    state = result.to_state()
    for interruption in result.interruptions:
        state.approve(interruption)
    result = await Runner.run(agent, state)
```

#### 재개된 실행의 세션 쓰기 실패 복구 {#recover-a-failed-resumed-session-write}

재개된 실행에서 승인된 도구 작업을 완료한 뒤에도 추가 모델 호출이 필요할 수 있습니다. 같은 모델 응답에 핸드오프가 포함된 경우도 여기에 해당합니다. 이때 완료된 도구 호출과 출력을 클라이언트 관리형 [`Session`][agents.memory.session.Session]에 쓰는 과정이 실패할 수 있습니다. 동일한 [`RunState`][agents.run_state.RunState]를 그대로 보관하거나 직렬화한 뒤 복원하고, 기존 세션 백엔드와 `session_id`을 사용해 `Runner.run(...)` 또는 `Runner.run_streamed(...)`를 다시 시도하세요. 이후 모델을 호출하기 전에 SDK는 쓰기 대기 중인 배치를 세션 기록과 대조합니다. 세션이 전체 배치를 커밋했지만 완료 확인에 실패했다면, SDK는 기록 끝부분이 배치와 정확히 일치하는 것을 확인하고 배치를 다시 추가하지 않습니다. 쓰기가 커밋되지 않았다면 SDK는 추가를 다시 시도합니다. SDK는 완료된 도구, 도구 가드레일, 훅 또는 핸드오프를 다시 실행하지 않습니다. 재개된 실행은 완료된 핸드오프에서 선택된 에이전트로 계속 진행됩니다.

세션 기록이 정확히 일치하지 않으면 안전을 위해 복구가 중단됩니다. 기존 세션 백엔드와 `session_id`을 사용하고, 재개된 실행에 해당 기록에 대한 독점 접근 권한을 부여하세요. 다른 작성자가 기록 끝부분을 변경했거나, 쓰기 대기 중인 배치의 일부만 존재하거나, 그 밖의 이유로 기록이 모호하다면 SDK는 다음 모델 호출 전에 [`UserError`][agents.exceptions.UserError]를 발생시킵니다. 재개하기 전에 기존 세션 기록을 복구하고, 완료된 작업은 다시 실행하지 마세요. 쓰기 대기 중인 배치, 선택된 에이전트, 누적된 도구 가드레일 결과는 `RunState`을 JSON이나 문자열로 직렬화한 뒤 복원해도 유지됩니다. 복구가 끝나기 전에 이후 승인 인터럽션이 발생한 경우에도 마찬가지입니다. [`stream_events()`][agents.result.RunResultStreaming.stream_events]가 세션 쓰기 오류를 발생시킨 후에도 [`RunResultStreaming.to_state()`][agents.result.RunResultStreaming.to_state]는 동일한 복구 데이터를 보존한 독립적인 상태를 반환합니다.

실행이 최종 출력을 수락하고 출력 가드레일 및 종료 훅까지 완료한 뒤 마지막 턴을 저장하지 못한 경우에는 이 복구가 적용되지 않습니다. 해당 상태를 재실행하면 종료 단계의 부수 효과가 반복될 수 있으므로 SDK는 `RunState`을 복구 불가로 표시합니다. 이후 해당 상태로 `Runner.run(...)` 또는 `Runner.run_streamed(...)`을 시도할 때마다, 세션 기록 대조, 샌드박스 준비, 모델 호출, 도구, 가드레일 또는 훅이 실행되기 전에 [`UserError`][agents.exceptions.UserError]가 발생합니다. 이 표시는 `RunState`을 직렬화해도 유지됩니다. 해당 상태로 재시도하지 말고 새 실행을 시작하세요. 이 제한은 실행을 종료하는 함수 도구의 출력과 기록에 포함하도록 수락된 `max_turns` 핸들러 출력에도 적용됩니다.

#### 재개 전 입력 추가 {#add-input-before-resuming}

실행이 아직 활성 상태라면 [`RunInputQueue`](running_agents.md#send-input-to-an-active-run)를 사용하세요. [가드레일이 후속 입력을 차단한](guardrails.md#input-guardrails-for-live-messages) 후에는 실행이 멈출 때까지 기다리세요. 다시 시도하기 전에 `updates.pending_input`과 세션 기록을 확인하고, 저장된 상태가 있다면 `state.pending_input`도 확인하세요.

큐에 남아 있는 메시지를 교체하려면 `updates.take_pending_input()`를 호출하세요. 교체 메시지와 그 밖에 유지하려는 메시지를 큐에 추가하세요. `state.clear_pending_input()`은 상태에 있는 입력만 지웁니다.

`previous_response_id`을 사용하는 실행의 진행 방향을 조정하는 경우, `state.pending_input`에 최초 작업이 포함되어 있을 수 있습니다. 수정 메시지를 교체하더라도 최초 작업은 유지하세요. 요청 시간이 초과되면 작업을 다시 보내기 전에 제공업체가 이미 작업을 받았는지 확인하세요. SDK가 호스티드 도구의 승인을 복원할 수 없다면 승인하기 전에 작업을 다시 검토하세요.

실행이 일시 중지되었거나 턴을 완료한 후 멈췄지만 아직 끝나지 않은 실행이 다음 모델 호출에 도달하기 전에 새 사용자 입력을 받았다면 [`RunState.add_input()`][agents.run_state.RunState.add_input]을 사용하세요. 문자열은 사용자 메시지로 변환되며 여러 번 호출하면 추가 순서가 유지됩니다. 미리 등록한 입력은 직렬화된 `RunState`의 일부이므로 `to_json()` / `from_json()`와 `to_string()` / `from_string()`를 사용한 직렬화 및 복원 후에도 유지됩니다.

도구 호출에 승인이 필요하면 승인하기 전에 호출 인수를 검토하세요. 메시지를 미리 등록하더라도 해당 인수는 바뀌지 않습니다. 예를 들어 도구가 보고서를 생성하는 방식은 그대로 두고 더 짧은 요약을 요청할 수 있습니다.

```python
state = result.to_state()
state.add_input("Summarize the report in two sentences.")

for interruption in state.get_interruptions():
    state.approve(interruption)

result = await Runner.run(agent, state)
```

러너는 도구 호출과 [핸드오프](handoffs.md)가 처리된 후 활성 상태인 에이전트에 전달할 메시지를 준비합니다. 핸드오프가 성공하면 수신 에이전트가 이어서 처리합니다. 핸드오프의 `failure_error_function`가 호출 오류를 처리하면 핸드오프를 요청한 에이전트가 계속 활성 상태로 남습니다. 어느 에이전트에 전달해도 되는 입력만 미리 등록하세요.

러너는 메시지를 활성 에이전트의 입력에 추가하기 전에 해당 에이전트의 입력 가드레일과 [`RunConfig`][agents.run.RunConfig]의 입력 가드레일로 미리 등록된 입력을 검사합니다. [모델 입력 필터](running_agents.md#call-model-input-filter)는 여전히 메시지를 수정하거나 제거할 수 있습니다. 선택 사항인 [핸드오프 후 입력 가드레일](guardrails.md#input-guardrails-after-a-handoff)도 모델 호출을 차단할 수 있습니다.

동일한 모델 응답에서 함수 도구와 핸드오프를 모두 요청하면 러너는 [`stop_on_first_tool`](agents.md#tool-use-behavior)을 적용하기 전에 핸드오프를 시도합니다. v0.29.0에서는 핸드오프가 나중에 성공하더라도 도구가 승인을 기다리는 동안 `add_input()`이 `UserError`를 발생시킬 수 있습니다.

클라이언트 관리형 [`Session`][agents.memory.session.Session]이 구성된 경우, 러너는 수락된 사전 등록 입력을 지속적으로 보존되는 [`InputItem`][agents.items.InputItem]으로 변환하고 모델 요청을 보내기 전에 세션 쓰기가 끝날 때까지 기다립니다. 클라이언트 관리형 세션과 서버 관리형 대화가 모두 없으면, 러너는 모델 요청을 보내기 전에 수락된 사전 등록 입력을 `InputItem`로 변환합니다. 서버 관리형 대화에서는 서버가 요청을 수락할 때까지 입력이 대기 상태로 남습니다. SDK는 직렬화, 재개, 안전한 재실행이 가능한 재시도 과정에서도 `InputItem` 항목을 하나만 보존합니다. 이는 SDK 내 항목에 대한 보장이며 제공업체에 한 번만 전달된다는 보장은 아닙니다. 요청이 제공업체에 이미 도달했을 가능성이 있는 상황에서 재시도 정책이 `RetryDecision(approve_unsafe_replay=True)`를 반환하면, 러너가 사전 등록 입력을 다시 보내 제공업체 측 작업이 반복될 수 있습니다. 정상적으로 수락된 입력은 `new_items`에 `InputItem`으로 표시됩니다. 독립된 복사본을 가져오려면 [`RunState.pending_input`][agents.run_state.RunState.pending_input]을 읽고, 재개 전에 미리 등록한 입력을 모두 버리려면 [`RunState.clear_pending_input()`][agents.run_state.RunState.clear_pending_input]을 호출하세요.

`RunState.add_input()`는 종료된 상태, 남은 모델 턴이 없는 상태, 수락된 모델 응답이 로컬 처리를 기다리는 상태, 그리고 대기 중인 도구 결과에 따라 다음 모델 호출 전에 실행이 끝날 수 있는 중단 상태를 거부합니다. 이러한 경우에는 현재 실행을 마치고 새 사용자 턴을 시작하세요.

스트리밍 실행에서는 먼저 [`stream_events()`][agents.result.RunResultStreaming.stream_events]의 소비를 마치세요. `result.to_state()`에서 재개하기 전에 [실행이 멈춘 이유를 확인하세요](#final-output). 전체 승인 흐름은 [휴먼인더루프 (HITL)](human_in_the_loop.md)를 참조하세요.

### 서버 관리형 대화 이어가기 {#server-managed-continuation}

[`last_response_id`][agents.result.RunResultBase.last_response_id]는 실행의 가장 최근 모델 응답 ID입니다. OpenAI Responses API 응답 체인을 이어가려면 다음 턴에서 이 값을 `previous_response_id`으로 전달하세요.

이미 `to_input_list()`, `session` 또는 `conversation_id`으로 대화를 이어가고 있다면 일반적으로 `last_response_id`은 필요하지 않습니다. 여러 단계로 이루어진 실행의 모든 모델 응답이 필요하다면 대신 `raw_responses`을 확인하세요.

## 도구로 사용되는 에이전트의 메타데이터 {#agent-as-tool-metadata}

중첩 [`Agent.as_tool()`][agents.agent.Agent.as_tool] 실행의 결과인 경우, [`agent_tool_invocation`][agents.result.RunResultBase.agent_tool_invocation]은 해당 실행을 포함하는 `Agent.as_tool()` 호출의 변경 불가능한 메타데이터를 제공합니다.

- `tool_name`
- `tool_call_id`
- `tool_arguments`

일반적인 최상위 실행에서는 `agent_tool_invocation`가 `None`입니다.

이는 중첩 실행 결과를 후처리하면서 이를 포함하는 `Agent.as_tool()` 호출의 도구 이름, 호출 ID 또는 원시 인수가 필요할 수 있는 `custom_output_extractor` 내부에서 특히 유용합니다. 관련 `Agent.as_tool()` 패턴은 [도구](tools.md)를 참조하세요.

해당 중첩 실행의 파싱된 구조화 입력도 필요하면 `context_wrapper.tool_input`을 읽으세요. [`RunState`][agents.run_state.RunState]은 중첩 도구 입력에 대해 이 필드를 공통 방식으로 직렬화하는 반면, `agent_tool_invocation`는 현재 중첩 호출의 메타데이터를 결과에 직접 노출합니다.

## 스트리밍 수명 주기 및 진단 {#streaming-lifecycle-and-diagnostics}

[`RunResultStreaming`][agents.result.RunResultStreaming]은 위와 동일한 결과 API를 상속하며 다음과 같은 스트리밍 전용 제어 기능을 추가로 제공합니다.

- 의미 단위의 스트림 이벤트를 소비하는 [`stream_events()`][agents.result.RunResultStreaming.stream_events]
- 실행 중 활성 에이전트를 추적하는 [`current_agent`][agents.result.RunResultStreaming.current_agent]
- 체크포인트나 승인 대기 상태에서 끝나는 경우를 포함해 스트림이 종료되었는지 확인하는 [`is_complete`][agents.result.RunResultStreaming.is_complete]
- 실행을 즉시 또는 현재 턴이 끝난 뒤 중지하는 [`cancel(...)`][agents.result.RunResultStreaming.cancel]

비동기 이터레이터가 끝날 때까지 `stream_events()`의 소비를 계속하세요. 해당 이터레이터가 끝나기 전에는 스트리밍 실행이 완료된 것이 아닙니다. 사용자에게 표시되는 마지막 토큰이 도착한 후에도 `final_output`, `interruptions`, `raw_responses` 같은 요약 속성은 아직 확정되지 않았거나 세션 저장에 따른 처리가 진행 중일 수 있습니다.

`cancel()`를 호출했다면 취소 및 정리 작업이 올바르게 끝날 수 있도록 `stream_events()`의 소비를 계속하세요.

Python에서는 스트리밍을 위한 별도의 `completed` 프로미스나 `error` 속성을 제공하지 않습니다. 실행을 종료시키는 오류는 `stream_events()`에서 발생합니다.

### 원시 응답 {#raw-responses}

[`raw_responses`][agents.result.RunResultBase.raw_responses]에는 실행 중 수집된 원시 모델 응답이 들어 있습니다. 여러 단계로 이루어진 실행에서는 핸드오프가 발생하거나 모델 호출과 도구 호출이 반복되는 등 여러 응답이 생성될 수 있습니다.

[`last_response_id`][agents.result.RunResultBase.last_response_id]는 `raw_responses`의 마지막 항목에 있는 ID입니다.

각 [`ModelResponse`][agents.items.ModelResponse]은 해당 모델 호출에 적용되는 두 가지 진단 정보도 제공합니다.

- [`request_id`][agents.items.ModelResponse.request_id]는 모델 어댑터와 전송 계층이 전파하는 경우에 제공되는 전송 계층의 요청 ID입니다. 기본 제공 `OpenAIResponsesModel` 및 `OpenAIChatCompletionsModel`은 서버에서 생성한 `x-request-id`가 있으면 HTTP 및 SSE 전송 경로를 통해 전파합니다. 구성된 엔드포인트가 OpenAI API인 경우, 운영 환경에서는 `None`가 아닌 값을 로그에 남겨 OpenAI 지원팀에서 관련 장애를 추적할 수 있도록 하세요. OpenAI 호환 제공업체나 프록시를 사용하는 경우에는 해당 서비스의 지원 채널을 이용하세요. 현재 `OpenAIResponsesWSModel`은 `request_id`을 `None`로 둡니다. 타사 어댑터는 요청 ID 전파를 보장하지 않습니다. AnyLLM Chat Completions 어댑터와 `LitellmModel`는 현재 `request_id`을 `None`로 둡니다. Agents SDK의 AnyLLM Responses 어댑터도 전송 계층의 요청 ID를 보존하지 않고 제공업체 응답을 정규화하면 `request_id`를 `None`으로 둘 수 있습니다.
- [`raw_usage`][agents.items.ModelResponse.raw_usage]는 Agents SDK가 정규화하기 전의 제공업체 사용량 페이로드를 보존하는 JSON 호환 스냅샷이며, 명시적으로 활성화해야 사용할 수 있습니다. `ModelSettings(preserve_raw_usage=True)`을 사용해 `raw_usage`를 활성화하세요. 자세한 내용은 [제공업체 사용량 페이로드 보존](usage.md#preserving-provider-usage-payloads)을 참조하세요.

`ModelResponse.request_id`과 `ModelResponse.raw_usage`은 각각 `None`일 수 있으므로, 대화 상태가 아닌 선택적 진단 정보로 처리하세요.

### 가드레일 결과 {#guardrail-results}

에이전트 수준의 가드레일 결과는 [`input_guardrail_results`][agents.result.RunResultBase.input_guardrail_results]과 [`output_guardrail_results`][agents.result.RunResultBase.output_guardrail_results]에서 확인할 수 있습니다.

도구 가드레일 결과는 [`tool_input_guardrail_results`][agents.result.RunResultBase.tool_input_guardrail_results]와 [`tool_output_guardrail_results`][agents.result.RunResultBase.tool_output_guardrail_results]에서 별도로 확인할 수 있습니다.

이 배열은 실행 전반에 걸쳐 누적되므로 가드레일의 결정을 기록하거나, 추가 가드레일 메타데이터를 저장하거나, 실행이 차단된 이유를 디버깅하는 데 유용합니다.

실행을 종료하는 함수 도구가 최종 출력을 직접 생성하고 에이전트 수준의 출력 가드레일이 이를 차단하면 한 가지 마스킹 규칙이 적용됩니다. 차단된 현재 응답에서 `output_guardrail_results`는 거부된 에이전트 출력을 대체하고 페이로드가 포함된 출력 메타데이터를 지우며, `tool_output_guardrail_results`는 페이로드가 포함된 도구 메타데이터를 대체합니다. 앞서 수락된 결과는 변경되지 않습니다. 민감한 내용이 제거된 출력 가드레일 결과는 [`OutputGuardrailTripwireTriggered`][agents.exceptions.OutputGuardrailTripwireTriggered]의 `guardrail_result`으로 제공됩니다. 민감한 내용이 제거된 출력 가드레일 및 도구 출력 가드레일 결과는 스트리밍 결과 상태와 `RunState`을 통해서도 제공됩니다. 자세한 내용은 [출력 가드레일](guardrails.md#output-guardrails)을 참조하세요.

### 컨텍스트 및 사용량 {#context-and-usage}

[`context_wrapper`][agents.result.RunResultBase.context_wrapper]는 앱 컨텍스트와 함께 승인, 사용량, 중첩 `tool_input` 등 SDK에서 관리하는 런타임 메타데이터를 제공합니다.

사용량은 `context_wrapper.usage`에서 추적합니다. 스트리밍 실행에서는 스트림의 마지막 청크가 처리될 때까지 사용량 합계가 실제 사용량보다 늦게 반영될 수 있습니다. 래퍼의 전체 구조와 저장 시 유의 사항은 [컨텍스트 관리](context.md)를 참조하세요.