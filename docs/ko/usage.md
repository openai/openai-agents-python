---
search:
  exclude: true
---
# 사용량

SDK는 한 실행에서 이루어지는 모델 호출의 토큰 사용량을 추적합니다. `result.context_wrapper.usage`을 사용해 사용량을 모니터링하고 비용을 추정할 수 있습니다.

## 추적 항목 {#what-is-tracked}

- **requests**: LLM API 호출 횟수
- **input_tokens**: 전송한 입력 토큰의 총개수
- **output_tokens**: 수신한 출력 토큰의 총개수
- **total_tokens**: 입력 토큰과 출력 토큰의 합계
- **request_usage_entries**: 요청별 사용량 세부 내역 목록
- **details**:
  - `input_tokens_details.cached_tokens`
  - `input_tokens_details.cache_write_tokens`
  - `output_tokens_details.reasoning_tokens`

실패한 모델 턴의 사용량도 이 합계에 포함될 수 있습니다. 예를 들어 모델이 마지막 시도의 사용량을 보고한 뒤 스트리밍 턴이 `ModelBehaviorError`로 끝나면, `requests`에는 러너가 재시도한 내역도 포함됩니다. 토큰 합계에는 보고된 사용량만 포함됩니다. 사용량을 보고하지 않고 시도가 실패하면 SDK는 해당 시도에서 소비한 토큰 수를 알 수 없습니다.

`result.stream_events()`에서 연결 오류가 발생하면 실행의 사용량 합계가 불완전한 것으로 간주하세요. SDK가 마지막 요청과 해당 요청의 토큰을 합계와 `request_usage_entries`에서 누락할 수 있습니다. 앱이 해당 요청의 사용량이 담긴 `response.completed` 이벤트를 수신했더라도 이런 일이 발생할 수 있습니다.

## 실행 사용량 조회 {#accessing-usage-from-a-run}

`Runner.run(...)` 이후 `result.context_wrapper.usage`을 통해 사용량을 조회할 수 있습니다.

```python
result = await Runner.run(agent, "What's the weather in Tokyo?")
usage = result.context_wrapper.usage

print("Requests:", usage.requests)
print("Input tokens:", usage.input_tokens)
print("Output tokens:", usage.output_tokens)
print("Total tokens:", usage.total_tokens)
```

사용량은 도구 호출이나 핸드오프를 생성하는 모델 호출을 포함해, 실행 중 이루어진 모든 모델 호출에 걸쳐 집계됩니다.

