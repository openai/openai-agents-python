---
search:
  exclude: true
---
# 휴먼인더루프 (HITL)

휴먼인더루프 (HITL) 흐름을 사용하면 민감한 도구 호출을 사람이 승인하거나 거부할 때까지 에이전트 실행을 일시 중지할 수 있습니다. 도구는 언제 승인이 필요한지 선언하고, 실행 결과는 보류 중인 승인 요청을 인터럽션(중단 처리)으로 표시합니다. `RunState`을 사용하면 일시 중지된 실행을 직렬화하고 결정이 내려진 뒤 재개할 수 있습니다.

승인 요청은 현재 최상위 에이전트에 국한되지 않고 실행 전체에 걸쳐 표시됩니다. 도구가 현재 에이전트에 속하든, 핸드오프를 통해 도달한 에이전트에 속하든, 중첩된 [`Agent.as_tool()`][agents.agent.Agent.as_tool] 실행에 속하든 같은 패턴이 적용됩니다. 중첩된 `Agent.as_tool()`의 경우에도 인터럽션은 외부 실행에 표시되므로, 외부 `RunState`에서 승인하거나 거부한 뒤 원래의 최상위 실행을 재개합니다.

`Agent.as_tool()`에서는 두 계층에서 승인이 필요할 수 있습니다. 에이전트 도구 자체가 `Agent.as_tool(..., needs_approval=...)`를 통해 승인을 요구할 수 있고, 중첩 실행이 시작된 뒤에는 중첩 에이전트 내부의 도구가 별도의 승인을 요청할 수 있습니다. 두 경우 모두 동일한 외부 실행 인터럽션 흐름으로 처리합니다.

이 페이지에서는 `interruptions`을 통한 수동 승인 흐름을 중점적으로 설명합니다. 애플리케이션이 코드에서 결정을 내릴 수 있다면, 일부 도구 유형에서는 프로그래밍 방식의 승인 콜백으로 실행을 일시 중지하지 않고 계속할 수도 있습니다.

## 승인이 필요한 도구의 설정 {#marking-tools-that-need-approval}

항상 승인을 요구하려면 `needs_approval`을 `True`로 설정합니다. 호출별로 결정하려면 비동기 함수를 제공할 수도 있습니다. 이 함수는 실행 컨텍스트, 파싱된 도구 매개변수, 도구 호출 ID를 받습니다.

호출 가능한 승인 규칙은 SDK가 인수를 안전하게 검사할 수 없으면 기본적으로 수동 승인을 요구합니다. 인수가 누락되었거나 비어 있거나 공백으로만 이루어져 있는 경우, JSON 형식이 잘못된 경우, 유효한 JSON이지만 객체가 아닌 경우(예: `null` 또는 리스트), 또는 `NaN`, `Infinity`, `-Infinity` 같은 비표준 상수가 포함된 경우에는 함수를 호출하지 않고 수동 승인을 요구합니다. 이 동작은 Runner와 Realtime 도구 호출에 동일하게 적용됩니다.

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

`needs_approval`은 [`function_tool`][agents.tool.function_tool], [`Agent.as_tool`][agents.agent.Agent.as_tool], [`ShellTool`][agents.tool.ShellTool], [`ApplyPatchTool`][agents.tool.ApplyPatchTool]에서 사용할 수 있습니다. 로컬 MCP 서버도 [`MCPServerStdio`][agents.mcp.server.MCPServerStdio], [`MCPServerSse`][agents.mcp.server.MCPServerSse], [`MCPServerStreamableHttp`][agents.mcp.server.MCPServerStreamableHttp]의 `require_approval`을 통해 승인을 지원합니다. 호스티드 MCP 서버는 [`HostedMCPTool`][agents.tool.HostedMCPTool]에서 `tool_config={"require_approval": "always"}`과 선택적 `on_approval_request` 콜백을 사용해 승인을 지원합니다. 셸 및 apply_patch 도구에서는 인터럽션을 표시하지 않고 자동으로 승인하거나 거부하려는 경우 `on_approval` 콜백을 사용할 수 있습니다.

