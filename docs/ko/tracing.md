---
search:
  exclude: true
---
# 트레이싱

Agents SDK에는 트레이싱 기능이 내장되어 있어 에이전트 실행 중 발생하는 LLM 생성, 도구 호출, 핸드오프, 가드레일, 커스텀 이벤트까지 종합적으로 기록합니다. [트레이스 대시보드](https://platform.openai.com/traces)에서 개발 및 프로덕션 환경의 워크플로를 디버깅하고 시각화하며 모니터링할 수 있습니다.

!!!note

    트레이싱은 기본적으로 활성화되어 있습니다. 다음 세 가지 방법으로 비활성화할 수 있습니다.

    1. 환경 변수 `OPENAI_AGENTS_DISABLE_TRACING=1`을 설정하여 트레이싱을 전역으로 비활성화할 수 있습니다.
    2. 코드에서 [`set_tracing_disabled(True)`][agents.set_tracing_disabled]을 사용하여 트레이싱을 전역으로 비활성화할 수 있습니다.
    3. [`agents.run.RunConfig.tracing_disabled`][]를 `True`으로 설정하여 단일 실행의 트레이싱을 비활성화할 수 있습니다.

***Zero Data Retention(ZDR) 정책에 따라 OpenAI API를 사용하는 조직은 트레이싱을 사용할 수 없습니다.***

## 트레이스와 스팬 {#traces-and-spans}

- **트레이스**는 '워크플로'의 처음부터 끝까지 이어지는 단일 작업을 나타냅니다. 트레이스는 여러 스팬으로 구성되며, 다음 속성을 가집니다.
    - `workflow_name`: 논리적 워크플로 또는 앱의 이름입니다. 예를 들어 '코드 생성'이나 '고객 서비스'가 있습니다.
    - `trace_id`: 트레이스의 고유 ID입니다. 지정하지 않으면 자동으로 생성됩니다. `trace_<32_alphanumeric>` 형식이어야 합니다.
    - `group_id`: 같은 대화의 여러 트레이스를 연결하는 선택적 그룹 ID입니다. 예를 들어 채팅 스레드 ID를 사용할 수 있습니다.
    - `disabled`: True이면 트레이스가 기록되지 않습니다.
    - `metadata`: 트레이스의 선택적 메타데이터입니다.
- **스팬**은 시작 시각과 종료 시각이 있는 작업을 나타냅니다. 스팬에는 다음 속성이 있습니다.
    - `started_at` 및 `ended_at` 타임스탬프
    - `trace_id`: 스팬이 속한 트레이스를 나타냅니다.
    - `parent_id`: 상위 스팬이 있는 경우 해당 스팬을 가리킵니다.
    - `span_data`: 스팬에 관한 정보입니다. 예를 들어 `AgentSpanData`에는 에이전트 정보가, `GenerationSpanData`에는 LLM 생성 정보가 들어 있습니다.

## 기본 트레이싱 {#default-tracing}

SDK는 기본적으로 다음 항목을 추적합니다.

- 전체 `Runner.{run, run_sync, run_streamed}()`을 `trace()`로 감쌉니다.
- 각 러너 호출을 `task_span()`로 감쌉니다.
- 각 모델 턴을 `turn_span()`으로 감쌉니다.
- 에이전트가 실행될 때마다 해당 실행을 `agent_span()`로 감쌉니다.
- LLM 생성을 `generation_span()`로 감쌉니다.
- 각 함수 도구 호출을 `function_span()`으로 감쌉니다.
- 가드레일을 `guardrail_span()`로 감쌉니다.
- 핸드오프를 `handoff_span()`로 감쌉니다.
- 오디오 입력(음성-텍스트 변환)을 `transcription_span()`으로 감쌉니다.
- 오디오 출력(텍스트-음성 변환)을 `speech_span()`로 감쌉니다.
- SDK는 관련 오디오 스팬을 `speech_group_span()` 아래에 배치할 수 있습니다.

기본 트레이스 이름은 문자열 리터럴 `Agent workflow`입니다. `trace`을 사용할 때 이름을 지정하거나, [`RunConfig`][agents.run.RunConfig]으로 이름과 기타 속성을 구성할 수 있습니다.

계층 구조를 더 간결하게 유지하려면 해당 실행에서 태스크 및 턴 스팬의 자동 생성을 비활성화하세요. 에이전트, 생성, 함수, 가드레일, 핸드오프 및 커스텀 스팬은 계속 기록됩니다.

```python
from agents import RunConfig, Runner

result = await Runner.run(
    agent,
    "Hello",
    run_config=RunConfig(tracing={"include_task_and_turn_spans": False}),
)
```

또한 [커스텀 트레이싱 프로세서](#custom-tracing-processors)를 설정하여 기존 대상을 대체하거나 보조 대상을 추가해 다른 곳으로 트레이스를 전송할 수 있습니다.

## 장시간 실행되는 워커와 즉시 내보내기 {#long-running-workers-and-immediate-exports}

기본 [`BatchTraceProcessor`][agents.tracing.processors.BatchTraceProcessor]는 트레이스가 시작될 때 해당 트레이스를, 각 스팬이 종료될 때 해당 스팬을 큐에 추가합니다. 몇 초마다 배치를 내보내며, 큐가 크기 임계값에 도달하면 더 일찍 내보냅니다. 프로세스가 정상적으로 종료될 때 마지막으로 내보내기를 시도합니다. 마지막 스팬이 도착하기 전에 트레이스가 [트레이스 대시보드](https://platform.openai.com/traces)에 표시될 수 있습니다.

장시간 실행되는 워커에서는 일반적으로 백그라운드 내보내기를 사용하면 됩니다. 작업이 끝날 때 버퍼에 있는 데이터를 전송하려면 `trace()` 블록을 빠져나온 후 [`flush_traces()`][agents.tracing.flush_traces]을 호출하세요. 에이전트가 아직 실행 중일 때 플러시하면 완료되지 않은 스팬은 이후 배치로 넘어갑니다.

```python
from agents import Runner, flush_traces, trace


@celery_app.task
def run_agent_task(prompt: str):
    try:
        with trace("celery_task"):
            result = Runner.run_sync(agent, prompt)
        return result.final_output
    finally:
        flush_traces()
```

```python
from fastapi import BackgroundTasks, FastAPI
from agents import Runner, flush_traces, trace

app = FastAPI()


def process_in_background(prompt: str) -> None:
    try:
        with trace("background_job"):
            Runner.run_sync(agent, prompt)
    finally:
        flush_traces()


@app.post("/run")
async def run(prompt: str, background_tasks: BackgroundTasks):
    background_tasks.add_task(process_in_background, prompt)
    return {"status": "queued"}
```

기본 프로세서에서 `flush_traces()`는 내보내기 시도가 끝날 때까지 호출을 차단합니다. 내보내기 도구가 재시도 횟수를 모두 소진하면 오류를 기록하고 배치를 삭제합니다. 전송에 실패하더라도 호출은 정상적으로 반환될 수 있습니다.

스팬이 누락되면 SDK 로그에서 내보내기 오류가 발생했는지 또는 큐가 가득 찼는지 확인하세요. `/v1/traces/ingest`에서 HTTP `204 No Content` 응답이 반환되면 서비스가 해당 배치를 수락했다는 뜻입니다. 대시보드에 표시되기까지는 시간이 더 걸릴 수 있습니다. 도구가 성공했는지 확인하려면 [도구 결과](results.md#input-next-turn-history-and-new-items) 또는 실행 중 발생한 예외를 확인하세요.

트레이싱을 비활성화하면 기본 공급자가 새 트레이스와 스팬을 생성하지 않지만, 프로세서가 이미 버퍼에 저장한 데이터는 삭제되지 않습니다. `set_tracing_disabled(True)` 또는 `OPENAI_AGENTS_DISABLE_TRACING=1`을 통해 트레이싱을 비활성화한 뒤에도 [`flush_traces()`][agents.tracing.flush_traces]은 버퍼에 남아 있는 데이터를 전송합니다.

## 상위 수준 트레이스 {#higher-level-traces}

`run()`을 여러 번 호출한 결과를 하나의 트레이스에 포함하고 싶을 수 있습니다. 이 경우 전체 코드를 `trace()`로 감싸면 됩니다.

```python
from agents import Agent, Runner, trace


async def main():
    agent = Agent(name="Joke generator", instructions="Tell funny jokes.")

    with trace("Joke workflow"):  # (1)!
        first_result = await Runner.run(agent, "Tell me a joke")
        second_result = await Runner.run(agent, f"Rate this joke: {first_result.final_output}")
        print(f"Joke: {first_result.final_output}")
        print(f"Rating: {second_result.final_output}")
```

1. `Runner.run`을 호출하는 두 코드가 `with trace()`로 감싸져 있으므로, 각 실행이 별도의 트레이스를 만드는 대신 모두 하나의 트레이스에 포함됩니다.

## 트레이스 생성 {#creating-traces}

[`trace()`][agents.tracing.trace] 함수로 트레이스를 생성할 수 있습니다. 트레이스는 시작하고 종료해야 합니다. 다음 두 가지 방법이 있습니다.

1. **권장**: 트레이스를 컨텍스트 관리자로 사용합니다. 예: `with trace(...) as my_trace`. 이렇게 하면 적절한 시점에 트레이스가 자동으로 시작되고 종료됩니다.
2. [`trace.start()`][agents.tracing.Trace.start]과 [`trace.finish()`][agents.tracing.Trace.finish]을 직접 호출할 수도 있습니다.

현재 트레이스는 Python의 [`contextvar`](https://docs.python.org/3/library/contextvars.html)로 추적됩니다. 따라서 동시 실행 환경에서도 별도 설정 없이 작동합니다. 트레이스를 직접 시작하고 종료한다면 현재 트레이스를 갱신할 수 있도록 `start()`에 `mark_as_current`을, `finish()`에 `reset_current`를 전달하세요.

## 스팬 생성 {#creating-spans}

기본적으로 [스팬 헬퍼][agents.tracing.create]는 활성 트레이스에 스팬을 추가합니다. 트레이스 안에서 SDK는 새 스팬을 현재 스팬의 하위에 배치합니다. 현재 스팬은 Python의 [`ContextVar`](https://docs.python.org/3/library/contextvars.html)로 추적합니다.

활성 트레이스가 없고 `parent`를 생략하면 SDK는 [`custom_span()`][agents.tracing.custom_span]으로 만든 스팬을 기록하지 않습니다. 해당 스팬 안에서 실행하면 빈 트레이스가 생성될 수 있습니다.

커스텀 스팬과 실행을 모두 기록하려면 `custom_span()`을 호출하기 **전에** 트레이스를 시작하세요. 이미 활성 트레이스가 있다면 해당 트레이스 안에서 스팬을 생성하세요.

```python
from agents import Agent, RunConfig, Runner, custom_span, trace


async def run_with_span(agent: Agent, prompt: str):
    with trace("Support workflow"):
        with custom_span("Answer question"):
            return await Runner.run(
                agent,
                prompt,
                run_config=RunConfig(trace_include_sensitive_data=False),
            )
```

이 예제에서는 해당 실행의 [민감한 데이터 수집](#sensitive-data)을 비활성화합니다. SDK는 커스텀 스팬의 이름과 `custom_span()`에 전달하는 데이터를 계속 기록합니다.

러너는 활성 트레이스의 키를 사용합니다. 별도의 트레이싱 키를 사용하는 경우 `tracing={"api_key": tracing_key}`을 통해 `trace()`에 전달하세요.

## 민감한 데이터 {#sensitive-data}

일부 스팬은 민감할 수 있는 데이터를 수집합니다.

`generation_span()`에는 LLM 생성의 입력과 출력이, `function_span()`에는 함수 호출의 입력과 출력이 저장됩니다. 여기에 민감한 데이터가 포함될 수 있으므로 [`RunConfig.trace_include_sensitive_data`][agents.run.RunConfig.trace_include_sensitive_data]을 통해 해당 데이터 수집을 비활성화할 수 있습니다.

승인이 필요한 함수 도구의 경우, 승인을 기다리며 일시 중지되는 스팬에는 SDK 내부의 결과 래퍼가 도구 출력으로 저장되지 않습니다. 애플리케이션이 커스텀 거부 메시지와 함께 호출을 거부하면, `trace_include_sensitive_data`가 `True`일 때만 함수 스팬이 해당 메시지를 출력과 오류 텍스트로 저장합니다. 설정값이 `False`이면 스팬에서 출력을 생략하고 일반 오류 텍스트 `Tool execution rejected`을 사용합니다.

마찬가지로 오디오 스팬에는 기본적으로 입력 및 출력 오디오의 Base64 인코딩 PCM 데이터가 포함됩니다. [`VoicePipelineConfig.trace_include_sensitive_audio_data`][agents.voice.pipeline_config.VoicePipelineConfig.trace_include_sensitive_audio_data]을 구성하여 이 오디오 데이터 수집을 비활성화할 수 있습니다.

기본적으로 `trace_include_sensitive_data`는 `True`입니다. 앱을 실행하기 전에 환경 변수 `OPENAI_AGENTS_TRACE_INCLUDE_SENSITIVE_DATA`을 `true/1` 또는 `false/0`으로 설정하여 내보내면 코드 변경 없이 기본값을 지정할 수 있습니다.

`trace_include_sensitive_data`가 `False`이면 Responses 모델 스팬에서 요청 입력과 응답 출력을 생략합니다. 공식 OpenAI 엔드포인트를 호출할 때는 스팬에 Responses API의 `response_id`이 상관관계 메타데이터로 계속 포함됩니다. 커스텀 엔드포인트의 경우 SDK는 민감한 데이터를 제거한 스팬에서 해당 식별자를 생략합니다.

## 커스텀 트레이싱 프로세서 {#custom-tracing-processors}

트레이싱의 전체 아키텍처는 다음과 같습니다.

- 초기화 시 트레이스 생성을 담당하는 전역 [`TraceProvider`][agents.tracing.provider.TraceProvider]를 생성합니다.
- `TraceProvider`에 [`BatchTraceProcessor`][agents.tracing.processors.BatchTraceProcessor]를 구성합니다. 이 프로세서는 트레이스와 스팬을 배치로 [`BackendSpanExporter`][agents.tracing.processors.BackendSpanExporter]에 전달하고, 이 내보내기 도구는 트레이스와 스팬을 배치 단위로 OpenAI 백엔드에 내보냅니다.

트레이스를 다른 백엔드나 추가 백엔드로 전송하거나 내보내기 동작을 변경하려면 다음 두 가지 방법으로 기본 구성을 변경할 수 있습니다.

1. [`add_trace_processor()`][agents.tracing.add_trace_processor]을 사용하면 트레이스와 스팬이 준비되는 대로 수신하는 **추가** 트레이스 프로세서를 등록할 수 있습니다. 이렇게 하면 OpenAI 백엔드로 전송하는 동시에 자체 처리를 수행할 수 있습니다.
2. [`set_trace_processors()`][agents.tracing.set_trace_processors]를 사용하면 기본 프로세서를 자체 트레이스 프로세서로 **교체**할 수 있습니다. 이 경우 OpenAI 백엔드로 전송하는 `TracingProcessor`을 포함하지 않으면 해당 백엔드로 트레이스가 전송되지 않습니다.

### 내보내기 전 민감한 데이터 제거 {#redaction-before-export}

트레이스 프로세서는 서로 독립적으로 이벤트를 관찰합니다. 기본 공급자는 프로세서의 콜백에서 발생한 예외를 처리하고 등록된 다른 프로세서를 계속 호출합니다. 따라서 데이터를 제거하는 프로세서를 내보내기 도구보다 먼저 등록해도, 제거에 실패하면 내보내기 도구가 데이터를 받는 것을 막을 수 없습니다. `add_trace_processor()`로 프로세서를 추가해도 기본 OpenAI 내보내기 도구는 등록된 상태로 유지됩니다.

민감한 데이터 제거에 성공한 경우에만 내보내려면, 애플리케이션이 관리하는 동일한 내보내기 도구에서 데이터 제거와 전송을 모두 처리하세요. `set_trace_processors()`를 사용해 기본 프로세서를 해당 내보내기 도구로 구성된 `BatchTraceProcessor`으로 교체하세요. 내보내기 도구는 직렬화된 페이로드를 복사하고, 복사본에서 민감한 데이터를 제거한 뒤, 처리된 결과만 대상에 전달해야 합니다. 직렬화, 복사 또는 데이터 제거에 실패하면 전송 대상을 호출하기 전에 배치를 폐기하세요. 페이로드, 예외 텍스트 또는 트레이스백을 포함하지 않는 고정된 실패 메시지를 로그에 남기세요.

[트레이스의 민감한 데이터 제거 코드 예제](https://github.com/openai/openai-agents-python/blob/main/examples/basic/trace_redaction.py)는 기존 트레이싱 API로 이러한 구성을 구현하는 방법을 보여 줍니다. 이 예제는 이벤트 카테고리와 트레이스 및 스팬의 연결 ID만 로컬 콘솔에 출력하며, API를 호출하지 않습니다. 예제의 허용 목록에는 이름, 메타데이터, 오류, 스팬 데이터가 포함되지 않습니다. 호출자가 제공하는 ID에는 민감한 정보가 없어야 하며, 그렇지 않다면 애플리케이션에서 해당 ID를 안전한 값으로 매핑해야 합니다. 이 진단 출력은 OpenAI 트레이싱 수집 스키마를 따르지 않습니다. 백엔드로 데이터를 전송하는 애플리케이션은 해당 백엔드와 호환되는 데이터 제거 정책과 전송 대상을 마련해야 합니다.

데이터 제거기와 전송 대상은 신뢰할 수 있는 애플리케이션 코드여야 합니다. 이들은 원본 데이터를 별도로 기록하거나 전송해서는 안 됩니다. 배치 프로세서는 백그라운드 내보내기, 명시적 플러시 또는 종료 중에 내보내기 도구를 호출할 수 있으므로, 콜백은 각 실행 컨텍스트에서 안전하게 동작해야 합니다. 실패한 배치는 폐기되지만 이후 배치는 계속 내보낼 수 있습니다. 프로세서를 교체하면 이후의 콜백에만 영향을 주며, 이전에 등록한 프로세서가 이미 버퍼에 저장한 데이터는 삭제되지 않습니다. 트레이스를 생성하거나 에이전트를 실행하기 전에 프로세서 교체를 구성하세요.


## OpenAI 이외 모델의 트레이싱 {#tracing-with-non-openai-models}

OpenAI 이외의 모델을 사용하는 경우에도 내보내기 도구에 OpenAI API 키를 제공하면 트레이싱을 비활성화하지 않고 OpenAI 트레이스 대시보드에서 무료로 트레이스를 확인할 수 있습니다. 어댑터 선택 및 설정 시 주의 사항은 모델 가이드의 [타사 어댑터](models/index.md#third-party-adapters) 섹션을 참조하세요.

```python
import os
from agents import set_tracing_export_api_key, Agent
from agents.extensions.models.any_llm_model import AnyLLMModel

tracing_api_key = os.environ["OPENAI_API_KEY"]
set_tracing_export_api_key(tracing_api_key)

model = AnyLLMModel(
    model="your-provider/your-model-name",
    api_key="your-api-key",
)

agent = Agent(
    name="Assistant",
    model=model,
)
```

단일 실행에만 다른 트레이싱 키가 필요하다면 전역 내보내기 도구를 변경하지 말고 `RunConfig`을 통해 키를 전달하세요.

```python
from agents import Runner, RunConfig

await Runner.run(
    agent,
    input="Hello",
    run_config=RunConfig(tracing={"api_key": "sk-tracing-123"}),
)
```

## 추가 참고 사항 {#additional-notes}
- OpenAI 트레이스 대시보드에서 트레이스를 무료로 확인할 수 있습니다.


## 에코시스템 통합 {#ecosystem-integrations}

다음 커뮤니티 및 공급업체 통합은 OpenAI Agents SDK의 트레이싱 API를 지원합니다.

각 통합에 대한 지원은 해당 통합의 유지관리자가 제공합니다. 이 목록에 포함되었다고 해서 OpenAI의 보증이나 보안 인증을 받은 것은 아닙니다. 새 통합의 등재를 요청하려면 [통합 등재 기준](https://github.com/openai/openai-agents-python/blob/main/CONTRIBUTING.md#tracing-integration-listings)을 따르세요.

### 외부 트레이싱 프로세서 목록 {#external-tracing-processors-list}

- [Weights & Biases](https://docs.wandb.ai/weave/guides/integrations/agents/openai-agents-sdk)
- [Arize Phoenix](https://arize.com/docs/phoenix/integrations/llm-providers/openai/openai-agents-sdk-tracing)
- [Future AGI](https://docs.futureagi.com/docs/tracing/auto/openai_agents/)
- [MLflow(자체 호스팅/OSS)](https://mlflow.org/docs/latest/tracing/integrations/openai-agent)
- [MLflow(Databricks 호스티드)](https://docs.databricks.com/aws/en/mlflow3/genai/tracing/integrations/openai-agent)
- [Braintrust](https://www.braintrust.dev/docs/integrations/agent-frameworks/openai-agents-sdk)
- [Pydantic Logfire](https://pydantic.dev/docs/logfire/integrations/llms/openai/#openai-agents)
- [AgentOps](https://docs.agentops.ai/v1/integrations/agentssdk)
- [Scorecard](https://docs.scorecard.io/features/tracing#agent-frameworks)
- [Respan](https://docs.respan.ai/docs/integrations/openai-agents-sdk)
- [LangSmith](https://docs.langchain.com/langsmith/trace-openai)
- [Maxim AI](https://www.getmaxim.ai/docs/sdk/python/integrations/openai/agents-sdk)
- [Comet Opik](https://www.comet.com/docs/opik/integrations/openai_agents)
- [Langfuse](https://langfuse.com/integrations/frameworks/openai-agents)
- [Langtrace](https://docs.langtrace.ai/supported-integrations/llm-frameworks/openai-agents-sdk)
- [Okahu-Monocle](https://github.com/monocle2ai/monocle)
- [Galileo](https://docs.galileo.ai/how-to-guides/third-party-integrations/openai-agent-integration)
- [Portkey AI](https://portkey.ai/docs/integrations/agents/openai-agents)
- [LangDB AI](https://docs.langdb.ai/getting-started/working-with-agent-frameworks/working-with-openai-agents-sdk/)
- [Agenta](https://agenta.ai/docs/observability/integrations/openai-agents)
- [PostHog](https://posthog.com/docs/ai-observability/installation/openai-agents)
- [Traccia](https://traccia.ai/docs/integrations/openai-agents/)
- [PromptLayer](https://docs.promptlayer.com/features/observability/traces/integrations#openai-agents-sdk)
- [HoneyHive](https://docs.honeyhive.ai/v2/integrations/openai-agents)
- [Asqav](https://www.asqav.com/docs/integrations#openai-agents)
- [Datadog](https://docs.datadoghq.com/llm_observability/instrumentation/auto_instrumentation/?tab=python#openai-agents)
- [Latitude](https://docs.latitude.so/telemetry/frameworks/openai-agents)
- [DProvenanceKit](https://dprovenance.dev/openai-agents/)
- [Tuning Engines](https://github.com/cerebrixos-org/tuning-engines-cli/tree/main/packages/tuning-agents#openai-agents-sdk)
- [Laminar](https://laminar.sh/docs/tracing/integrations/openai-agents-sdk)
- [Noveum](https://github.com/Noveum/noveum-trace/blob/main/docs/OPENAI_AGENTS_INTEGRATION.md)