---
search:
  exclude: true
---
# 스트리밍

스트리밍을 사용하면 에이전트 실행이 진행되는 동안 업데이트를 구독할 수 있습니다. 이를 통해 최종 사용자에게 진행 상황과 응답의 일부를 표시할 수 있습니다.

스트리밍하려면 [`Runner.run_streamed()`][agents.run.Runner.run_streamed]을 호출하여 [`RunResultStreaming`][agents.result.RunResultStreaming]을 받습니다. `result.stream_events()`를 호출하면 아래에 설명하는 [`StreamEvent`][agents.stream_events.StreamEvent] 객체의 비동기 스트림을 얻을 수 있습니다.

비동기 이터레이터가 끝날 때까지 `result.stream_events()`를 계속 소비하세요. 이터레이터가 끝나야 스트리밍 실행이 완료됩니다. 세션 저장, 승인 상태 정리, 기록 압축 등의 후처리는 화면에 표시되는 마지막 토큰이 도착한 뒤에 완료될 수 있습니다. 루프가 끝나면 `result.is_complete`에 최종 실행 상태가 반영됩니다.

## 사용자에게 표시할 콘텐츠 선택 {#choose-what-to-show-users}

`message_output_created` 이벤트는 에이전트가 메시지 하나를 완성했다는 뜻입니다. 그 후에도 에이전트는 도구를 호출하고 다른 메시지를 작성할 수 있습니다. 예를 들어 보고서를 작성하고 도구로 저장한 뒤, 저장이 완료되었다고 알릴 수 있습니다. 두 메시지 모두 스트림에 나타납니다. 이 예에서는 저장 완료 메시지만 [최종 출력](results.md#final-output)입니다.

핸드오프가 있는 단일 실행에서는 첫 번째 에이전트의 텍스트에 이어 전문가 에이전트의 텍스트를 받을 수 있습니다. 앱에서 라우터와 전문가 에이전트를 따로 실행하면 각 실행에 자체 최종 출력이 있을 수 있습니다. 메시지를 클라이언트에 보내기 전에 [채팅에 표시할 메시지를 선택하세요](results.md#choose-which-messages-to-show-in-chat).

UI에 최종 답변만 필요하다면 `result.stream_events()`이 성공적으로 끝날 때까지 기다리세요. `result.final_output`을 읽기 전에 [`result.checkpoint_reason`](results.md#final-output)과 [`result.interruptions`](#streaming-and-approvals)를 확인하세요. 에이전트가 일시 중지된 상태에서 스트림이 `is_complete=True` 상태로 끝날 수 있습니다.

구조화된 출력의 경우 검증된 객체에서 표시할 필드를 선택하세요. 텍스트 델타에서는 JSON 필드 하나가 여러 이벤트에 나뉘거나 여러 필드의 일부가 한 이벤트에 포함될 수 있습니다.

SDK 이벤트는 서버에만 보관하세요. raw 이벤트에는 도구 인자의 일부가 포함될 수 있으며, 실행 항목에는 전체 인자나 도구 결과가 포함될 수 있습니다. `trace_include_sensitive_data=False`과 같은 [트레이스 설정](tracing.md#sensitive-data)은 이벤트 스트림을 변경하지 않습니다. 텍스트 델타에도 비공개 데이터가 다시 나타날 수 있습니다. 애플리케이션에서 현재 사용자에게 표시해도 되는지 확인한 콘텐츠만 전송하세요.

진행 상황은 클라이언트에 전송할 별도의 메시지로 구성하세요. 사용자에게 도구가 실행되었다는 사실을 보여줄 수 있다면, 도구 이름, 인자 또는 출력은 보내지 않고 진행 상황만 알리세요. 다음 예제에서는 설정해 둔 `agent`과 애플리케이션의 비동기 함수 `send_to_client`를 사용합니다.

```python
from agents import Runner

result = Runner.run_streamed(agent, input="Check the order status.")
async for event in result.stream_events():
    if event.type == "run_item_stream_event" and event.name == "tool_output":
        await send_to_client({"status": "Tool result received"})
```

클라이언트 연결이 끊기면 [실행을 중지하고 정리가 끝날 때까지 기다리세요](#stop-when-your-event-consumer-exits-early).

함수 도구가 실행되는 *동안* 진행 상황을 알리려면 [로컬 컨텍스트](context.md#local-context)에 콜백이나 큐를 전달하세요. 도구가 해당 콜백이나 큐를 통해 업데이트를 전달하고 에이전트에는 결과 하나만 반환하도록 하세요. 러너는 로컬 컨텍스트의 변경 사항이나 제너레이터가 내보내는 값을 스트림 이벤트로 변환하지 않습니다.

## raw 응답 이벤트 {#raw-response-events}

[`RawResponsesStreamEvent`][agents.stream_events.RawResponsesStreamEvent] 객체는 모델의 raw 이벤트를 래핑합니다. 각 객체의 `data` 필드에는 `response.created` 또는 `response.output_text.delta`과 같은 유형의 OpenAI Responses API 이벤트가 들어 있습니다. 텍스트 델타는 메시지의 일부입니다. 에이전트가 도구를 호출하거나 다른 에이전트에 핸드오프하기 전에 도착할 수 있습니다.

컴퓨터 도구의 raw 이벤트는 저장된 결과와 마찬가지로 프리뷰와 정식 출시(GA)를 구분합니다. 프리뷰 흐름은 `action` 하나를 포함한 `computer_call` 항목을 스트리밍하는 반면, `gpt-5.5`은 일괄 처리된 `actions[]`을 포함한 `computer_call` 항목을 스트리밍할 수 있습니다. 상위 수준의 [`RunItemStreamEvent`][agents.stream_events.RunItemStreamEvent] 인터페이스에서는 이를 위해 컴퓨터 도구 전용 이벤트 이름을 추가하지 않습니다. 두 형태 모두 `tool_called`로 표시되며, 스크린샷 결과는 `computer_call_output` 항목을 래핑한 `tool_output`으로 반환됩니다.

이 예제는 중간 메시지를 포함한 모든 텍스트 델타를 로컬 터미널에 출력합니다.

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

## 스트리밍과 추론 기한 {#streaming-and-reasoning-deadlines}

[지속적 추론](running_agents.md#persistent-reasoning)을 사용하면 raw `response.incomplete` 이벤트가 기한을 알릴 수 있습니다. 실행을 재개할 수 있는지는 러너가 확인하도록 두세요. 스트림에서 오류가 발생하면 결과를 사용하기 전에 오류를 처리하세요.

[API 클라이언트 마이그레이션](running_agents.md#migrate-an-api-client)을 스트리밍하려면 이 스크립트를 `stream_migration.py`로 저장하고 `export_tests.py` 및 `migration.py`과 같은 디렉터리에 두세요. Docker를 시작하고 `python stream_migration.py`를 실행하세요. 테스트 헬퍼는 각 수정본과 해당 테스트 보고서를 출력합니다. 스크립트는 UTC 기한 이벤트가 도착하면 기한을 출력하고, 스트림이 끝나면 최종 답변 또는 일시 중지 메시지를 출력합니다.

```python
import asyncio

from migration import make_agent, migration_task

from agents import ProviderItem, Runner


async def main():
    task = await migration_task()
    result = Runner.run_streamed(make_agent(), task, max_turns=12)
    async for event in result.stream_events():
        if event.type == "run_item_stream_event" and isinstance(event.item, ProviderItem):
            item = event.item.raw_item
            if item["type"] == "reasoning_deadline":
                print("Deadline (UTC)", item["deadline"])
    return result


if __name__ == "__main__":
    result = asyncio.run(main())
    if result.checkpoint_reason or result.interruptions:
        saved = result.to_state().to_string()
        print("The run paused for review.")
    else:
        print(result.final_output)
```

`result.checkpoint_reason == "reasoning_deadline_exceeded"`인 경우 [상태를 복원하고 갱신을 준비하세요: `saved`](running_agents.md#resume-in-another-process). 도구에 승인이 필요하다면 [도구 인자를 검토하세요](#streaming-and-approvals). 재개할 때 `Runner.run()`와 `Runner.run_streamed()` 사이를 전환할 수 있습니다.

## 스트리밍과 승인 {#streaming-and-approvals}

스트리밍은 도구 승인을 위해 일시 중지되는 실행과 함께 사용할 수 있습니다. 도구에 승인이 필요하면 `result.stream_events()`이 끝나고, 대기 중인 승인 요청은 [`RunResultStreaming.interruptions`][agents.result.RunResultStreaming.interruptions]에 표시됩니다. `result.to_state()`을 사용해 결과를 [`RunState`][agents.run_state.RunState]로 변환한 뒤, 인터럽션(중단 처리)을 승인하거나 거부하고 `Runner.run_streamed(...)`로 재개하세요.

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

일시 중지 및 재개의 전체 절차는 [휴먼인더루프 (HITL) 가이드](human_in_the_loop.md)를 참조하세요.

## 현재 턴 이후 스트리밍 취소 {#cancel-streaming-after-the-current-turn}

에이전트가 작업을 계속하는 동안 요청을 수정하려면 [실행 방향을 조정하세요](running_agents.md#send-input-to-an-active-run). 방향 조정으로 요청이 중단되면 러너는 해당 요청에서 아직 읽지 않은 이벤트를 폐기합니다. UI에는 앞서 수신한 텍스트가 이미 표시되었을 수 있습니다. 스트림이 끝날 때까지 해당 텍스트를 초안으로 취급하세요.

스트리밍 실행을 도중에 중지해야 한다면 [`result.cancel()`][agents.result.RunResultStreaming.cancel]를 호출하세요. 기본적으로 실행을 즉시 중지합니다. 현재 턴을 정상적으로 마친 뒤 중지하려면 대신 `result.cancel(mode="after_turn")`을 호출하세요.

러너가 후속 호출을 준비하는 동안 취소하면 해당 호출에서 아직 시작하지 않은 입력 가드레일을 건너뜁니다. 이미 시작된 로컬 세션 쓰기 작업은 취소를 지연시킬 수 있습니다. 세션 클라이언트에 타임아웃을 설정하세요. 스트림이 끝나면 [대기 중인 메시지가 있는지 확인하세요](running_agents.md#keep-messages-when-a-run-stops).

`result.stream_events()`가 끝나야 스트리밍 실행이 완료됩니다. 마지막으로 표시되는 토큰이 도착한 뒤에도 SDK가 세션 항목을 저장하거나 승인 상태를 확정하거나 기록을 압축하고 있을 수 있습니다.

[`result.to_input_list(mode="normalized")`][agents.result.RunResultBase.to_input_list]의 결과로 실행을 수동으로 이어가고 있고 `cancel(mode="after_turn")`이 도구 턴 이후에 멈춘 경우, 새 사용자 턴을 바로 추가하지 마세요. 대신 정규화된 입력으로 `result.last_agent`을 다시 실행하여 완료되지 않은 기존 사용자 턴을 이어가세요.

-   완료되지 않은 실행을 재개하기 전에 새 사용자 입력이 들어오면, 스트림을 끝까지 소비한 결과를 `result.to_state()`로 변환하고 [`state.add_input(...)`][agents.run_state.RunState.add_input]를 호출한 다음 해당 상태에서 재개하세요. 러너는 다음 모델 호출 직전에 추가해 둔 입력을 반영합니다. [재개 전에 입력 추가](results.md#add-input-before-resuming)를 참조하세요.
-   스트리밍 실행이 도구 승인 때문에 중지된 경우에는 이를 새 턴으로 취급하지 마세요. 스트림을 끝까지 소비하고 `result.interruptions`을 확인한 뒤, 대신 `result.to_state()`에서 재개하세요.
-   [`RunConfig.session_input_callback`][agents.run.RunConfig.session_input_callback]를 사용하여 다음 모델 호출 전에 불러온 세션 기록과 새 사용자 입력을 병합하는 방식을 맞춤 설정할 수 있습니다. 반복된 메시지를 다시 작성한 뒤 저장하는 예제는 [기록과 새 입력의 병합 방식 제어](sessions/index.md#control-how-history-and-new-input-merge)를 참조하세요.

### 이벤트 소비자의 조기 종료 시 실행 중지 {#stop-when-your-event-consumer-exits-early}

백그라운드 실행과 이벤트 소비자의 수명 주기는 서로 독립적입니다. 애플리케이션이 이벤트를 순회하는 `async for` 루프에서 빠져나오거나, 이벤트를 처리하는 중에 예외가 발생하거나 소비자가 취소되더라도 실행은 모델과 도구를 계속 호출할 수 있습니다. `aclose()`로 이벤트 이터레이터를 닫기만 하면 실행이 끝날 때까지 기다릴 뿐, 실행 취소를 요청하지는 않습니다. 소비자가 다음 이벤트를 기다리는 중에 취소되면 실행 취소도 요청됩니다. 따라서 원치 않는 작업을 멈추기 위해 소비자가 어느 시점에 취소되는지에 의존하지 마세요.

소비자 하나가 실행을 소유하는 경우, 조기에 종료할 때는 명시적으로 취소하고 정리가 끝날 때까지 기다리세요. 이 예제에서 `agent`는 에이전트이고, `handle_event(event)`은 서버에서 각 이벤트를 처리합니다.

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

스트림을 정상적으로 끝까지 소비하면 결과는 변경되지 않습니다. 조기 `break`, 핸들러 예외 또는 소비자 취소가 발생하면 정리 블록으로 진입합니다. `cancel()`은 취소를 요청하고, 정리 스트림을 소비하면 SDK의 스트림 정리 절차가 실행됩니다. `result.is_complete`를 호출하거나 정리 스트림을 끝까지 소비하더라도 도구 내부의 모든 비동기 종료 처리기가 완료된다고 보장할 수는 없습니다. 이러한 종료 처리기에 의존하는 애플리케이션은 도구의 정리 작업을 별도로 추적하고 완료될 때까지 기다려야 합니다.

이 예제는 소비자가 하나이고 비동기 도구가 취소에 협조한다고 가정합니다. 정리 도중 다시 취소되면 정리 블록이 중단될 수 있으며, 정리 중에 발생한 예외가 기존 예외를 대체할 수 있습니다. 이러한 사례를 처리해야 하는 애플리케이션에는 별도로 감독하는 정리 작업과 명시적인 오류 처리 정책이 필요합니다. 취소하더라도 도구가 이미 일으킨 효과는 되돌릴 수 없습니다.

## 실행 항목 이벤트와 에이전트 이벤트 {#run-item-events-and-agent-events}

[`RunItemStreamEvent`][agents.stream_events.RunItemStreamEvent]는 상위 수준 이벤트입니다. 항목이 완전히 생성되면 이를 알려줍니다. 따라서 토큰 단위가 아니라 "메시지 생성", "도구 실행"과 같은 단위로 진행 상황을 전달할 수 있습니다. 마찬가지로 [`AgentUpdatedStreamEvent`][agents.stream_events.AgentUpdatedStreamEvent]는 현재 에이전트가 바뀌면(예: 핸드오프가 발생하면) 이를 알려줍니다.

### 실행 항목 이벤트 이름 {#run-item-event-names}

`RunItemStreamEvent.name`는 의미가 정의된 다음과 같은 고정 이벤트 이름을 사용합니다.

-   `message_output_created`
-   `handoff_requested`
-   `handoff_occured`
-   `tool_called`
-   `tool_search_called`
-   `tool_search_output_created`
-   `tool_output`
-   `provider_item_created`
-   `reasoning_item_created`
-   `mcp_approval_requested`
-   `mcp_approval_response`
-   `mcp_list_tools`

`handoff_occured`는 하위 호환성을 위해 의도적으로 잘못된 철자를 유지합니다.

`provider_item_created`에는 [`ProviderItem`][agents.items.ProviderItem]이 담깁니다. 예를 들어 `event.item.raw_item["type"]`은 `reasoning_deadline`, `current_time_reminder`, `clock_call` 또는 `clock_call_output`일 수 있습니다. 시간 측정은 Responses API가 담당합니다. 도구 결과를 보낼 필요는 없습니다.

핸드오프 호출은 `handoff_requested`으로만 내보내며, `tool_called`로는 중복해서 내보내지 않습니다. 같은 턴의 일반 함수 도구 호출에서는 여전히 `tool_called`를 내보냅니다.

호스티드 도구 검색을 사용하면 모델이 도구 검색을 요청할 때 `tool_search_called`을 내보내고, Responses API가 로드한 도구의 하위 집합을 반환할 때 `tool_search_output_created`을 내보냅니다.

프로그래밍 방식 도구 호출(Programmatic Tool Calling)에서는 생성된 `program`와 프로그램에 속한 일반 하위 도구 호출에 대해 `tool_called`을 내보냅니다. 하위 도구의 출력과 생성된 `program`에 대응하는 `program_output`에 대해서는 `tool_output`을 내보냅니다. 프로그램에 속한 호스티드 MCP 항목인 `mcp_approval_request`과 `mcp_list_tools`는 예외입니다. 이들은 [`MCPApprovalRequestItem`][agents.items.MCPApprovalRequestItem]과 [`MCPListToolsItem`][agents.items.MCPListToolsItem]을 각각 래핑하여 `mcp_approval_requested`와 `mcp_list_tools`으로 내보냅니다. 나머지 항목은 raw 항목의 `type`를 확인하여 구분하세요. 프로그램에 속한 하위 호출에는 유형이 `program`인 `caller`도 포함되며, 그 호출자 ID로 상위 프로그램을 식별할 수 있습니다.

이 예제는 디버깅을 위해 실행 항목과 에이전트 변경 사항을 로컬 콘솔에 출력합니다. raw 이벤트는 건너뛰지만 도구 결과와 중간 메시지는 출력합니다.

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