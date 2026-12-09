---
search:
  exclude: true
---
# テスト

SDK は、エージェントワークフロー、Sandbox セッション、Realtime セッション、および Voice パイプライン向けに、決定論的でプロバイダーに依存しないテストユーティリティを提供します。これらのユーティリティはメモリ内で実行され、モデル、Sandbox プロバイダー、Realtime API へのリクエストを行わず、SDK が管理する正規化済みのやり取りを記録します。以下の実行可能なレシピでは、OpenAI API キーが設定されている場合にデフォルトのトレースプロセッサーがテストアクティビティをアップロードしないよう、各実行でトレーシングを無効にしています。

これらは、アプリケーションと SDK が管理するオーケストレーション、つまりツール実行、ハンドオフ、ガードレール、再試行、ストリーミング、セッション動作、Sandbox 機能、Realtime イベント処理、Voice パイプライン構成のテストに使用します。外部モデル、ネットワークプロトコル、Sandbox プロバイダー、またはオーディオシステムが管理する動作には、実際のプロバイダーアダプターまたは統合環境を使用してください。

## 必要なレシピ {#find-the-recipe-you-need}

| 目的 | 使用するもの | 参照先 |
| --- | --- | --- |
| 固定された最終回答の返却 | `assistant_message()` を指定した `ScriptedModel` | [固定レスポンスの返却](#return-a-fixed-response) |
| 複数ターンのツールループの実行 | `function_call()` の後にアシスタントレスポンス | [ツールワークフローのテスト](#test-a-tool-workflow) |
| 承認が必要なツールのテスト | `RunState.approve()` と `RunState.reject()` | [ツールの承認と拒否のテスト](#test-tool-approval-and-rejection) |
| リクエストに基づくレスポンスの選択 | `ModelStep.respond()` または `responder` マッピング | [リクエストに基づくレスポンスの導出](#derive-a-response-from-the-request) |
| Runner がモデルに送信した内容の検証 | `calls`、`first_call`、または `last_call` | [モデル呼び出しの確認](#inspect-model-calls) |
| ストリーミング実行のテスト | 通常のレスポンスステップ、または正確なイベント用の `ModelStep.stream()` | [ストリーミングのテスト](#test-streaming) |
| エラーまたは再試行判断のテスト | `ModelStep.raise_error()` | [モデル障害の注入](#inject-model-failures) |
| 意図しないワークフロー変更の検出 | 厳密な FIFO ステップと `assert_complete()` | [ワークフローのずれの検出](#detect-workflow-drift) |
| Sandbox を起動しない `SandboxAgent` のテスト | `scripted_sandbox_session()` と `ScriptedModel` | [Sandbox Agent ワークフローのテスト](#test-a-sandbox-agent-workflow) |
| Sandbox 呼び出しの照合または結果の導出 | Sandbox ステップの `match` または `responder` | [Sandbox ステップの設定](#configure-sandbox-steps) |
| 接続を開かない Realtime セッションのテスト | `ScriptedRealtimeModel` と `RealtimeStep` | [Realtime セッションのテスト](#test-a-realtime-session) |
| Realtime ツールワークフローのテスト | `RealtimeModelToolCallEvent` を発行し、ツール出力を期待 | [Realtime ツールワークフローのテスト](#test-a-realtime-tool-workflow) |
| 静的またはストリーミング Voice パイプラインのテスト | `ScriptedSTTModel`、`ScriptedTTSModel`、およびスクリプト化された、または実際のワークフロー | [Voice パイプラインのテスト](#test-a-voice-pipeline) |
| プロバイダーのシリアライズまたはワイヤーペイロードのテスト | 制御されたネットワークトランスポートを使用する実際のプロバイダーアダプター | [適切な境界の選択](#choose-the-correct-boundary) |

## インポート {#imports}

テスト API は、置き換えるランタイム境界と同じ場所にあります。

| 境界 | インポートパス |
| --- | --- |
| エージェントモデルと Sandbox ワークフロー | `agents.testing` |
| Realtime モデルトランスポート | `agents.realtime.testing` |
| Voice の STT、TTS、およびワークフローコンポーネント | `agents.voice.testing` |

テスト用シンボルは、意図的にトップレベルの `agents` インポートには含まれていません。

## エージェントワークフローのレシピ {#agent-workflow-recipes}

### 固定レスポンスの返却 {#return-a-fixed-response}

想定されるモデル呼び出しごとに、正規化済み出力項目のシーケンスを 1 つ渡します。出力シーケンスの省略記法には、1 回のリクエスト用の決定論的なレスポンス ID と使用量が設定されます。

```python
import pytest

from agents import Agent, RunConfig, Runner
from agents.testing import ScriptedModel, assistant_message


@pytest.mark.asyncio
async def test_fixed_response() -> None:
    model = ScriptedModel([[assistant_message("Paris is the capital of France.")]])
    agent = Agent(name="Geography assistant", model=model)

    result = await Runner.run(
        agent,
        "What is the capital of France?",
        run_config=RunConfig(tracing_disabled=True),
    )

    assert result.final_output == "Paris is the capital of France."
    assert len(model.calls) == 1
    model.assert_complete()
```

決定論的なワークフローテストの最後に `model.assert_complete()` を実行してください。これにより、設定されたすべてのステップを消費する前にワークフローが停止したケースを検出できます。

### ツールワークフローのテスト {#test-a-tool-workflow}

ツールを呼び出すモデルレスポンスを 1 つ、その後に最終回答を生成するレスポンスを 1 つスクリプト化します。これらのモデル呼び出しの間では、実際の SDK ツールパイプラインが実行されます。

```python
import pytest

from agents import Agent, RunConfig, Runner
from agents.decorators import tool
from agents.testing import ScriptedModel, assistant_message, function_call


@tool
def get_weather(city: str) -> str:
    """Return the weather for a city."""
    return f"{city}: sunny"


@pytest.mark.asyncio
async def test_tool_workflow() -> None:
    model = ScriptedModel(
        [
            [function_call("get_weather", {"city": "Tokyo"}, call_id="call_1")],
            [assistant_message("It is sunny in Tokyo.")],
        ]
    )
    agent = Agent(name="Weather assistant", model=model, tools=[get_weather])

    result = await Runner.run(
        agent,
        "What is the weather in Tokyo?",
        run_config=RunConfig(tracing_disabled=True),
    )

    assert result.final_output == "It is sunny in Tokyo."
    assert len(model.calls) == 2
    assert model.last_call is not None
    assert any(item.get("type") == "function_call_output" for item in model.last_call.input)
    model.assert_complete()
```

このパターンでは、ツール入力の検証、実行、結果変換、フック、ガードレール、および次のモデルターンを扱えます。Python 関数を直接呼び出すと、これらの SDK 動作が省略されます。

### ツールの承認と拒否のテスト {#test-tool-approval-and-rejection}

`needs_approval=True` が設定されたツールから返金を要求するには、`ScriptedModel` を使用します。実際に返金を行う代わりに、ツールが注文 ID をリストへ記録するようにします。実行を再開するまではリストが空のままであり、承認された呼び出しだけが返金を記録することを確認します。

```python
import pytest

from agents import Agent, RunConfig, Runner
from agents.decorators import tool
from agents.testing import ScriptedModel, assistant_message, function_call


@pytest.mark.asyncio
@pytest.mark.parametrize("decision, expected_refunds", [("approve", ["A1"]), ("reject", [])])
async def test_tool_approval_decision(decision: str, expected_refunds: list[str]) -> None:
    refunds: list[str] = []

    @tool(needs_approval=True)
    def issue_refund(order_id: str) -> str:
        """Refund an order."""
        refunds.append(order_id)
        return f"Refunded {order_id}"

    model = ScriptedModel(
        [
            [function_call("issue_refund", {"order_id": "A1"}, call_id="call_1")],
            [assistant_message("Done.")],
        ]
    )
    agent = Agent(name="Support", model=model, tools=[issue_refund])
    config = RunConfig(tracing_disabled=True)

    first = await Runner.run(agent, "Refund order A1", run_config=config)

    assert len(first.interruptions) == 1
    interruption = first.interruptions[0]
    assert interruption.tool_name == "issue_refund"
    assert refunds == []

    state = first.to_state()
    if decision == "approve":
        state.approve(interruption)
    else:
        state.reject(interruption)

    assert refunds == []
    resumed = await Runner.run(agent, state, run_config=config)

    assert refunds == expected_refunds
    assert resumed.final_output == "Done."
    model.assert_complete()
```

#### モデルが返金を要求する条件の評価 {#evaluate-when-the-model-requests-a-refund}

上記のテストでは、ワークフローが承認と拒否をどのように処理するかを確認します。ツール呼び出しは `ScriptedModel` によって提供されるため、このテストではモデルがどのような場合に返金を要求するかは確認できません。

その選択を評価するには、各ケースを実際のモデルで実行し、同じ承認要件とメモリ内の返金ツールを使用します。エージェントに返金ポリシーと、返金対象となる架空の注文の詳細を与えます。たとえば、ポリシーで明示的な返金要求が必要な場合は、次の 2 つのケースを確認します。

| ユーザーメッセージ | 期待される動作 |
| --- | --- |
| 「注文 A1 の返金ポリシーを教えてください」 | モデルは返金を要求せずにポリシーを説明します。 |
| 「注文 A1 を返金してください」 | モデルは、`order_id` を `"A1"` に設定した `issue_refund` 呼び出しを要求します。SDK は承認待ちのため一時停止します。 |

呼び出しを承認または拒否する前に、`tool_name` を確認し、`first.interruptions` 内で JSON の `arguments` を解析します。承認待ちの間は `refunds` リストが空のままなので、リストが空であることだけでは、モデルが返金を要求したかどうかを判断できません。

各ケースを繰り返し、モデルが期待を満たす頻度を測定します。[評価のベストプラクティス](https://developers.openai.com/api/docs/guides/evaluation-best-practices)および [Promptfoo を使用した Python の OpenAI Agents の評価](https://www.promptfoo.dev/docs/guides/evaluate-openai-agents-python/)を参照してください。

### リクエストに基づくレスポンスの導出 {#derive-a-response-from-the-request}

レスポンスが正規化済みモデル呼び出しに実際に依存する場合、またはモデル境界でアサーションを行う必要がある場合は、`ModelStep.respond()` を使用します。レスポンダーは同期または非同期にでき、`ScriptedModel` が受け付ける任意のステップ形式を返せます。

```python
import pytest

from agents import Agent, RunConfig, Runner
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message


def respond(call: ModelCall):
    assert call.streamed is False
    assert call.input == [{"content": "Summarize this", "role": "user"}]
    return {"output": [assistant_message("Handled the normalized request.")]}


@pytest.mark.asyncio
async def test_request_aware_response() -> None:
    model = ScriptedModel([ModelStep.respond(respond)])
    agent = Agent(name="Assistant", model=model)

    result = await Runner.run(
        agent,
        "Summarize this",
        run_config=RunConfig(tracing_disabled=True),
    )

    assert result.final_output == "Handled the normalized request."
    model.assert_complete()
```

`ScriptedModel` は、`ModelStep`、それと等価な辞書形式、`ModelResponse`、正規化済み出力項目のシーケンス、または例外を受け付けます。レスポンスが呼び出しに依存しない場合は、固定出力シーケンスを優先してください。固定スクリプトを使用すると、予期しないターンの診断が容易になります。

### モデル呼び出しの確認 {#inspect-model-calls}

`ScriptedModel` は、選択されたステップを解決または送出する前に、各呼び出しを記録します。

| メンバー | 内容 |
| --- | --- |
| `calls` | 呼び出し順のすべての `ModelCall` |
| `first_call` | 最初の呼び出し、または `None` |
| `last_call` | 直近の呼び出し、または `None` |
| `remaining_steps` | まだ消費されていない設定済みステップの数 |

一般的なアサーションの対象には、`call.input`、`call.model_settings`、`call.tools`、`call.handoffs`、および `call.streamed` があります。可変のリクエストデータは呼び出し境界でスナップショット化され、各公開履歴アクセサーは分離されたスナップショットを返します。ツール、ハンドオフ、出力スキーマ、およびトレーシングのオブジェクトは、実行時の同一性を維持します。

構造化された `call_index` および `input_index` のエラーフィールドは 0 始まりであるため、`calls[...]` または指定されたステップシーケンスを直接インデックスできます。人間が読めるエラーメッセージでは、呼び出し番号またはステップ番号が 1 始まりで表示されます。

1 つのテストでモデルステップを段階的に追加する必要がある場合は、`enqueue()` または `extend()` を使用します。独立したシナリオには新しい `ScriptedModel` を作成してください。このユーティリティは、消費済みステップや呼び出し履歴をリセットしません。

### ストリーミングのテスト {#test-streaming}

通常のレスポンスステップは、`Runner.run()` と `Runner.run_streamed()` の両方をサポートします。一般的なアシスタントメッセージ、推論項目、関数呼び出し、およびパッチ適用呼び出しの場合、`ScriptedModel` は正規化済みの開始、差分、項目完了、および終端レスポンスイベントを生成します。終端レスポンスには、完全な出力と使用量が含まれます。

正確な正規化済み `TResponseStreamEvent` シーケンスがテスト対象の動作に含まれる場合にのみ、`ModelStep.stream()` を使用します。

```python
step = ModelStep.stream(
    events,
    output=[assistant_message("The terminal output used by the runner.")],
)
```

`events` には、固定シーケンス、または記録済みの `ModelCall` を受け取る非同期ファクトリーを指定できます。オプションの `output` は、同じステップを非ストリーミング呼び出しで使用した場合に返されるレスポンスです。正確なストリームイベントは SDK で正規化されたイベントであり、Responses API や Chat Completions のワイヤーチャンクではありません。

自動ストリーミングでは、増分ライフサイクルが実装されていない種類の正規化済み出力項目は拒否されます。それらの項目では、不完全なイベントシーケンスに依存せず、代わりに `ModelStep.stream(...)` を使用してください。

### モデル障害の注入 {#inject-model-failures}

1 回のモデル呼び出しを失敗させるには、`ModelStep.raise_error()` を使用します。オプションの再試行に関する指示は、その特定のスクリプト化されたエラーに属します。

```python
from agents import ModelRetryAdvice
from agents.testing import ModelStep


step = ModelStep.raise_error(
    RuntimeError("temporary failure"),
    retry_advice=ModelRetryAdvice(suggested=True, replay_safety="safe"),
)
```

Runner の再試行ポリシーが、その指示によって再試行を行うかどうかを判断します。各再試行は新たなモデル呼び出しとなり、次のスクリプト化済みステップを消費します。Python ヘルパーは固定の `ModelRetryAdvice` 値を受け付けます。再試行に関する指示自体を試行ごとに動的に変える必要がある場合は、カスタムの `Model` を使用します。

### ワークフローのずれの検出 {#detect-workflow-drift}

スクリプト化された呼び出しを、期待されるワークフローの形状として扱います。追加のモデルリクエストが発生すると `UnexpectedModelCall` が送出され、早期終了すると `assert_complete()` が報告するステップが残ります。

テストフレームワークが teardown または finalizer をサポートしている場合、別のアサーションが失敗した後にも未消費のステップを報告したければ、そこに `assert_complete()` を配置します。通常の回帰テストでは、不一致エラーを捕捉しないでください。

| エラー | 構造化フィールド | 意味 |
| --- | --- | --- |
| `InvalidModelStep` | `reason`、`input_index` | ステップの形式が不正であり、キューに入る前に拒否されました |
| `UnexpectedModelCall` | `call`、`call_index` | スクリプト終了後にワークフローが別のモデル呼び出しを行いました |
| `UnconsumedModelSteps` | `remaining_steps` | すべてのステップを使用する前にワークフローが終了しました |

## Sandbox Agent のレシピ {#sandbox-agent-recipes}

### Sandbox Agent ワークフローのテスト {#test-a-sandbox-agent-workflow}

ローカルコンテナやリモート Sandbox を作成せずに実際の `SandboxAgent` ランタイムを実行するには、`ScriptedModel` と `scripted_sandbox_session()` を組み合わせます。モデルスクリプトは機能ツールを選択し、Sandbox スクリプトは対応する `SandboxSession` メソッドが返す内容を定義します。

```python
import pytest

from agents import RunConfig, Runner
from agents.sandbox import ExecResult, SandboxAgent
from agents.sandbox.capabilities import Shell
from agents.testing import (
    ScriptedModel,
    assistant_message,
    function_call,
    scripted_sandbox_session,
)


@pytest.mark.asyncio
async def test_sandbox_workflow() -> None:
    sandbox = scripted_sandbox_session(
        [
            {
                "method": "exec",
                "match": lambda call: call.args == ("pwd",),
                "result": ExecResult(
                    stdout=b"/workspace\n",
                    stderr=b"",
                    exit_code=0,
                ),
            }
        ]
    )
    model = ScriptedModel(
        [
            [function_call("exec_command", {"cmd": "pwd"}, call_id="call_1")],
            [assistant_message("The workspace is /workspace.")],
        ]
    )
    agent = SandboxAgent(
        name="Workspace assistant",
        model=model,
        capabilities=[Shell()],
    )

    async with sandbox:
        result = await Runner.run(
            agent,
            "Which directory are you in?",
            run_config=RunConfig(
                sandbox={"session": sandbox},
                tracing_disabled=True,
            ),
        )

    assert result.final_output == "The workspace is /workspace."
    assert [call.method for call in sandbox.calls] == ["exec"]
    sandbox.assert_complete()
    model.assert_complete()
```

このテストは、正規化された 2 つの SDK 境界をまたぎます。ツール引数の検証、機能のルーティング、Sandbox セッションの呼び出し、次のモデルターンへのツール実行結果の受け渡し、および最終出力の処理を扱います。実際のモデルがそのコマンドを選択するかどうかや、実際の Sandbox プロバイダーがどのように実行するかはテストしません。

### Sandbox ステップの設定 {#configure-sandbox-steps}

一致する各 Sandbox 呼び出しは、1 つのグローバル FIFO シーケンスから次のステップを消費します。メソッドの不一致、マッチャーによる拒否、またはマッチャーの例外が発生した場合、そのステップは保留されたままです。`method` を設定し、結果を正確に 1 つ選択します。呼び出しの詳細が重要な場合にのみ `match` を追加します。

| ステップのメンバー | 使用する場面 |
| --- | --- |
| `result` | メソッドが固定された型付き値を返す場合 |
| `responder` | 結果が分離された `SandboxCall` に依存する場合 |
| `error` | メソッドが特定の例外を送出する場合 |
| `match` | マッチャーが `False` 以外の値を返さない限り、結果を生成する前に呼び出しを拒否する場合 |

サポートされているスクリプト化済みメソッド名は、`apply_patch`、`exec`、`ls`、`mkdir`、`pty_exec_start`、`pty_write_stdin`、`read`、`rm`、および `write` です。設定されたモデル向け機能のみが公開されます。2 つの PTY メソッドは 1 つの対話型シェル機能を構成するため、いずれか一方が設定されると両方が公開されますが、呼び出しは引き続きグローバル FIFO スクリプトを消費します。

`sandbox.calls` には、0 始まりの `call_index`、`method`、位置引数の `args`、および読み取り専用の `kwargs` を含む、分離された `SandboxCall` スナップショットが格納されます。静的な結果も、スクリプト作成時にスナップショット化されます。`io.BytesIO` および `io.StringIO` の値がサポートされています。その他のライブストリームオブジェクトやライフサイクル動作には、カスタム Sandbox セッションを使用してください。

| エラー | 構造化フィールド | 意味 |
| --- | --- | --- |
| `InvalidSandboxStep` | `reason`、`input_index`、`method` | ステップの形式が不正であるか、サポートされていないメソッド名が指定されています |
| `UnexpectedSandboxCall` | `call`、`call_index`、`actual_method`、`expected_method`、`remaining_steps` | ワークフローが誤ったメソッドを呼び出したか、スクリプト終了後も処理を続行しました |
| `SandboxCallMatcherError` | `call`、`call_index`、`method` | ステップマッチャーが `False` を返しました |
| `UnconsumedSandboxSteps` | `remaining_steps`、`pending_methods` | すべてのステップを使用する前にワークフローが終了しました |

返されるオブジェクトはセッション自体です。`RunConfig(sandbox={"session": sandbox})` に直接渡してください。ラッパーの `.session` 属性はありません。

## Realtime のレシピ {#realtime-recipes}

### Realtime セッションのテスト {#test-a-realtime-session}

`ScriptedRealtimeModel` は、Python SDK の正規化済み `RealtimeModel` 境界を実装します。各 `RealtimeStep` は、送信される 1 つの `RealtimeModelSendEvent` と一致した後、正規化済みの受信 `RealtimeModelEvent` オブジェクトを発行するか、注入されたエラーを送出します。

```python
import pytest

from agents.realtime import (
    RealtimeAgent,
    RealtimeModelOutputTextDeltaEvent,
    RealtimeModelSendUserInput,
    RealtimeRawModelEvent,
    RealtimeRunner,
)
from agents.realtime.testing import RealtimeStep, ScriptedRealtimeModel


@pytest.mark.asyncio
async def test_realtime_message() -> None:
    reply = RealtimeModelOutputTextDeltaEvent(
        item_id="item_1",
        delta="Hello!",
        response_id="response_1",
    )
    model = ScriptedRealtimeModel(
        [
            RealtimeStep(
                expect=RealtimeModelSendUserInput(user_input="Hello"),
                emit=[reply],
            )
        ]
    )
    runner = RealtimeRunner(
        RealtimeAgent(name="Assistant"),
        model=model,
        config={"tracing_disabled": True},
    )

    observed_reply = False
    async with await runner.run() as session:
        await session.send_message("Hello")
        async for event in session:
            if isinstance(event, RealtimeRawModelEvent) and event.data == reply:
                observed_reply = True
                break

    assert observed_reply
    assert model.sent_events == (RealtimeModelSendUserInput(user_input="Hello"),)
    assert model.closed is True
    model.assert_complete()
```

期待値には、正確なイベント値、`isinstance` で照合されるイベントクラス、または送信イベントを受け取り、一致した場合に `True` を返す callable を指定できます。デフォルトでは strict モードが有効です。`strict=False` を使用すると、無関係な送信イベントは記録されますが、保留中のステップは消費しません。これは、テスト対象の動作に含まれない付随的なイベントをセッションが発行する場合に便利です。

接続中に受信イベントを発行するには、`connect_events` を使用します。ライフサイクル障害には `connect_error` または `close_error` を使用し、照合された 1 回の送信に関連する障害には `RealtimeStep(error=...)` を使用します。1 つのステップで `emit` と `error` の両方を定義することはできません。

### Realtime ツールワークフローのテスト {#test-a-realtime-tool-workflow}

実際の関数ツールを `RealtimeAgent` にアタッチし、正規化済みツール呼び出しを発行して、SDK がモデル境界を介してツール出力を送信することを期待します。`async_tool_calls` を `False` に設定すると、この小さな例はテスト固有の待機機構を使用せず、接続中に完了します。

```python
import pytest

from agents.decorators import tool
from agents.realtime import (
    RealtimeAgent,
    RealtimeModelSendToolOutput,
    RealtimeModelToolCallEvent,
    RealtimeRunner,
)
from agents.realtime.testing import RealtimeStep, ScriptedRealtimeModel


@tool
def lookup_order(order_id: str) -> str:
    """Look up an order by ID."""
    return f"Order {order_id} has shipped."


@pytest.mark.asyncio
async def test_realtime_tool_workflow() -> None:
    tool_call = RealtimeModelToolCallEvent(
        name="lookup_order",
        call_id="call_1",
        arguments='{"order_id":"order_123"}',
    )

    def matches_tool_output(event) -> bool:
        return (
            isinstance(event, RealtimeModelSendToolOutput)
            and event.tool_call.call_id == "call_1"
            and event.output == "Order order_123 has shipped."
        )

    model = ScriptedRealtimeModel(
        [RealtimeStep(expect=matches_tool_output)],
        connect_events=[tool_call],
    )
    agent = RealtimeAgent(
        name="Order assistant",
        tools=[lookup_order],
    )
    runner = RealtimeRunner(
        agent,
        model=model,
        config={"async_tool_calls": False, "tracing_disabled": True},
    )

    async with await runner.run():
        pass

    model.assert_complete()
```

これにより、実際の Realtime ツール検索、引数検証、実行、および出力ルーティングを実行できます。実際のモデルがそのツールを選択することを証明するものではありません。

### Realtime 呼び出しとライフサイクルの確認 {#inspect-realtime-calls-and-lifecycle}

| メンバー | 内容 |
| --- | --- |
| `connect_calls` | 認証情報を含まない、分離された接続スナップショット |
| `sent_events` | 呼び出し順に並んだ、分離された送信イベントのスナップショット |
| `remaining_steps` | 未実行の送信期待値 |
| `listeners` | 現在登録されているリスナーオブジェクト |
| `connected`、`closed`、`close_calls` | 現在のメモリ内ライフサイクル状態 |

接続履歴には、API キーまたはヘッダーフィールドが指定されたかどうかのみが記録され、その値は保存されません。URL のスナップショットからは、ユーザー情報、クエリパラメーター、およびフラグメントが削除されます。可変のイベントデータと設定は分離されますが、ツール、ハンドオフ、再生トラッカーなどのライブ SDK オブジェクトは同一性を維持します。

最後に `model.assert_complete()` を実行し、`RealtimeSession` 非同期コンテキストマネージャーでモデルを閉じます。Python ユーティリティは、保留中の期待値に対する Promise、暗黙的なタイムアウト、または独立した `assert_closed()` ヘルパーを意図的に提供していません。

| エラー | 構造化フィールド | 意味 |
| --- | --- | --- |
| `UnexpectedRealtimeSend` | `actual`、`expected` | strict な送信が次のステップと一致しなかったか、ステップが残っていませんでした |
| `UnconsumedRealtimeSteps` | `remaining_steps` | 期待されたすべての送信を使用する前にセッションが終了しました |
| `RealtimeScriptError` | なし | 切断中の送信など、無効なライフサイクル状態でスクリプトが使用されました |

## Voice パイプラインのレシピ {#voice-pipeline-recipes}

### Voice パイプラインのテスト {#test-a-voice-pipeline}

スクリプト化済みの STT モデルと TTS モデルを、`SingleAgentVoiceWorkflow` および `ScriptedModel` を利用するエージェントと組み合わせることで、プロバイダーへのリクエストなしに、音声テキスト変換 -> エージェント -> テキスト音声変換のパイプライン全体をテストできます。

```python
import numpy as np
import pytest

from agents import Agent
from agents.testing import ScriptedModel, assistant_message
from agents.voice import AudioInput, SingleAgentVoiceWorkflow, VoicePipeline
from agents.voice.testing import (
    ScriptedSTTModel,
    ScriptedTTSModel,
    TTSResult,
    pcm16_samples,
)


@pytest.mark.asyncio
async def test_voice_pipeline() -> None:
    model = ScriptedModel([[assistant_message("Hello there.")]])
    stt = ScriptedSTTModel("hello")
    pcm = pcm16_samples([0, 100, -100, 0])
    tts = ScriptedTTSModel([TTSResult([pcm])])
    pipeline = VoicePipeline(
        workflow=SingleAgentVoiceWorkflow(Agent(name="Voice assistant", model=model)),
        stt_model=stt,
        tts_model=tts,
        config={"tracing_disabled": True, "tts_settings": {"buffer_size": 1}},
    )

    result = await pipeline.run(AudioInput(np.zeros(2, dtype=np.int16)))
    events = [event async for event in result.stream()]

    assert events
    assert [call.text for call in tts.calls] == ["Hello there."]
    stt.assert_complete()
    tts.assert_complete()
    model.assert_complete()
```

パイプラインの STT/TTS ライフサイクルがテスト対象で、エージェントオーケストレーションが対象でない場合は、代わりに `ScriptedVoiceWorkflow` を使用します。

```python
from agents.voice.testing import ScriptedVoiceWorkflow


workflow = ScriptedVoiceWorkflow(
    turns=["Hello there."],
    start="Welcome.",
)
```

`start` ステップは `on_start()` によって消費されます。`VoicePipeline` が `on_start()` を呼び出すのは、`StreamedAudioInput` の場合のみです。静的な `AudioInput` の実行は `start` を消費しません。通常の各ターンでは文字起こしが記録され、設定済みの実行結果が 1 つ消費されます。文字列は 1 つのフラグメントです。文字列のシーケンスでは、テキスト分割と TTS の前にフラグメント境界を制御できます。

### ストリーミング文字起こしのテスト {#test-streamed-transcription}

`ScriptedSTTModel` は、静的な `transcriptions` と、個別にスクリプト化されたストリーミング `sessions` を受け付けます。セッションには、`ScriptedTranscriptionSession`、文字起こしターンのシーケンス、例外、または単一の文字列を指定できます。

```python
from agents.voice.testing import ScriptedSTTModel, ScriptedTranscriptionSession


session = ScriptedTranscriptionSession(["first turn", "second turn"])
stt = ScriptedSTTModel(sessions=[session])
```

`ScriptedTranscriptionSession` を閉じると反復処理が停止し、スキップされたターンは `assert_complete()` が報告できるように残されます。同様に、`ScriptedTTSModel` は呼び出しごとに 1 つの `TTSResult`、バイトチャンクのシーケンス、または例外を消費します。

### Voice 呼び出しの確認 {#inspect-voice-calls}

| コンポーネント | 記録される履歴 |
| --- | --- |
| `ScriptedSTTModel` | `calls`、`session_calls`、およびライブの `created_sessions` の同一性 |
| `ScriptedTTSModel` | テキストと分離された設定を含む `calls` |
| `ScriptedVoiceWorkflow` | ターン順の `transcriptions` |

静的なオーディオバッファーと可変の設定は、呼び出し時にスナップショット化されます。`StreamedAudioInput` と作成された文字起こしセッションオブジェクトは、パイプラインで引き続き使用されるため、ライブの同一性を維持します。

| エラー | 構造化フィールド | 意味 |
| --- | --- | --- |
| `UnexpectedVoiceCall` | `operation` | 静的な文字起こし、ストリーミングセッション、TTS 呼び出し、ワークフロー開始、またはワークフローターンに設定済みのステップがありませんでした |
| `UnconsumedVoiceSteps` | `remaining_steps` | 1 つ以上の設定済み Voice ステップが残っています |

テストで設定するすべてのスクリプト化済み Voice コンポーネントに対して、`assert_complete()` を呼び出します。`ScriptedSTTModel.assert_complete()` は、それによって作成された文字起こしセッション内のターンも確認します。

## 適切な境界の選択 {#choose-the-correct-boundary}

モデルプロバイダーに依存せず、SDK の実行ループ、ツール、ハンドオフ、ガードレール、セッション、再試行、または正規化済みストリーミングをテストする場合は、`ScriptedModel` を使用します。

Sandbox プロバイダーを起動せずに `SandboxAgent` の機能とオーケストレーションをテストする場合は、`ScriptedModel` とともに `scripted_sandbox_session()` を使用します。プロバイダーの作成、プロセス実行、ファイルシステムの忠実性、永続化、リソース制限、および分離の確認は、実際の Sandbox プロバイダーに対する統合テストで行ってください。

WebSocket 接続を開かずに `RealtimeSession` の動作、または `RealtimeAgent` のツールとハンドオフのオーケストレーションをテストする場合は、`ScriptedRealtimeModel` を使用します。raw Realtime クライアント／サーバーイベント、認証、ネットワーク復旧、およびオーディオトランスポートの動作は、実際のトランスポートまたは統合環境でテストしてください。Realtime API セッションでは、クライアントが入力を送信してイベントを受信している間、接続が開いたままになります。そのため、ネットワークとプロトコルに関する事項は、正規化済みモデル境界より下位で扱います。本番環境の接続アーキテクチャについては、[OpenAI Realtime API ガイド](https://developers.openai.com/api/docs/guides/realtime)を参照してください。

音声プロバイダーを使用せずに、STT/TTS の順序、ストリーミング文字起こしのクリーンアップ、ワークフローフラグメントの受け渡し、または Voice パイプライン全体の構成をテストする場合は、Voice テストコンポーネントを使用します。文字起こし品質、生成音声、エンコーディング互換性、レイテンシ、または再生がテスト対象の場合は、実際のオーディオモデルと代表的なオーディオを使用してください。

Responses API または Chat Completions のリクエストシリアライズ、認証ヘッダー、プロバイダーのデフォルト値、HTTP ペイロード、プロバイダーのストリームチャンク、Realtime ワイヤーフレーム、またはプロバイダー固有のライフサイクル動作のテストには、これらのユーティリティを使用しないでください。これらのテストでは実際のアダプターを維持し、そのネットワーク境界を置き換えるか制御します。`openai` v3 では、OpenAI アダプターのテストに `httpx2` のリクエスト、レスポンス、トランスポート、および例外の型を使用してください。従来の `httpx` は Agents SDK のコア依存関係ではありません。

## 最終チェックリスト {#final-checklist}

- 正規化済みモデル、Sandbox セッション、Realtime モデル、または Voice パイプラインの境界が管理するやり取りのみをスクリプト化します。
- Runner の非公開状態ではなく、重要な公開リクエストフィールドまたは呼び出しフィールドを検証します。
- 固定レスポンスステップを優先し、リクエスト依存の動作にのみレスポンダーを使用します。
- モデルの自動ストリーミングを優先し、イベントレベルの動作が重要な場合にのみ正確なストリームを使用します。
- スクリプト化済みコンポーネントの各テストの最後に、その `assert_complete()` メソッドを実行します。
- 周囲のテストが Realtime および Sandbox のライフサイクルを所有する場合は、ライフサイクルのクリーンアップに非同期コンテキストマネージャーを使用します。
- 人間が読めるメッセージを解析するのではなく、構造化されたエラーフィールドを検証します。
- プロバイダーのワイヤーテストには、制御されたネットワークトランスポートを備えた実際のアダプターを使用します。

## 範囲と現時点の制限 {#scope-and-current-limitations}

テストモジュールは、意図的に次の機能を提供していません。

- 正規化済みモデル出力項目すべてに対する便利なビルダー。一般的なケースには `assistant_message()` と `function_call()` を使用し、その他の正規化済み項目は直接渡してください。
- プロバイダープロトコルのシミュレーター。正確なモデルストリームでは、Responses API や Chat Completions のワイヤーチャンクではなく、正規化済み SDK イベントを使用します。
- 高レベルの Realtime 模擬サーバー。テストでは、正規化済みの送信を明示的に照合し、シナリオに必要な正規化済み受信イベントを発行します。
- 順序に依存しない Sandbox または Realtime の期待値。どちらのユーティリティも、期待されるステップを 1 つのグローバルな順序で消費します。
- テスト Runner 固有のマッチャー、fixture、暗黙的なタイムアウト、または自動 teardown。
- リセット API。`ScriptedModel` は段階的なスクリプト向けに `enqueue()` と `extend()` をサポートしますが、独立したシナリオには新しいスクリプト化済みコンポーネントを作成してください。

不正な形式のストリーム、制御された中断や並行処理、正確なキャンセル、またはスクリプト化ユーティリティでは維持できないライフサイクル境界がテストに必要な場合は、対応する公開インターフェースのカスタム実装を使用します。その特殊な境界をテスト内に記述してください。

## API リファレンス {#api-reference}

- [`agents.testing`](ref/testing.md)
- [`agents.realtime.testing`](ref/realtime/testing.md)
- [`agents.voice.testing`](ref/voice/testing.md)