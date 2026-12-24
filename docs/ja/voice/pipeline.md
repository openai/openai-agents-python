---
search:
  exclude: true
---
# パイプラインとワークフロー

[`VoicePipeline`][agents.voice.pipeline.VoicePipeline] は、エージェントを使ったワークフローを簡単に音声アプリにできるクラスです。実行するワークフローを渡すと、パイプラインは入力音声の文字起こし、発話の終了検出、適切なタイミングでのワークフローの呼び出し、ワークフローの出力の音声変換を行います。

```mermaid
graph LR
    %% Input
    A["🎤 Audio Input"]

    %% Voice Pipeline
    subgraph Voice_Pipeline [Voice Pipeline]
        direction TB
        B["Transcribe (speech-to-text)"]
        C["Your Code"]:::highlight
        D["Text-to-speech"]
        B --> C --> D
    end

    %% Output
    E["🎧 Audio Output"]

    %% Flow
    A --> Voice_Pipeline
    Voice_Pipeline --> E

    %% Custom styling
    classDef highlight fill:#ffcc66,stroke:#333,stroke-width:1px,font-weight:700;

```

## パイプラインの設定 {#configuring-a-pipeline}

パイプラインの作成時には、次の項目を設定できます。

1. 新しい音声が文字起こしされるたびに実行されるコードである [`workflow`][agents.voice.workflow.VoiceWorkflowBase]。
2. 使用する [`speech-to-text`][agents.voice.model.STTModel] および [`text-to-speech`][agents.voice.model.TTSModel] モデル。
3. 次のような項目を設定できる [`config`][agents.voice.pipeline_config.VoicePipelineConfig]。
    - モデル名をモデルに対応付けるモデルプロバイダー
    - トレーシングの設定（トレーシングの無効化、音声ファイルのアップロードの有無、ワークフロー名、トレース ID など）
    - プロンプト、言語、使用するデータ型など、TTS モデルと STT モデルの設定

### 単一エージェントのワークフローへのアプリケーションコンテキストの受け渡し {#pass-application-context-to-a-single-agent-workflow}

音声エージェント、そのツール、またはライフサイクルフックがアプリケーションの状態や依存関係を必要とする場合は、`context` を [`SingleAgentVoiceWorkflow`][agents.voice.workflow.SingleAgentVoiceWorkflow] に渡します。

```python
from dataclasses import dataclass

from agents import Agent
from agents.voice import SingleAgentVoiceWorkflow, VoicePipeline


@dataclass
class VoiceContext:
    user_id: str


agent = Agent[VoiceContext](name="Voice assistant")
workflow = SingleAgentVoiceWorkflow(
    agent,
    context=VoiceContext(user_id="user-123"),
)
pipeline = VoicePipeline(workflow=workflow)
```

ワークフローは、後続の文字起こしターンも含め、自ら開始するすべてのエージェント実行に同じコンテキストオブジェクトを渡します。ツールとライフサイクルフックは、[`RunContextWrapper.context`][agents.run_context.RunContextWrapper.context] を通じてこのオブジェクトを受け取ります。コンテキストはアプリケーション内にとどまり、モデルには送信されません。型付けとライフサイクルについては、[コンテキスト管理](../context.md)を参照してください。

### ツールの回答の直接読み上げ {#speak-a-direct-tool-answer}

[`SingleAgentVoiceWorkflow`][agents.voice.workflow.SingleAgentVoiceWorkflow] は、モデルからストリーミングされたテキストを音声モデルに送信します。`tool_use_behavior="stop_on_first_tool"` によりツールの結果だけで実行が終了する場合、ワークフローは音声を出力しません。モデルに応答を生成させるには、デフォルトの `"run_llm_again"` を使用してください。

モデルの 2 回目の呼び出しを省くには、[`VoiceWorkflowBase`][agents.voice.workflow.VoiceWorkflowBase] を実装し、ユーザーに聞かせたいテキストを yield します。ツールの結果には内部情報が含まれることもあるため、読み上げる結果は選別してください。

このワークフローは、ヘルプデスクの営業時間に関する質問に回答します。実行の完了を待ち、会話履歴を保存して、営業時間だけを読み上げます。

```python
from collections.abc import AsyncIterator

from agents import Agent, ModelSettings, Runner
from agents.decorators import tool
from agents.voice import VoicePipeline, VoiceWorkflowBase

HOURS_ANSWER = "The desk closes at six."


@tool
def lookup_hours() -> str:
    """Return the help desk hours."""
    return HOURS_ANSWER


class HoursWorkflow(VoiceWorkflowBase):
    def __init__(self):
        self.agent = Agent(
            name="Help desk",
            tools=[lookup_hours],
            model_settings=ModelSettings(tool_choice="required"),
            tool_use_behavior="stop_on_first_tool",
        )
        self.history = []

    async def run(self, transcription: str) -> AsyncIterator[str]:
        self.history.append({"role": "user", "content": transcription})
        result = await Runner.run(self.agent, self.history)
        self.history = result.to_input_list()
        if result.final_output == HOURS_ANSWER:
            yield result.final_output


pipeline = VoicePipeline(workflow=HoursWorkflow())
```

