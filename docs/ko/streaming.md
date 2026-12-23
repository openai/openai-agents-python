---
search:
  exclude: true
---
# 스트리밍

스트리밍을 사용하면 에이전트 실행이 진행되는 동안 업데이트를 구독할 수 있습니다. 이를 통해 최종 사용자에게 진행 상황과 부분 응답을 보여줄 수 있습니다.

스트리밍하려면 [`Runner.run_streamed()`][agents.run.Runner.run_streamed]을 호출합니다. 그러면 [`RunResultStreaming`][agents.result.RunResultStreaming]을 반환합니다. `result.stream_events()`를 호출하면 아래에서 설명하는 [`StreamEvent`][agents.stream_events.StreamEvent] 객체의 비동기 스트림을 얻습니다.

비동기 반복자가 끝날 때까지 `result.stream_events()`의 이벤트를 계속 소비합니다. 반복자가 끝나야 스트리밍 실행이 완료됩니다. 세션 저장, 승인 상태 기록, 기록 압축 등의 후처리는 화면에 마지막 토큰이 표시된 뒤에 끝날 수 있습니다. 루프가 종료되면 `result.is_complete`에 최종 실행 상태가 반영됩니다.

## 사용자에게 표시할 메시지 선택 {#choose-what-to-show-users}