[`OpenAIResponsesCompactionSession`][agents.memory.openai_responses_compaction_session.OpenAIResponsesCompactionSession]이 실행 종료 전에 대화 기록을 자동으로 압축하면, 해당 `responses.compact` 요청에서 보고된 사용량도 같은 실행의 합계에 추가됩니다. 실행 외부에서 수동으로 호출한 `run_compaction()`에는 이를 포함하는 실행 컨텍스트가 없으므로, 이전 실행에서 반환된 사용량 객체가 업데이트되지 않습니다. [OpenAI Responses 압축 세션](sessions/index.md#openai-responses-compaction-sessions)을 참조하세요.

### 서드파티 어댑터의 사용량 보고 활성화 {#enabling-usage-with-third-party-adapters}

사용량 보고 방식은 서드파티 어댑터와 제공업체 백엔드에 따라 다릅니다. 서드파티 어댑터를 통해 모델에 액세스하고 정확한 `result.context_wrapper.usage` 값이 필요한 경우 다음 사항을 확인하세요.

- `AnyLLMModel`는 업스트림 제공업체가 사용량을 반환하면 이를 자동으로 전달합니다. Chat Completions 백엔드의 응답을 스트리밍할 때는 사용량 청크를 받기 위해 `ModelSettings(include_usage=True)`이 필요할 수 있습니다.
- `LitellmModel`에서는 일부 제공업체 백엔드가 기본적으로 사용량을 보고하지 않으므로, `ModelSettings(include_usage=True)`이 필요한 경우가 많습니다.

모델 가이드의 [서드파티 어댑터](models/index.md#third-party-adapters) 섹션에서 어댑터별 참고 사항을 검토하고, 실제로 배포할 제공업체 백엔드에서 사용량이 제대로 보고되는지 확인하세요.

## 요청별 사용량 추적 {#per-request-usage-tracking}

SDK가 각 요청에서 집계한 토큰 수를 확인하려면 `request_usage_entries`를 사용하세요.

```python
result = await Runner.run(agent, "What's the weather in Tokyo?")

for i, request in enumerate(result.context_wrapper.usage.request_usage_entries):
    print(f"Request {i + 1}: {request.input_tokens} in, {request.output_tokens} out")
```

러너가 모델 요청을 재시도해 성공하면 `usage.requests`에는 앞서 실패한 시도도 포함됩니다. 사용량이 보고되지 않은 실패 시도의 경우 `usage.request_usage_entries`에 토큰이 0개로 표시됩니다. 해당 시도의 실제 토큰 수는 알 수 없습니다.

SDK는 한 [`Usage`][agents.usage.Usage] 객체를 다른 객체에 합산할 때 요청별 항목과 각 항목에 중첩된 입력 및 출력 토큰 세부 정보를 복사합니다. 이후 원본 사용량 객체를 변경해도 집계 객체의 `request_usage_entries`은 바뀌지 않으며, 집계 객체를 변경해도 원본 항목은 바뀌지 않습니다.

## 제공업체의 사용량 페이로드 보존 {#preserving-provider-usage-payloads}

Agents SDK는 제공업체가 반환한 사용량을 [`Usage`][agents.usage.Usage] 필드로 정규화하여 모델 제공업체에 관계없이 일관된 합계를 제공합니다. 애플리케이션에서 제공업체별 사용량 필드를 보존해야 하거나, 누락된 필드와 제공업체가 0으로 보고한 필드를 구분해야 하는 경우 [`ModelSettings.preserve_raw_usage`][agents.model_settings.ModelSettings.preserve_raw_usage]를 `True`으로 설정하세요.

```python
from agents import Agent, ModelSettings, Runner

agent = Agent(
    name="Assistant",
    model_settings=ModelSettings(preserve_raw_usage=True),
)
result = await Runner.run(agent, "What's the weather in Tokyo?")

for response in result.raw_responses:
    print(response.raw_usage)
```

Agents SDK는 각 [`ModelResponse.raw_usage`][agents.items.ModelResponse.raw_usage] 값에 해당 모델 호출에서 제공업체가 반환한 페이로드를 독립적인 JSON 호환 스냅샷으로 저장합니다. Agents SDK는 실행 전체에 걸쳐 `raw_usage`을 집계하지 않습니다. 보존 기능이 비활성화되어 있거나, 제공업체가 사용량 페이로드를 반환하지 않거나, 업스트림 어댑터가 어떤 필드가 있었는지에 관한 정보를 이미 버린 경우 값은 `None`로 유지됩니다.

`preserve_raw_usage`은 모델 어댑터에 도달한 사용량 페이로드만 보존하며, 제공업체에 사용량을 요청하지는 않습니다. 스트리밍을 지원하는 Chat Completions 제공업체에 사용량을 명시적으로 요청해야 하는 경우 `ModelSettings(include_usage=True)`도 설정하세요.

`LitellmModel`는 현재 스트리밍 실행과 비스트리밍 실행 모두에서 `ModelResponse.raw_usage`을 채우지 않으므로, 이 어댑터에서는 `preserve_raw_usage=True` 설정이 아무 효과가 없습니다. `LitellmModel`을 사용하는 경우 정규화된 [`Usage`][agents.usage.Usage] 필드를 계속 사용하거나, 제공업체별로 어떤 필드가 있었는지 확인해야 한다면 가공되지 않은 사용량 데이터 보존을 지원하는 어댑터를 선택하세요.

## 세션 사용 시 사용량 조회 {#accessing-usage-with-sessions}

`Session`(예: `SQLiteSession`)을 사용하면 `Runner.run(...)`를 호출할 때마다 해당 실행의 사용량이 반환됩니다. 세션은 컨텍스트를 유지하기 위해 대화 기록을 보존하지만, 사용량은 실행별로 독립적으로 집계됩니다.

```python
session = SQLiteSession("my_conversation")

first = await Runner.run(agent, "Hi!", session=session)
print(first.context_wrapper.usage.total_tokens)  # Usage for first run

second = await Runner.run(agent, "Can you elaborate?", session=session)
print(second.context_wrapper.usage.total_tokens)  # Usage for second run
```

세션은 실행 간에 대화 컨텍스트를 유지하지만, `Runner.run()` 호출이 반환하는 사용량 지표는 해당 실행에만 해당합니다. 세션에서는 이전 메시지가 각 실행에 입력으로 다시 제공될 수 있으며, 이는 이후 턴의 입력 토큰 수에 영향을 줍니다.

## RunState 체크포인트의 사용량 {#usage-in-runstate-checkpoints}

[`RunResult.to_state()`][agents.result.RunResult.to_state]는 그때까지 누적된 사용량의 독립적인 스냅샷을 생성합니다. 해당 체크포인트에서 재개한 실행은 저장된 합계로 시작하여 자체 모델 호출의 사용량을 더합니다. 재개된 실행에서 새로 집계한 사용량은 기존 `RunResult`나 같은 결과에서 생성한 다른 체크포인트에 추가되지 않습니다.

```python
first = await Runner.run(agent, "First request")
checkpoint_a = first.to_state()
checkpoint_b = first.to_state()

resumed_a = await Runner.run(agent, checkpoint_a)
resumed_b = await Runner.run(agent, checkpoint_b)

assert resumed_a.context_wrapper.usage is not first.context_wrapper.usage
assert resumed_b.context_wrapper.usage is not resumed_a.context_wrapper.usage
```

이러한 격리는 [`Usage`][agents.usage.Usage]의 `request_usage_entries` 목록에도 적용됩니다. 재개된 중첩 [`Agent.as_tool()`][agents.agent.Agent.as_tool] 실행은 최상위 실행 단위의 독립 집계에 대한 예외입니다. 중첩 실행에서 앞서 이루어진 모델 호출과 마찬가지로, 재개 후의 모델 사용량도 현재 진행 중인 바깥쪽 실행의 사용량에 합산되도록 설계되어 있습니다.

## 훅에서의 사용량 활용 {#using-usage-in-hooks}

`RunHooks`을 사용하는 경우 각 훅에 전달되는 `context` 객체에 `usage`이 포함됩니다. 이를 통해 실행 수명 주기의 주요 시점에 사용량을 기록할 수 있습니다.

```python
class MyHooks(RunHooks):
    async def on_agent_end(self, context: RunContextWrapper, agent: Agent, output: Any) -> None:
        u = context.usage
        print(f"{agent.name} → {u.requests} requests, {u.total_tokens} total tokens")
```

## API 레퍼런스 {#api-reference}

자세한 API 문서는 다음 항목을 참조하세요.

-   [`Usage`][agents.usage.Usage] - 사용량 추적 데이터 구조
-   [`RequestUsage`][agents.usage.RequestUsage] - 요청별 사용량 세부 정보
-   [`RunContextWrapper`][agents.run.RunContextWrapper] - 실행 컨텍스트에서의 사용량 조회
-   [`RunHooks`][agents.run.RunHooks] - 수명 주기 중 사용량 추적에 훅 연결