### OpenAI 音声モデルの設定 {#configure-openai-speech-models}

`openai-agents` のバージョン `0.28.0` 以降、`VoicePipeline` のデフォルトの OpenAI プロバイダーでは、テキスト読み上げに `gpt-realtime-2.1-mini` を使用します。Realtime API を使うには、`tts_model` を省略するか、`"gpt-realtime-2.1-mini"` に設定します。プロバイダーは、テキストのセグメントごとに Realtime 接続を開きます。実際に読み上げられる言葉は、入力テキストと異なることがあります。アプリケーションで一字一句同じ読み上げが必要な場合は、その要件を満たすカスタムの [`TTSModel`][agents.voice.model.TTSModel] を渡してください。

以前のバージョンを使用している場合や、`tts_model="gpt-4o-mini-tts"` を明示的に設定している場合は、[2027 年 1 月 6 日の提供終了](https://developers.openai.com/api/docs/deprecations)までに `0.28.0` 以降にアップグレードし、旧モデルの明示的な指定を削除してください。組み込みのプロバイダーは、`gpt-realtime-2.1-mini` を除くすべてのモデル名に対して Speech API を使用します。

デフォルトの OpenAI 音声モデルを設定するには、[`STTModelSettings`][agents.voice.model.STTModelSettings] と [`TTSModelSettings`][agents.voice.model.TTSModelSettings] を `VoicePipelineConfig` 経由で渡します。

```python
from agents.voice import STTModelSettings, TTSModelSettings, VoicePipeline, VoicePipelineConfig

config = VoicePipelineConfig(
    stt_settings=STTModelSettings(
        language="en",
        prompt="A customer support call about product AC-42.",
    ),
    tts_settings=TTSModelSettings(
        voice="marin",
    ),
)
pipeline = VoicePipeline(workflow=workflow, config=config)
```

入力音声がすべてそろっている場合、`STTModelSettings.language` と `prompt` は文字起こしリクエストに渡されます。[`StreamedAudioInput`][agents.voice.input.StreamedAudioInput] の場合は、WebSocket セッションの設定時に、OpenAI の文字起こしセッションにも `language` と `prompt` に加え、ストリーミング専用の設定である `languages` と `keywords` が渡されます。`gpt-transcribe` と `gpt-live-transcribe` は、入力として想定される言語のリストである `languages` と、音声にそのまま現れる可能性のある語句のリストである `keywords` を使用します。`languages` が設定されている場合は、`language` よりも優先されます。設定されていない場合、これら 2 つのモデルには、SDK の単一の `language` の値が、要素を 1 つだけ含む `languages` リストとして渡されます。他の文字起こしモデルには、引き続き単一値の `language` フィールドが渡されます。API がサポートする言語コードを使用し、`prompt` には文字起こしの指示を繰り返すのではなく、録音内容や録音時の状況を記述してください。キーワードは文字起こしのヒントであり、出力に必ず含まれるわけではありません。OpenAI の[文字起こしコンテキストガイド](https://developers.openai.com/api/docs/guides/transcription#improve-transcription-quality)を参照してください。

想定される複数の言語を切り替えられるストリーミング文字起こしを行うには、ストリーミング専用のフィールドを明示的に設定します。

```python
config = VoicePipelineConfig(
    stt_settings=STTModelSettings(
        languages=["en", "es"],
        keywords=["AC-42", "Agents SDK"],
        prompt="A customer support call about product AC-42.",
    ),
)
```

`TTSModelSettings.dtype` には、ネイティブの `int16` または `float32` として解釈される NumPy の dtype 表記を指定できます。これには、`np.int16`、`np.float32`、`"int16"`、`"float32"` や、`"f4"` などのエイリアスが含まれます。それ以外の dtype や非ネイティブのバイト順を指定すると、パイプラインがストリーミングされた TTS 音声を変換する際に [`UserError`][agents.exceptions.UserError] が発生します。

デフォルトの Realtime モデルでは、`ash`（デフォルト）、`marin`、`cedar` などの音声を使用してください。`TTSModelSettings.speed` を設定する場合は、`0.25` から `1.5` までの範囲で値を選んでください。このモデルでは、プロバイダーは `fable`、`onyx`、`nova` を受け付けません。モデルごとに利用できる音声については、[音声オプション](https://developers.openai.com/api/docs/guides/text-to-speech#voice-options)を参照してください。OpenAI のカスタム音声を利用できる組織は、代わりにカスタム音声 ID を渡すことができます。

```python
config = VoicePipelineConfig(
    tts_settings=TTSModelSettings(
        voice={"id": "voice_123abc"},
    ),
)
```

カスタム音声を利用できるのは、対象となるお客様に限られます。使用前に OpenAI API で作成する必要があります。利用資格、同意、作成に関する要件については、OpenAI の[カスタム音声ガイド](https://developers.openai.com/api/docs/guides/text-to-speech#custom-voices)を参照してください。

[`OpenAIVoiceModelProvider`][agents.voice.models.openai_model_provider.OpenAIVoiceModelProvider] は、設定された `AsyncOpenAI` クライアントを、非ストリーミングの文字起こしリクエスト、TTS リクエスト、ストリーミング STT 接続に使用します。ストリーミング STT の WebSocket 接続では、そのクライアントからエンドポイント、認証情報、デフォルトヘッダー、デフォルトのクエリパラメーターを取得します。プロバイダーの所有関係と優先順位のルールについては、[API キーとクライアント](../config.md#api-keys-and-clients)を参照してください。

## パイプラインの実行 {#running-a-pipeline}

パイプラインは [`run()`][agents.voice.pipeline.VoicePipeline.run] メソッドで実行できます。このメソッドには、次の 2 つの形式で音声を渡せます。

1. [`AudioInput`][agents.voice.input.AudioInput] は、入力音声がすべてそろっており、その結果を得るだけでよい場合に使用します。録音済みの音声や、ユーザーが話し終えたタイミングが明確なプッシュツートークアプリなど、発話の終了を検出する必要がない場合に便利です。
2. [`StreamedAudioInput`][agents.voice.input.StreamedAudioInput] は、ユーザーが話し終えたタイミングを検出する必要がある場合に使用します。音声チャンクを検出したそばから送信でき、音声パイプラインは「音声アクティビティ検出」と呼ばれる処理を通じて、適切なタイミングでエージェントのワークフローを自動実行します。

## 実行結果 {#results}

音声パイプラインの実行結果は [`StreamedAudioResult`][agents.voice.result.StreamedAudioResult] です。このオブジェクトを使うと、イベントを発生順にストリーミングで受け取れます。[`VoiceStreamEvent`][agents.voice.events.VoiceStreamEvent] には、次のような種類があります。

1. [`VoiceStreamEventAudio`][agents.voice.events.VoiceStreamEventAudio] は、音声チャンクを含みます。
2. [`VoiceStreamEventLifecycle`][agents.voice.events.VoiceStreamEventLifecycle] は、ターンの開始や終了などのライフサイクルイベントを通知します。
3. [`VoiceStreamEventError`][agents.voice.events.VoiceStreamEventError] は、エラーイベントです。

モデルがチェックポイントで一時停止すると、`SingleAgentVoiceWorkflow` は `UserError` を送出します。その時点で、ユーザーはすでに応答の一部を聞いている可能性があります。[実行を保存して再開する](../running_agents.md#resume-in-another-process)には、カスタムの [`VoiceWorkflowBase`][agents.voice.workflow.VoiceWorkflowBase] を実装してください。

パイプラインの実行を終了させるエラーは、アプリケーションが [`StreamedAudioResult.stream()`][agents.voice.result.StreamedAudioResult.stream] からイベントを受け取っている間に送出されます。実行自体は正常でも、音声の文字起こしセッションを閉じる処理に失敗した場合、ストリームは無期限に待機する代わりに、その終了処理のエラーを送出します。ターンがすでに失敗しており、文字起こしセッションを閉じる処理にも失敗した場合は、元のターンのエラーが主エラーとして保持されます。

```python
result = await pipeline.run(input)

async for event in result.stream():
    if event.type == "voice_stream_event_audio":
        # play audio
        pass
    elif event.type == "voice_stream_event_lifecycle":
        # lifecycle
        pass
    elif event.type == "voice_stream_event_error":
        # error
        pass
```

## ベストプラクティス {#best-practices}

### 割り込み {#interruptions}

Agents SDK には現在、[`StreamedAudioInput`][agents.voice.input.StreamedAudioInput] の割り込みを処理する組み込み機能がありません。代わりに、ターンが検出されるたびにワークフローが個別に実行されます。アプリケーション側で割り込みを処理するには、[`VoiceStreamEventLifecycle`][agents.voice.events.VoiceStreamEventLifecycle] イベントを監視できます。`turn_started` は、新しいターンの文字起こしが完了し、処理が始まることを示します。`turn_ended` は、該当するターンの音声がすべて送出された後に発生します。たとえば、これらのイベントを使って、モデルがターンを開始した時点で話者のマイクをミュートし、アプリケーションがそのターンの音声をすべて再生し終えた時点でミュートを解除できます。