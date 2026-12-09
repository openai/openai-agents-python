---
search:
  exclude: true
---
# 스트리밍

스트리밍을 사용하면 에이전트 실행이 진행되는 동안 업데이트를 구독할 수 있습니다. 최종 사용자에게 진행 상황 업데이트와 부분 응답을 표시할 때 유용합니다.

스트리밍하려면 [`Runner.run_streamed()`][agents.run.Runner.run_streamed]을 호출하면 됩니다. 그러면 [`RunResultStreaming`][agents.result.RunResultStreaming]이 반환됩니다. `result.stream_events()`를 호출하면 아래에서 설명하는 [`StreamEvent`][agents.stream_events.StreamEvent] 객체의 비동기 스트림을 가져올 수 있습니다.

비동기 이터레이터가 완료될 때까지 `result.stream_events()`를 계속 소비해야 합니다. 이터레이터가 종료되기 전까지 스트리밍 실행은 완료되지 않으며, 세션 영속화, 승인 상태 기록, 기록 압축 같은 후처리는 마지막으로 표시되는 토큰이 도착한 후에도 계속될 수 있습니다. 루프가 종료되면 `result.is_complete`에 최종 실행 상태가 반영됩니다.

## 원시 응답 이벤트 {#raw-response-events}

[`RawResponsesStreamEvent`][agents.stream_events.RawResponsesStreamEvent] 객체는 LLM에서 직접 전달된 원시 이벤트를 래핑합니다. 각 객체의 `data` 필드에는 `response.created` 또는 `response.output_text.delta` 같은 유형의 OpenAI Responses API 이벤트가 포함됩니다. 이러한 이벤트는 응답 메시지가 생성되는 즉시 사용자에게 스트리밍하려는 경우 유용합니다.

컴퓨터 도구의 원시 이벤트는 저장된 결과와 동일하게 프리뷰와 GA를 구분합니다. 프리뷰 흐름은 하나의 `action`이 포함된 `computer_call` 항목을 스트리밍하며, `gpt-5.5`는 일괄 처리된 `actions[]`가 포함된 `computer_call` 항목을 스트리밍할 수 있습니다. 상위 수준의 [`RunItemStreamEvent`][agents.stream_events.RunItemStreamEvent] 인터페이스는 이를 위해 컴퓨터 전용 이벤트 이름을 별도로 추가하지 않습니다. 두 형식 모두 계속 `tool_called`으로 노출되며, 스크린샷 결과는 `computer_call_output` 항목을 래핑하는 `tool_output`로 반환됩니다.

예를 들어 다음 코드는 LLM이 생성한 텍스트를 토큰 단위로 출력합니다.

```python
import asyncio
from openai.types.responses import ResponseTextDeltaEvent
from agents import Agent, Runner


async def main():
    agent = Agent(
        name="Joker",
        instructions="You are a helpful assistant.",
    )

    result = Runner.run_streamed(agent, input="Please tell me 5 jokes.")
    async for event in result.stream_events():
        if event.type == "raw_response_event" and isinstance(event.data, ResponseTextDeltaEvent):
            print(event.data.delta, end="", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
```

## 스트리밍과 승인 {#streaming-and-approvals}

스트리밍은 도구 승인을 위해 일시 중지되는 실행과 호환됩니다. 도구에 승인이 필요하면 `result.stream_events()`가 완료되고, 대기 중인 승인이 [`RunResultStreaming.interruptions`][agents.result.RunResultStreaming.interruptions]에 노출됩니다. `result.to_state()`를 사용하여 결과를 [`RunState`][agents.run_state.RunState]로 변환하고, 인터럽션(중단 처리)을 승인하거나 거부한 다음 `Runner.run_streamed(...)`으로 재개합니다.

```python
result = Runner.run_streamed(agent, "Delete temporary files if they are no longer needed.")
async for _event in result.stream_events():
    pass

if result.interruptions:
    state = result.to_state()
    for interruption in result.interruptions:
        state.approve(interruption)
    result = Runner.run_streamed(agent, state)
    async for _event in result.stream_events():
        pass
```

일시 중지 및 재개에 관한 전체 안내는 [휴먼인더루프 (HITL) 가이드](human_in_the_loop.md)를 참고하세요.

## 현재 턴 이후 스트리밍 취소 {#cancel-streaming-after-the-current-turn}

