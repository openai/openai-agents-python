---
search:
  exclude: true
---
# 결과

`Runner.run` 메서드를 호출하면 다음 두 결과 유형 중 하나가 반환됩니다.

- `Runner.run(...)` 또는 `Runner.run_sync(...)`에서 반환하는 [`RunResult`][agents.result.RunResult]
- `Runner.run_streamed(...)`에서 반환하는 [`RunResultStreaming`][agents.result.RunResultStreaming]

두 유형 모두 [`RunResultBase`][agents.result.RunResultBase]를 상속합니다. 이 기본 클래스는 `final_output`, `new_items`, `last_agent`, `raw_responses`, `to_state()` 등의 공통 결과 인터페이스를 제공합니다.

`RunResultStreaming`는 [`stream_events()`][agents.result.RunResultStreaming.stream_events], [`current_agent`][agents.result.RunResultStreaming.current_agent], [`is_complete`][agents.result.RunResultStreaming.is_complete], [`cancel(...)`][agents.result.RunResultStreaming.cancel]과 같은 스트리밍 전용 기능을 추가로 제공합니다.

## 용도에 맞는 결과 인터페이스 선택 {#choose-the-right-result-surface}

대부분의 애플리케이션에는 몇 가지 결과 속성이나 헬퍼만 있으면 됩니다.

| 필요한 정보 또는 기능 | 사용 항목 |
| --- | --- |
| 한 번의 실행에서 나온 최종 출력 | `final_output` |
| 전체 로컬 대화 기록을 포함하며 다음 턴에 그대로 다시 사용할 수 있는 입력 목록 | `to_input_list()` |
| 에이전트, 도구, 핸드오프, 승인 메타데이터가 포함된 상세 실행 항목 | `new_items` |
| 일반적으로 다음 사용자 턴을 처리할 에이전트 | `last_agent` |
| `previous_response_id`을 사용한 OpenAI Responses API 체인 연결 | `last_response_id` |
| 대기 중인 승인과 재개 가능한 스냅샷 | `interruptions` 및 `to_state()` |
| 현재 중첩 `Agent.as_tool()` 호출의 메타데이터 | `agent_tool_invocation` |
| 가공되지 않은 모델 호출 데이터 또는 가드레일 진단 정보 | `raw_responses` 및 가드레일 결과 배열 |

## 최종 출력 {#final-output}

[`final_output`][agents.result.RunResultBase.final_output] 속성에는 마지막으로 실행된 에이전트의 최종 출력이 들어 있습니다. 값은 다음 중 하나입니다.

- 마지막 에이전트에 `output_type`이 정의되어 있지 않으면 `str`
- 모델이 최종 답변을 생성했고 마지막 에이전트에 출력 유형이 정의되어 있으면 `last_agent.output_type` 유형의 객체
- 승인 인터럽션(중단 처리)으로 일시 중지되는 등 최종 출력이 생성되기 전에 실행이 멈췄으면 `None`

