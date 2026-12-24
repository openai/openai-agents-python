---
search:
  exclude: true
---
# ガードレール

ガードレールを使うと、ユーザーの入力やエージェントの出力をチェックし、検証できます。たとえば、高性能な（そのぶん処理が遅く、コストも高い）モデルを使って顧客からの問い合わせに対応するエージェントがあるとします。悪意のあるユーザーに、そのモデルを数学の宿題に使われたくはないでしょう。そこで、高速で低コストなモデルでガードレールを実行できます。ガードレールが不正利用を検知すると、すぐにエラーを発生させ、時間とコストを節約できます。ブロッキング実行では高コストなモデルが起動しないことが保証されますが、並列実行ではガードレールが完了する前にモデルがすでに起動している場合があります。詳しくは、下の「実行モード」を参照してください。

ガードレールには 2 種類あります。

1. 入力ガードレールは、初期入力と、再開前にステージングした新しい入力をチェックします。ハンドオフ後のチェックも有効にできます。
2. 出力ガードレールは、エージェントが提示した回答をランナーが受け入れる前にチェックします。

## ワークフローでの適用範囲 {#workflow-boundaries}

以下は、ユーザーからのリクエストが 1 件の実行に適用されるデフォルトの動作です。[実行中のフォローアップ](#input-guardrails-for-live-messages)によって、ほかのエージェントでもチェックが実行される場合があります。

-   開始エージェントの **入力ガードレール** は、初期入力をチェックします。アクティブなエージェントのガードレールは、[再開前に追加された入力](results.md#add-input-before-resuming)をチェックします。また、[各ハンドオフ後に引き継ぎ先エージェントの入力をチェックする](#input-guardrails-after-a-handoff)こともできます。
-   **出力ガードレール** は、回答候補を生成したエージェント上で、その回答候補をチェックします。
-   **ツールガードレール** は、ガードレールが設定された関数ツールが呼び出されるたびに実行されます。サーバーでガードレールを設定したローカル MCP ツールも対象です。入力ガードレールはツールの実行前に、出力ガードレールは実行後に適用されます。

マネージャー、ハンドオフ、または処理を委任された専門エージェントを含むワークフローで、カスタム関数ツールの呼び出しごとに実行前、実行後、またはその両方でチェックが必要な場合は、エージェントレベルの入力・出力ガードレールだけに頼らず、ツールガードレールを使用してください。

## 入力ガードレール {#input-guardrails}

ガードレールは外部の分類器を直接呼び出すことができ、別のエージェントを実行する必要はありません。OpenAI のネイティブ Decisions クライアントの例については、[Decisions API](models/index.md#decisions-api) を参照してください。

入力ガードレールは 3 つのステップで実行されます。

1. ガードレールは、初期入力、新しい入力のバッチ、またはハンドオフ後の引き継ぎ先エージェントの入力を受け取ります。
2. 次に、ガードレール関数が実行され、[`GuardrailFunctionOutput`][agents.guardrail.GuardrailFunctionOutput] を生成します。この値は [`InputGuardrailResult`][agents.guardrail.InputGuardrailResult] にラップされます。
3. 最後に、[`.tripwire_triggered`][agents.guardrail.GuardrailFunctionOutput.tripwire_triggered] が真かどうかを確認します。真の場合は [`InputGuardrailTripwireTriggered`][agents.exceptions.InputGuardrailTripwireTriggered] 例外が発生するため、ユーザーに適切に応答したり、例外を処理したりできます。

再開前に新しい入力をステージングするには、`RunState.add_input()` を使用します。ランナーは次のモデル呼び出しの前に、アクティブなエージェントと `RunConfig` の入力ガードレールが完了するまで待機します。[推論の期限を更新](running_agents.md#resume-in-another-process)するだけの場合、ガードレールには `configuration_update` が 1 つだけ入ったリストが渡されます。ユーザーメッセージを必須とするガードレールは、この更新をブロックします。

### 実行モード {#execution-modes}

初期入力に対して、ガードレールは 2 つの実行モードをサポートします。

- **並列実行** （デフォルト、`run_in_parallel=True`）: ガードレールはエージェントと並行して実行されます。両方が同時に開始されるため、最も低レイテンシーです。ただし、ガードレールのトリップワイヤーが作動した場合、キャンセルされるまでにエージェントがすでにトークンを消費し、ツールを実行している可能性があります。

- **ブロッキング実行** （`run_in_parallel=False`）: ガードレールは、エージェントが開始する前に実行を完了します。ガードレールのトリップワイヤーが作動すると、エージェントは実行されず、トークンの消費やツールの実行も発生しません。コストを最適化したい場合や、ツール呼び出しによる副作用を避けたい場合に適しています。

入力ガードレールは、判定を返す前に失敗することがあります。たとえば、ガードレールが呼び出したサービスが HTTP 500 を返す場合があります。ランナーからは、クライアントで発生した例外がそのまま伝播することがあります。`InputGuardrailTripwireTriggered` だけを捕捉すると、入力が拒否された場合は処理できますが、このエラーは捕捉できません。

[ストリーミング実行](streaming.md#choose-what-to-show-users)では、`result.stream_events()` を反復処理する `async for` ループの外側でエラーを処理してください。並列ガードレールでは、チェックが失敗する前にテキストを受け取ることがあります。メインのエージェントを開始する前に必ず通過させたいチェックには、`run_in_parallel=False` を設定してください。ただし、チェック自体が失敗する可能性はあります。

ランナーに[セッション](sessions/index.md)を渡すと、入力ガードレールが初期ユーザー入力を拒否した場合でも、デフォルトではセッションにその入力が保存されます。これは、ストリーミングの有無にかかわらず、どちらのモードにも当てはまります。後続の実行で同じセッションを使用すると、その入力がモデルに送信されることがあります。セッション履歴に残さないようにするには、ランナーを呼び出す前にアプリで入力をチェックしてください。

`RunState` に入力がステージングされている場合、ランナーは新しいバッチをセッションに保存する前にチェックします。チェックに失敗した場合は、再試行する前に[ステージングされた入力を確認](results.md#add-input-before-resuming)してください。その後のハンドオフ時のチェックでは、バッチがセッションに保存されたあとにモデル呼び出しがブロックされることがあります。

### ハンドオフ後の入力ガードレール {#input-guardrails-after-a-handoff}

各引き継ぎ先エージェントが受け取る入力をチェックするには、それらのエージェントに `input_guardrails` を設定し、ランナーに `RunConfig(run_handoff_input_guardrails=True)` を渡します。各ハンドオフのあと、ランナーは引き継ぎ先エージェントのチェックに合格してから、そのエージェントの最初のモデル呼び出しを行います。`run_in_parallel=True` が設定されたガードレールでも同様です。このハンドオフ時のチェックでは、`RunConfig.input_guardrails` は繰り返しません。

トリップワイヤーが作動すると、引き継ぎ先のモデル呼び出しが停止します。ただし、引き継ぎ元エージェントのツール、ハンドオフのコールバック、引き継ぎ先の初期設定はすでに実行されている場合があります。

ローカル履歴を使用する場合、チェックには、ハンドオフ用の入力フィルターとモデル入力フィルターの適用後の入力項目が渡されます。新しい `auto_previous_response_id=True` チェーンの場合、チェックには、すでにサーバーに送信されたツール実行結果など、同じ実行内のそれ以前の項目も含まれます。ランナーは、カスタムモデルが追加で提供するコンテキストをチェックできません。

ランナーはサーバーの履歴を取得しません。ガードレール付きのハンドオフでは、`conversation_id` を使用する場合、初期の `previous_response_id` を指定する場合、またはサーバー管理の履歴を再開する場合に、`UserError` が発生します。このオプションをサーバー管理の履歴および `call_model_input_filter` と併用すると、実行の開始前に `UserError` が発生します。入力と履歴に関するその他の制約については、[`RunConfig.run_handoff_input_guardrails`][agents.run.RunConfig.run_handoff_input_guardrails] を参照してください。

承認待ちで一時停止する実行では、ローカル履歴を使用し、開始時と毎回の再開時にこのオプションを有効にしてください。再開時にこのオプションを指定しないと、ランナーは `UserError` を発生させます。オプションを有効にして、同じ `RunState` で再試行してください。ガードレール付きのハンドオフ中に、引き継ぎ先のモデルが最初の応答を正常に返す前に作成されたチェックポイントからは、実行を再開できません。

### ライブメッセージの入力ガードレール {#input-guardrails-for-live-messages}

アクティブなエージェントは[ライブメッセージ](running_agents.md#send-input-to-an-active-run)をチェックします。ハンドオフ後、受け取り側のエージェントが同じメッセージを 2 回チェックすることがあります。

1. ランナーは、アクティブなエージェントと `RunConfig` の入力ガードレールで、新しいバッチをチェックします。`run_handoff_input_guardrails=False` の場合でも、これらのチェックは実行されます。バッチが拒否されると、ライブメッセージはキューに残ります。
2. [ハンドオフ時のチェック](#input-guardrails-after-a-handoff)を有効にすると、受け取り側のエージェントは、最初のモデル呼び出しの前に入力全体もチェックします。このチェックが失敗した時点で、キューはすでに空になっており、メッセージはセッションに含まれている場合があります。

代わりのメッセージを送る前に、[メッセージがどこにあるかを確認](results.md#add-input-before-resuming)してください。

## 出力ガードレール {#output-guardrails}

[ライブ入力](running_agents.md#send-input-to-an-active-run)では、回答後のフォローアップによって別のターンが始まることがあります。回答候補を生成するエージェントは、それぞれ自身の出力ガードレールを実行します。たとえば、フォローアップによってハンドオフが発生する場合、ランナーは最初のエージェントの回答をチェックし、その後で受け取り側のエージェントの回答をチェックできます。

出力ガードレールは 3 つのステップで実行されます。

1. まず、ガードレールがエージェントの生成した出力を受け取ります。
2. 次に、ガードレール関数が実行され、[`GuardrailFunctionOutput`][agents.guardrail.GuardrailFunctionOutput] を生成します。この値は [`OutputGuardrailResult`][agents.guardrail.OutputGuardrailResult] にラップされます。
3. 最後に、[`.tripwire_triggered`][agents.guardrail.GuardrailFunctionOutput.tripwire_triggered] が真かどうかを確認します。真の場合は [`OutputGuardrailTripwireTriggered`][agents.exceptions.OutputGuardrailTripwireTriggered] 例外が発生するため、ユーザーに適切に応答したり、例外を処理したりできます。

!!! Note

    終了フックや出力ガードレールは複数回実行されることがあります。[最終出力](results.md#final-output)を公開する前に、`Runner.run()` が戻るか、`result.stream_events()` の読み取りが完了するまで待ってください。

    出力ガードレールはエージェントの処理が完了したあとに必ず実行されるため、`run_in_parallel` パラメーターには対応していません。

出力トリップワイヤーが作動した場合と、ガードレール関数が例外を発生させた場合とでは、セッションの動作が異なります。トリップワイヤーは最終出力の候補を拒否します。トリップワイヤーが作動すると、ランナーは、完了済みのツール呼び出し項目とツール出力項目を、それらの呼び出しの再生に必要な推論コンテキストとともに保存するよう、設定されたセッションに要求します。拒否された最終出力の候補は保存対象から除外します。ランナーは、ストリーミング実行と非ストリーミング実行の両方でこのトリップワイヤーのルールを適用します。ガードレール関数がトリップワイヤーの結果を返さずに例外を発生させた場合、ランナーは判定を不明として扱い、ガードレールの例外を伝播させる前に、最終ターンで完了した項目を保存するよう、設定されたセッションに要求します。そのセッションへの書き込みにも失敗した場合は、セッションの書き込みエラーが優先されます。ストリーミング実行でも、非ストリーミング実行と同じ順序で保存処理が行われ、最終的な例外は `stream_events()` から発生します。出力ガードレールの実行中に [`RunResultStreaming.cancel()`][agents.result.RunResultStreaming.cancel] を即時キャンセルとして呼び出すと、実行中のガードレールがキャンセルされ、最終ターンのセッションへの書き込みは開始されません。

最終出力となる関数ツールの出力には、追加の処理が必要です。エージェントレベルの出力ガードレールが値をチェックする時点で、ツールはすでに実行されているためです。[`Agent.tool_use_behavior`][agents.agent.Agent.tool_use_behavior] によりツールの実行結果が最終出力となり、出力トリップワイヤーがその出力を拒否した場合、SDK は、検証済みのフィールドから関数呼び出しと出力のペアを再構築できるときに限り、再生可能なペアを保持します。保持される `function_call_output` のペイロードは、デフォルトのテキスト `"Output withheld by an output guardrail."` に置き換えられます。元のツール出力のペイロードは、セッション、`RunState`、ストリーミング実行結果の状態、サンドボックスのメモリ入力のいずれにも保持されません。一方、SDK は関数の引数など、再生に必要な検証済みの関数呼び出しメタデータを保持します。そのため、拒否された出力にも含まれていたデータが、そのメタデータに残る場合があります。現在の応答の [`OutputGuardrailResult`][agents.guardrail.OutputGuardrailResult] オブジェクトでも、`agent_output` は実際に使用されるプレースホルダーに置き換えられ、`output_info` はクリアされます。現在の応答の [`ToolOutputGuardrailResult`][agents.tool_guardrails.ToolOutputGuardrailResult] オブジェクトでは、許可または拒否を示す動作タイプは保持されますが、ペイロードを含む `output_info` と拒否メッセージは同じプレースホルダーに置き換えられます。それ以前に受け入れられたターンとガードレールの結果は変わりません。応答に推論や、SDK が安全にサニタイズできないその他の形式が含まれる場合、SDK は拒否された出力のペイロードを保持せず、現在の応答に対応する末尾部分全体を破棄します。ガードレール関数が例外を発生させた場合は、拒否の判定が返されていないため、ツールの結果が最終出力となった完了済みターンには、前述の例外発生時の保存動作が適用されます。

アプリケーションでデータを含まない別のプレースホルダーが必要な場合は、[`RunConfig.output_guardrail_blocked_message`][agents.run.RunConfig.output_guardrail_blocked_message] に空でない文字列または同期フォーマッターを設定してください。フォーマッターは、SDK のデフォルト値、ガードレール名、エージェント、アクティブな実行コンテキストを含む [`OutputGuardrailBlockedMessageArgs`][agents.run.OutputGuardrailBlockedMessageArgs] を受け取ります。拒否されたツール出力やガードレールの `output_info` が渡されることはありません。返されたテキストは、SDK がサニタイズ済みの、ツールの結果が最終出力となったターンを保持する箇所で保存・再生されます。そのため、テキストに機密データを含めず、実行コンテキストからシークレットをコピーしないでください。フォーマッターが例外を発生させた場合、`None`、空の値、文字列でない値のいずれかを返した場合、または awaitable を生成した場合、SDK はデフォルトのプレースホルダーを使います。非同期フォーマッター関数は、`RunConfig` の構築時に拒否されます。

```python
from agents import OutputGuardrailBlockedMessageArgs, RunConfig


def blocked_message(args: OutputGuardrailBlockedMessageArgs[dict[str, str]]) -> str:
    return f"Output blocked by policy: {args.guardrail_name}."


run_config = RunConfig(output_guardrail_blocked_message=blocked_message)
```

## ツールガードレール {#tool-guardrails}

ツールガードレールは **`FunctionTool` インスタンス** をラップし、ツールの実行前後に呼び出しを検証したり、ブロックしたりできるようにします。ツール自体に設定し、そのツールが呼び出されるたびに実行されます。

- 入力ツールガードレールはツールの実行前に実行されます。呼び出しをスキップしたり、出力をメッセージに置き換えたり、トリップワイヤーを作動させたりできます。
- 出力ツールガードレールはツールの実行後に実行されます。出力を置き換えたり、トリップワイヤーを作動させたりできます。
- 関数ツールに承認が必要な場合、通常、入力ツールガードレールは承認後、ツールの実行直前に実行されます。承認待ちの中断が通知される前に入力チェックを行うには、[`RunConfig.tool_execution`][agents.run.RunConfig.tool_execution] に [`ToolExecutionConfig(pre_approval_tool_input_guardrails=True)`][agents.run.ToolExecutionConfig] を設定してください。承認前のチェックに合格した呼び出しも、承認後、ツールの実行前に再度チェックされます。
- ツールガードレールは `FunctionTool` の実行パイプラインを使用します。`tool` または [`function_tool`][agents.tool.function_tool] で作成したカスタムツールに直接設定できます。ローカル MCP サーバーに `tool_input_guardrails` と `tool_output_guardrails` を設定することもでき、その場合、SDK はこれらのリストをそのサーバーが公開するすべてのツールに適用します。ハンドオフは関数ツールのパイプラインではなく、SDK のハンドオフ用パイプラインで処理されるため、ハンドオフの呼び出し自体にはツールガードレールは適用されません。ホスト型ツール（`WebSearchTool`、`FileSearchTool`、`HostedMCPTool`、`CodeInterpreterTool`、`ImageGenerationTool`）と組み込みの実行ツール（`ComputerTool`、`ShellTool`、`ApplyPatchTool`、`LocalShellTool`）は、このガードレールのパイプラインを使用しません。また、[`Agent.as_tool()`][agents.agent.Agent.as_tool] では現在、ツールガードレールのオプションを直接指定できません。ローカル MCP の設定については、[MCP サーバーのツールガードレール](mcp.md#tool-guardrails)を参照してください。

詳しくは、下のコードスニペットを参照してください。

## トリップワイヤー {#tripwires}

エージェントの入力や出力がガードレールのチェックに合格しなかった場合、ガードレールはトリップワイヤーでそのことを通知できます。ランナーはただちに `InputGuardrailTripwireTriggered` または `OutputGuardrailTripwireTriggered` 例外を発生させ、エージェントの実行を停止します。ツールガードレールでは、対応する `ToolInputGuardrailTripwireTriggered` と `ToolOutputGuardrailTripwireTriggered` の例外を使用します。

エージェントレベルのトリップワイヤーでは、例外の `guardrail_result` から、どのガードレールがトリップワイヤーを作動させたかを特定できます。ランナーが入力トリップワイヤーの例外を発生させた場合、`exception.run_data.input_guardrail_results` には、トリップワイヤーを作動させた結果も含め、実行が停止するまでに完了したすべての入力ガードレールの結果が含まれます。出力トリップワイヤーでは、同様に、それまでに蓄積された結果を `exception.run_data.output_guardrail_results` で取得できます。

一方、ツールのトリップワイヤー例外では、作動の原因となった `guardrail` と `output` が直接公開されます。各例外の `run_data.tool_input_guardrail_results` と `run_data.tool_output_guardrail_results` のリストには、失敗前に完了したターンから蓄積された結果が保持されます。トリップワイヤーを作動させた結果は、例外の `output` から取得できます。`MaxTurnsExceeded` など、ランナーが管理するその他の失敗でも、完了したツールガードレールの結果はこれらのリストに保持されます。`stream_events()` が例外を発生させたあと、ストリーミングの実行結果でも、それまでに蓄積されたエージェントとツールのガードレールの結果を同じリストから取得できます。ランナーの管理外の実行経路で例外が発生した場合、`run_data` は `None` になることがあります。

## ガードレールの実装 {#implementing-a-guardrail}

入力を受け取り、[`GuardrailFunctionOutput`][agents.guardrail.GuardrailFunctionOutput] を返す関数を用意します。この例では、関数の内部でエージェントを実行します。

```python
from pydantic import BaseModel
from agents import (
    Agent,
    GuardrailFunctionOutput,
    InputGuardrailTripwireTriggered,
    RunContextWrapper,
    Runner,
    TResponseInputItem,
)
from agents.decorators import input_guardrail


class MathHomeworkOutput(BaseModel):
    is_math_homework: bool
    reasoning: str


guardrail_agent = Agent(  # (1)!
    name="Guardrail check",
    instructions="Check if the user is asking you to do their math homework.",
    output_type=MathHomeworkOutput,
)


@input_guardrail
async def math_guardrail(  # (2)!
    ctx: RunContextWrapper[None], agent: Agent, input: str | list[TResponseInputItem]
) -> GuardrailFunctionOutput:
    result = await Runner.run(guardrail_agent, input, context=ctx.context)

    return GuardrailFunctionOutput(
        output_info=result.final_output,  # (3)!
        tripwire_triggered=result.final_output.is_math_homework,
    )


agent = Agent(  # (4)!
    name="Customer support agent",
    instructions="You are a customer support agent. You help customers with their questions.",
    input_guardrails=[math_guardrail],
)


async def main():
    # This should trip the guardrail
    try:
        await Runner.run(agent, "Hello, can you help me solve for x: 2x + 3 = 11?")
        print("Guardrail didn't trip - this is unexpected")

    except InputGuardrailTripwireTriggered:
        print("Math homework guardrail tripped")
```

1. このエージェントをガードレール関数内で使用します。
2. これは、エージェントの入力とコンテキストを受け取り、結果を返すガードレール関数です。
3. ガードレールの結果に追加情報を含めることができます。
4. これは、ワークフローを定義する実際のエージェントです。

出力ガードレールも同様です。

```python
from pydantic import BaseModel
from agents import (
    Agent,
    GuardrailFunctionOutput,
    OutputGuardrailTripwireTriggered,
    RunContextWrapper,
    Runner,
)
from agents.decorators import output_guardrail


class MessageOutput(BaseModel):  # (1)!
    response: str


class MathOutput(BaseModel):  # (2)!
    reasoning: str
    is_math: bool


guardrail_agent = Agent(
    name="Guardrail check",
    instructions="Check if the output includes any math.",
    output_type=MathOutput,
)


@output_guardrail
async def math_guardrail(  # (3)!
    ctx: RunContextWrapper, agent: Agent, output: MessageOutput
) -> GuardrailFunctionOutput:
    result = await Runner.run(guardrail_agent, output.response, context=ctx.context)

    return GuardrailFunctionOutput(
        output_info=result.final_output,
        tripwire_triggered=result.final_output.is_math,
    )


agent = Agent(  # (4)!
    name="Customer support agent",
    instructions="You are a customer support agent. You help customers with their questions.",
    output_guardrails=[math_guardrail],
    output_type=MessageOutput,
)


async def main():
    # This should trip the guardrail
    try:
        await Runner.run(agent, "Hello, can you help me solve for x: 2x + 3 = 11?")
        print("Guardrail didn't trip - this is unexpected")

    except OutputGuardrailTripwireTriggered:
        print("Math output guardrail tripped")
```

1. これは、実際のエージェントの出力型です。
2. これは、ガードレールの出力型です。
3. これは、エージェントの出力を受け取り、結果を返すガードレール関数です。
4. これは、ワークフローを定義する実際のエージェントです。

最後に、ツールガードレールの例を示します。

```python
import json
from agents import (
    Agent,
    Runner,
    ToolGuardrailFunctionOutput,
)
from agents.decorators import tool, tool_input_guardrail, tool_output_guardrail


@tool_input_guardrail
def block_secrets(data):
    args = json.loads(data.context.tool_arguments or "{}")
    if "sk-" in json.dumps(args):
        return ToolGuardrailFunctionOutput.reject_content(
            "Remove secrets before calling this tool."
        )
    return ToolGuardrailFunctionOutput.allow()


@tool_output_guardrail
def redact_output(data):
    text = str(data.output or "")
    if "sk-" in text:
        return ToolGuardrailFunctionOutput.reject_content("Output contained sensitive data.")
    return ToolGuardrailFunctionOutput.allow()


@tool(
    tool_input_guardrails=[block_secrets],
    tool_output_guardrails=[redact_output],
)
def classify_text(text: str) -> str:
    """Classify text for internal routing."""
    return f"length:{len(text)}"


agent = Agent(name="Classifier", tools=[classify_text])
result = Runner.run_sync(agent, "hello world")
print(result.final_output)
```