로컬 `ShellTool` 및 `ApplyPatchTool`에서는 승인을 명시적으로 활성화해야 합니다. `needs_approval`의 기본값은 `False`입니다. `on_approval` 콜백만으로는 승인이 활성화되지 않습니다. `needs_approval=True` 또는 호출 가능한 승인 정책도 설정해야 합니다. SDK는 승인이 필요하지만 아직 승인 결정이 없는 호출에만 콜백을 실행합니다. 실행 책임과 구성 예제는 [로컬 셸 및 파일 편집 승인](tools.md#approval-for-local-shell-and-file-edits)을 참조하세요.

`ComputerTool`에서는 `on_safety_check`을 사용하여 Responses API가 반환한 안전 검사를 수락하거나 거부합니다. 이 콜백은 보류 중인 안전 검사가 있는 컴퓨터 호출에만 실행되며, 이 페이지에서 설명하는 일시 중지 및 재개 승인 흐름은 사용하지 않습니다. 자세한 내용과 예제는 [컴퓨터 안전 검사](tools.md#pending-computer-safety-checks)를 참조하세요.

## 승인 흐름의 동작 방식 {#how-the-approval-flow-works}

1. 모델이 도구 호출을 생성하면 러너가 해당 호출의 승인 규칙(`needs_approval`, `require_approval` 또는 이에 해당하는 호스티드 MCP 규칙)을 평가합니다.
2. 해당 도구 호출에 대한 승인 결정이 [`RunContextWrapper`][agents.run_context.RunContextWrapper]에 이미 저장되어 있으면 러너는 다시 묻지 않고 진행합니다. 호출별 승인은 특정 호출 ID에만 적용됩니다. 동일한 도구 ID에 해당하는 향후 호출에도 같은 결정을 적용하려면 `always_approve=True` 또는 `always_reject=True`을 전달합니다.
3. 승인 규칙에 따라 승인이 필요하지만 해당 도구 호출에 대한 결정이 저장되어 있지 않으면 실행이 일시 중지됩니다. `RunResult.interruptions`(또는 `RunResultStreaming.interruptions`)에는 `agent.name`, `tool_name`, `arguments` 등의 세부 정보를 담은 [`ToolApprovalItem`][agents.items.ToolApprovalItem] 항목이 포함됩니다. 핸드오프 이후나 중첩된 `Agent.as_tool()` 실행 내부에서 발생한 승인 요청도 여기에 포함됩니다.
4. `result.to_state()`을 사용하여 결과를 `RunState`으로 변환하고, `state.approve(...)` 또는 `state.reject(...)`를 호출한 다음, `Runner.run(agent, state)` 또는 `Runner.run_streamed(agent, state)`로 재개합니다. 여기서 `agent`는 해당 실행의 원래 최상위 에이전트입니다.
5. 재개된 실행은 중단된 지점에서 이어지며, 새로운 승인이 필요하면 이 흐름을 다시 따릅니다.

`ScriptedModel`으로 두 결정을 모두 실행해 볼 수 있는 테스트는 [도구 승인 및 거부 테스트](testing.md#test-tool-approval-and-rejection)를 참조하세요.

`always_approve=True` 또는 `always_reject=True`로 만든 지속 결정은 승인 상태를 담은 `RunContextWrapper`을 재사용하는 동안 계속 적용됩니다. 별도의 `Runner.run(...)` 또는 `Runner.run_streamed(...)` 호출에서도 마찬가지입니다. 새 실행에 일반 애플리케이션 컨텍스트 객체를 전달하면 새 래퍼가 생성되므로, 해당 객체만 재사용해서는 승인 상태가 이어지지 않습니다. `RunState`에도 지속 결정이 저장되므로, 나중에 일시 중지된 실행을 재개할 때 `state.to_string()` / `RunState.from_string(...)` 및 `state.to_json()` / `RunState.from_json(...)`을 거쳐도 결정이 유지됩니다.

호출 ID에 대해 명시적으로 내린 결정은 도구의 기본 결정보다 우선합니다. 예를 들어, 호출 A를 거부한 뒤 같은 도구의 호출 B를 `always_approve=True`로 승인해도 호출 A는 거부된 상태로 남습니다. 이후 기본 결정을 다시 변경해도 두 결정은 그대로 유지됩니다.

함수 도구의 지속 결정은 승인을 요청한 에이전트에만 적용됩니다. 다른 에이전트의 함수 도구는 이름이 같다는 이유만으로 해당 결정을 상속하지 않습니다.

!!! warning "셸 및 파일 편집의 지속 결정은 에이전트별로 구분되지 않음"

    로컬 [`ShellTool`][agents.tool.ShellTool] 및 [`ApplyPatchTool`][agents.tool.ApplyPatchTool]의 경우, 지속 결정은 도구의 유형과 이름을 기준으로 일치 여부를 판단하며, 도구를 소유한 에이전트나 실행기 또는 편집기는 고려하지 않습니다. 에이전트가 승인 상태를 공유하면, 핸드오프 이후 실행기나 편집기의 권한이 서로 다르더라도 `always_approve=True` 결정이 유형과 이름이 같은 다른 에이전트의 도구에 적용될 수 있습니다. 기본 이름은 각각 `shell` 및 `apply_patch`입니다. 이 지속 승인이 적용되면 SDK는 승인을 다시 요청하지 않으며, 대상 도구의 `needs_approval` 정책이나 `on_approval` 콜백도 다시 평가하지 않습니다. `always_reject=True` 결정도 같은 방식으로 공유됩니다.

    실행기 또는 편집기의 권한이 서로 다르면 호출별 결정을 사용합니다. `state.approve(interruption)` 또는 `state.reject(interruption)`를 호출하되, `always_approve` 및 `always_reject`은 기본값인 `False`로 둡니다. 새 셸 호출이나 파일 편집 호출마다 사람의 결정을 요구하려면 `needs_approval=True`도 설정하고 `on_approval`는 생략합니다. 호출별 결정은 기존의 지속 결정을 지우지 않습니다.

    실행 권한이 다른 새 실행을 시작할 때는 승인 상태가 담긴 래퍼를 재사용하지 말고 새 `RunContextWrapper`을 사용합니다. 기존 `RunState`을 재개하면 새 컨텍스트 객체나 래퍼를 전달하더라도 승인 상태가 유지됩니다. 컨텍스트를 재정의해도 승인 상태는 초기화되지 않습니다.

[`HostedMCPTool`][agents.tool.HostedMCPTool]의 승인 요청에서 Agents SDK는 `server_label`과 도구 이름의 조합으로 도구의 지속 결정을 식별합니다. 어느 호스티드 MCP 서버에서 `lookup_account`에 항상 승인 결정을 내려도 다른 서버에 있는 같은 이름의 도구는 승인되지 않습니다. Agents SDK는 호스티드 MCP 승인 요청의 두 식별 필드가 모두 비어 있지 않을 때만 항상 승인 또는 항상 거부 결정을 저장합니다.

보류 중인 모든 승인 요청을 한 번에 처리할 필요는 없습니다. `interruptions`에는 일반 함수 도구, 호스티드 MCP 승인 요청, 중첩된 `Agent.as_tool()` 승인 요청이 섞여 있을 수 있습니다. 일부 항목만 승인하거나 거부한 뒤 다시 실행하면 결정이 내려진 호출은 계속 진행할 수 있습니다. 결정이 내려지지 않은 항목은 `interruptions`에 남아 실행을 다시 일시 중지합니다.

## 사용자 지정 거부 메시지 {#custom-rejection-messages}

도구 호출이 거부되면 기본적으로 SDK의 표준 거부 메시지가 실행에 반환됩니다. 이 메시지는 두 수준에서 사용자 지정할 수 있습니다.

- 실행 전체의 기본값: [`RunConfig.tool_error_formatter`][agents.run.RunConfig.tool_error_formatter]을 설정하여 실행 전체에서 승인 요청이 거부될 때 모델에 표시되는 기본 메시지를 지정합니다.
- 호출별 재정의: 특정 도구 호출이 거부되었을 때 다른 메시지를 표시하려면 `state.reject(...)`에 `rejection_message=...`를 전달합니다.

두 가지가 모두 제공되면 호출별 `rejection_message`이 실행 전체에 적용되는 포매터보다 우선합니다.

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

두 수준을 함께 보여 주는 전체 예제는 [`examples/agent_patterns/human_in_the_loop_custom_rejection.py`](https://github.com/openai/openai-agents-python/tree/main/examples/agent_patterns/human_in_the_loop_custom_rejection.py)를 참조하세요.

## 자동 승인 결정 {#automatic-approval-decisions}

수동 `interruptions`은 가장 범용적인 패턴이지만, 유일한 방법은 아닙니다.

- 로컬 [`ShellTool`][agents.tool.ShellTool] 및 [`ApplyPatchTool`][agents.tool.ApplyPatchTool]은 `on_approval`을 사용하여 코드에서 즉시 승인하거나 거부할 수 있습니다.
- [`HostedMCPTool`][agents.tool.HostedMCPTool]은 `tool_config={"require_approval": "always"}`과 `on_approval_request`를 함께 사용하여 같은 방식으로 코드에서 결정할 수 있습니다.
- 일반 [`function_tool`][agents.tool.function_tool] 도구와 [`Agent.as_tool()`][agents.agent.Agent.as_tool]은 이 페이지의 수동 인터럽션 흐름을 사용합니다.

이러한 콜백에서 결정을 반환하면 사람이 응답할 때까지 일시 중지하지 않고 실행을 계속합니다. Realtime 및 음성 세션 API의 경우 [Realtime 가이드](realtime/guide.md)의 승인 흐름을 참조하세요.

## 스트리밍 및 세션 {#streaming-and-sessions}

같은 인터럽션 흐름이 스트리밍 실행에도 적용됩니다. 스트리밍 실행이 일시 중지되면 반복자가 종료될 때까지 [`RunResultStreaming.stream_events()`][agents.result.RunResultStreaming.stream_events]를 계속 소비한 다음, [`RunResultStreaming.interruptions`][agents.result.RunResultStreaming.interruptions]을 확인하여 승인 요청을 처리합니다. 재개된 출력도 계속 스트리밍하려면 [`Runner.run_streamed(...)`][agents.run.Runner.run_streamed]로 재개합니다. 이 패턴의 스트리밍 버전은 [스트리밍](streaming.md)을 참조하세요.

세션도 함께 사용한다면 `RunState`에서 재개할 때 같은 세션 인스턴스를 계속 전달하거나, 같은 세션 ID와 백엔드 저장소를 사용하도록 구성된 다른 세션 객체를 전달합니다. 재개된 턴은 같은 저장된 대화 기록에 추가됩니다. 세션 수명 주기에 관한 자세한 내용은 [세션](sessions/index.md)을 참조하세요.

## 예제: 일시 중지, 승인, 재개 {#example-pause-approve-resume}

아래 코드는 JavaScript HITL 가이드와 동일한 흐름을 보여 줍니다. 도구에 승인이 필요하면 실행을 일시 중지하고, 상태를 디스크에 저장했다가 다시 불러온 뒤, 결정을 받아 실행을 재개합니다.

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

이 예제에서 `prompt_approval`은 `input()`을 사용하므로 동기 함수이며, `run_in_executor(...)`로 실행합니다. 승인을 받는 방식이 이미 비동기식이라면(예: HTTP 요청이나 비동기 데이터베이스 쿼리), 대신 `async def` 함수를 사용하고 해당 함수를 직접 `await`할 수 있습니다.

승인 요청으로 일시 중지될 수 있는 실행에서 스트리밍을 사용하려면 `Runner.run_streamed`을 호출하고, 종료될 때까지 `result.stream_events()`를 소비한 다음, 위와 동일한 `result.to_state()` 및 재개 단계를 따릅니다.

## 리포지토리의 패턴 및 코드 예제 {#repository-patterns-and-examples}

- **스트리밍 승인**: `examples/agent_patterns/human_in_the_loop_stream.py`에서는 `stream_events()`를 끝까지 소비하고 보류 중인 도구 호출을 승인한 뒤 `Runner.run_streamed(agent, state)`으로 재개하는 방법을 보여 줍니다.
- **사용자 지정 거부 메시지**: `examples/agent_patterns/human_in_the_loop_custom_rejection.py`에서는 승인 요청이 거부될 때 실행 수준의 `tool_error_formatter`과 호출별 `rejection_message` 재정의를 함께 사용하는 방법을 보여 줍니다.
- **도구로 사용되는 에이전트의 승인**: `Agent.as_tool(..., needs_approval=...)`에서는 위임된 에이전트 작업에 검토가 필요할 때 동일한 인터럽션 흐름을 적용합니다. 중첩 인터럽션도 외부 실행에 표시되므로, 중첩 에이전트가 아니라 원래의 최상위 에이전트를 재개합니다.
- **로컬 셸 및 apply_patch 도구**: `ShellTool` 및 `ApplyPatchTool`도 `needs_approval`을 지원합니다. 호출별 결정에는 `state.approve(interruption)` 또는 `state.reject(interruption)`를 사용합니다. `always_approve=True` 및 `always_reject=True` 옵션은 결정을 `RunContextWrapper`과 `RunState`에 저장합니다. 이 옵션을 사용하기 전에 [승인 범위 경고](#how-the-approval-flow-works)를 확인하세요. 콜백 안에서 승인을 처리하려면 `on_approval`을 제공하세요. `examples/tools/shell.py`은 기본적으로 운영자에게 결정을 요청하는 대화형 콜백을 보여 줍니다. 기존 승인 결정이 없는 셸 호출을 자동으로 거부하려면 `ShellTool`에 `needs_approval=True` 및 `on_approval=lambda _context, _item: {"approve": False, "reason": "Disabled by policy"}`을 설정합니다. 대신 애플리케이션에서 일시 중지된 실행을 검토하게 하려면 인터럽션을 처리합니다(`examples/tools/shell_human_in_the_loop.py` 참조). 호스티드 셸 환경에서는 `needs_approval` 또는 `on_approval`을 지원하지 않습니다. [도구 가이드](tools.md)를 참조하세요.
- **로컬 MCP 서버**: MCP 도구 호출에 승인을 요구하려면 `MCPServerStdio` / `MCPServerSse` / `MCPServerStreamableHttp`에서 `require_approval`을 사용합니다(`examples/mcp/get_all_mcp_tools_example/main.py` 및 `examples/mcp/tool_filter_example/main.py` 참조).
- **호스티드 MCP 서버**: HITL을 강제하려면 `HostedMCPTool`에 `tool_config={"require_approval": "always"}`를 설정합니다. 자동으로 승인하거나 거부하려면 선택적으로 `on_approval_request`을 제공할 수 있습니다(`examples/hosted_mcp/human_in_the_loop.py` 및 `examples/hosted_mcp/on_approval.py` 참조). 신뢰하는 서버에는 `"never"`를 사용합니다(`examples/hosted_mcp/simple.py`).
- **세션 및 메모리**: 턴 간에 대화 기록을 유지하려면 `Runner.run`에 세션을 전달하고, 일시 중지된 실행을 재개할 때 승인 결정을 유지하려면 `RunState`를 사용합니다. SQLite 및 OpenAI Conversations 세션 예제는 각각 `examples/memory/memory_session_hitl_example.py` 및 `examples/memory/openai_session_hitl_example.py`에 있습니다.
- **실시간 에이전트**: Realtime 데모는 `RealtimeSession`의 `approve_tool_call` / `reject_tool_call`을 통해 도구 호출을 승인하거나 거부하는 WebSocket 메시지를 제공합니다(서버 측 핸들러는 `examples/realtime/app/server.py`, API 인터페이스는 [Realtime 가이드](realtime/guide.md#tool-approvals) 참조).

## 타이머를 통한 실행 재개 {#resume-a-run-on-a-timer}

알림을 설정할 때는 도구 승인을 활용하여 알림 시각까지 실행을 일시 중지할 수 있습니다. 애플리케이션이 기다리는 동안 워커는 종료해도 됩니다. 이 패턴은 [지속적 추론](running_agents.md#persistent-reasoning) 없이도 작동합니다.

리포지토리 루트에서 [예약 대기 예제](https://github.com/openai/openai-agents-python/blob/main/examples/agent_patterns/scheduled_wait.py)를 실행합니다. 스크립트로 동작하는 모델과 시뮬레이션 시계를 사용하므로 API 키가 필요하지 않습니다.

```bash
uv run python examples/agent_patterns/scheduled_wait.py
```

에이전트는 6시간 대기를 요청합니다. 2시간 뒤 두 번째 워커가 저장된 재개 시각을 읽고 `4 hours left.`를 출력합니다. 사용자가 이미 보고서를 확인했다고 말하면 워커는 알림을 취소합니다.

이 에이전트의 도구는 `wait_for` 하나로 제한합니다. 이 도구는 승인이 필요합니다. 실행이 일시 중지되면 `schedule_wait(result.to_state(), now=...)`을 호출합니다. [스트리밍 실행](streaming.md#streaming-and-approvals)이라면 먼저 스트림을 끝까지 읽습니다.

예제는 보류 중인 `wait_for` 호출이 정확히 하나인지, 대기 시간이 1~86,400초인지, 모델 턴이 남아 있는지 확인합니다. 반환된 `ScheduledWait`을 서버에 저장합니다. 여기에는 직렬화된 상태, 도구 호출 ID, Unix 시간(초)으로 표시한 `wake_at`가 들어 있습니다. `wake_at`에 맞춰 타이머를 설정합니다.

| 발생한 이벤트 | 워커의 동작 |
| --- | --- |
| 타이머가 일찍 울림 | 레코드를 유지하고 원래 재개 시각에 맞춰 타이머를 다시 설정합니다. 모델은 호출하지 않습니다. |
| 재개 시각 전에 사용자 메시지가 도착함 | 레코드의 처리 권한을 확보하고 대기를 거부한 뒤, 메시지를 상태에 추가합니다. |
| 재개 시각 또는 그 이후에 타이머가 울리거나 메시지가 도착함 | 레코드의 처리 권한을 확보하고 대기를 승인한 뒤, 메시지가 있으면 상태에 추가합니다. |

예제는 인메모리 딕셔너리를 사용합니다. 프로덕션에서는 하나의 트랜잭션에서 레코드의 소유권을 확인하고 처리 권한을 확보하여 한 워커만 실행을 재개할 수 있도록 합니다. 결과를 저장할 때까지 레코드를 유지합니다.

`claim_wait()`과 `prepare_resume()`에 같은 시각과 메시지를 전달합니다. 레코드의 처리 권한을 확보한 워커만 `prepare_resume()`을 호출해야 합니다. 반환된 `RunState`를 원래의 가드레일, 훅, 세션과 함께 러너에 전달합니다.

가드레일이 재개 시각 전에 도착한 메시지를 차단하면 세션에 대기를 거부한 결과가 이미 들어 있을 수 있습니다. 다시 시도하기 전에 [저장된 결과를 확인](#recovering-after-a-crash)하세요. 이미 결과가 있는 호출은 절대 승인하지 마세요.

## 장기 승인 대기 {#long-running-approvals}

`RunState`은 장기간 보관할 수 있도록 설계되었습니다. `state.to_json()` 또는 `state.to_string()`로 보류 중인 작업을 데이터베이스나 큐에 저장한 뒤, 나중에 `RunState.from_json(...)` 또는 `RunState.from_string(...)`로 복원할 수 있습니다.

### 서버에서의 승인 상태 보관 {#keep-approval-state-on-the-server}

직렬화된 `RunState`에는 승인 결정, 보류 중인 도구 호출, 도구 인수를 비롯한 실행 상태가 포함됩니다. SDK는 이 상태를 복원하지만, `RunState.from_json()` 및 `RunState.from_string()`은 스냅샷의 진위나 제출자의 신원을 확인하지 않습니다. 신뢰할 수 있는 저장소에서 가져왔거나 애플리케이션에서 전체 무결성과 소유권을 검증한 스냅샷만 역직렬화하세요. 스키마 검사나 도구 호출 지문만으로는 스냅샷의 진위를 확인할 수 없습니다.

브라우저 또는 모바일 승인 인터페이스에서는 전체 스냅샷을 애플리케이션이 관리하는 서버 저장소에 보관하세요. 검토자에게는 열람 권한이 있는 도구 세부 정보와 보류 중인 승인 요청의 불투명 식별자만 보내세요. 도구 이름과 인수는 신뢰할 수 없는 표시용 콘텐츠로 취급하고 HTML로 렌더링할 때 이스케이프하세요.

결정이 도착하면 서버는 다음을 수행해야 합니다.

1. 애플리케이션 세션이나 인증 미들웨어를 사용하여 검토자의 신원을 인증합니다. 승인 요청 본문에서 검토자 신원을 가져오지 마세요.
2. 검토자에게 저장된 실행과 선택한 보류 중인 호출에 대해 결정을 내릴 권한이 있는지 확인합니다. 실행 ID나 결정 ID를 알고 있다는 사실만으로는 권한이 부여되지 않습니다.
3. 제출된 결정 식별자와 불리언 결정값을 서버에 저장된 보류 요청과 대조해 검증합니다. 서버가 보관한 스냅샷을 로드하고 `state.get_interruptions()`로 보류 항목을 가져옵니다. 클라이언트가 제공하는 대체 도구 호출, 인수, 승인 기록, 직렬화된 상태는 받아들이지 마세요.
4. 서버가 보관한 항목에 `state.approve(...)` 또는 `state.reject(...)`을 적용한 다음 실행을 재개합니다. 동시 제출이나 재전송으로 같은 스냅샷이 두 번 재개되지 않도록 저장소를 통해 각 보류 요청이 한 번만 소비되게 하세요. 공유 저장소에서는 실행을 재개하기 전에 소유권을 확인하고 상태를 전환하는 작업을 원자적으로 수행하세요.

[서버 측 승인 코드 예제](https://github.com/openai/openai-agents-python/blob/main/examples/agent_patterns/human_in_the_loop_server.py)는 CLI 클라이언트 시뮬레이션과 단일 프로세스의 단일 이벤트 루프 안에서만 사용하는 저장소로 이 패턴을 보여 줍니다. 이 예제에서는 일괄 처리에 포함된 보류 중인 모든 호출에 대해 각각 결정을 내려야 합니다. 예제는 역직렬화 및 실행 재개 전에 요청을 소비하므로, 실패하거나 취소되어도 요청은 소비된 상태로 남습니다. 프로덕션 애플리케이션은 인증, 요청 보호, 저장 데이터 보존, 재시도 전에 도구의 외부 부수 효과를 대조·확인하는 복구 절차를 갖춰야 합니다. 이 예제는 그대로 배포할 수 있는 HTTP 서비스가 아닙니다.

`context`을 `context_override`로 바꾸거나, `strict_context=True`을 설정하거나, 직렬화된 승인 기록만 제거해도 신뢰할 수 없는 스냅샷은 안전해지지 않습니다. 실행 재개에 영향을 주는 다른 필드가 남아 있기 때문입니다. 애플리케이션이 전체 스냅샷을 클라이언트를 통해 전송한다면, 역직렬화 전에 스냅샷의 무결성을 검증하고, 권한이 있는 사용자 및 해당 실행에 스냅샷을 바인딩하고, 재전송을 통한 재사용을 차단해야 합니다. 이러한 검증은 스냅샷을 암호화하거나 클라이언트에서 그 내용을 숨기지 않습니다.

### 비정상 종료 후 복구 {#recovering-after-a-crash}

승인은 도구 호출의 실행을 허용할 뿐, 정확히 한 번만 실행된다는 보장은 하지 않습니다. 도구가 외부 작업을 수행한 뒤 애플리케이션이 업데이트된 실행 상태를 저장하기 전에 프로세스가 중단되면, 이전에 승인된 스냅샷에서 재개할 때 도구가 다시 실행될 수 있습니다. 예를 들어, 결제가 완료되었어도 저장된 스냅샷에는 결제 결과가 기록되지 않았을 수 있습니다.

중대한 외부 부수 효과를 일으키는 도구의 경우, 애플리케이션은 논리적으로 동일한 각 작업에 고정된 멱등성 키를 할당하고, 중복 효과를 원자적으로 방지하는 대상 시스템에 그 키를 전달해야 합니다. 재시도할 때는 같은 키와 작업 매개변수를 사용하고, 대상 시스템의 키 보존 기간과 재시도 규칙을 준수하세요. 승인 결정이나 로컬 완료 플래그만으로는 외부 작업과 실행 상태 저장을 하나의 원자적 작업으로 묶을 수 없습니다.

대상 시스템이 멱등성을 보장하지 않거나 그 보장이 더 이상 유효하지 않다면, 재시도하기 전에 대상 시스템에서 결과를 대조·확인하세요. 일반 조회에서 결과가 나오지 않았다고 해서 재시도가 안전한 것은 아닙니다. 읽기에 지연이 있을 수 있고, 이전 요청이 아직 완료될 수도 있습니다. 이전 시도에서 작업이 수행되지 않았고 앞으로도 수행될 수 없다는 사실을 신뢰할 수 있는 원천을 통해 확인한 뒤에만 재시도하세요. 결과가 여전히 불확실하면 애플리케이션은 결과를 알 수 없는 상태로 기록하고 자동 재실행을 피해야 합니다.

### 직렬화 옵션 {#serialization-options}

유용한 직렬화 옵션:

- `context_serializer`: 매핑이 아닌 컨텍스트 객체가 직렬화되는 방식을 사용자 지정합니다.
- `context_deserializer`: `RunState.from_json(...)` 또는 `RunState.from_string(...)`로 상태를 로드할 때 매핑이 아닌 컨텍스트 객체를 복원합니다.
- `strict_context=True`: 컨텍스트가 이미 매핑이거나 `context_serializer`가 제공된 경우가 아니면 직렬화에 실패하도록 합니다. 마찬가지로 컨텍스트가 이미 매핑이거나 `context_deserializer`이 제공된 경우가 아니면 역직렬화에 실패하도록 합니다.
- `context_override`: 상태를 로드할 때 직렬화된 컨텍스트를 바꿉니다. 원래 컨텍스트 객체를 복원하지 않으려는 경우에 유용하지만, 이미 직렬화된 페이로드에서 해당 컨텍스트를 제거하지는 않습니다.
- `include_tracing_api_key=True`: 재개된 작업에서 같은 자격 증명으로 트레이스를 계속 내보내야 할 때 직렬화된 트레이스 페이로드에 트레이싱 API 키를 포함합니다.

직렬화된 실행 상태에는 애플리케이션 컨텍스트뿐 아니라 승인, 사용량, 직렬화된 `tool_input`, 중첩 에이전트 도구의 재개 상태, 트레이스 메타데이터, 서버에서 관리하는 대화 설정 등 SDK가 관리하는 런타임 메타데이터도 포함됩니다. 직렬화된 상태를 저장하거나 전송할 계획이라면 `RunContextWrapper.context`를 영속 데이터로 취급하고, 상태와 함께 비밀 정보도 전달할 의도가 없다면 여기에 비밀 정보를 넣지 마세요.

## 보류 중인 작업의 버전 관리 {#versioning-pending-tasks}

승인 대기가 길어질 수 있다면 에이전트 정의 또는 SDK의 버전 표식을 직렬화된 상태와 함께 저장하세요. 그러면 모델, 프롬프트 또는 도구 정의가 변경될 때 해당 버전과 일치하는 코드 경로에서 역직렬화하여 호환성 문제를 피할 수 있습니다.

모델 체크포인트, 턴 결정, 제공업체의 타이밍 기록 또는 저장된 추론 노력 업데이트가 들어 있는 스냅샷을 처리하려면 `RunState` 스키마 `1.29`을 읽을 수 있는 워커가 필요합니다. 중첩 실행에 해당 스키마가 필요한 경우에도 마찬가지입니다. 이전 버전의 워커는 스냅샷을 거부합니다.

롤링 업그레이드 중에는 새 버전으로 체크포인트를 쓰기 전에 체크포인트를 읽는 워커를 먼저 업데이트하거나, 호환되는 워커로 체크포인트를 전달하세요. 예를 들어, SDK `0.26.2`은 `0.26.1`의 스키마 `1.22`을 읽을 수 있습니다. 하지만 `0.26.2`으로 저장할 때는 이전 체크포인트를 불러와 승인 결정을 전혀 바꾸지 않고 다시 저장하는 경우에도 항상 스키마 `1.26`로 기록합니다. `0.26.1`로 롤백하면 해당 워커는 새로 저장된 체크포인트에서 실행을 재개할 수 없습니다.