스트리밍 실행을 도중에 중지해야 한다면 [`result.cancel()`][agents.result.RunResultStreaming.cancel]을 호출하세요. 기본적으로 실행이 즉시 중지됩니다. 현재 턴을 정상적으로 완료한 후 중지하려면 대신 `result.cancel(mode="after_turn")`를 호출하세요.

`result.stream_events()`가 완료되기 전까지 스트리밍 실행은 완료되지 않습니다. 마지막으로 표시되는 토큰 이후에도 SDK에서 세션 항목을 영속화하거나, 승인 상태를 마무리하거나, 기록을 압축하고 있을 수 있습니다.

[`result.to_input_list(mode="normalized")`][agents.result.RunResultBase.to_input_list]에서 수동으로 계속 진행하고 있으며 `cancel(mode="after_turn")`가 도구 턴 이후 중지되는 경우, 새 사용자 턴을 즉시 추가하는 대신 정규화된 입력으로 `result.last_agent`를 다시 실행하여 완료되지 않은 기존 사용자 턴을 계속 진행하세요.

- 완료되지 않은 실행이 재개되기 전에 새 사용자 입력이 도착하면, 모두 소비한 결과를 `result.to_state()`으로 변환하고 [`state.add_input(...)`][agents.run_state.RunState.add_input]을 호출한 다음 해당 상태에서 재개하세요. 러너는 다음 모델 호출 직전에 준비된 입력을 수용합니다. 자세한 내용은 [재개 전 입력 추가](results.md#add-input-before-resuming)를 참고하세요.
- 스트리밍 실행이 도구 승인을 위해 중지된 경우 이를 새 턴으로 처리하지 마세요. 스트림을 끝까지 소비하고 `result.interruptions`를 확인한 다음 `result.to_state()`에서 재개하세요.
- 다음 모델 호출 전에 조회된 세션 기록과 새 사용자 입력을 병합하는 방식을 사용자 지정하려면 [`RunConfig.session_input_callback`][agents.run.RunConfig.session_input_callback]을 사용하세요. 메시지를 재작성한 후 반복되는 메시지를 저장하는 예제는 [기록과 새 입력의 병합 방식 제어](sessions/index.md#control-how-history-and-new-input-merge)를 참고하세요.

### 이벤트 소비자 조기 종료 시 중지 {#stop-when-your-event-consumer-exits-early}

백그라운드 실행과 이벤트 소비자의 수명 주기는 서로 분리되어 있습니다. 애플리케이션이 이벤트를 순회하는 `async for` 루프에서 빠져나오거나, 이벤트 처리 중 예외를 발생시키거나, 이벤트를 처리 중인 소비자를 취소해도 실행은 모델 및 도구 호출을 계속할 수 있습니다. `aclose()`만으로 이벤트 이터레이터를 닫으면 실행이 완료될 때까지 기다리며, 취소를 요청하지는 않습니다. 소비자가 다음 이벤트를 기다리는 동안 취소하면 실행 취소가 요청되므로, 원치 않는 작업을 중지하기 위해 취소가 발생하는 시점에 의존하지 마세요.

하나의 소비자가 실행을 소유하는 경우 조기에 종료할 때 명시적으로 취소하고 정리가 완료될 때까지 기다리세요. 다음 예제에서 `agent`은 에이전트이고 `forward(event)`은 애플리케이션의 비동기 이벤트 핸들러입니다.

```python
from agents import Runner

result = Runner.run_streamed(agent, input="Please tell me 5 jokes.")
events = result.stream_events()
exhausted = False
try:
    async for event in events:
        await forward(event)
    else:
        exhausted = True
finally:
    if not exhausted:
        result.cancel()
        await events.aclose()
        # Use a fresh iterator in case cancellation already closed the original.
        async for _event in result.stream_events():
            pass
```

정상적으로 모두 소비하면 결과는 변경되지 않습니다. 조기 `break`, 핸들러 예외 또는 소비자 취소가 발생하면 정리 블록으로 진입합니다. `cancel()`은 취소를 요청하며, 정리 스트림을 소비하면 SDK의 스트림 정리 경로가 실행됩니다. `result.is_complete`도 정리 스트림의 완료도 도구 내부의 모든 비동기 종료 처리기가 완료되었음을 보장하지 않습니다. 이러한 종료 처리기에 의존하는 애플리케이션은 도구 정리를 별도로 추적하고 기다려야 합니다.

이 예제에서는 소비자가 하나이고 비동기 도구가 협력적으로 동작한다고 가정합니다. 정리 중 추가 취소가 발생하면 정리 블록이 중단될 수 있으며, 정리 실패가 원래 예외를 대체할 수 있습니다. 이러한 사례를 처리해야 하는 애플리케이션에는 감독되는 정리 작업과 명시적인 오류 처리 정책이 필요합니다. 취소를 수행해도 이미 발생한 도구의 효과는 되돌릴 수 없습니다.

## 실행 항목 이벤트와 에이전트 이벤트 {#run-item-events-and-agent-events}

[`RunItemStreamEvent`][agents.stream_events.RunItemStreamEvent]는 상위 수준 이벤트입니다. 항목이 완전히 생성되면 이를 알려줍니다. 따라서 각 토큰 단위가 아니라 "메시지 생성됨", "도구 실행됨" 등의 수준에서 진행 상황 업데이트를 전달할 수 있습니다. 마찬가지로 [`AgentUpdatedStreamEvent`][agents.stream_events.AgentUpdatedStreamEvent]는 현재 에이전트가 변경될 때 업데이트를 제공합니다(예: 핸드오프 결과).

### 실행 항목 이벤트 이름 {#run-item-event-names}

`RunItemStreamEvent.name`는 다음과 같은 고정된 시맨틱 이벤트 이름 집합을 사용합니다.

- `message_output_created`
- `handoff_requested`
- `handoff_occured`
- `tool_called`
- `tool_search_called`
- `tool_search_output_created`
- `tool_output`
- `reasoning_item_created`
- `mcp_approval_requested`
- `mcp_approval_response`
- `mcp_list_tools`

`handoff_occured`의 철자가 잘못된 것은 이전 버전과의 호환성을 위한 의도적인 조치입니다.

핸드오프 호출은 `handoff_requested`로만 내보내며, `tool_called`로 중복해서 내보내지 않습니다. 동일한 턴의 일반 함수 도구 호출은 계속 `tool_called`를 내보냅니다.

호스티드 툴 검색을 사용하면 모델이 도구 검색 요청을 보낼 때 `tool_search_called`이 내보내지고, Responses API가 로드된 하위 집합을 반환할 때 `tool_search_output_created`이 내보내집니다.

Programmatic Tool Calling을 사용하면 생성된 `program`와 일반적인 프로그램 소유 하위 도구 호출에 대해 `tool_called`가 내보내집니다. 하위 도구 출력과 생성된 `program`에 대응하는 `program_output`에 대해서는 `tool_output`가 내보내집니다. 프로그램 소유 호스티드 MCP의 `mcp_approval_request` 및 `mcp_list_tools` 항목은 예외입니다. 이 항목들은 각각 [`MCPApprovalRequestItem`][agents.items.MCPApprovalRequestItem] 및 [`MCPListToolsItem`][agents.items.MCPListToolsItem]을 래핑하는 `mcp_approval_requested`와 `mcp_list_tools`으로 내보내집니다. 나머지 항목을 구분하려면 원시 항목의 `type`을 확인하세요. 프로그램 소유 하위 호출에는 유형이 `program`이고 호출자 ID가 상위 프로그램을 식별하는 `caller`도 포함됩니다.

예를 들어 다음 코드는 원시 이벤트를 무시하고 사용자에게 업데이트를 스트리밍합니다.

```python
import asyncio
import random
from agents import Agent, ItemHelpers, Runner
from agents.decorators import tool


@tool
def how_many_jokes() -> int:
    return random.randint(1, 10)


async def main():
    agent = Agent(
        name="Joker",
        instructions="First call the `how_many_jokes` tool, then tell that many jokes.",
        tools=[how_many_jokes],
    )

    result = Runner.run_streamed(
        agent,
        input="Hello",
    )
    print("=== Run starting ===")

    async for event in result.stream_events():
        # We'll ignore the raw responses event deltas
        if event.type == "raw_response_event":
            continue
        # When the agent updates, print that
        elif event.type == "agent_updated_stream_event":
            print(f"Agent updated: {event.new_agent.name}")
            continue
        # When items are generated, print them
        elif event.type == "run_item_stream_event":
            if event.item.type == "tool_call_item":
                print("-- Tool was called")
            elif event.item.type == "tool_call_output_item":
                print(f"-- Tool output: {event.item.output}")
            elif event.item.type == "message_output_item":
                print(f"-- Message output:\n {ItemHelpers.text_message_output(event.item)}")
            else:
                pass  # Ignore other event types

    print("=== Run complete ===")


if __name__ == "__main__":
    asyncio.run(main())
```