---
search:
  exclude: true
---
# パイプラインとワークフロー

[`VoicePipeline`][agents.voice.pipeline.VoicePipeline] は、エージェントのワークフローを音声アプリに簡単に変換できるクラスです。実行するワークフローを渡すと、パイプラインが入力音声の文字起こし、発話の終了検知、適切なタイミングでのワークフローの呼び出し、ワークフローの出力の音声化を行います。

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

パイプラインを作成するときは、以下の項目を設定できます。

1. 新しい音声が文字起こしされるたびに実行されるコードを定義する [`workflow`][agents.voice.workflow.VoiceWorkflowBase]
2. 使用する [`speech-to-text`][agents.voice.model.STTModel] と [`text-to-speech`][agents.voice.model.TTSModel] のモデル
3. 以下のような項目を設定できる [`config`][agents.voice.pipeline_config.VoicePipelineConfig]
    - モデル名をモデルに対応付けるモデルプロバイダー
    - トレーシングの設定。トレーシングを無効にするかどうか、音声ファイルをアップロードするかどうか、ワークフロー名、トレース ID など
    - TTS モデルと STT モデルの設定。プロンプト、言語、使用するデータ型など

### 単一エージェントのワークフローへのアプリケーションコンテキストの受け渡し {#pass-application-context-to-a-single-agent-workflow}

音声エージェント、そのツール、またはライフサイクルフックがアプリケーションの状態や依存関係を必要とする場合は、[`SingleAgentVoiceWorkflow`][agents.voice.workflow.SingleAgentVoiceWorkflow] に `context` を渡します。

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

ワークフローは、それ以降の文字起こしターンも含め、開始するすべてのエージェント実行に同じコンテキストオブジェクトを渡します。ツールとライフサイクルフックは、[`RunContextWrapper.context`][agents.run_context.RunContextWrapper.context] を通じてそのコンテキストを受け取ります。コンテキストはアプリケーション内に保持され、モデルには送信されません。型付けとライフサイクルについては、[コンテキスト管理](../context.md)を参照してください。

### ツールの回答の直接読み上げ {#speak-a-direct-tool-answer}

[`SingleAgentVoiceWorkflow`][agents.voice.workflow.SingleAgentVoiceWorkflow] は、モデルがストリーミングで出力したテキストを音声モデルに送信します。`tool_use_behavior="stop_on_first_tool"` によってツールの結果だけで実行が終了した場合、ワークフローは音声を出力しません。モデルに返答を生成させるには、デフォルトの `"run_llm_again"` を使用してください。

モデルの 2 回目の呼び出しを省くには、[`VoiceWorkflowBase`][agents.voice.workflow.VoiceWorkflowBase] を実装し、ユーザーに聞かせたいテキストを yield します。ツールの結果には内部情報が含まれることがあるため、どの結果を読み上げるかは選んでください。

以下のワークフローは、ヘルプデスクの受付時間に関する質問に答えます。実行が終了するまで待ち、会話履歴を保存して、受付時間だけを読み上げます。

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

`openai-agents` のバージョン `0.28.0` 以降では、`VoicePipeline` のデフォルトのOpenAIプロバイダーは、テキスト読み上げに `gpt-realtime-2.1-mini` を使用します。Realtime APIを使用するには、`tts_model` を省略するか、`"gpt-realtime-2.1-mini"` に設定します。プロバイダーはテキストのセグメントごとに Realtime 接続を開きます。読み上げられる内容は、入力テキストと異なる場合があります。アプリケーションで入力と完全に同じ文言が必要な場合は、その要件を満たすカスタムの [`TTSModel`][agents.voice.model.TTSModel] を渡してください。

