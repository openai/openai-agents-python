---
search:
  exclude: true
---
# Model context protocol (MCP)

[Model context protocol](https://modelcontextprotocol.io/introduction)(MCP)은 애플리케이션이 언어 모델에 도구와
컨텍스트를 제공하는 방식을 표준화합니다. 공식 문서에서는 다음과 같이 설명합니다.

> MCP는 애플리케이션이 LLM에 컨텍스트를 제공하는 방식을 표준화하는 개방형 프로토콜입니다. MCP를 AI
> 애플리케이션의 USB-C 포트라고 생각하면 됩니다. USB-C가 기기에 다양한 주변 기기와 액세서리를 연결하는 표준 방식을
> 제공하듯이, MCP는 AI 모델을 다양한 데이터 소스와 도구에 연결하는 표준 방식을 제공합니다.

Agents Python SDK는 여러 MCP 전송 방식을 지원합니다. 따라서 기존 MCP 서버를 재사용하거나 자체 서버를 구축하여 파일 시스템, HTTP 또는 커넥터 기반 도구를 에이전트에 제공할 수 있습니다.

!!! warning "연결 전 MCP 서버의 신뢰성 확인"

    MCP 도구는 모델 컨텍스트의 데이터를 노출하거나 제공된 자격 증명으로 작업을 수행할 수 있습니다. 신뢰할 수 있는 서버에만 연결하고, 최소 권한의 자격 증명을 사용하며, 액세스 토큰은 URL이 아닌 인증 필드나 헤더에 넣으세요. 민감한 작업에는 승인을 요구하세요. [OpenAI MCP 보안 지침](https://developers.openai.com/api/docs/guides/tools-connectors-mcp#risks-and-safety)을 참조하세요.

## MCP 통합 방식 선택 {#choosing-an-mcp-integration}

MCP 서버를 에이전트에 연결하기 전에 도구 호출을 어디서 실행할지, 어떤 전송 방식을 사용할 수 있는지 결정하세요. 다음 표는 Python SDK가 지원하는 옵션을 정리한 것입니다.

| 필요한 작업 | 권장 옵션 |
| ------------------------------------------------------------------------------------ | ----------------------------------------------------- |
| OpenAI Responses API가 모델을 대신해 공개적으로 접근 가능한 MCP 서버를 호출하도록 설정 | [`HostedMCPTool`][agents.tool.HostedMCPTool]을 통한 **호스티드 MCP 서버 도구** |
| 로컬 또는 원격에서 운영하는 Streamable HTTP 서버에 연결 | [`MCPServerStreamableHttp`][agents.mcp.server.MCPServerStreamableHttp]을 통한 **Streamable HTTP MCP 서버** |
| 서버 전송 이벤트(SSE)를 사용하는 HTTP 서버와 통신 | [`MCPServerSse`][agents.mcp.server.MCPServerSse]를 통한 **SSE 기반 HTTP MCP 서버** |
| 로컬 프로세스를 실행하고 표준 입력과 표준 출력으로 통신 | [`MCPServerStdio`][agents.mcp.server.MCPServerStdio]를 통한 **stdio MCP 서버** |

아래 섹션에서는 각 옵션의 사용 방법과 구성 방법, 어떤 상황에서 각 전송 방식을 선택하면 좋은지 설명합니다.

원격 MCP 서버의 엔드포인트 URL과 인증 요구 사항은 서버 제공업체의 문서에서 확인하세요. [공식 MCP 레지스트리](https://registry.modelcontextprotocol.io/)에서도 공개된 서버를 찾을 수 있습니다. SDK에는 제공업체의 웹사이트 URL이 아니라 MCP 엔드포인트 URL을 설정하세요. 두 URL은 서로 다를 수 있습니다.

## MCP Python SDK v1 및 v2 {#mcp-python-sdk-v1-and-v2}

Agents SDK는 종속성 범위 `mcp>=1.19.0,<3`를 통해 `mcp` Python 패키지의 두 메이저 버전을 모두 지원합니다. 설치된 `mcp` 패키지 버전은 서버와 협상하는 MCP 프로토콜 버전과 별개입니다. Agents SDK는 설치된 패키지의 메이저 버전을 감지하고 stdio, SSE, Streamable HTTP 연결을 자동으로 조정하므로 일반적인 서버 구성에는 별도의 버전 설정이 필요하지 않습니다.

MCP Python SDK v2가 설치되어 있으면 Agents SDK는 구성된 로컬 전송 방식을 감싸는 v2 `mcp.Client`을 `mode="auto"`과 함께 생성합니다. 클라이언트는 먼저 설치된 MCP SDK가 지원하는 최신 프로토콜 버전으로 `server/discover` 탐색 요청을 보냅니다. 최신 서버는 이 요청에 응답하고, 클라이언트는 그 결과를 채택합니다. 이전 서버가 `server/discover`을 지원하지 않으면 클라이언트는 기존 `initialize` 핸드셰이크로 폴백하여 그 과정에서 협상한 프로토콜 버전을 사용합니다. 따라서 MCP Python SDK v2를 설치하더라도 모든 연결에서 최신 MCP 프로토콜 버전을 사용하는 것은 아닙니다. MCP Python SDK의 [프로토콜 버전 협상 가이드](https://py.sdk.modelcontextprotocol.io/protocol-versions/)를 참조하세요.

대부분의 애플리케이션에서는 종속성 리졸버가 호환되는 버전을 선택하도록 두는 것이 좋습니다. 애플리케이션이 특정 메이저 버전을 유지해야 한다면 `openai-agents`와 함께 명시적인 제약 조건을 추가하세요.

```bash
# MCP Python SDK v1
pip install "mcp>=1.19.0,<2"

# MCP Python SDK v2
pip install "mcp>=2,<3"
```

HTTP 전송 방식을 사용자 지정할 때는 설치된 MCP 패키지가 사용하는 HTTP 스택을 사용해야 합니다.

| 사용자 지정 항목 | MCP Python SDK v1 | MCP Python SDK v2 |
| --- | --- | --- |
| `params["auth"]` | `httpx.Auth` | `httpx2.Auth` |
| `params["httpx_client_factory"]` 반환값 | `httpx.AsyncClient` | `httpx2.AsyncClient` |
| `MCPServerStreamableHttp`의 `params["ignore_initialized_notification_failure"] = True` | 지원됨 | 지원되지 않음. 연결 전에 거부됨 |

가능하면 아래 Streamable HTTP 예제처럼 `Authorization` 헤더를 사용하세요. `Authorization` 헤더는 두 패키지 버전에서 변경 없이 작동합니다. 애플리케이션이 `params["auth"]` 또는 `params["httpx_client_factory"]`를 제공하는 경우, 해당 값에는 설치된 `mcp` 패키지의 메이저 버전에 맞는 HTTP 타입을 사용해야 합니다. 애플리케이션에서 `MCPServerStreamableHttp`의 `params["ignore_initialized_notification_failure"] = True`을 설정하는 경우, `mcp<2`을 유지하거나 업그레이드하기 전에 해당 옵션을 비활성화해야 합니다.

원격 MCP 연결은 OpenAI Responses API가 관리하므로 이러한 로컬 `mcp` 종속성 요구 사항은 [`HostedMCPTool`][agents.tool.HostedMCPTool]에 적용되지 않습니다.

## 에이전트 수준의 MCP 구성 {#agent-level-mcp-configuration}

전송 방식을 선택하는 것 외에도 `Agent.mcp_config`을 설정하여 MCP 도구가 준비되는 방식을 조정할 수 있습니다.

```python
from agents import Agent

agent = Agent(
    name="Assistant",
    mcp_servers=[server],
    mcp_config={
        # Try to convert MCP tool schemas to strict JSON schema.
        "convert_schemas_to_strict": True,
        # If None, MCP tool failures are raised as exceptions instead of
        # returning model-visible error text.
        "failure_error_function": None,
        # Prefix local MCP tool names with their server name.
        "include_server_in_tool_names": True,
    },
)
```

참고 사항:

- `convert_schemas_to_strict`는 가능한 경우에만 적용됩니다. 스키마를 변환할 수 없으면 원래 스키마를 사용합니다.
- `failure_error_function`은 MCP 도구 호출 실패를 모델에 표시하는 방식을 제어합니다.
- `failure_error_function`를 설정하지 않으면 SDK는 기본 도구 오류 포매터를 사용합니다.
- 서버 수준의 `failure_error_function`는 해당 서버에서 `Agent.mcp_config["failure_error_function"]`보다 우선합니다.
- `include_server_in_tool_names`은 명시적으로 활성화해야 합니다. 활성화하면 각 로컬 MCP 도구가 서버 접두사가 붙은 결정적 이름으로 모델에 노출됩니다. 이렇게 하면 여러 MCP 서버에서 같은 이름의 도구를 제공할 때 이름 충돌을 방지할 수 있습니다. 생성된 이름은 ASCII 문자로만 구성되며 `FunctionTool` 인스턴스의 이름 길이 제한을 준수합니다. 또한 같은 에이전트에 구성된 로컬 `FunctionTool` 인스턴스의 이름이나 활성화된 핸드오프의 이름과 충돌하지 않습니다. SDK는 여전히 원래 서버에서 원래 MCP 도구 이름으로 호출합니다.

## 전송 방식 공통 패턴 {#shared-patterns-across-transports}

전송 방식을 선택한 후에는 대부분의 통합에서 다음 사항을 추가로 결정해야 합니다.

- 일부 도구만 노출하는 방법([도구 필터링](#tool-filtering)).
- 서버가 재사용 가능한 프롬프트도 제공하는지 여부([프롬프트](#prompts)).
- `list_tools()`을 캐시할지 여부([캐싱](#caching)).
- MCP 활동이 트레이스에 표시되는 방식([트레이싱](#tracing)).

로컬 MCP 서버(`MCPServerStdio`, `MCPServerSse`, `MCPServerStreamableHttp`)에는 승인 정책과 호출별 `_meta` 페이로드도 공통으로 적용됩니다. Streamable HTTP 섹션에서 가장 상세한 예제를 제공하며, 다른 로컬 전송 방식에도 같은 패턴이 적용됩니다.

## 1. 호스티드 MCP 서버 도구 {#1-hosted-mcp-server-tools}

호스티드 도구는 도구 호출과 응답의 전 과정을 OpenAI 인프라에서 처리합니다. 애플리케이션 코드에서 도구를 나열하고 호출하는 대신, [`HostedMCPTool`][agents.tool.HostedMCPTool]이 서버 레이블과 선택적 커넥터 메타데이터를 Responses API에 전달합니다. 모델은 Python 프로세스에 추가로 콜백하지 않고 원격 서버의 도구를 나열하고 호출합니다. 현재 호스티드 도구는 Responses API의 호스티드 MCP 통합을 지원하는 OpenAI 모델에서 사용할 수 있습니다.

### 기본 호스티드 MCP 도구 {#basic-hosted-mcp-tool}

에이전트의 `tools` 목록에 [`HostedMCPTool`][agents.tool.HostedMCPTool]을 추가하여 호스티드 도구를 생성합니다. `tool_config`
딕셔너리는 REST API에 전송하는 JSON과 같은 구조입니다.

```python
import asyncio

from agents import Agent, HostedMCPTool, Runner


async def main() -> None:
    agent = Agent(
        name="Assistant",
        instructions="Use the DeepWiki hosted MCP server to inspect openai/openai-agents-python.",
        tools=[
            HostedMCPTool(
                tool_config={
                    "type": "mcp",
                    "server_label": "deepwiki",
                    "server_url": "https://mcp.deepwiki.com/mcp",
                    "require_approval": "never",
                }
            )
        ],
    )

    result = await Runner.run(
        agent,
        "Which language is the repository openai/openai-agents-python written in?",
    )
    print(result.final_output)


asyncio.run(main())
```

호스티드 서버는 도구를 자동으로 노출하므로 `mcp_servers`에 추가할 필요가 없습니다.

호스티드 도구 검색이 필요할 때만 호스티드 MCP 서버를 로드하도록 하려면 `tool_config["defer_loading"] = True`을 설정하고 에이전트에 [`ToolSearchTool`][agents.tool.ToolSearchTool]을 추가하세요. 이 기능은 OpenAI Responses 모델에서만 지원됩니다. 전체 도구 검색 설정 방법과 제약 사항은 [도구](tools.md#hosted-tool-search)를 참조하세요.

### 호스티드 MCP 결과 스트리밍 {#streaming-hosted-mcp-results}

호스티드 도구는 함수 도구와 동일한 방식으로 결과 스트리밍을 지원합니다. `Runner.run_streamed`를 사용하면
모델이 작업하는 동안 순차적으로 도착하는 MCP 출력을 처리할 수 있습니다.

```python
result = Runner.run_streamed(agent, "Summarise this repository's top languages")
async for event in result.stream_events():
    if event.type == "run_item_stream_event":
        print(f"Received: {event.item}")
print(result.final_output)
```

### 선택적 승인 흐름 {#optional-approval-flows}

서버가 민감한 작업을 수행할 수 있다면 도구를 실행할 때마다 사람이 승인하거나 프로그램에서 승인하도록 설정할 수 있습니다. `tool_config`의 `require_approval`에 단일 정책(`"always"`, `"never"`) 또는 도구 이름을 정책에 매핑하는 딕셔너리를 설정하세요. Python 코드에서 승인 여부를 결정하려면 `on_approval_request` 콜백을 제공하세요.

```python
from agents import MCPToolApprovalFunctionResult, MCPToolApprovalRequest

SAFE_TOOLS = {"read_wiki_structure", "read_wiki_contents", "ask_wiki_question"}


def approve_tool(request: MCPToolApprovalRequest) -> MCPToolApprovalFunctionResult:
    if request.data.name in SAFE_TOOLS:
        return {"approve": True}
    return {"approve": False, "reason": "Escalate to a human reviewer"}


agent = Agent(
    name="Assistant",
    tools=[
        HostedMCPTool(
            tool_config={
                "type": "mcp",
                "server_label": "deepwiki",
                "server_url": "https://mcp.deepwiki.com/mcp",
                "require_approval": "always",
            },
            on_approval_request=approve_tool,
        )
    ],
)
```

콜백은 동기 또는 비동기 방식으로 구현할 수 있으며, 모델이 실행을 계속하는 데 승인 정보가 필요할 때마다 호출됩니다.

### 커넥터 기반 호스티드 서버 {#connector-backed-hosted-servers}

호스티드 MCP는 OpenAI 커넥터도 지원합니다. `server_url`을 지정하는 대신 `connector_id`와 액세스 토큰을 제공하세요. Responses API가 인증을 처리하고 호스티드 서버가 커넥터의 도구를 노출합니다.

```python
import os

HostedMCPTool(
    tool_config={
        "type": "mcp",
        "server_label": "google_calendar",
        "connector_id": "connector_googlecalendar",
        "authorization": os.environ["GOOGLE_CALENDAR_AUTHORIZATION"],
        "require_approval": "never",
    }
)
```

스트리밍, 승인, 커넥터를 포함하여 실제로 실행할 수 있는 호스티드 도구 예제 코드는 [`examples/hosted_mcp`](https://github.com/openai/openai-agents-python/tree/main/examples/hosted_mcp)에 있습니다.

## 2. Streamable HTTP MCP 서버 {#2-streamable-http-mcp-servers}

네트워크 연결을 직접 관리하려면 [`MCPServerStreamableHttp`][agents.mcp.server.MCPServerStreamableHttp]을 사용하세요. Streamable HTTP 서버는 전송 방식을 직접 제어하거나 지연 시간을 낮게 유지하면서 자체 인프라에서 서버를 실행하려는 경우에 적합합니다.

로컬 서버를 시작하지 않고 Streamable HTTP를 시험해 보려면 신뢰하는 원격 서버에 연결하세요. 다음 예제는 MCP 토큰을 전송하지 않으므로 서버가 익명 요청을 허용하는지 확인하세요. 이 스크립트는 도구나 모델을 호출하지 않고 도구 이름만 출력합니다.

```python
import asyncio

from agents.mcp import MCPServerStreamableHttp


async def main() -> None:
    async with MCPServerStreamableHttp(
        name="DeepWiki",
        params={"url": "https://mcp.deepwiki.com/mcp", "timeout": 15},
        client_session_timeout_seconds=15,
    ) as server:
        print([tool.name for tool in await server.list_tools()])


asyncio.run(main())
```

OpenAI API 키 없이 `await server.list_tools()`를 호출할 수 있습니다. [전체 DeepWiki 예제 코드](https://github.com/openai/openai-agents-python/tree/main/examples/mcp/streamable_http_remote_example)는 에이전트를 실행하며 `OPENAI_API_KEY`이 필요합니다.

Bearer 토큰이 필요한 로컬 서버에서 에이전트를 실행하려면 `OPENAI_API_KEY`와 `MCP_SERVER_TOKEN`를 모두 설정하세요. MCP 토큰은 `Authorization` 헤더에 전달하세요.

```python
import asyncio
import os

from agents import Agent, Runner
from agents.mcp import MCPServerStreamableHttp
from agents.model_settings import ModelSettings


async def main() -> None:
    token = os.environ["MCP_SERVER_TOKEN"]
    async with MCPServerStreamableHttp(
        name="Streamable HTTP Python Server",
        params={
            "url": "http://localhost:8000/mcp",
            "headers": {"Authorization": f"Bearer {token}"},
            "timeout": 10,
        },
        cache_tools_list=True,
    ) as server:
        agent = Agent(
            name="Assistant",
            instructions="Use the MCP tools to answer the questions.",
            mcp_servers=[server],
            model_settings=ModelSettings(tool_choice="required"),
        )

        result = await Runner.run(agent, "Add 7 and 22.")
        print(result.final_output)


asyncio.run(main())
```

생성자는 다음 추가 옵션을 받습니다.

- `client_session_timeout_seconds`은 MCP ClientSession의 읽기 시간 제한을 제어합니다. `MCPServerStdio`, `MCPServerSse`, `MCPServerStreamableHttp`에서 기본값은 `5`초입니다. `datetime.timedelta`로 표현할 수 있고 최소 1마이크로초인 양의 유한 값을 지정하면 유한한 시간 제한이 설정됩니다. `None`과 `0`는 시간 제한을 비활성화합니다. 그 밖의 값은 서버를 생성할 때 거부됩니다.
- `use_structured_content`는 텍스트 출력보다 `tool_result.structured_content`을 우선할지 결정합니다.
- `max_retry_attempts`은 SDK가 이 서버에서 `list_tools()` 및 `call_tool()`를 재시도하는 횟수를 제한합니다. 기본값(`0`)은 재시도를 비활성화합니다. `-1`은 횟수 제한을 없앱니다.

    도구가 환불을 처리했지만 응답이 유실된 경우, 재시도하면 환불이 두 번 처리될 수 있습니다. 해당 서버에서 호출하는 모든 도구가 반복 실행에 안전한 경우에만 재시도를 활성화하세요. 예를 들어 결제 서비스가 멱등성 키 하나당 한 번만 환불을 처리한다면, 환불 도구는 시도할 때마다 같은 키를 재사용할 수 있습니다. 그렇지 않다면 재시도를 비활성화한 상태로 두세요. 다시 시도하기 전에 서비스가 변경 사항을 적용하지 않은 채 첫 번째 요청의 처리를 완료했는지 확인하세요.

- `retry_backoff_seconds_base`는 지수 백오프의 기본 대기 시간을 초 단위로 설정합니다.
- `retry_backoff_seconds_max`은 재시도 간 대기 시간의 상한을 초 단위로 설정합니다. 기본값인 `None`는 지수 백오프에 상한을 두지 않습니다.
- `max_list_pages`는 자동 `list_tools()` 또는 `list_prompts()` 호출 한 번에서 성공적으로 가져올 수 있는 페이지 수를 제한합니다. 기본값인 `None`은 페이지 수를 제한하지 않습니다. 양의 정수로 제한을 설정한 경우 허용된 마지막 페이지에서 조회가 완료되면 성공합니다. 이후에도 가져올 페이지가 있으면 부분 목록을 반환하거나 캐시하지 않고 `UserError`를 발생시킵니다.
- `tool_filter`을 사용하면 일부 도구만 노출할 수 있습니다([도구 필터링](#tool-filtering) 참조).
- `require_approval`은 로컬 MCP 도구에 휴먼인더루프 (HITL) 승인 정책을 활성화합니다.
- `failure_error_function`는 모델에 표시되는 MCP 도구 실패 메시지를 사용자 지정합니다. 대신 오류를 발생시키려면 `None`으로 설정하세요.
- `tool_meta_resolver`는 `call_tool()` 전에 호출별 MCP `_meta` 페이로드를 주입합니다.
- `custom_data_extractor`은 `MCPToolCustomDataContext`을 받아, 내보내는 MCP 도구 출력 항목에 추가할 SDK 전용 사용자 지정 데이터를 반환합니다.

### 로컬 MCP 서버의 승인 정책 {#approval-policies-for-local-mcp-servers}

`MCPServerStdio`, `MCPServerSse`, `MCPServerStreamableHttp`은 모두 `require_approval`를 받습니다.

지원되는 형식:

- 모든 도구에 적용되는 `"always"` 또는 `"never"`
- 모든 도구에 승인을 요구하는 `True`, 어떤 도구에도 승인을 요구하지 않는 `False`(각각 `"always"` 및 `"never"`과 동일)
- `{"delete_file": "always", "read_file": "never"}`와 같은 도구별 맵
- 그룹화된 객체: `{"always": {"tool_names": [...]}, "never": {"tool_names": [...]}}`
- 시그니처가 `(run_context, agent, tool) -> bool | Awaitable[bool]`인 동기 또는 비동기 호출 가능 객체. 승인이 필요하면 `True`를 반환하고, 승인 없이 호출을 허용하려면 `False`을 반환하세요.

도구별 맵과 그룹화된 객체는 모두 MCP 도구 이름과 정확히 일치하는 항목에만 적용됩니다. 정책에 포함하지 않은 도구는 서버가 나중에 추가하는 도구를 포함해 승인 없이 실행할 수 있습니다. `"*"`는 이름이 `*`인 도구에만 일치합니다.

모든 도구에 승인을 요구하려면 `require_approval="always"`을 설정하세요. 예외를 두려면 호출 가능 객체를 사용하세요. 다음 예제에서는 `list_files`을 제외한 모든 도구에 승인을 요구합니다.

```python
from agents.mcp import MCPServerStreamableHttp

server = MCPServerStreamableHttp(
    name="Filesystem MCP",
    params={"url": "http://localhost:8000/mcp"},
    require_approval=lambda run_context, agent, tool: tool.name not in {"list_files"},
)
```

호출 가능 객체는 현재 `RunContextWrapper`, 에이전트, 그리고 `tool.annotations`을 포함한 원래 MCP SDK의 `Tool`를 받습니다. 호출 가능 객체는 애플리케이션 컨텍스트나 도구 메타데이터를 사용하여 승인 필요 여부를 결정할 수 있습니다. 서버가 제공하는 어노테이션은 참고 정보입니다. 애플리케이션이 서버의 분류를 신뢰하는 경우에만 이를 근거로 승인을 생략하세요.

`FunctionTool.needs_approval` 호출 가능 객체와 달리, 로컬 MCP의 `require_approval` 호출 가능 객체는 개별 호출의 인수나 호출 ID를 받지 않습니다.

`agent`를 제공하지 않고 `MCPUtil.to_function_tool()`을 직접 호출하면 호출 가능 정책이 실행되지 않으며 변환된 도구에는 승인이 필요합니다. 이처럼 안전을 위해 승인을 요구하는 폴백은 레거시 직접 변환 호출에 적용됩니다.

전체 일시 중지 및 재개 흐름은 [휴먼인더루프 (HITL)](human_in_the_loop.md)와 `examples/mcp/get_all_mcp_tools_example/main.py`를 참조하세요.

### `tool_meta_resolver`을 사용한 호출별 메타데이터 {#per-call-metadata-with-tool_meta_resolver}

MCP 서버가 `_meta`에 요청 메타데이터(예: 테넌트 ID 또는 트레이스 컨텍스트)를 요구한다면 `tool_meta_resolver`을 사용하세요. 아래 예제에서는 `Runner.run(...)`에 `dict`를 `context`으로 전달한다고 가정합니다.

```python
from agents.mcp import MCPServerStreamableHttp, MCPToolMetaContext


def resolve_meta(context: MCPToolMetaContext) -> dict[str, str] | None:
    run_context_data = context.run_context.context or {}
    tenant_id = run_context_data.get("tenant_id")
    if tenant_id is None:
        return None
    return {"tenant_id": str(tenant_id), "source": "agents-sdk"}


server = MCPServerStreamableHttp(
    name="Metadata-aware MCP",
    params={"url": "http://localhost:8000/mcp"},
    tool_meta_resolver=resolve_meta,
)
```

실행 컨텍스트가 Pydantic 모델, 데이터 클래스 또는 사용자 지정 클래스라면 대신 속성에 접근하여 테넌트 ID를 읽으세요.

### 핸드오프 시 자격 증명 {#credentials-across-handoffs}

두 에이전트가 `params["headers"]`에 고정된 `Authorization` 헤더를 설정한 `MCPServerStreamableHttp` 인스턴스를 공유하면, MCP 서버는 핸드오프 전후에 같은 자격 증명을 받습니다.

서버에서 에이전트를 구분해야 한다면 에이전트마다 별도의 `MCPServerStreamableHttp` 인스턴스를 생성하세요. 두 인스턴스에 같은 URL을 사용할 수 있습니다. 각 인스턴스에는 서버가 해당 에이전트의 것인지 확인할 수 있는 자격 증명을 부여하세요. 각 인스턴스를 해당 에이전트의 `mcp_servers` 목록에 전달하세요.

MCP 서버는 도구가 호출될 때마다 자격 증명을 검증하고 호출자가 요청한 리소스에 해당 도구를 사용할 수 있는지 확인해야 합니다. 클라이언트는 `tool_meta_resolver`을 통해 `_meta`에 임의의 에이전트 이름을 제공할 수 있습니다. 서명되지 않은 이 레이블은 로깅에만 사용하고, 이를 근거로 액세스 권한을 부여해서는 안 됩니다.

### MCP 도구 출력: 텍스트, 이미지 및 기타 콘텐츠 {#mcp-tool-outputs-text-images-and-other-content}

MCP 결과가 콘텐츠 블록을 사용하면 SDK는 텍스트 콘텐츠를 텍스트 출력으로 전달하고, 이미지 콘텐츠는 도구 출력의 이미지 유형 항목으로 변환합니다. 오디오 및 리소스 블록을 포함한 다른 유형의 MCP 콘텐츠 블록은 해당 블록을 유효한 JSON으로 직렬화한 값을 텍스트 출력으로 전달합니다. 여러 콘텐츠 블록이 포함된 응답은 출력 항목 목록으로 전달됩니다. `use_structured_content=True`가 비어 있지 않고 오류가 아닌 `structuredContent` 페이로드를 선택하면, 해당 구조화된 페이로드가 콘텐츠 블록보다 우선합니다. 구조화된 콘텐츠가 없거나 비어 있으면 콘텐츠 블록을 사용합니다.

`custom_data_extractor` 콜백에서 `context.tool_output`를 사용하면 SDK가 선택한 결과를 확인할 수 있습니다. 예를 들어 SDK가 배열 `["sale", "clearance"]`을 선택하면 이 필드에는 해당 배열이 JSON 문자열로 들어 있습니다. SDK가 콘텐츠 블록을 사용하면 이 필드에는 변환된 블록이 들어 있습니다.

`context.structured_content`에는 JSON 객체의 읽기 전용 복사본이 들어 있습니다. 배열, 스칼라 또는 값이 없는 경우에는 `None`입니다.

## 3. SSE 기반 HTTP MCP 서버 {#3-http-with-sse-mcp-servers}

!!! warning

    MCP 프로젝트에서는 서버 전송 이벤트(SSE) 전송 방식의 사용을 중단하도록 권장합니다. 새 통합에는 Streamable HTTP 또는 stdio를 우선 사용하고, SSE는 레거시 서버에만 사용하세요.

MCP 서버가 SSE 기반 HTTP 전송 방식을 구현한다면 [`MCPServerSse`][agents.mcp.server.MCPServerSse]를 인스턴스화하세요. 전송 방식을 제외하면 API는 Streamable HTTP 서버와 동일합니다.

```python
from agents import Agent, Runner
from agents.model_settings import ModelSettings
from agents.mcp import MCPServerSse

workspace_id = "demo-workspace"

async with MCPServerSse(
    name="SSE Python Server",
    params={
        "url": "http://localhost:8000/sse",
        "headers": {"X-Workspace": workspace_id},
    },
    cache_tools_list=True,
) as server:
    agent = Agent(
        name="Assistant",
        mcp_servers=[server],
        model_settings=ModelSettings(tool_choice="required"),
    )
    result = await Runner.run(agent, "What's the weather in Tokyo?")
    print(result.final_output)
```

## 4. stdio MCP 서버 {#4-stdio-mcp-servers}

로컬 하위 프로세스로 실행되는 MCP 서버에는 [`MCPServerStdio`][agents.mcp.server.MCPServerStdio]를 사용하세요. SDK는 프로세스를 시작하고 파이프를 열린 상태로 유지하다가 컨텍스트 관리자를 종료할 때 자동으로 닫습니다. 이 옵션은 개념을 빠르게 검증하거나 서버가 명령줄 진입점만 제공하는 경우에 유용합니다.

```python
from pathlib import Path
from agents import Agent, Runner
from agents.mcp import MCPServerStdio

current_dir = Path(__file__).parent
samples_dir = current_dir / "sample_files"

async with MCPServerStdio(
    name="Filesystem Server via npx",
    params={
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-filesystem", str(samples_dir)],
    },
    client_session_timeout_seconds=30,
) as server:
    agent = Agent(
        name="Assistant",
        instructions="Use the files in the sample directory to answer questions.",
        mcp_servers=[server],
    )
    result = await Runner.run(agent, "List the files available to you.")
    print(result.final_output)
```

!!! tip "패키지 러너의 콜드 스타트"

    `npx -y` 및 `uvx`와 같은 패키지 러너는 MCP 서버를 시작하기 전에 패키지를 다운로드할 수 있습니다. 연결 설정 중에 다운로드하느라 시간이 걸리지 않도록 패키지를 미리 설치하세요.

    예제에서는 초기화와 이후 세션 요청에 더 많은 시간을 허용하도록 `client_session_timeout_seconds`을 늘립니다. MCP Python SDK v1에서는 이 설정으로 초기화 중 패키지를 다운로드할 시간도 확보할 수 있습니다. MCP Python SDK v2에서는 첫 `server/discover` 요청에 별도의 시간 제한이 적용되며, 이 설정으로는 해당 시간 제한을 변경할 수 없습니다. v2에서 콜드 스타트가 느리다면 패키지를 미리 설치하세요. 세션 시간 제한을 늘리는 것만으로는 연결 설정의 모든 단계에 적용되는 시간 제한을 조정할 수 없습니다.

## 5. MCP 서버 관리자 {#5-mcp-server-manager}

MCP 서버가 여러 개라면 `MCPServerManager`를 사용하여 먼저 서버에 연결하고, 연결에 성공한 서버만 에이전트에 노출하세요. 생성자 옵션과 재연결 동작은 [MCPServerManager API 레퍼런스](ref/mcp/manager.md)를 참조하세요.

```python
from agents import Agent, Runner
from agents.mcp import MCPServerManager, MCPServerStreamableHttp

servers = [
    MCPServerStreamableHttp(name="calendar", params={"url": "http://localhost:8000/mcp"}),
    MCPServerStreamableHttp(name="docs", params={"url": "http://localhost:8001/mcp"}),
]

async with MCPServerManager(servers) as manager:
    agent = Agent(
        name="Assistant",
        instructions="Use MCP tools when they help.",
        mcp_servers=manager.active_servers,
    )
    result = await Runner.run(agent, "Which MCP tools are available?")
    print(result.final_output)
```

주요 동작:

- `drop_failed_servers=True`가 기본값으로 설정되어 있으면 `active_servers`에는 연결에 성공한 서버만 포함됩니다.
- 입력 이터러블에 같은 서버 객체가 여러 번 포함되어 있어도 관리자는 그 서버를 한 번만 관리합니다. `all_servers`와 `active_servers`에는 해당 서버의 항목이 하나씩만 포함되며, 해당 서버의 연결과 정리도 각각 한 번만 실행됩니다.
- 실패는 `failed_servers`과 `errors`에서 추적합니다.
- 첫 번째 연결 실패 시 오류를 발생시키려면 `strict=True`를 설정하세요.
- 연결에 실패한 서버만 다시 시도하려면 `reconnect(failed_only=True)`을 호출하고, 모든 서버를 다시 시작하려면 `reconnect(failed_only=False)`을 호출하세요.
- `connect_all()`, `reconnect()`, `cleanup_all()` 호출은 순차적으로 처리됩니다. 수명 주기 작업이 이미 실행 중이면 다른 작업은 같은 서버를 동시에 연결하거나 정리하지 않고 진행 중인 작업이 완료될 때까지 기다립니다.
- `connect_timeout_seconds`, `cleanup_timeout_seconds`, `connect_in_parallel`을 설정하여 수명 주기 동작을 조정할 수 있습니다. 두 수명 주기 시간 제한의 기본값은 모두 10초입니다. 초 단위의 양의 유한 값 또는 시간 제한을 비활성화하는 `None`을 허용하며, 객체 생성 시와 값을 할당할 때 모두 유효성을 검사합니다. 0을 지정하면 즉시 기한에 도달하므로 허용되지 않습니다.

## 공통 서버 기능 {#common-server-capabilities}

아래 섹션의 내용은 모든 MCP 서버 전송 방식에 적용됩니다. 구체적으로 제공되는 API는 서버 클래스에 따라 달라집니다.

## 도구 필터링 {#tool-filtering}

각 MCP 서버는 에이전트에 필요한 함수만 노출할 수 있도록 도구 필터를 지원합니다. 필터링은 인스턴스를 생성할 때 구성하거나 실행마다 동적으로 적용할 수 있습니다.

### 정적 도구 필터링 {#static-tool-filtering}

[`create_static_tool_filter`][agents.mcp.create_static_tool_filter]를 사용하여 간단한 허용 목록과 차단 목록을 구성하세요.

```python
from pathlib import Path

from agents.mcp import MCPServerStdio, create_static_tool_filter

samples_dir = Path("/path/to/files")

filesystem_server = MCPServerStdio(
    params={
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-filesystem", str(samples_dir)],
    },
    tool_filter=create_static_tool_filter(allowed_tool_names=["read_file", "write_file"]),
)
```

`allowed_tool_names`과 `blocked_tool_names`을 모두 제공하면 SDK는 허용 목록을 먼저 적용한 다음 남은 도구 집합에서 차단된 도구를 제거합니다.

### 동적 도구 필터링 {#dynamic-tool-filtering}

더 복잡한 로직이 필요하면 [`ToolFilterContext`][agents.mcp.ToolFilterContext]를 받는 호출 가능 객체를 전달하세요. 이 객체는 동기 또는 비동기 방식으로 구현할 수 있으며 도구를 노출해야 할 때 `True`을 반환합니다.

```python
from pathlib import Path

from agents.mcp import MCPServerStdio, ToolFilterContext

samples_dir = Path("/path/to/files")


async def context_aware_filter(context: ToolFilterContext, tool) -> bool:
    if context.agent.name == "Code Reviewer" and tool.name.startswith("danger_"):
        return False
    return True


async with MCPServerStdio(
    params={
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-filesystem", str(samples_dir)],
    },
    tool_filter=context_aware_filter,
) as server:
    ...
```

필터 컨텍스트는 현재 `run_context`, 도구를 요청하는 `agent`, 그리고 `server_name`을 제공합니다.

## 도구 가드레일 {#tool-guardrails}

로컬 MCP 서버 클래스는 `tool_input_guardrails`과 `tool_output_guardrails`을 받습니다. SDK는 서버 전체에 적용되는 이 가드레일을 필터링 후 남은 모든 MCP 도구에 연결합니다. 입력 가드레일은 MCP 서버 호출을 차단하고 대체 콘텐츠를 제공할 수 있습니다. 출력 가드레일은 SDK가 변환된 MCP 결과를 모델에 다시 보내기 전에 해당 결과를 검사합니다. 이 가드레일은 [도구 가드레일](guardrails.md#tool-guardrails)에 설명된 것과 동일한 함수 도구 실행 파이프라인, 승인 순서, 결과 추적 및 트립와이어 예외를 사용합니다.

```python
import json

from agents import ToolGuardrailFunctionOutput
from agents.decorators import tool_input_guardrail
from agents.mcp import MCPServerStdio


@tool_input_guardrail
def block_secret_arguments(data):
    arguments = json.loads(data.context.tool_arguments or "{}")
    if "secret" in arguments:
        return ToolGuardrailFunctionOutput.reject_content(
            "Remove secrets before calling this MCP tool."
        )
    return ToolGuardrailFunctionOutput.allow()


filesystem_server = MCPServerStdio(
    params={
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-filesystem", "."],
    },
    tool_input_guardrails=[block_secret_arguments],
)
```

이 구성은 `MCPServerStdio`, `MCPServerSse`, `MCPServerStreamableHttp`과 같은 로컬 MCP 서버 객체가 노출하는 도구에만 적용됩니다. Responses API가 호스티드 도구로 실행하는 [`HostedMCPTool`][agents.tool.HostedMCPTool]에는 클라이언트 측 도구 가드레일을 추가하지 않습니다.

## 프롬프트 {#prompts}

MCP 서버는 에이전트 지침을 동적으로 생성하는 프롬프트도 제공할 수 있습니다. 프롬프트를 지원하는 서버는 두 가지
메서드를 제공합니다.

- `list_prompts()`은 사용 가능한 프롬프트 템플릿을 나열합니다.
- `get_prompt(name, arguments)`는 구체적인 프롬프트를 가져오며, 필요한 경우 매개변수를 전달할 수 있습니다.

```python
from agents import Agent

prompt_result = await server.get_prompt(
    "generate_code_review_instructions",
    {"focus": "security vulnerabilities", "language": "python"},
)
instructions = prompt_result.messages[0].content.text

agent = Agent(
    name="Code Reviewer",
    instructions=instructions,
    mcp_servers=[server],
)
```

## 페이지네이션 {#pagination}

기본 제공 로컬 MCP 서버 클래스는 도구와 프롬프트를 나열할 때 `nextCursor`를 자동으로 따라갑니다. `list_tools()`은 필터를 적용하거나 캐시를 채우기 전에 전체 도구 목록을 수집하며, `list_prompts()`은 `nextCursor=None`을 포함하는 하나의 통합 결과를 반환합니다. 후속 페이지를 가져오지 못하거나 서버가 동일한 커서를 반복해서 반환하면, 작업은 부분 결과를 노출하거나 캐시하지 않고 오류를 발생시킵니다.

리소스는 여전히 페이지를 명시적으로 요청해야 합니다. 다음 페이지를 가져오려면 `list_resources()` 또는 `list_resource_templates()`이 반환한 `nextCursor`를 `cursor` 인수로 다시 전달하세요.

## 캐싱 {#caching}

에이전트가 실행될 때마다 각 MCP 서버에서 `list_tools()`을 호출합니다. 원격 서버는 눈에 띄는 지연을 유발할 수 있으므로 모든 MCP 서버 클래스는 `cache_tools_list` 옵션을 제공합니다. 도구 정의가 자주 바뀌지 않는다고 확신할 때만 `True`로 설정하세요. 나중에 목록을 강제로 갱신하려면 서버 인스턴스에서 `invalidate_tools_cache()`을 호출하세요.

`cache_tools_list=False`에서도 `call_tool()`은 마지막 도구 목록을 사용하여 필수 인수를 확인할 수 있습니다. 같은 서버 인스턴스를 다시 연결하는 경우, `server.call_tool()`을 직접 호출하기 전에 `await server.list_tools()`를 실행하세요. 동적 도구 필터를 사용하는 경우에는 `run_context`과 `agent`를 `list_tools()`에 전달하세요.

캐싱이 활성화되어 있으면 각 `list_tools()` 결과에는 중첩된 입력 스키마를 포함한 캐시된 도구 정의의 독립적인 복사본이 들어 있습니다. 동적 도구 필터 콜백도 독립적인 복사본을 검사합니다. 따라서 반환된 도구나 필터에 전달된 도구를 수정해도 서버의 캐시된 스키마나 이후 `list_tools()` 결과는 바뀌지 않습니다.

## 트레이싱 {#tracing}

[트레이싱](./tracing.md)은 다음을 포함한 MCP 활동을 자동으로 기록합니다.

1. 도구를 나열하기 위해 MCP 서버에 보내는 호출
2. 도구 호출에 포함된 MCP 관련 정보

![MCP 트레이싱 스크린샷](../assets/images/mcp-tracing.jpg)

## 추가 자료 {#further-reading}

- [Model Context Protocol](https://modelcontextprotocol.io/) – 사양 및 설계 가이드
- [examples/mcp](https://github.com/openai/openai-agents-python/tree/main/examples/mcp) – 실행 가능한 stdio, SSE 및 Streamable HTTP 예제 코드
- [examples/hosted_mcp](https://github.com/openai/openai-agents-python/tree/main/examples/hosted_mcp) – 승인과 커넥터를 포함한 호스티드 MCP 전체 예제 코드