`stop_on_first_tool`을 사용하는 경우처럼 [도구 사용 동작](agents.md#tool-use-behavior)에 따라 도구 결과로 실행이 끝나면, SDK는 `output_type`를 사용해 답변을 파싱하는 모델 단계를 건너뜁니다. 사용자 정의 `output_type`를 사용하는 경우에는 `final_output`을 해당 유형으로 사용하기 전에 도구 결과를 직접 검증하세요.

출력 가드레일은 실행이 끝나기 전에 동작합니다. 출력 가드레일에서 Pydantic 모델을 기대한다면 도구가 검증된 모델 인스턴스를 반환하도록 하세요. 도구 오류로 인해 문자열이 반환될 수 있으므로, 가드레일에서 모델 필드를 읽기 전에 출력 유형을 확인하세요. `final_output_as()`은 값을 파싱하거나 변환하지 않습니다.

!!! note

    `final_output`의 타입은 `Any`입니다. 핸드오프에 따라 실행을 마무리하는 에이전트가 달라질 수 있으므로, SDK는 가능한 모든 출력 유형을 정적으로 알 수 없습니다.

스트리밍 실행에서는 `stream_events()`을 끝까지 소비하고 대기 중인 승인이 있는지 확인한 다음 `final_output`을 읽으세요. [사용자에게 표시할 내용 선택](streaming.md#choose-what-to-show-users)을 참조하세요.

## 채팅에 표시할 메시지 선택 {#choose-which-messages-to-show-in-chat}

사용자 질문 하나로 여러 실행이 시작될 수 있습니다. 라우터는 튜터를 선택하기 위해 `math`를 반환할 수 있습니다. 튜터는 두 번째 실행에서 질문에 답합니다. 각 실행에는 고유한 `final_output`이 있습니다. `assistant` 역할이나 메시지의 `phase`만으로는 어떤 출력을 채팅에 표시해야 하는지 알 수 없습니다.

사용자에게 표시할 채팅 기록은 앱에서 관리하세요. 이 예제에서는 두 실행이 [서버 관리형 대화](running_agents.md#server-managed-conversations)를 공유합니다. 튜터의 대화 기록에 질문과 라우팅 결정이 이미 있으므로 두 번째 실행에서는 새 지시만 보냅니다.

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

질문과 `visible_chat`에서 얻은 튜터의 답변을 앱에 저장하세요. 사용자가 채팅을 다시 열면 저장한 메시지를 불러오세요. 다음 턴에는 대화 ID를 재사용하고 새 질문만 보내세요. `to_input_list()`을 보내면 서버에 이미 있는 항목을 중복 전송하게 됩니다.

## 입력, 다음 턴 기록, 새 항목 {#input-next-turn-history-and-new-items}

각 인터페이스는 서로 다른 정보를 제공합니다.

| 속성 또는 헬퍼 | 포함 내용 | 주요 용도 |
| --- | --- | --- |
| [`input`][agents.result.RunResultBase.input] | 이 실행 구간의 기본 입력입니다. 핸드오프 입력 필터가 기록을 재작성했다면, 이후 실행에 사용된 필터링된 입력이 반영됩니다. | 실행에 실제로 사용된 입력 감사 |
| [`to_input_list()`][agents.result.RunResultBase.to_input_list] | 실행을 입력 항목으로 표현합니다. 기본 모드인 `mode="preserve_all"`은 `new_items`에서 변환한 기록을 유지하되, SDK의 기본 중첩 핸드오프 기록으로 이미 이동한 동일한 세션 항목 인스턴스는 다시 추가하지 않습니다. 핸드오프 필터링이 모델 기록을 재작성한 경우 `mode="normalized"`는 실행을 이어가는 데 사용할 표준 입력을 우선합니다. | 수동 채팅 루프, 클라이언트 관리형 대화 상태, 일반 입력 항목 기록 검사 |
| [`new_items`][agents.result.RunResultBase.new_items] | 에이전트, 도구, 핸드오프, 승인 메타데이터를 포함하는 상세 [`RunItem`][agents.items.RunItem] 래퍼입니다. | 로그, UI, 감사, 디버깅 |
| [`raw_responses`][agents.result.RunResultBase.raw_responses] | 실행 중 각 모델 호출에서 수집한 가공되지 않은 [`ModelResponse`][agents.items.ModelResponse] 객체입니다. | 제공자 수준의 진단 또는 가공되지 않은 응답 검사 |

실제 사용 시에는 다음을 참고하세요.

- 실행 내용을 일반 입력 항목으로 확인하려면 `to_input_list()`을 사용하세요.
- 핸드오프 필터링이나 중첩 핸드오프 기록 재작성 후 다음 `Runner.run(..., input=...)` 호출에 사용할 표준 로컬 입력이 필요하면 `to_input_list(mode="normalized")`을 사용하세요.
- SDK가 기록을 불러오고 저장하도록 하려면 [`session=...`](sessions/index.md)을 사용하세요.
- `conversation_id` 또는 `previous_response_id`로 OpenAI 서버 관리형 상태를 사용한다면, 일반적으로 `to_input_list()`을 다시 보내지 말고 저장된 ID를 재사용하면서 새 사용자 입력만 전달하세요.
- 로그, UI 또는 감사에 변환된 전체 기록이 필요하면 기본 `to_input_list()` 모드 또는 `new_items`를 사용하세요.

SDK의 기본 중첩 핸드오프 기록이 메시지 항목을 그대로 보존할 때, 세션, `RunState`, `to_input_list()`은 내용으로 중복을 제거하지 않고 이미 포함된 개별 항목 인스턴스를 추적합니다. 내용이 같더라도 별도로 발생한 메시지는 별개로 유지되며, 이미 포함된 동일한 인스턴스만 두 번 추가되지 않습니다.

모델 출력을 다시 입력으로 사용할 수 있도록 변환할 때, `to_input_list()`, [`ModelResponse.to_input_items()`][agents.items.ModelResponse.to_input_items], 각 [`RunItemBase.to_input_item()`][agents.items.RunItemBase.to_input_item] 호출은 제공자의 출력 전용 `created_by` 메타데이터를 제거합니다. 여기에는 중첩된 `shell_call_output` 청크의 `created_by`도 포함됩니다. 변환 시 영향을 받는 매핑을 새로 구성하며, 기존의 가공되지 않은 항목은 변경하지 않습니다.

JavaScript SDK와 달리 Python은 실행 중 새로 생성된 모델 형식의 항목만 담는 별도의 `output` 속성을 제공하지 않습니다. SDK 메타데이터가 필요하면 `new_items`를 사용하고, 가공되지 않은 모델 페이로드가 필요하면 `raw_responses`을 확인하세요.

컴퓨터 도구 항목을 대화 입력으로 다시 제출할 때는 Responses 페이로드의 가공되지 않은 구조를 사용합니다. 프리뷰 모델의 `computer_call` 항목은 단일 `action`을 보존하고, 정식 출시(GA) 모델의 `gpt-5.5` 컴퓨터 호출은 여러 `actions[]`을 묶어서 보존할 수 있습니다. [`to_input_list()`][agents.result.RunResultBase.to_input_list]과 [`RunState`][agents.run_state.RunState]는 모델이 생성한 구조를 그대로 유지합니다. 따라서 프리뷰와 정식 출시 모델의 컴퓨터 도구 호출 모두에서 항목을 대화 입력으로 수동 재제출하거나, 실행을 일시 중지했다가 재개하거나, 저장된 대화 기록을 사용할 수 있습니다. 로컬 실행 결과는 계속 `new_items`에 `computer_call_output` 항목으로 표시됩니다.

### 새 항목 {#new-items}

[`new_items`][agents.result.RunResultBase.new_items]에서 실행 중에 일어난 일을 가장 자세히 확인할 수 있습니다. 주요 항목 유형은 다음과 같습니다.

- 재개 후 모델 호출 직전에 `RunState.pending_input`에서 받아들인 입력을 나타내는 [`InputItem`][agents.items.InputItem]
- 어시스턴트 메시지를 나타내는 [`MessageOutputItem`][agents.items.MessageOutputItem]
- 추론 항목을 나타내는 [`ReasoningItem`][agents.items.ReasoningItem]
- Responses 도구 검색 요청과 로드된 검색 결과를 나타내는 [`ToolSearchCallItem`][agents.items.ToolSearchCallItem] 및 [`ToolSearchOutputItem`][agents.items.ToolSearchOutputItem]
- 도구 호출과 그 결과를 나타내는 [`ToolCallItem`][agents.items.ToolCallItem] 및 [`ToolCallOutputItem`][agents.items.ToolCallOutputItem]
- 승인을 기다리며 일시 중지된 도구 호출을 나타내는 [`ToolApprovalItem`][agents.items.ToolApprovalItem]
- 호스티드 MCP 승인 및 도구 카탈로그를 나타내는 [`MCPApprovalRequestItem`][agents.items.MCPApprovalRequestItem], [`MCPApprovalResponseItem`][agents.items.MCPApprovalResponseItem], [`MCPListToolsItem`][agents.items.MCPListToolsItem]
- 핸드오프 요청과 완료된 이관을 나타내는 [`HandoffCallItem`][agents.items.HandoffCallItem] 및 [`HandoffOutputItem`][agents.items.HandoffOutputItem]

연결된 에이전트, 도구 출력, 핸드오프 경계 또는 승인 경계를 확인해야 한다면 `to_input_list()` 대신 `new_items`을 사용하세요.

호스티드 도구 검색을 사용하는 경우, 모델이 생성한 검색 요청은 `ToolSearchCallItem.raw_item`에서 확인하고, 해당 턴에 로드된 네임스페이스, 함수 또는 호스티드 MCP 서버는 `ToolSearchOutputItem.raw_item`에서 확인하세요.

프로그래밍 방식 도구 호출(Programmatic Tool Calling)에서 생성된 `program`는 `ToolCallItem`입니다. 해당 프로그램에 속하는 일반 하위 도구 호출도 `ToolCallItem` 항목으로 표시되며, 이에 대응하는 `program_output`은 `ToolCallOutputItem`입니다. 프로그램에 속하는 호스티드 MCP의 `mcp_approval_request` 및 `mcp_list_tools` 항목은 예외로, 각각 `MCPApprovalRequestItem` 및 `MCPListToolsItem` 항목이 됩니다.

가공되지 않은 항목은 타입이 지정된 Responses 객체일 수도 있고 매핑일 수도 있습니다. 특히 프로그램에 속하는 셸 호출과 패치 적용 호출은 매핑을 사용합니다. 매핑도 안전하게 처리할 수 있는 다음 검사 패턴을 사용하세요.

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

프로그램에 속하는 하위 호출에서는 `caller`의 `type` 필드 값이 `program`이고, `caller_id`은 상위 프로그램 호출을 식별합니다.

## 대화 이어가기 또는 재개 {#continue-or-resume-the-conversation}

### 다음 턴의 에이전트 {#next-turn-agent}

[`last_agent`][agents.result.RunResultBase.last_agent]에는 마지막으로 실행된 에이전트가 들어 있습니다. 핸드오프가 있었다면 보통 이 에이전트가 다음 사용자 턴을 처리하기에 가장 적합합니다.

스트리밍 모드에서는 실행이 진행되면서 [`RunResultStreaming.current_agent`][agents.result.RunResultStreaming.current_agent]가 갱신되므로, 스트림이 끝나기 전에 핸드오프를 확인할 수 있습니다.

### 인터럽션과 실행 상태 {#interruptions-and-run-state}

도구에 승인이 필요하면 대기 중인 승인 항목이 [`RunResult.interruptions`][agents.result.RunResult.interruptions] 또는 [`RunResultStreaming.interruptions`][agents.result.RunResultStreaming.interruptions]에 표시됩니다. 직접 호출한 도구, 핸드오프 이후 호출한 도구, 중첩된 [`Agent.as_tool()`][agents.agent.Agent.as_tool] 실행에서 요청한 승인이 모두 포함될 수 있습니다.

[`to_state()`][agents.result.RunResult.to_state]를 호출해 재개 가능한 [`RunState`][agents.run_state.RunState]를 캡처하세요. 대기 중인 항목을 승인하거나 거부한 다음 `Runner.run(...)` 또는 `Runner.run_streamed(...)`로 실행을 재개하세요.

[`ToolCallOutputItem`][agents.items.ToolCallOutputItem]의 출력이 Pydantic 모델이나 데이터 클래스이면 `RunState`은 해당 출력을 구조화된 데이터로 직렬화합니다. `RunState`은 딕셔너리, 리스트, 튜플 내부도 순회하면서 그 안에 있는 Pydantic 모델이나 데이터 클래스를 변환합니다. 튜플은 JSON으로 변환했다가 복원하면 리스트가 됩니다. JSON과 호환되지 않는 다른 값은 문자열 표현으로 저장될 수 있으므로, 사용자 정의 유형을 정확히 보존해야 한다면 명시적으로 JSON과 호환되는 데이터를 반환하세요.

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

재개된 실행은 승인된 도구 작업을 완료한 후에도 모델을 다시 호출해야 할 수 있습니다. 같은 모델 응답에 핸드오프가 포함된 경우도 이에 해당합니다. 이때 완료된 도구 호출과 출력을 클라이언트 관리형 [`Session`][agents.memory.session.Session]에 쓰는 과정에서 실패할 수 있습니다. 동일한 [`RunState`][agents.run_state.RunState]를 유지하거나 이를 직렬화한 뒤 복원하고, 원래 세션 백엔드와 `session_id`을 사용해 `Runner.run(...)` 또는 `Runner.run_streamed(...)`를 다시 시도하세요. SDK는 후속 모델 호출을 하기 전에 대기 중인 배치를 세션 기록과 대조하여 정합성을 확인합니다. 세션에 전체 배치가 커밋되었으나 완료 응답을 받지 못한 경우, SDK는 세션 기록의 끝부분이 정확히 일치하는 것을 확인하고 배치를 다시 추가하지 않습니다. 쓰기가 커밋되지 않았다면 SDK가 추가를 다시 시도합니다. SDK는 이미 완료된 도구, 도구 가드레일, 훅 또는 핸드오프를 다시 실행하지 않습니다. 재개된 실행은 완료된 핸드오프에서 선택한 에이전트로 이어집니다.

세션 기록이 정확히 일치하지 않으면 SDK는 안전을 위해 복구를 중단합니다. 원래 세션 백엔드와 `session_id`를 사용하고, 재개된 실행만 해당 기록에 접근할 수 있도록 하세요. 다른 쓰기 작업이 기록의 끝부분을 변경했거나, 대기 중인 배치의 일부만 기록에 있거나, 그 밖의 이유로 기록이 모호하면 SDK는 모델을 다시 호출하기 전에 [`UserError`][agents.exceptions.UserError]를 발생시킵니다. 재개하기 전에 원래 세션 기록을 복구하고, 완료된 작업은 다시 실행하지 마세요. 대기 중인 배치, 선택된 에이전트, 누적된 도구 가드레일 결과는 `RunState`을 JSON과 문자열로 직렬화한 뒤 복원해도 유지됩니다. 복구가 끝나기 전에 후속 승인 인터럽션이 발생하더라도 마찬가지입니다. [`stream_events()`][agents.result.RunResultStreaming.stream_events]에서 세션 쓰기 오류가 발생한 후에도 [`RunResultStreaming.to_state()`][agents.result.RunResultStreaming.to_state]는 동일한 복구 데이터를 보존한 독립된 상태를 반환합니다.

이 복구는 실행이 최종 출력을 수락하고 출력 가드레일과 종료 훅을 모두 완료한 뒤 최종 턴을 저장하는 데 실패한 경우에는 적용되지 않습니다. 해당 상태를 다시 실행하면 종료 단계의 수명 주기 동작이 반복될 수 있으므로, SDK는 `RunState`을 복구 불가능으로 표시합니다. 이후 이 상태로 `Runner.run(...)` 또는 `Runner.run_streamed(...)`을 시도할 때마다 세션 정합성 확인, 샌드박스 준비, 모델 호출, 도구, 가드레일 또는 훅을 실행하기 전에 [`UserError`][agents.exceptions.UserError]가 발생합니다. 이 표시는 `RunState`을 직렬화해도 유지됩니다. 해당 상태를 재시도하는 대신 새 실행을 시작하세요. 이 제한은 실행을 종료하는 함수 도구의 출력과 대화 기록에 포함하도록 수락된 `max_turns` 핸들러의 출력에도 적용됩니다.

#### 재개 전 입력 추가 {#add-input-before-resuming}

실행이 일시 중지되거나 턴을 완료한 뒤 멈춘 상태에서, 아직 끝나지 않은 실행이 다음 모델을 호출하기 전에 새 사용자 입력이 도착하면 [`RunState.add_input()`][agents.run_state.RunState.add_input]을 사용하세요. 문자열은 사용자 메시지로 변환되며 여러 번 호출하면 추가 순서가 유지됩니다. 이렇게 준비한 입력은 직렬화된 `RunState`에 포함되므로 `to_json()` / `from_json()` 및 `to_string()` / `from_string()`으로 직렬화한 뒤 복원해도 유지됩니다.

```python
state = result.to_state()
state.add_input("Also keep the generated report in the project folder.")

for interruption in state.get_interruptions():
    state.approve(interruption)

result = await Runner.run(agent, state)
```

재개 시 러너는 현재 에이전트의 입력 가드레일과 [`RunConfig`][agents.run.RunConfig]의 입력 가드레일을 준비된 입력에만 적용합니다. 클라이언트 관리형 [`Session`][agents.memory.session.Session]을 구성한 경우, 러너는 수락된 입력을 지속적으로 보존되는 [`InputItem`][agents.items.InputItem]으로 변환하고 세션 쓰기가 끝날 때까지 기다린 후 모델에 요청을 보냅니다. 클라이언트 관리형 세션도 서버 관리형 대화도 없으면, 러너는 모델 요청을 보내기 전에 수락된 입력을 `InputItem`로 변환합니다. 서버 관리형 대화에서는 서버가 요청을 수락할 때까지 입력이 대기 상태로 유지됩니다. SDK는 직렬화, 재개, 안전하게 다시 실행할 수 있는 재시도를 거치더라도 `InputItem` 항목이 한 번만 기록되도록 보장합니다. SDK가 항목을 한 번만 기록한다고 해서 제공자에게도 한 번만 전달됨을 보장하는 것은 아닙니다. 요청이 제공자에게 도달했을 수 있는 상황에서 재시도 정책이 `RetryDecision(approve_unsafe_replay=True)`을 반환하면 러너가 준비된 입력을 다시 보낼 수 있으며, 제공자 측 작업이 반복될 수 있습니다. 정상적으로 받아들인 입력은 `new_items`에 `InputItem`으로 표시됩니다. 준비된 입력의 독립된 복사본을 얻으려면 [`RunState.pending_input`][agents.run_state.RunState.pending_input]을 읽고, 재개 전에 준비된 입력을 모두 삭제하려면 [`RunState.clear_pending_input()`][agents.run_state.RunState.clear_pending_input]을 호출하세요.

`RunState.add_input()`은 이미 종료된 상태, 남은 모델 턴이 없는 상태, 수락된 모델 응답이 로컬 처리를 기다리는 상태, 대기 중인 도구 결과로 인해 다음 모델 호출 전에 실행이 끝날 수 있는 인터럽션 상태를 거부합니다. 이러한 경우에는 대신 현재 실행을 마친 뒤 새 사용자 턴을 시작하세요.

스트리밍 실행에서는 먼저 [`stream_events()`][agents.result.RunResultStreaming.stream_events]를 끝까지 소비한 다음 `result.interruptions`을 확인하고 `result.to_state()`에서 재개하세요. 전체 승인 흐름은 [휴먼인더루프 (HITL)](human_in_the_loop.md)를 참조하세요.

### 서버 관리형 대화 이어가기 {#server-managed-continuation}

[`last_response_id`][agents.result.RunResultBase.last_response_id]는 실행에서 가장 최근에 받은 모델 응답의 ID입니다. OpenAI Responses API 체인을 이어가려면 다음 턴에서 이 값을 `previous_response_id`으로 전달하세요.

이미 `to_input_list()`, `session` 또는 `conversation_id`를 사용해 대화를 이어가고 있다면 일반적으로 `last_response_id`은 필요하지 않습니다. 여러 단계로 이루어진 실행의 모든 모델 응답이 필요하다면 대신 `raw_responses`을 확인하세요.

## 도구로 사용되는 에이전트의 메타데이터 {#agent-as-tool-metadata}

결과가 중첩된 [`Agent.as_tool()`][agents.agent.Agent.as_tool] 실행에서 반환되면, [`agent_tool_invocation`][agents.result.RunResultBase.agent_tool_invocation]은 해당 실행을 감싸는 `Agent.as_tool()` 호출의 변경 불가능한 메타데이터를 제공합니다.

- `tool_name`
- `tool_call_id`
- `tool_arguments`

일반적인 최상위 실행에서는 `agent_tool_invocation`이 `None`입니다.

이는 특히 `custom_output_extractor`에서 유용합니다. 중첩 실행의 결과를 후처리하는 동안 그 실행을 감싸는 `Agent.as_tool()` 호출의 도구 이름, 호출 ID 또는 가공되지 않은 인수가 필요할 수 있기 때문입니다. 관련 `Agent.as_tool()` 패턴은 [도구](tools.md)를 참조하세요.

중첩 실행의 파싱된 구조화 입력도 필요하다면 `context_wrapper.tool_input`을 읽으세요. 이 필드는 [`RunState`][agents.run_state.RunState]가 중첩 도구 입력에 대해 공통으로 직렬화하는 필드입니다. 반면 `agent_tool_invocation`는 현재 중첩 호출의 메타데이터를 결과에서 바로 제공합니다.

## 스트리밍 수명 주기 및 진단 {#streaming-lifecycle-and-diagnostics}

[`RunResultStreaming`][agents.result.RunResultStreaming]은 위와 동일한 결과 인터페이스를 상속하며, 다음과 같은 스트리밍 전용 기능을 추가로 제공합니다.

- 의미 단위의 스트림 이벤트를 소비하는 [`stream_events()`][agents.result.RunResultStreaming.stream_events]
- 실행 중 활성 에이전트를 추적하는 [`current_agent`][agents.result.RunResultStreaming.current_agent]
- 스트리밍 실행이 완전히 끝났는지 확인하는 [`is_complete`][agents.result.RunResultStreaming.is_complete]
- 실행을 즉시 또는 현재 턴이 끝난 후 중지하는 [`cancel(...)`][agents.result.RunResultStreaming.cancel]

비동기 이터레이터가 끝날 때까지 `stream_events()`을 계속 소비하세요. 스트리밍 실행은 이터레이터가 종료되어야 완료됩니다. 마지막으로 표시되는 토큰이 도착한 후에도 `final_output`, `interruptions`, `raw_responses`와 같은 요약 속성의 갱신이나 세션 저장 등의 부수 효과 처리가 진행 중일 수 있습니다.

`cancel()`를 호출했다면 취소 및 정리 작업이 정상적으로 완료될 수 있도록 `stream_events()`을 계속 소비하세요.

Python은 스트리밍용으로 별도의 `completed` 프로미스나 `error` 속성을 제공하지 않습니다. 실행을 종료시키는 스트리밍 오류는 `stream_events()`에서 발생하며, `is_complete`은 실행이 종료 상태에 도달했는지를 나타냅니다.

### 가공되지 않은 응답 {#raw-responses}

[`raw_responses`][agents.result.RunResultBase.raw_responses]에는 실행 중 수집된 가공되지 않은 모델 응답이 들어 있습니다. 여러 단계로 이루어진 실행에서는 핸드오프가 발생하거나 모델 호출과 도구 호출이 반복될 때 응답이 여러 개 생성될 수 있습니다.

[`last_response_id`][agents.result.RunResultBase.last_response_id]는 `raw_responses`의 마지막 항목에서 가져온 ID입니다.

각 [`ModelResponse`][agents.items.ModelResponse]는 개별 모델 호출에 해당하는 두 가지 진단 정보도 제공합니다.

- [`request_id`][agents.items.ModelResponse.request_id]는 모델 어댑터와 전송 계층이 전달하는 경우에 확인할 수 있는 전송 요청 ID입니다. 내장 `OpenAIResponsesModel`과 `OpenAIChatCompletionsModel`은 서버가 생성한 `x-request-id`이 있으면 HTTP 및 SSE 경로에서 이를 전달합니다. 구성된 엔드포인트가 OpenAI API라면 장애 발생 시 OpenAI 지원팀에서 해당 요청을 찾을 수 있도록, 프로덕션 환경에서 `None`이 아닌 값을 로그에 기록하세요. OpenAI 호환 제공자나 프록시를 사용한다면 해당 서비스의 지원 채널을 이용하세요. `OpenAIResponsesWSModel`은 현재 `request_id`을 `None`로 둡니다. 서드파티 어댑터는 요청 ID 전달을 보장하지 않습니다. AnyLLM Chat Completions 어댑터와 `LitellmModel`은 현재 `request_id`를 `None`로 둡니다. Agents SDK의 AnyLLM Responses 어댑터도 전송 요청 ID를 보존하지 않고 제공자 응답을 정규화할 때는 `request_id`을 `None`로 둘 수 있습니다.
- [`raw_usage`][agents.items.ModelResponse.raw_usage]는 Agents SDK가 정규화하기 전 제공자의 사용량 페이로드를 담은 JSON 호환 스냅샷이며, 별도로 활성화해야 합니다. `ModelSettings(preserve_raw_usage=True)`으로 `raw_usage`을 활성화하세요. [제공자의 사용량 페이로드 보존](usage.md#preserving-provider-usage-payloads)을 참조하세요.

`ModelResponse.request_id`과 `ModelResponse.raw_usage`는 각각 `None`일 수 있으므로, 대화 상태가 아니라 선택적 진단 정보로 취급하세요.

### 가드레일 결과 {#guardrail-results}

에이전트 수준의 가드레일 결과는 [`input_guardrail_results`][agents.result.RunResultBase.input_guardrail_results]와 [`output_guardrail_results`][agents.result.RunResultBase.output_guardrail_results]에서 확인할 수 있습니다.

도구 가드레일 결과는 별도로 [`tool_input_guardrail_results`][agents.result.RunResultBase.tool_input_guardrail_results]과 [`tool_output_guardrail_results`][agents.result.RunResultBase.tool_output_guardrail_results]에서 확인할 수 있습니다.

이 배열에는 실행 전반의 결과가 누적되므로 가드레일 결정 로깅, 추가 메타데이터 저장, 실행이 차단된 원인 파악에 유용합니다.

에이전트 수준의 출력 가드레일이 실행을 종료하는 함수 도구에서 직접 생성된 최종 출력을 차단하면, 한 가지 마스킹 규칙이 적용됩니다. 차단된 현재 응답에서 `output_guardrail_results`은 거부된 에이전트 출력을 대체하고 페이로드를 포함한 출력 메타데이터를 지웁니다. `tool_output_guardrail_results`는 페이로드를 포함한 도구 메타데이터를 대체합니다. 이전에 수락된 결과는 변경되지 않습니다. 민감한 내용이 제거된 출력 가드레일 결과는 [`OutputGuardrailTripwireTriggered`][agents.exceptions.OutputGuardrailTripwireTriggered]의 `guardrail_result`으로 제공됩니다. 민감한 내용이 제거된 출력 가드레일 결과와 도구 출력 가드레일 결과는 스트리밍 결과 상태와 `RunState`에서도 확인할 수 있습니다. [출력 가드레일](guardrails.md#output-guardrails)을 참조하세요.

### 컨텍스트 및 사용량 {#context-and-usage}

[`context_wrapper`][agents.result.RunResultBase.context_wrapper]은 앱 컨텍스트와 함께 승인, 사용량, 중첩 `tool_input` 등 SDK가 관리하는 런타임 메타데이터를 제공합니다.

사용량은 `context_wrapper.usage`에서 추적합니다. 스트리밍 실행에서는 스트림의 마지막 청크가 처리될 때까지 사용량 합계에 반영이 늦어질 수 있습니다. 래퍼의 전체 구조와 저장 시 유의 사항은 [컨텍스트 관리](context.md)를 참조하세요.