以前のバージョンを使用しているか、`tts_model="gpt-4o-mini-tts"` を明示的に設定している場合は、[2027 年 1 月 6 日の提供終了](https://developers.openai.com/api/docs/deprecations)までに `0.28.0` 以降にアップグレードし、古いモデルの上書き設定を削除してください。組み込みプロバイダーは、`gpt-realtime-2.1-mini` を除くすべてのモデル名に対して Speech API を使用します。

デフォルトのOpenAI音声モデルを設定するには、[`STTModelSettings`][agents.voice.model.STTModelSettings] と [`TTSModelSettings`][agents.voice.model.TTSModelSettings] を `VoicePipelineConfig` 経由で渡します。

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

入力音声がすべて揃っている場合、`STTModelSettings.language` と `prompt` は文字起こしリクエストに渡されます。[`StreamedAudioInput`][agents.voice.input.StreamedAudioInput] の場合、WebSocket セッションの設定時に、OpenAIの文字起こしセッションには `language` と `prompt` に加え、ストリーミング専用の設定 `languages` と `keywords` も渡されます。`gpt-transcribe` と `gpt-live-transcribe` は、入力で想定される言語のリスト `languages` と、音声に現れる可能性がある語句をそのまま列挙したリスト `keywords` を使用します。`languages` が設定されている場合は、`language` よりも優先されます。設定されていない場合、これら 2 つのモデルには、SDK の単一の `language` の値が、要素を 1 つだけ持つ `languages` リストとして渡されます。他の文字起こしモデルには、引き続き単数形のフィールド `language` が渡されます。API がサポートする言語コードを使用し、`prompt` には文字起こしの指示を繰り返すのではなく、録音の内容や状況を記述してください。キーワードは文字起こしのヒントであり、出力に必ず含まれるわけではありません。OpenAIの[文字起こしコンテキストガイド](https://developers.openai.com/api/docs/guides/transcription#improve-transcription-quality)を参照してください。

想定される複数の言語を切り替えながらストリーミングで文字起こしするには、ストリーミング専用のフィールドを明示的に設定します。

```python
config = VoicePipelineConfig(
    stt_settings=STTModelSettings(
        languages=["en", "es"],
        keywords=["AC-42", "Agents SDK"],
        prompt="A customer support call about product AC-42.",
    ),
)
```

`TTSModelSettings.dtype` には、ネイティブの `int16` または `float32` として解釈される NumPy の dtype 表記を指定できます。これには、`np.int16`、`np.float32`、`"int16"`、`"float32"` や、`"f4"` などのエイリアスが含まれます。それ以外の dtype やネイティブではないバイトオーダーを指定すると、パイプラインがストリーミングされた TTS 音声を変換するときに [`UserError`][agents.exceptions.UserError] が発生します。

デフォルトの Realtime モデルでは、`ash`（デフォルト）、`marin`、`cedar` などの音声を使用してください。`TTSModelSettings.speed` を設定する場合は、`0.25` から `1.5` までの範囲で値を選んでください。このモデルでは、プロバイダーは `fable`、`onyx`、`nova` を受け付けません。モデルごとに利用できるオプションについては、[音声オプション](https://developers.openai.com/api/docs/guides/text-to-speech#voice-options)を参照してください。OpenAIのカスタム音声を利用できる組織では、代わりにカスタム音声 ID を渡すことができます。

```python
config = VoicePipelineConfig(
    tts_settings=TTSModelSettings(
        voice={"id": "voice_123abc"},
    ),
)
```

カスタム音声は、利用資格のあるお客様に限り、事前にOpenAIの API で作成したうえで使用できます。利用条件、同意、作成要件については、OpenAIの[カスタム音声ガイド](https://developers.openai.com/api/docs/guides/text-to-speech#custom-voices)を参照してください。

[`OpenAIVoiceModelProvider`][agents.voice.models.openai_model_provider.OpenAIVoiceModelProvider] は、ストリーミング以外の文字起こしリクエスト、TTS リクエスト、ストリーミング STT 接続に、設定済みの `AsyncOpenAI` クライアントを使用します。ストリーミング STT の WebSocket 接続は、エンドポイント、認証情報とデフォルトのヘッダー、およびデフォルトのクエリパラメーターをそのクライアントから取得します。プロバイダーによるクライアントの管理と設定の優先順位については、[API キーとクライアント](../config.md#api-keys-and-clients)を参照してください。

## パイプラインの実行 {#running-a-pipeline}

パイプラインは [`run()`][agents.voice.pipeline.VoicePipeline.run] メソッドで実行できます。音声入力は、次の 2 つの形式で渡せます。

1. [`AudioInput`][agents.voice.input.AudioInput] は、入力音声がすべて揃っており、その音声に対する結果だけを得たい場合に使用します。録音済みの音声を使う場合や、ユーザーが話し終えたタイミングが明確なプッシュトゥトークアプリなど、発話の終了を検知する必要がない場合に便利です。
2. [`StreamedAudioInput`][agents.voice.input.StreamedAudioInput] は、ユーザーが話し終えたタイミングを検知する必要がある場合に使用します。音声チャンクを取得するたびに送信でき、音声パイプラインは「アクティビティ検知」と呼ばれる処理を通じて、適切なタイミングでエージェントのワークフローを自動的に実行します。

## 結果 {#results}

音声パイプラインの実行結果は、[`StreamedAudioResult`][agents.voice.result.StreamedAudioResult] です。このオブジェクトを使うと、イベントを発生順にストリーミングで受け取れます。[`VoiceStreamEvent`][agents.voice.events.VoiceStreamEvent] には、次のような種類があります。

1. [`VoiceStreamEventAudio`][agents.voice.events.VoiceStreamEventAudio] は、音声チャンクを含みます。
2. [`VoiceStreamEventLifecycle`][agents.voice.events.VoiceStreamEventLifecycle] は、ターンの開始や終了などのライフサイクルイベントを通知します。
3. [`VoiceStreamEventError`][agents.voice.events.VoiceStreamEventError] は、エラーイベントです。

パイプラインの処理を終了させるエラーは、アプリケーションが [`StreamedAudioResult.stream()`][agents.voice.result.StreamedAudioResult.stream] からイベントを受け取っている間に例外として発生します。それまでの処理が正常に完了していても、文字起こしセッションを閉じる処理に失敗した場合は、ストリームは無期限に待機せず、その終了処理のエラーを送出します。ターンの処理がすでに失敗しており、文字起こしセッションを閉じる処理にも失敗した場合は、ストリームは元のターンのエラーを主エラーとして保持します。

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

Agents SDKには現在、[`StreamedAudioInput`][agents.voice.input.StreamedAudioInput] の割り込みを処理する組み込み機能はありません。代わりに、ターンが検知されるたびにワークフローが個別に実行されます。アプリケーション内で割り込みを処理するには、[`VoiceStreamEventLifecycle`][agents.voice.events.VoiceStreamEventLifecycle] イベントを監視できます。`turn_started` は、新しいターンの文字起こしが完了し、処理が始まることを示します。`turn_ended` は、該当するターンの音声がすべて配信された後に発生します。たとえば、これらのイベントを使うと、モデルがターンを開始したときに話者のマイクをミュートし、そのターンの音声をアプリケーションがすべて再生し終えた後でミュートを解除できます。