---
search:
  exclude: true
---
# 휴먼인더루프 (HITL)

휴먼인더루프 (HITL) 흐름을 사용하면 사용자가 민감한 도구 호출을 승인하거나 거부할 때까지 에이전트 실행을 일시 중지할 수 있습니다. 도구는 승인이 필요한 시점을 선언하고, 실행 결과는 대기 중인 승인을 인터럽션(중단 처리)으로 표시하며, `RunState`를 사용하면 일시 중지된 실행을 직렬화하고 결정이 내려진 후 재개할 수 있습니다.

이 승인 인터페이스는 현재 최상위 에이전트에 한정되지 않고 실행 전체에 적용됩니다. 도구가 현재 에이전트, 핸드오프를 통해 도달한 에이전트 또는 중첩된 [`Agent.as_tool()`][agents.agent.Agent.as_tool] 실행에 속한 경우에도 같은 패턴이 적용됩니다. 중첩된 `Agent.as_tool()`의 경우에도 인터럽션은 외부 실행에 표시되므로, 외부 `RunState`에서 승인하거나 거부한 후 원래 최상위 실행을 재개합니다.

`Agent.as_tool()`를 사용하면 서로 다른 두 계층에서 승인이 발생할 수 있습니다. 에이전트 도구 자체가 `Agent.as_tool(..., needs_approval=...)`를 통해 승인을 요구할 수 있고, 중첩 실행이 시작된 후 중첩 에이전트 내부의 도구가 별도의 승인을 요청할 수도 있습니다. 두 경우 모두 동일한 외부 실행 인터럽션 흐름을 통해 처리됩니다.

이 페이지에서는 `interruptions`를 통한 수동 승인 흐름을 중점적으로 설명합니다. 애플리케이션이 코드에서 결정을 내릴 수 있다면 일부 도구 유형에서는 프로그래밍 방식의 승인 콜백도 지원하므로 실행을 일시 중지하지 않고 계속할 수 있습니다.

## 승인이 필요한 도구 표시 {#marking-tools-that-need-approval}

항상 승인을 요구하려면 `needs_approval`을 `True`로 설정하거나, 호출마다 승인 여부를 결정하는 비동기 함수를 제공합니다. 이 호출 가능 객체는 실행 컨텍스트, 파싱된 도구 매개변수 및 도구 호출 ID를 받습니다.

SDK가 인수를 안전하게 검사할 수 없으면 호출 가능 승인 규칙은 기본적으로 승인을 요구합니다. 인수가 없거나, 비어 있거나, 공백만 포함하거나, 잘못된 JSON이거나, 유효한 JSON이지만 객체가 아닌 경우(예: `null` 또는 목록), 혹은 `NaN`, `Infinity`, `-Infinity` 같은 비표준 상수를 포함하는 경우에는 호출 가능 객체가 호출되지 않으며 수동 승인이 필요합니다. 이 동작은 Runner와 Realtime 도구 호출에서 동일합니다.

```python
from agents import Agent
from agents.decorators import tool


@tool(needs_approval=True)
async def cancel_order(order_id: int) -> str:
    return f"Cancelled order {order_id}"


async def requires_review(_ctx, params, _call_id) -> bool:
    return "refund" in params.get("subject", "").lower()


@tool(needs_approval=requires_review)
async def send_email(subject: str, body: str) -> str:
    return f"Sent '{subject}'"


agent = Agent(
    name="Support agent",
    instructions="Handle tickets and ask for approval when needed.",
    tools=[cancel_order, send_email],
)
```

