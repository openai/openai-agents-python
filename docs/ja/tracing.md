---
search:
  exclude: true
---
# トレーシング

Agents SDK にはトレーシング機能が組み込まれており、エージェントの実行中に発生する LLM による生成、ツール呼び出し、ハンドオフ、ガードレール、さらにはカスタムイベントまで、包括的に記録します。[トレースダッシュボード](https://platform.openai.com/traces) では、開発時にも本番環境でも、ワークフローのデバッグ、可視化、監視ができます。

!!!note

    トレーシングはデフォルトで有効です。無効にする一般的な方法は 3 つあります。

    1. 環境変数 `OPENAI_AGENTS_DISABLE_TRACING=1` を設定して、トレーシングをグローバルに無効にします
    2. コード内で [`set_tracing_disabled(True)`][agents.set_tracing_disabled] を使って、トレーシングをグローバルに無効にします
    3. [`agents.run.RunConfig.tracing_disabled`][] を `True` に設定して、1 回の実行に限りトレーシングを無効にします

***ゼロデータ保持 (ZDR) ポリシーのもとで OpenAI の API を利用している組織では、トレーシングを利用できません。***

## トレースとスパン {#traces-and-spans}

- **トレース** は、「ワークフロー」全体にわたる 1 つの処理を表します。トレースはスパンで構成され、次のプロパティを持ちます。
    - `workflow_name`: 論理的なワークフローまたはアプリの名前です。たとえば、「コード生成」や「カスタマーサービス」です。
    - `trace_id`: トレースの一意な ID です。指定しない場合は自動的に生成されます。形式は `trace_<32_alphanumeric>` である必要があります。
    - `group_id`: 同じ会話に属する複数のトレースを関連付けるためのオプションのグループ ID です。たとえば、チャットスレッド ID を使用できます。
    - `disabled`: True の場合、トレースは記録されません。
    - `metadata`: トレースのオプションのメタデータです。
- **スパン** は、開始時刻と終了時刻のある処理を表します。スパンには次のプロパティがあります。
    - `started_at` と `ended_at` のタイムスタンプです。
    - `trace_id` は、スパンが属するトレースを示します。
    - `parent_id` は、このスパンの親スパンがある場合に、その親スパンを指します。
    - `span_data` は、スパンに関する情報です。たとえば、`AgentSpanData` にはエージェントに関する情報が、`GenerationSpanData` には LLM による生成に関する情報が含まれます。

## デフォルトのトレーシング {#default-tracing}

デフォルトでは、SDK は次の処理をトレースします。

- `Runner.{run, run_sync, run_streamed}()` 全体は `trace()` で囲まれます。
- ランナーの呼び出しごとに `task_span()` で囲まれます。
- モデルのターンごとに `turn_span()` で囲まれます。
- エージェントが実行されるたびに `agent_span()` で囲まれます。
- LLM による生成は `generation_span()` で囲まれます。
- 関数ツールの呼び出しはそれぞれ `function_span()` で囲まれます。
- ガードレールは `guardrail_span()` で囲まれます。
- ハンドオフは `handoff_span()` で囲まれます。
- 音声入力 (音声からテキストへの変換) は `transcription_span()` で囲まれます。
- 音声出力 (テキストから音声への変換) は `speech_span()` で囲まれます。
- SDK は、関連する音声スパンを `speech_group_span()` の子スパンとしてまとめることがあります。

デフォルトのトレース名は、文字列 `Agent workflow` です。`trace` を使ってこの名前を指定できます。または、[`RunConfig`][agents.run.RunConfig] で名前やその他のプロパティを設定できます。

階層をよりコンパクトにしたい場合は、その実行の自動タスクスパンと自動ターンスパンを無効にします。エージェント、生成、関数、ガードレール、ハンドオフ、カスタムの各スパンは引き続き記録されます。

```python
from agents import RunConfig, Runner

result = await Runner.run(
    agent,
    "Hello",
    run_config=RunConfig(tracing={"include_task_and_turn_spans": False}),
)
```

また、[カスタムトレーシングプロセッサー](#custom-tracing-processors) を設定して、既定の送信先の代わりに、または追加の送信先として、トレースを別の場所に送信できます。

## 長時間稼働するワーカーと即時エクスポート {#long-running-workers-and-immediate-exports}

デフォルトの [`BatchTraceProcessor`][agents.tracing.processors.BatchTraceProcessor] は、トレースを開始時に、各スパンを終了時にキューへ追加します。数秒ごとにバッチをエクスポートしますが、キューがサイズのしきい値に達すると、その時点でエクスポートします。また、プロセスの正常終了時にも最後のエクスポートを試みます。最後のスパンが届く前に、トレースが [トレースダッシュボード](https://platform.openai.com/traces) に表示されることがあります。

長時間稼働するワーカーでは、通常はバックグラウンドでのエクスポートに任せることができます。ジョブの終了時にバッファー内のデータを送信するには、`trace()` ブロックを抜けた後で [`flush_traces()`][agents.tracing.flush_traces] を呼び出します。エージェントの実行中にフラッシュすると、まだ終了していないスパンは後続のバッチに送られます。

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

デフォルトのプロセッサーでは、`flush_traces()` はエクスポートの試行が完了するまでブロックします。エクスポーターがすべての再試行に失敗すると、エラーをログに記録し、バッチを破棄します。送信に失敗しても、呼び出し自体は正常に戻ることがあります。

スパンが見つからない場合は、エクスポートエラーやキューの満杯を示すメッセージが SDK のログにないか確認してください。`/v1/traces/ingest` から HTTP `204 No Content` レスポンスが返った場合、そのバッチはサービスに受理されています。ダッシュボードに表示されるまでには、さらに時間がかかることがあります。ツールが正常に実行されたかどうかは、[ツールの実行結果](results.md#input-next-turn-history-and-new-items) または実行時に発生した例外を確認してください。

トレーシングを無効にすると、デフォルトのプロバイダーは新しいトレースやスパンを作成しなくなりますが、そのプロセッサーがすでにバッファーに格納したデータは破棄されません。`set_tracing_disabled(True)` または `OPENAI_AGENTS_DISABLE_TRACING=1` でトレーシングを無効にした後も、[`flush_traces()`][agents.tracing.flush_traces] でバッファー内のデータを引き続きフラッシュできます。

## 複数の実行をまとめるトレース {#higher-level-traces}

`run()` の複数の呼び出しを、1 つのトレースにまとめたい場合があります。その場合は、コード全体を `trace()` で囲みます。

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

1. `Runner.run` の 2 つの呼び出しを `with trace()` で囲んでいるため、実行ごとに別々のトレースが作成されるのではなく、両方の実行が 1 つのトレースに含まれます。

## トレースの作成 {#creating-traces}

トレースの作成には、[`trace()`][agents.tracing.trace] 関数を使用できます。トレースは開始と終了の処理が必要です。その方法は 2 つあります。

1. **推奨**: `with trace(...) as my_trace` のように、トレースをコンテキストマネージャーとして使用します。適切なタイミングでトレースが自動的に開始・終了されます。
2. [`trace.start()`][agents.tracing.Trace.start] と [`trace.finish()`][agents.tracing.Trace.finish] を手動で呼び出すこともできます。

現在のトレースは、Python の [`contextvar`](https://docs.python.org/3/library/contextvars.html) を使って追跡されます。そのため、並行実行でも特別な設定なしで動作します。トレースを手動で開始・終了する場合は、現在のトレースを更新するために、`start()` に `mark_as_current` を、`finish()` に `reset_current` を渡してください。

## スパンの作成 {#creating-spans}

デフォルトでは、[スパンのヘルパー関数][agents.tracing.create] はアクティブなトレースにスパンを追加します。トレース内では、SDK は新しいスパンを現在のスパンの子としてネストします。現在のスパンは、Python の [`ContextVar`](https://docs.python.org/3/library/contextvars.html) を使って追跡されます。

アクティブなトレースがなく、`parent` を省略した場合、SDK は [`custom_span()`][agents.tracing.custom_span] で作成したスパンを記録しません。そのスパン内で実行すると、空のトレースが生成されることがあります。

カスタムスパンと実行の両方を記録するには、`custom_span()` を呼び出す **前に** トレースを開始してください。トレースがすでにアクティブであれば、その中でスパンを作成します。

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

この例では、実行時の [機密データの取得](#sensitive-data) を無効にしています。SDK は、カスタムスパンの名前と、`custom_span()` に渡したデータを引き続き記録します。

ランナーは、アクティブなトレースのキーを使用します。トレーシング専用のキーを使用する場合は、`tracing={"api_key": tracing_key}` を使って `trace()` に渡してください。

## 機密データ {#sensitive-data}

一部のスパンには、機密性のあるデータが含まれる場合があります。

`generation_span()` は LLM による生成の入力と出力を保存し、`function_span()` は関数呼び出しの入力と出力を保存します。これらには機密データが含まれる可能性があるため、[`RunConfig.trace_include_sensitive_data`][agents.run.RunConfig.trace_include_sensitive_data] でデータの取得を無効にできます。

承認が必要な関数ツールでは、承認待ちで一時停止したスパンは、SDK 内部の結果ラッパーをツール出力として保存しません。アプリケーションがカスタムの拒否メッセージを指定して呼び出しを拒否した場合、関数スパンは `trace_include_sensitive_data` が `True` のときに限り、そのメッセージを出力とエラーテキストの両方に保存します。設定が `False` の場合、スパンは出力を省略し、汎用のエラーテキスト `Tool execution rejected` を使用します。

同様に、音声スパンにはデフォルトで、入力音声と出力音声の Base64 エンコード済み PCM データが含まれます。[`VoicePipelineConfig.trace_include_sensitive_audio_data`][agents.voice.pipeline_config.VoicePipelineConfig.trace_include_sensitive_audio_data] を設定することで、この音声データの取得を無効にできます。

デフォルトでは、`trace_include_sensitive_data` は `True` です。アプリを実行する前に、環境変数 `OPENAI_AGENTS_TRACE_INCLUDE_SENSITIVE_DATA` を `true/1` または `false/0` に設定してエクスポートすれば、コードを変更せずにデフォルト値を設定できます。

`trace_include_sensitive_data` が `False` の場合、Responses モデルのスパンにはリクエストの入力とレスポンスの出力が含まれません。OpenAI の公式エンドポイントへの呼び出しでは、Responses API の `response_id` が関連付け用のメタデータとしてスパンに引き続き含まれます。カスタムエンドポイントの場合、SDK はマスキング済みのスパンからその識別子を除外します。

## カスタムトレーシングプロセッサー {#custom-tracing-processors}

トレーシングのアーキテクチャの概要は次のとおりです。

- 初期化時に、トレースの作成を担うグローバルな [`TraceProvider`][agents.tracing.provider.TraceProvider] を作成します。
- `TraceProvider` に [`BatchTraceProcessor`][agents.tracing.processors.BatchTraceProcessor] を設定します。このプロセッサーは、トレースとスパンをバッチにまとめて [`BackendSpanExporter`][agents.tracing.processors.BackendSpanExporter] に渡し、エクスポーターがそれらを OpenAI のバックエンドにバッチでエクスポートします。

トレースを別のバックエンドや追加のバックエンドに送信したり、エクスポーターの動作を変更したりするために、このデフォルト設定をカスタマイズする方法は 2 つあります。

1. [`add_trace_processor()`][agents.tracing.add_trace_processor] を使用すると、トレースとスパンが準備でき次第それらを受け取るトレースプロセッサーを **追加** できます。OpenAI のバックエンドへの送信に加えて、独自の処理を実行できます。
2. [`set_trace_processors()`][agents.tracing.set_trace_processors] を使用すると、デフォルトのプロセッサーを独自のトレースプロセッサーに **置き換える** ことができます。OpenAI のバックエンドに送信する `TracingProcessor` を含めない限り、トレースは OpenAI のバックエンドに送信されません。

### エクスポート前のマスキング {#redaction-before-export}

トレースプロセッサーはそれぞれ独立してトレースやスパンを監視します。デフォルトのプロバイダーは、あるプロセッサーのコールバックで発生した例外を捕捉し、登録されている他のプロセッサーの呼び出しを続けます。そのため、エクスポーターより先にマスキング用プロセッサーを登録しても、マスキングに失敗したときにエクスポーターがデータを受け取ることは防げません。また、`add_trace_processor()` でプロセッサーを追加しても、デフォルトの OpenAI エクスポーターは登録されたままです。

マスキングの成功をエクスポートの条件とする場合は、アプリケーションが管理する同じエクスポーター内で、マスキングと送信の両方を行ってください。`set_trace_processors()` を使用して、デフォルトのプロセッサーを、そのエクスポーターを設定した `BatchTraceProcessor` に置き換えます。エクスポーターは、シリアル化されたペイロードをコピーし、そのコピーにマスキングを適用して、マスキング済みのデータのみを送信先に渡すようにしてください。シリアル化、コピー、マスキングのいずれかに失敗した場合は、送信先を呼び出す前にバッチを破棄します。ログには定型のエラーメッセージのみを記録し、ペイロード、例外の内容、トレースバックは含めないでください。

[トレースのマスキングのコード例](https://github.com/openai/openai-agents-python/blob/main/examples/basic/trace_redaction.py) では、既存のトレーシング API を使ってこの構成を実装する方法を示しています。このコード例は、イベントのカテゴリーと、トレースやスパンの関連付けに使う ID のみをローカルコンソールに出力し、API は呼び出しません。許可リストには、名前、メタデータ、エラー、スパンデータは含まれません。呼び出し元が指定する ID には機密情報を含めないでください。機密情報が含まれる場合は、アプリケーションでその ID を安全な値に置き換えてください。この診断出力は、OpenAI のトレーシングデータ取り込み用スキーマには準拠していません。バックエンドへデータを送信するアプリケーションでは、そのバックエンドに対応するマスキングポリシーと送信先を用意する必要があります。

マスキング処理と送信先は、信頼できるアプリケーションコードであることが前提です。どちらも、元のデータを独自にログへ記録したり送信したりしてはいけません。バッチプロセッサーは、バックグラウンドでのエクスポート時、明示的なフラッシュ時、またはシャットダウン時にエクスポーターを呼び出すことがあるため、コールバックはこれらのどの実行コンテキストでも安全に動作する必要があります。失敗したバッチは破棄されますが、後続のバッチは引き続きエクスポートできます。プロセッサーの置き換えが適用されるのは、それ以降のコールバックです。以前に登録されていたプロセッサーがすでにバッファーに格納したデータは消去されません。置き換えは、トレースの作成やエージェントの実行より前に設定してください。


## OpenAI 以外のモデルでのトレーシング {#tracing-with-non-openai-models}

OpenAI 以外のモデルを使用する場合も、トレーシングを無効にせずに、トレーシング用エクスポーターに OpenAI API キーを渡せば、OpenAI のトレースダッシュボードでトレーシングを無料で利用できます。アダプターの選択と設定に関する注意事項は、モデルガイドの [サードパーティー製アダプター](models/index.md#third-party-adapters) を参照してください。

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

1 回の実行に限って別のトレーシング用キーが必要な場合は、グローバルなエクスポーターの設定を変更する代わりに、`RunConfig` でキーを渡してください。

```python
from agents import Runner, RunConfig

await Runner.run(
    agent,
    input="Hello",
    run_config=RunConfig(tracing={"api_key": "sk-tracing-123"}),
)
```

## 補足 {#additional-notes}
- OpenAI のトレースダッシュボードでトレースを無料で確認できます。


## エコシステムの連携機能 {#ecosystem-integrations}

以下のコミュニティやベンダーによる連携機能は、OpenAI Agents SDK のトレーシング API をサポートしています。

各連携機能のサポートは、そのメンテナーが提供します。この一覧への掲載は、OpenAI による推奨やセキュリティ認証を意味するものではありません。新規掲載を申請するには、[連携機能の掲載基準](https://github.com/openai/openai-agents-python/blob/main/CONTRIBUTING.md#tracing-integration-listings) に従ってください。

### 外部トレーシングプロセッサーの一覧 {#external-tracing-processors-list}

- [Weights & Biases](https://docs.wandb.ai/weave/guides/integrations/agents/openai-agents-sdk)
- [Arize Phoenix](https://arize.com/docs/phoenix/integrations/llm-providers/openai/openai-agents-sdk-tracing)
- [Future AGI](https://docs.futureagi.com/docs/tracing/auto/openai_agents/)
- [MLflow (セルフホスト / OSS)](https://mlflow.org/docs/latest/tracing/integrations/openai-agent)
- [MLflow (Databricks ホスト版)](https://docs.databricks.com/aws/en/mlflow3/genai/tracing/integrations/openai-agent)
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