`message_output_created` 이벤트는 에이전트가 메시지 하나를 완성했다는 뜻입니다. 에이전트는 이후에도 도구를 호출하고 다른 메시지를 작성할 수 있습니다. 예를 들어 보고서 초안을 작성하고, 도구로 저장한 뒤, 저장이 완료되었다는 메시지를 보낼 수 있습니다. 두 메시지 모두 스트림에 나타납니다. 이 예에서는 저장 확인 메시지만 [최종 출력](results.md#final-output)입니다.

단일 실행에서 핸드오프가 일어나면 첫 번째 에이전트의 텍스트에 이어 전문 에이전트의 텍스트를 받을 수 있습니다. 앱에서 라우터와 전문 에이전트를 별도로 실행하면 각 실행에 고유한 최종 출력이 있을 수 있습니다. 클라이언트에 메시지를 보내기 전에 [채팅에 표시할 메시지를 선택](results.md#choose-which-messages-to-show-in-chat)합니다.

UI에 최종 답변만 필요하다면 `result.stream_events()`이 성공적으로 끝날 때까지 기다린 뒤, [대기 중인 승인](#streaming-and-approvals)이 있는지 확인하고 나서 `result.final_output`을 읽습니다. 구조화된 출력의 경우 검증된 객체에서 표시할 필드를 선택합니다. 텍스트 델타에서는 JSON 필드 하나가 여러 이벤트에 걸쳐 나뉘거나 여러 필드의 일부가 한 이벤트에 담길 수 있습니다.

SDK 이벤트는 서버에만 보관합니다. 가공되지 않은 이벤트에는 도구 인수의 일부가 포함될 수 있으며, 실행 항목에는 전체 도구 인수나 도구 결과가 포함될 수 있습니다. `trace_include_sensitive_data=False`와 같은 [트레이스 설정](tracing.md#sensitive-data)은 이벤트 스트림에 영향을 주지 않습니다. 텍스트 델타에도 비공개 데이터가 다시 나타날 수 있습니다. 애플리케이션에서 현재 사용자에게 표시해도 된다고 확인한 콘텐츠만 전송합니다.

진행 상황을 알리려면 클라이언트에 보낼 별도의 메시지를 만듭니다. 사용자가 도구가 실행되었다는 사실을 볼 수 있다면, 도구 이름, 인수, 출력은 보내지 않고 진행 상황만 알립니다. 다음 예제에서는 설정해 둔 `agent`과 애플리케이션의 비동기 `send_to_client` 함수를 사용합니다.

```python
from agents import Runner

result = Runner.run_streamed(agent, input="Check the order status.")
async for event in result.stream_events():
    if event.type == "run_item_stream_event" and event.name == "tool_output":
        await send_to_client({"status": "Tool result received"})
```

클라이언트 연결이 끊어지면 [실행을 중지하고 정리가 끝날 때까지 기다립니다](#stop-when-your-event-consumer-exits-early).

함수 도구가 실행되는 *동안* 진행 상황을 알리려면 [로컬 컨텍스트](context.md#local-context)에 콜백이나 큐를 전달합니다. 도구가 이곳을 통해 업데이트를 전달하고 에이전트에는 결과 하나만 반환하도록 합니다. 러너는 로컬 컨텍스트의 변경 사항이나 제너레이터가 생성한 값을 스트림 이벤트로 변환하지 않습니다.

## 가공되지 않은 응답 이벤트 {#raw-response-events}

[`RawResponsesStreamEvent`][agents.stream_events.RawResponsesStreamEvent] 객체는 모델에서 받은 가공되지 않은 이벤트를 래핑합니다. 각 객체의 `data` 필드에는 유형이 `response.created` 또는 `response.output_text.delta` 등인 OpenAI Responses API 이벤트가 담깁니다. 텍스트 델타는 메시지의 일부입니다. 에이전트가 도구를 호출하거나 다른 에이전트에 핸드오프하기 전에 도착할 수 있습니다.

가공되지 않은 컴퓨터 도구 이벤트에서도 저장된 결과와 마찬가지로 프리뷰와 GA가 구분됩니다. 프리뷰 플로우에서는 `action` 하나를 담은 `computer_call` 항목을 스트리밍하는 반면, `gpt-5.5`은 여러 `actions[]`을 묶어서 담은 `computer_call` 항목을 스트리밍할 수 있습니다. 상위 수준의 [`RunItemStreamEvent`][agents.stream_events.RunItemStreamEvent] 인터페이스에는 이를 위한 별도의 컴퓨터 전용 이벤트 이름이 없습니다. 두 형태 모두 `tool_called`로 표시되며, 스크린샷 결과는 `computer_call_output` 항목을 래핑하는 `tool_output`으로 반환됩니다.

이 예제에서는 중간 메시지를 포함한 모든 텍스트 델타를 로컬 터미널에 출력합니다.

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

도구 승인을 기다리며 일시 중지되는 실행에도 스트리밍을 사용할 수 있습니다. 도구에 승인이 필요하면 `result.stream_events()`가 끝나고, 대기 중인 승인은 [`RunResultStreaming.interruptions`][agents.result.RunResultStreaming.interruptions]에 표시됩니다. `result.to_state()`로 결과를 [`RunState`][agents.run_state.RunState]로 변환하고, 인터럽션(중단 처리)을 승인하거나 거부한 뒤 `Runner.run_streamed(...)`로 실행을 재개합니다.

일시 중지와 재개에 관한 전체 절차는 [휴먼인더루프 (HITL) 가이드](human_in_the_loop.md)를 참조합니다.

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

## 현재 턴 이후 스트리밍 취소 {#cancel-streaming-after-the-current-turn}

스트리밍 실행을 도중에 멈춰야 한다면 [`result.cancel()`][agents.result.RunResultStreaming.cancel]을 호출합니다. 기본적으로 이 호출은 실행을 즉시 중지합니다. 현재 턴을 정상적으로 마친 뒤 중지하려면 대신 `result.cancel(mode="after_turn")`을 호출합니다.

`result.stream_events()`가 끝나야 스트리밍 실행이 완료됩니다. 화면에 마지막 토큰이 표시된 뒤에도 SDK가 세션 항목을 저장하거나, 승인 상태를 확정하거나, 기록을 압축하고 있을 수 있습니다.

[`result.to_input_list(mode="normalized")`][agents.result.RunResultBase.to_input_list]의 결과로 수동으로 실행을 이어가는 중에 `cancel(mode="after_turn")`가 도구 실행 턴 이후에 중지되면, 새 사용자 턴을 바로 추가하지 말고 정규화된 입력으로 `result.last_agent`를 다시 실행해 아직 끝나지 않은 기존 사용자 턴을 이어갑니다.

-   미완료 실행을 재개하기 전에 새 사용자 입력이 도착하면, 스트림을 끝까지 소비한 뒤 `result.to_state()`으로 결과를 변환하고 [`state.add_input(...)`][agents.run_state.RunState.add_input]을 호출한 다음 해당 상태에서 실행을 재개합니다. 러너는 다음 모델 호출 직전에 대기 중인 입력을 반영합니다. [재개 전 입력 추가](results.md#add-input-before-resuming)를 참조합니다.
-   도구 승인을 위해 스트리밍 실행이 중지되었다면 이를 새 턴으로 처리하지 않습니다. 스트림을 끝까지 소비하고 `result.interruptions`을 확인한 뒤 `result.to_state()`에서 재개합니다.
-   [`RunConfig.session_input_callback`][agents.run.RunConfig.session_input_callback]을 사용하면 다음 모델 호출 전에 불러온 세션 기록과 새 사용자 입력을 병합하는 방식을 지정할 수 있습니다. 반복되는 메시지를 다시 작성해 저장하는 예제는 [기록과 새 입력의 병합 방식 제어](sessions/index.md#control-how-history-and-new-input-merge)를 참조합니다.

### 이벤트 소비자가 일찍 종료될 때 실행 중지 {#stop-when-your-event-consumer-exits-early}

백그라운드 실행과 이벤트 소비자의 수명 주기는 서로 독립적입니다. 애플리케이션이 이벤트를 순회하는 `async for` 루프를 중간에 빠져나오거나, 이벤트를 처리하는 중에 예외를 발생시키거나, 이벤트를 처리 중인 소비자를 취소하더라도 백그라운드 실행은 모델과 도구를 계속 호출할 수 있습니다. `aclose()`로 이벤트 반복자를 닫기만 하면 실행이 끝날 때까지 기다릴 뿐, 취소를 요청하지는 않습니다. 소비자가 다음 이벤트를 기다리는 동안 취소되면 실행 취소도 요청되지만, 원치 않는 작업을 막기 위해 취소가 어느 시점에 발생하는지에 의존해서는 안 됩니다.

소비자 하나가 실행을 담당하는 경우, 소비자가 일찍 종료될 때 명시적으로 실행을 취소하고 정리가 끝날 때까지 기다립니다. 이 예제에서 `agent`은 에이전트이며, `handle_event(event)`는 서버에서 각 이벤트를 처리합니다.

```python
from agents import Runner

result = Runner.run_streamed(agent, input="Please tell me 5 jokes.")
events = result.stream_events()
exhausted = False
try:
    async for event in events:
        await handle_event(event)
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

반복이 정상적으로 끝나면 결과는 그대로 유지됩니다. `break`로 루프를 중간에 빠져나오거나, 핸들러에서 예외가 발생하거나, 소비자가 취소되면 정리 블록으로 진입합니다. `cancel()`은 취소를 요청하며, 정리 스트림을 소비하면 SDK의 스트림 정리 절차가 실행됩니다. `result.is_complete`을 호출하거나 정리 스트림을 끝까지 소비하더라도 도구 내부의 모든 비동기 종료 처리가 끝났다고 보장할 수는 없습니다. 이러한 종료 처리에 의존하는 애플리케이션은 도구의 정리 작업을 별도로 추적하고 완료될 때까지 기다려야 합니다.

이 예제에서는 소비자가 하나이고 비동기 도구가 취소 요청에 협조한다고 가정합니다. 정리 중에 다시 취소되면 정리 블록이 중단될 수 있으며, 정리 작업에서 발생한 예외가 원래 예외를 대체할 수 있습니다. 이러한 경우를 처리해야 하는 애플리케이션에는 별도로 관리하는 정리 태스크와 명시적인 오류 처리 정책이 필요합니다. 취소하더라도 도구가 이미 일으킨 변경은 되돌릴 수 없습니다.

## 실행 항목 이벤트 및 에이전트 이벤트 {#run-item-events-and-agent-events}

[`RunItemStreamEvent`][agents.stream_events.RunItemStreamEvent]는 상위 수준의 이벤트입니다. 이 이벤트는 항목이 완전히 생성된 시점을 알려줍니다. 이를 통해 토큰마다 진행 상황을 알리는 대신 "메시지 생성 완료", "도구 실행 완료" 등의 단위로 알릴 수 있습니다. 마찬가지로 [`AgentUpdatedStreamEvent`][agents.stream_events.AgentUpdatedStreamEvent]는 핸드오프 등의 결과로 현재 에이전트가 바뀔 때 업데이트를 제공합니다.

### 실행 항목 이벤트 이름 {#run-item-event-names}

`RunItemStreamEvent.name`은 의미별로 정해진 다음 이벤트 이름 집합을 사용합니다.

-   `message_output_created`
-   `handoff_requested`
-   `handoff_occured`
-   `tool_called`
-   `tool_search_called`
-   `tool_search_output_created`
-   `tool_output`
-   `reasoning_item_created`
-   `mcp_approval_requested`
-   `mcp_approval_response`
-   `mcp_list_tools`

`handoff_occured`는 하위 호환성을 위해 의도적으로 잘못된 철자를 유지합니다.

핸드오프 호출은 `handoff_requested`으로만 발생하며, `tool_called`로는 중복 발생하지 않습니다. 같은 턴의 일반 함수 도구 호출에서는 여전히 `tool_called`가 발생합니다.

호스티드 도구 검색을 사용하면 모델이 도구 검색을 요청할 때 `tool_search_called`이 발생하고, Responses API가 로드한 도구의 부분 집합을 반환할 때 `tool_search_output_created`이 발생합니다.

프로그래밍 방식 도구 호출(Programmatic Tool Calling)에서는 생성된 `program`와 프로그램에 속한 일반 하위 도구 호출에 대해 `tool_called`이 발생합니다. 하위 도구 출력과 생성된 `program`에 대응하는 `program_output`에 대해서는 `tool_output`이 발생합니다. 프로그램에 속한 호스티드 MCP의 `mcp_approval_request` 및 `mcp_list_tools` 항목은 예외입니다. 두 항목은 각각 [`MCPApprovalRequestItem`][agents.items.MCPApprovalRequestItem]과 [`MCPListToolsItem`][agents.items.MCPListToolsItem]을 래핑하는 `mcp_approval_requested` 및 `mcp_list_tools`으로 발생합니다. 나머지 항목은 가공되지 않은 항목의 `type`를 확인해 구분합니다. 프로그램에 속한 하위 호출에는 유형이 `program`인 `caller`도 포함되며, 여기에 있는 호출자 ID로 상위 프로그램을 식별할 수 있습니다.

이 예제에서는 디버깅을 위해 실행 항목과 에이전트 변경 사항을 로컬 콘솔에 출력합니다. 가공되지 않은 이벤트는 건너뛰지만 도구 결과와 중간 메시지는 출력합니다.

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