`needs_approval`은 [`function_tool`][agents.tool.function_tool], [`Agent.as_tool`][agents.agent.Agent.as_tool], [`ShellTool`][agents.tool.ShellTool], [`ApplyPatchTool`][agents.tool.ApplyPatchTool]에서 사용할 수 있습니다. 로컬 MCP 서버에서도 [`MCPServerStdio`][agents.mcp.server.MCPServerStdio], [`MCPServerSse`][agents.mcp.server.MCPServerSse], [`MCPServerStreamableHttp`][agents.mcp.server.MCPServerStreamableHttp]의 `require_approval`을 통해 승인을 지원합니다. 호스티드 MCP 서버는 `tool_config={"require_approval": "always"}` 및 선택적 `on_approval_request` 콜백과 함께 [`HostedMCPTool`][agents.tool.HostedMCPTool]를 통해 승인을 지원합니다. 셸 및 apply_patch 도구는 인터럽션을 표시하지 않고 자동으로 승인하거나 거부하려는 경우 `on_approval` 콜백을 받을 수 있습니다.

로컬 `ShellTool` 및 `ApplyPatchTool`에서 승인은 선택적으로 활성화해야 하며, `needs_approval`의 기본값은 `False`입니다. `on_approval` 콜백만으로는 승인이 활성화되지 않습니다. `needs_approval=True` 또는 호출 가능한 승인 정책도 함께 설정해야 합니다. SDK는 승인이 필요하고 기존 승인 결정이 없는 호출에 대해서만 콜백을 호출합니다. 실행 책임과 구성 예제는 [로컬 셸 및 파일 편집 승인](tools.md#approval-for-local-shell-and-file-edits)을 참조하세요.

`ComputerTool`의 경우 `on_safety_check`을 사용하여 Responses API가 반환한 안전 검사를 수락하거나 거부합니다. 이 콜백은 대기 중인 검사가 있는 컴퓨터 호출에 대해서만 실행되며, 이 페이지에서 설명하는 일시 중지 및 재개 승인 흐름을 사용하지 않습니다. 자세한 내용과 예제는 [컴퓨터 안전 검사](tools.md#pending-computer-safety-checks)를 참조하세요.

## 승인 흐름의 작동 방식 {#how-the-approval-flow-works}

1. 모델이 도구 호출을 생성하면 러너는 해당 승인 규칙(`needs_approval`, `require_approval` 또는 이에 해당하는 호스티드 MCP 규칙)을 평가합니다.
2. 해당 도구 호출의 승인 결정이 이미 [`RunContextWrapper`][agents.run_context.RunContextWrapper]에 저장되어 있으면 러너는 확인을 요청하지 않고 계속 진행합니다. 호출별 승인은 특정 호출 ID로 범위가 한정됩니다. 동일한 도구 ID의 향후 호출에도 같은 결정을 유지하려면 `always_approve=True` 또는 `always_reject=True`을 전달합니다.
3. 승인 규칙이 승인을 요구하고 해당 도구 호출에 대해 저장된 결정이 없으면 실행이 일시 중지되고, `RunResult.interruptions` 또는 `RunResultStreaming.interruptions`에 `agent.name`, `tool_name`, `arguments` 등의 세부 정보가 포함된 [`ToolApprovalItem`][agents.items.ToolApprovalItem] 항목이 저장됩니다. 여기에는 핸드오프 이후 또는 중첩된 `Agent.as_tool()` 실행 내부에서 요청된 승인도 포함됩니다.
4. `result.to_state()`을 사용하여 결과를 `RunState`로 변환하고, `state.approve(...)` 또는 `state.reject(...)`를 호출한 다음, `Runner.run(agent, state)` 또는 `Runner.run_streamed(agent, state)`을 사용하여 재개합니다. 여기서 `agent`는 해당 실행의 원래 최상위 에이전트입니다.
5. 재개된 실행은 중단된 지점부터 계속되며, 새로운 승인이 필요하면 이 흐름으로 다시 진입합니다.

`ScriptedModel`을 사용하여 두 결정을 모두 테스트할 수 있는 실행 가능한 예제는 [도구 승인 및 거부 테스트](testing.md#test-tool-approval-and-rejection)를 참조하세요.

`always_approve=True` 또는 `always_reject=True`로 생성한 지속적 결정은 승인을 포함하는 `RunContextWrapper`가 재사용되는 동안 유지되며, 별도의 `Runner.run(...)` 또는 `Runner.run_streamed(...)` 호출 사이에서도 적용됩니다. 일반 애플리케이션 컨텍스트 객체를 새 실행에 전달하면 새로운 래퍼가 생성되므로, 해당 객체만 재사용해서는 승인이 이어지지 않습니다. `RunState`도 지속적 결정을 저장하므로, 나중에 일시 중지된 실행을 재개할 때 `state.to_string()` / `RunState.from_string(...)` 및 `state.to_json()` / `RunState.from_json(...)`을 거쳐도 결정이 유지됩니다.

호출 ID에 대한 명시적 결정은 도구의 기본값보다 우선합니다. 예를 들어 호출 A를 거부한 다음 `always_approve=True`를 사용하여 동일한 도구의 호출 B를 승인해도 호출 A는 계속 거부된 상태로 유지됩니다. 기본값을 다시 변경해도 두 결정은 그대로 유지됩니다.

함수 도구의 지속적 결정은 승인을 요청한 에이전트로 범위가 한정됩니다. 다른 에이전트의 함수 도구는 이름이 같다는 이유만으로 결정을 상속하지 않습니다.

!!! warning "에이전트 범위에 한정되지 않는 지속적 셸 및 파일 편집 결정"

    로컬 [`ShellTool`][agents.tool.ShellTool] 및 [`ApplyPatchTool`][agents.tool.ApplyPatchTool]의 지속적 결정은 소유 에이전트, 실행기 또는 편집기가 아니라 도구 유형과 이름을 기준으로 일치합니다. 에이전트가 승인 상태를 공유하면 핸드오프 후 실행기나 편집기의 권한이 서로 다르더라도 `always_approve=True` 결정이 유형과 이름이 같은 다른 에이전트의 도구에 적용될 수 있습니다. 기본 이름은 각각 `shell` 및 `apply_patch`입니다. 이러한 지속적 승인이 적용되면 SDK는 다시 확인을 요청하거나 대상 도구의 `needs_approval` 정책 또는 `on_approval` 콜백을 재평가하지 않습니다. `always_reject=True` 결정도 같은 방식으로 공유됩니다.

    실행기나 편집기의 권한이 서로 다른 경우 호출별 결정을 사용합니다. `state.approve(interruption)` 또는 `state.reject(interruption)`를 호출하고 `always_approve` 및 `always_reject`은 기본값인 `False`로 유지합니다. 새로운 셸 또는 파일 편집 호출마다 사용자의 결정을 요구하려면 `needs_approval=True`도 설정하고 `on_approval`는 생략합니다. 호출별 결정은 기존의 지속적 결정을 제거하지 않습니다.

    서로 다른 실행 권한으로 새 실행을 시작할 때는 승인을 보유한 래퍼를 재사용하지 말고 새로운 `RunContextWrapper`를 사용합니다. 기존 `RunState`을 재개하면 새 컨텍스트 객체나 래퍼를 전달하더라도 해당 승인이 유지됩니다. 컨텍스트 재정의로 승인 상태가 초기화되지는 않습니다.

[`HostedMCPTool`][agents.tool.HostedMCPTool]의 승인 요청에 대해 Agents SDK는 `server_label`과 도구 이름의 조합으로 지속적 도구 결정을 식별합니다. 한 호스티드 MCP 서버의 `lookup_account`에 대한 항상 승인 결정은 다른 서버에서 이름이 같은 도구를 승인하지 않습니다. Agents SDK는 호스티드 MCP 승인 요청에 비어 있지 않은 두 ID 필드가 모두 포함된 경우에만 항상 승인 또는 항상 거부 결정을 유지합니다.

대기 중인 모든 승인을 한 번에 처리할 필요는 없습니다. `interruptions`에는 일반 함수 도구, 호스티드 MCP 승인, 중첩된 `Agent.as_tool()` 승인이 함께 포함될 수 있습니다. 일부 항목만 승인하거나 거부한 후 다시 실행하면 처리된 호출은 계속 진행되고, 처리되지 않은 호출은 `interruptions`에 남아 실행을 다시 일시 중지할 수 있습니다.

## 사용자 지정 거부 메시지 {#custom-rejection-messages}

기본적으로 거부된 도구 호출은 SDK의 표준 거부 텍스트를 실행에 반환합니다. 다음 두 계층에서 이 메시지를 사용자 지정할 수 있습니다.

-   실행 전체의 대체 메시지: [`RunConfig.tool_error_formatter`][agents.run.RunConfig.tool_error_formatter]을 설정하여 전체 실행에서 승인 거부 시 모델에 표시되는 기본 메시지를 제어합니다.
-   호출별 재정의: 특정 거부된 도구 호출 하나에 다른 메시지를 표시하려면 `state.reject(...)`에 `rejection_message=...`를 전달합니다.

둘 다 제공된 경우 호출별 `rejection_message`이 실행 전체 포매터보다 우선합니다.

```python
from agents import RunConfig, ToolErrorFormatterArgs


def format_rejection(args: ToolErrorFormatterArgs[None]) -> str | None:
    if args.kind != "approval_rejected":
        return None
    return "Publish action was canceled because approval was rejected."


run_config = RunConfig(tool_error_formatter=format_rejection)

# Later, while resolving a specific interruption:
state.reject(
    interruption,
    rejection_message="Publish action was canceled because the reviewer denied approval.",
)
```

두 계층을 함께 사용하는 전체 예제는 [`examples/agent_patterns/human_in_the_loop_custom_rejection.py`](https://github.com/openai/openai-agents-python/tree/main/examples/agent_patterns/human_in_the_loop_custom_rejection.py)를 참조하세요.

## 자동 승인 결정 {#automatic-approval-decisions}

수동 `interruptions`은 가장 일반적인 패턴이지만 유일한 방식은 아닙니다.

-   로컬 [`ShellTool`][agents.tool.ShellTool] 및 [`ApplyPatchTool`][agents.tool.ApplyPatchTool]은 `on_approval`을 사용하여 코드에서 즉시 승인하거나 거부할 수 있습니다.
-   [`HostedMCPTool`][agents.tool.HostedMCPTool]는 `on_approval_request`와 함께 `tool_config={"require_approval": "always"}`을 사용하여 같은 방식으로 프로그래밍 방식의 결정을 내릴 수 있습니다.
-   일반 [`function_tool`][agents.tool.function_tool] 도구 및 [`Agent.as_tool()`][agents.agent.Agent.as_tool]은 이 페이지의 수동 인터럽션 흐름을 사용합니다.

이러한 콜백이 결정을 반환하면 사용자의 응답을 기다리기 위해 일시 중지하지 않고 실행이 계속됩니다. Realtime 및 음성 세션 API는 [Realtime 가이드](realtime/guide.md)의 승인 흐름을 참조하세요.

## 스트리밍 및 세션 {#streaming-and-sessions}

동일한 인터럽션 흐름이 스트리밍 실행에서도 작동합니다. 스트리밍 실행이 일시 중지된 후 반복자가 종료될 때까지 [`RunResultStreaming.stream_events()`][agents.result.RunResultStreaming.stream_events]를 계속 소비하고, [`RunResultStreaming.interruptions`][agents.result.RunResultStreaming.interruptions]를 검사하여 처리한 다음, 재개된 출력도 계속 스트리밍하려면 [`Runner.run_streamed(...)`][agents.run.Runner.run_streamed]로 재개합니다. 이 패턴의 스트리밍 버전은 [스트리밍](streaming.md)을 참조하세요.

세션도 사용 중이라면 `RunState`에서 재개할 때 동일한 세션 인스턴스를 계속 전달하거나, 동일한 세션 ID와 백업 스토리지를 사용하도록 구성된 다른 세션 객체를 전달합니다. 그러면 재개된 턴이 동일하게 저장된 대화 기록에 추가됩니다. 세션 수명 주기의 자세한 내용은 [세션](sessions/index.md)을 참조하세요.

## 예제: 일시 중지, 승인, 재개 {#example-pause-approve-resume}

아래 스니펫은 JavaScript HITL 가이드와 같은 흐름을 보여 줍니다. 도구에 승인이 필요하면 실행을 일시 중지하고, 상태를 디스크에 저장한 후 다시 불러와 결정을 수집한 다음 재개합니다.

```python
import asyncio
import json
from pathlib import Path

from agents import Agent, Runner, RunState
from agents.decorators import tool


async def needs_oakland_approval(_ctx, params, _call_id) -> bool:
    return "Oakland" in params.get("city", "")


@tool(needs_approval=needs_oakland_approval)
async def get_temperature(city: str) -> str:
    return f"The temperature in {city} is 20° Celsius"


agent = Agent(
    name="Weather assistant",
    instructions="Answer weather questions with the provided tools.",
    tools=[get_temperature],
)

STATE_PATH = Path(".cache/hitl_state.json")


def prompt_approval(tool_name: str, arguments: str | None) -> bool:
    answer = input(f"Approve {tool_name} with {arguments}? [y/N]: ").strip().lower()
    return answer in {"y", "yes"}


async def main() -> None:
    result = await Runner.run(agent, "What is the temperature in Oakland?")

    while result.interruptions:
        # Persist the paused state.
        state = result.to_state()
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        STATE_PATH.write_text(state.to_string())

        # Load the state later (could be a different process).
        stored = json.loads(STATE_PATH.read_text())
        state = await RunState.from_json(agent, stored)

        for interruption in result.interruptions:
            approved = await asyncio.get_running_loop().run_in_executor(
                None, prompt_approval, interruption.name or "unknown_tool", interruption.arguments
            )
            if approved:
                state.approve(interruption, always_approve=False)
            else:
                state.reject(interruption)

        result = await Runner.run(agent, state)

    print(result.final_output)


if __name__ == "__main__":
    asyncio.run(main())
```

이 예제에서 `prompt_approval`는 `input()`을 사용하고 `run_in_executor(...)`로 실행되므로 동기식입니다. 승인 소스가 이미 비동기식인 경우(예: HTTP 요청 또는 비동기 데이터베이스 쿼리) `async def` 함수를 사용하고 직접 `await`할 수 있습니다.

승인으로 인해 일시 중지될 수 있는 실행에서 스트리밍을 사용하려면 `Runner.run_streamed`을 호출하고 완료될 때까지 `result.stream_events()`를 소비한 다음, 위에 표시된 것과 동일한 `result.to_state()` 및 재개 단계를 따릅니다.

## 리포지토리 패턴 및 예제 {#repository-patterns-and-examples}

- **스트리밍 승인**: `examples/agent_patterns/human_in_the_loop_stream.py`에서는 `stream_events()`를 모두 소비한 다음, `Runner.run_streamed(agent, state)`으로 재개하기 전에 대기 중인 도구 호출을 승인하는 방법을 보여 줍니다.
- **사용자 지정 거부 텍스트**: `examples/agent_patterns/human_in_the_loop_custom_rejection.py`에서는 승인이 거부될 때 실행 수준의 `tool_error_formatter`과 호출별 `rejection_message` 재정의를 결합하는 방법을 보여 줍니다.
- **에이전트 도구 승인**: `Agent.as_tool(..., needs_approval=...)`에서는 위임된 에이전트 작업에 검토가 필요할 때 동일한 인터럽션 흐름을 적용합니다. 중첩된 인터럽션도 외부 실행에 표시되므로 중첩 에이전트가 아니라 원래 최상위 에이전트를 재개합니다.
- **로컬 셸 및 apply_patch 도구**: `ShellTool` 및 `ApplyPatchTool`도 `needs_approval`을 지원합니다. 호출별 결정에는 `state.approve(interruption)` 또는 `state.reject(interruption)`를 사용합니다. `always_approve=True` 및 `always_reject=True` 옵션은 `RunContextWrapper` 및 `RunState`에 결정을 유지합니다. 이러한 옵션을 사용하기 전에 [승인 범위 경고](#how-the-approval-flow-works)를 검토하세요. 콜백 내부에서 승인을 처리하려면 `on_approval`을 제공합니다. `examples/tools/shell.py`에서는 기본적으로 운영자에게 확인을 요청하는 대화형 콜백을 보여 줍니다. 기존 승인 결정이 없는 셸 호출을 자동으로 거부하려면 `ShellTool`에서 `needs_approval=True` 및 `on_approval=lambda _context, _item: {"approve": False, "reason": "Disabled by policy"}`을 설정합니다. 애플리케이션이 일시 중지된 실행을 검토하도록 하려면 인터럽션을 처리합니다(`examples/tools/shell_human_in_the_loop.py` 참조). 호스티드 셸 환경은 `needs_approval` 또는 `on_approval`을 지원하지 않습니다. [도구 가이드](tools.md)를 참조하세요.
- **로컬 MCP 서버**: MCP 도구 호출을 제어하려면 `MCPServerStdio` / `MCPServerSse` / `MCPServerStreamableHttp`에서 `require_approval`을 사용합니다(`examples/mcp/get_all_mcp_tools_example/main.py` 및 `examples/mcp/tool_filter_example/main.py` 참조).
- **호스티드 MCP 서버**: HITL을 강제하려면 `HostedMCPTool`에서 `tool_config={"require_approval": "always"}`를 설정하고, 선택적으로 자동 승인 또는 거부를 위한 `on_approval_request`을 제공합니다(`examples/hosted_mcp/human_in_the_loop.py` 및 `examples/hosted_mcp/on_approval.py` 참조). 신뢰할 수 있는 서버에는 `"never"`를 사용합니다(`examples/hosted_mcp/simple.py`).
- **세션 및 메모리**: 턴 간 대화 기록을 유지하려면 세션을 `Runner.run`에 전달하고, 일시 중지된 실행을 재개할 때 승인 결정을 유지하려면 `RunState`를 사용합니다. SQLite 및 OpenAI Conversations 세션 변형은 `examples/memory/memory_session_hitl_example.py` 및 `examples/memory/openai_session_hitl_example.py`에 있습니다.
- **실시간 에이전트**: 실시간 데모는 `RealtimeSession`에서 `approve_tool_call` / `reject_tool_call`을 통해 도구 호출을 승인하거나 거부하는 WebSocket 메시지를 제공합니다. 서버 측 핸들러는 `examples/realtime/app/server.py`을, API 인터페이스는 [Realtime 가이드](realtime/guide.md#tool-approvals)를 참조하세요.

## 장기 승인 {#long-running-approvals}

`RunState`은 지속 가능하도록 설계되었습니다. `state.to_json()` 또는 `state.to_string()`을 사용하여 대기 중인 작업을 데이터베이스나 큐에 저장하고, 나중에 `RunState.from_json(...)` 또는 `RunState.from_string(...)`을 사용하여 다시 생성합니다.

### 서버의 승인 상태 유지 {#keep-approval-state-on-the-server}

직렬화된 `RunState`에는 승인 결정, 대기 중인 도구 호출, 도구 인수를 비롯한 실행 상태가 포함됩니다. SDK는 이 상태를 복원하지만 `RunState.from_json()` 및 `RunState.from_string()`은 스냅샷이나 이를 제출한 사용자를 인증하지 않습니다. 신뢰할 수 있는 스토리지의 스냅샷 또는 애플리케이션에서 전체 무결성과 소유권을 검증한 스냅샷만 역직렬화하세요. 스키마 검사나 도구 호출 지문만으로는 스냅샷을 인증할 수 없습니다.

브라우저 또는 모바일 승인 인터페이스에서는 전체 스냅샷을 애플리케이션이 제어하는 서버 스토리지에 보관합니다. 검토자에게는 해당 검토자가 볼 권한이 있는 도구 세부 정보와 대기 중인 결정의 불투명한 식별자만 전송합니다. 도구 이름과 인수는 신뢰할 수 없는 표시 콘텐츠로 취급하고 HTML로 렌더링할 때 이스케이프합니다.

결정이 도착하면 서버는 다음을 수행해야 합니다.

1. 애플리케이션의 세션 또는 인증 미들웨어를 사용하여 검토자를 인증합니다. 승인 요청 본문에서 검토자의 ID를 가져오지 마세요.
2. 해당 검토자에게 저장된 실행과 선택된 대기 중 호출에 대해 조치할 권한이 있는지 확인합니다. 실행 ID 또는 결정 ID를 보유하고 있다는 사실만으로 권한이 부여되지는 않습니다.
3. 제출된 결정 식별자와 불리언 결정을 서버에 저장된 대기 중 요청과 대조하여 검증합니다. 서버 소유의 스냅샷을 로드하고 `state.get_interruptions()`을 사용하여 대기 중 항목을 가져옵니다. 클라이언트가 제공한 대체 도구 호출, 인수, 승인 레코드 또는 직렬화된 상태를 수락하지 마세요.
4. 서버 소유 항목에 `state.approve(...)` 또는 `state.reject(...)`를 적용한 다음 실행을 재개합니다. 동시 제출이나 재전송된 제출로 인해 동일한 스냅샷이 두 번 재개되지 않도록 대기 중인 각 요청의 소비를 스토리지와 조정합니다. 공유 스토리지에서는 재개된 실행을 시작하기 전에 소유자를 확인하는 원자적 상태 전환을 사용합니다.

[서버 측 승인 예제](https://github.com/openai/openai-agents-python/blob/main/examples/agent_patterns/human_in_the_loop_server.py)는 CLI 클라이언트 시뮬레이션과 단일 프로세스의 하나의 이벤트 루프로 제한된 스토어를 사용하여 이 패턴을 보여 줍니다. 이 예제에서는 배치의 대기 중인 모든 호출에 대해 각각 하나의 결정이 필요합니다. 예제는 역직렬화 및 재개된 실행 전에 요청을 소비하므로 실패와 취소가 발생해도 요청이 소비됩니다. 프로덕션 애플리케이션에서는 인증, 요청 보호, 스토리지 보존 및 재시도 전에 도구 부작용을 조정하는 복구 기능을 제공해야 합니다. 이 예제는 배포 가능한 HTTP 서비스가 아닙니다.

`context`을 `context_override`로 바꾸거나, `strict_context=True`를 설정하거나, 직렬화된 승인 레코드만 제거해도 신뢰할 수 없는 스냅샷이 안전해지지는 않습니다. 다른 필드도 재개된 실행을 계속 제어합니다. 애플리케이션이 전체 스냅샷을 클라이언트를 통해 전송한다면 역직렬화하기 전에 무결성을 검증하고, 권한을 부여받은 사용자 및 실행에 연결하며, 재전송을 방지해야 합니다. 이러한 검증은 스냅샷을 암호화하거나 그 내용을 클라이언트로부터 숨기지 않습니다.

### 충돌 후 복구 {#recovering-after-a-crash}

승인은 도구 호출의 실행을 허용하지만 정확히 한 번만 실행된다고 보장하지는 않습니다. 도구가 외부 작업을 수행한 후 애플리케이션이 업데이트된 실행 상태를 저장하기 전에 프로세스가 중지되면, 이전에 승인된 스냅샷에서 재개할 때 도구가 다시 실행될 수 있습니다. 예를 들어 저장된 스냅샷에 결제 결과 기록이 없어도 결제가 완료되었을 수 있습니다.

중대한 부작용이 있는 도구의 경우 애플리케이션은 각 논리적 작업에 안정적인 멱등성 키를 할당하고, 중복 효과를 원자적으로 방지하는 대상에 해당 키를 전달해야 합니다. 재시도할 때 동일한 키와 작업 매개변수를 재사용하고 대상의 키 보존 기간 및 재시도 규칙을 준수합니다. 승인 결정이나 로컬 완료 플래그만으로는 외부 작업과 저장된 실행 상태를 하나의 원자적 작업으로 만들 수 없습니다.

대상에서 강제하는 멱등성을 사용할 수 없거나 더 이상 유효하지 않다면 재시도 전에 대상과 결과를 조정합니다. 일반 조회에서 결과가 없다고 해서 재시도가 안전하다는 의미는 아닙니다. 읽기가 지연될 수 있고 이전 요청이 여전히 완료될 수도 있습니다. 권위 있는 조정을 통해 이전 시도에서 작업을 수행하지 않았고 앞으로도 수행될 수 없음이 확인된 경우에만 재시도합니다. 결과가 여전히 불확실하면 애플리케이션은 이를 알 수 없음으로 기록하고 자동 재실행을 피해야 합니다.

### 직렬화 옵션 {#serialization-options}

유용한 직렬화 옵션은 다음과 같습니다.

-   `context_serializer`: 매핑이 아닌 컨텍스트 객체의 직렬화 방식을 사용자 지정합니다.
-   `context_deserializer`: `RunState.from_json(...)` 또는 `RunState.from_string(...)`으로 상태를 로드할 때 매핑이 아닌 컨텍스트 객체를 다시 빌드합니다.
- `strict_context=True`: 컨텍스트가 이미 매핑이거나 `context_serializer`을 제공한 경우가 아니면 직렬화에 실패하며, 컨텍스트가 이미 매핑이거나 `context_deserializer`를 제공한 경우가 아니면 역직렬화에 실패합니다.
- `context_override`: 상태를 로드할 때 직렬화된 컨텍스트를 교체합니다. 원래 컨텍스트 객체를 복원하지 않으려는 경우 유용하지만, 이미 직렬화된 페이로드에서 해당 컨텍스트를 제거하지는 않습니다.
- `include_tracing_api_key=True`: 재개된 작업에서 동일한 자격 증명으로 트레이스를 계속 내보내야 하는 경우 직렬화된 트레이스 페이로드에 트레이싱 API 키를 포함합니다.

직렬화된 실행 상태에는 애플리케이션 컨텍스트뿐 아니라 승인, 사용량, 직렬화된 `tool_input`, 중첩된 에이전트 도구 재개, 트레이스 메타데이터, 서버 관리 대화 설정 등 SDK가 관리하는 런타임 메타데이터도 포함됩니다. 직렬화된 상태를 저장하거나 전송할 계획이라면 `RunContextWrapper.context`을 영구 저장 데이터로 취급하고, 상태와 함께 의도적으로 전달하려는 경우가 아니라면 비밀 정보를 넣지 마세요.

## 대기 중인 작업의 버전 관리 {#versioning-pending-tasks}

승인이 장시간 대기할 수 있다면 직렬화된 상태와 함께 에이전트 정의 또는 SDK의 버전 마커를 저장합니다. 그러면 모델, 프롬프트 또는 도구 정의가 변경될 때 비호환성을 방지하도록 일치하는 코드 경로로 역직렬화를 라우팅할 수 있습니다.

롤링 업그레이드 중에는 새 작성기를 활성화하기 전에 체크포인트를 읽는 워커를 업데이트하거나, 호환되는 워커로 체크포인트를 라우팅합니다. 예를 들어 SDK `0.26.2`는 `0.26.1`의 스키마 `1.22`를 읽을 수 있지만, `0.26.2`을 사용한 모든 저장은 승인을 변경하지 않고 이전 체크포인트를 로드하고 저장하는 경우에도 스키마 `1.26`을 기록합니다. `0.26.1`로 롤백하면 해당 워커는 새로 저장된 체크포인트를 재개할 수 없습니다.