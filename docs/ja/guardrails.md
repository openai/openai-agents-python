---
search:
  exclude: true
---
# ガードレール

ガードレールを使用すると、ユーザー入力やエージェントの出力をチェックし、検証できます。たとえば、顧客からの問い合わせに対応するために、非常に高性能な (その分、低速で高コストな) モデルを使うエージェントがあるとします。悪意のあるユーザーに、このモデルを数学の宿題に使われたくはないでしょう。そこで、高速で低コストなモデルを使ってガードレールを実行できます。ガードレールが不正利用を検出すると、すぐにエラーを発生させ、時間とコストを節約できます。ブロッキング実行では高コストなモデルが起動しないことが保証されますが、並列実行ではガードレールが完了する前に高コストなモデルが起動している場合があります。詳しくは、後述の「実行モード」を参照してください。

ガードレールには 2 種類あります。

1. 入力ガードレールは、最初のユーザー入力をチェックします。ハンドオフ後の入力もチェックできます。
2. 出力ガードレールは、エージェントの最終出力に対して実行されます。

## ワークフロー内の適用範囲 {#workflow-boundaries}

ガードレールはエージェントやツールに設定しますが、ワークフロー内で実行されるタイミングは種類によって異なります。

-   **入力ガードレール** は、デフォルトでは最初のエージェントに対してのみ実行されます。[各ハンドオフ後に、ハンドオフ先のエージェントへの入力をチェックする](#input-guardrails-after-a-handoff)こともできます。
-   **出力ガードレール** は、最終出力を生成するエージェントに対してのみ実行されます。
-   **ツールガードレール** は、ガードレールが設定された関数ツールが呼び出されるたびに実行されます。ローカル MCP ツールも、サーバー側でガードレールを設定していれば対象になります。入力ガードレールはツールの実行前に、出力ガードレールは実行後に動作します。

マネージャー、ハンドオフ、専門エージェントへの委任を含むワークフローで、カスタム関数ツールの呼び出しごとに実行前または実行後 (あるいはその両方) のチェックが必要な場合は、エージェントレベルの入出力ガードレールだけに頼らず、ツールガードレールを使用してください。

## 入力ガードレール {#input-guardrails}

ガードレールは外部の分類器を直接呼び出すことができ、別のエージェントを実行する必要はありません。OpenAI Decisions のネイティブクライアントを使う例については、[Decisions API](models/index.md#decisions-api) を参照してください。

入力ガードレールは 3 つのステップで実行されます。

1. まず、ガードレールはエージェントに渡されたものと同じ入力を受け取ります。
2. 次に、ガードレール関数が実行され、[`GuardrailFunctionOutput`][agents.guardrail.GuardrailFunctionOutput] を生成します。この出力は [`InputGuardrailResult`][agents.guardrail.InputGuardrailResult] にラップされます。
3. 最後に、[`.tripwire_triggered`][agents.guardrail.GuardrailFunctionOutput.tripwire_triggered] が true かどうかを確認します。true の場合は [`InputGuardrailTripwireTriggered`][agents.exceptions.InputGuardrailTripwireTriggered] 例外が発生するため、ユーザーに適切に応答したり、例外を処理したりできます。

### 実行モード {#execution-modes}

最初の入力に対して、ガードレールは 2 つの実行モードをサポートしています。

- **並列実行** (デフォルト、`run_in_parallel=True`): ガードレールはエージェントと並行して実行されます。両方が同時に開始されるため、レイテンシーを最小限に抑えられます。ただし、ガードレールのトリップワイヤーが作動した場合、エージェントはキャンセルされるまでにトークンを消費したり、ツールを実行したりしている可能性があります。

- **ブロッキング実行** (`run_in_parallel=False`): ガードレールの実行は、エージェントが起動する *前に* 完了します。ガードレールのトリップワイヤーが作動すると、エージェントは実行されず、トークンの消費やツールの実行を防げます。コストを抑えたい場合や、ツール呼び出しによる副作用を避けたい場合に適しています。

入力ガードレールは、判定を返す前に失敗することがあります。たとえば、ガードレールが呼び出すサービスが HTTP 500 を返す場合です。ランナーはクライアントの例外を伝播することがあります。`InputGuardrailTripwireTriggered` だけを捕捉すると、拒否は処理できますが、このエラーは捕捉できません。

[ストリーミング実行](streaming.md#choose-what-to-show-users)では、`result.stream_events()` を反復処理する `async for` ループの周囲でエラーを処理してください。並列実行のガードレールでは、チェックが失敗する前にテキストを受け取ることがあります。メインのエージェントが起動する前に必ず通過しなければならないチェックには、`run_in_parallel=False` を設定してください。ただし、チェック自体が失敗する可能性はあります。

ランナーに[セッション](sessions/index.md)を渡すと、入力ガードレールがユーザー入力を拒否した場合でも、デフォルトではその入力がセッションに保存されます。これは、どちらの実行モードでも、ストリーミングの有無にかかわらず適用されます。後で同じセッションを使って実行すると、拒否された入力がモデルに送信される可能性があります。その入力をセッション履歴に残さないようにするには、アプリ内でチェックし、通過した場合にのみランナーを呼び出してください。

### ハンドオフ後の入力ガードレール {#input-guardrails-after-a-handoff}

各ハンドオフ先のエージェントが受け取る内容をチェックするには、それらのエージェントに `input_guardrails` を設定し、ランナーに `RunConfig(run_handoff_input_guardrails=True)` を渡します。各ハンドオフの後、ランナーはハンドオフ先のエージェントのチェックをすべて通過してから、そのエージェントの最初のモデル呼び出しを行います。これは、`run_in_parallel=True` が設定されているガードレールにも適用されます。ランナーは `RunConfig.input_guardrails` を再実行しません。

トリップワイヤーが作動すると、ハンドオフ先でのモデル呼び出しが停止します。ただし、ハンドオフ元のエージェントのツール、ハンドオフのコールバック、ハンドオフ先のセットアップはすでに実行されている場合があります。

ローカル履歴を使用する場合、チェックには、ハンドオフフィルターとモデル入力フィルターが適用された後の入力項目が渡されます。新規の `auto_previous_response_id=True` チェーンを使用する場合、チェック対象には、サーバーに送信済みのツール実行結果など、同じ実行内のそれ以前の項目も含まれます。カスタムモデルから提供される追加のコンテキストは、ランナーではチェックできません。

ランナーはサーバーの履歴を取得しません。`conversation_id` を使用する場合、初期の `previous_response_id` を指定する場合、またはサーバー管理の履歴から再開する場合、ガードレール付きのハンドオフでは `UserError` が発生します。このオプションをサーバー管理の履歴および `call_model_input_filter` と組み合わせると、実行開始前に `UserError` が発生します。入力と履歴に関するその他の制約については、[`RunConfig.run_handoff_input_guardrails`][agents.run.RunConfig.run_handoff_input_guardrails] を参照してください。

承認待ちで一時停止する実行では、ローカル履歴を使用し、実行開始時と再開時の毎回、このオプションを有効にしてください。再開時に指定しなかった場合、ランナーは `UserError` を発生させます。このオプションを有効にして、同じ `RunState` で再試行してください。ガードレール付きのハンドオフ中に、ハンドオフ先で最初のモデル応答が正常に返る前に取得されたチェックポイントからは再開できません。

## 出力ガードレール {#output-guardrails}

出力ガードレールは 3 つのステップで実行されます。

1. まず、ガードレールはエージェントが生成した出力を受け取ります。
2. 次に、ガードレール関数が実行され、[`GuardrailFunctionOutput`][agents.guardrail.GuardrailFunctionOutput] を生成します。この出力は [`OutputGuardrailResult`][agents.guardrail.OutputGuardrailResult] にラップされます。
3. 最後に、[`.tripwire_triggered`][agents.guardrail.GuardrailFunctionOutput.tripwire_triggered] が true かどうかを確認します。true の場合は [`OutputGuardrailTripwireTriggered`][agents.exceptions.OutputGuardrailTripwireTriggered] 例外が発生するため、ユーザーに適切に応答したり、例外を処理したりできます。

!!! Note

    出力ガードレールはエージェントの最終出力を対象とするため、そのエージェントが *最後の* エージェントである場合にのみ実行されます。入力ガードレールと同様、ガードレールは通常、個々のエージェントに対応します。エージェントごとに異なるガードレールを使うため、関連するコードを同じ場所に置くと読みやすくなります。

    出力ガードレールは常にエージェントの実行が完了してから動作するため、`run_in_parallel` パラメーターはサポートしていません。

出力トリップワイヤーが作動した場合と、ガードレール関数が例外を発生させた場合とでは、セッションの動作が異なります。トリップワイヤーが作動すると、最終出力の候補は拒否されます。その際、ランナーは設定済みのセッションに対し、拒否された最終出力の候補を除外しつつ、完了済みのツール呼び出し項目とツール出力項目を、それらの呼び出しの再生に必要な推論コンテキストとともに永続化するよう求めます。ランナーはこのトリップワイヤーのルールを、ストリーミング実行と非ストリーミング実行の両方に適用します。ガードレール関数がトリップワイヤーの結果を返さずに例外を発生させた場合、ランナーは判定を不明として扱い、ガードレールの例外を通知する前に、完了済みの最終ターンの項目を永続化するよう、設定済みのセッションに求めます。そのセッションへの書き込みも失敗した場合は、書き込みエラーが優先されます。ストリーミング実行では、非ストリーミング実行と同じ順序で永続化が行われ、`stream_events()` から最終的な例外が発生します。出力ガードレールの実行中に [`RunResultStreaming.cancel()`][agents.result.RunResultStreaming.cancel] を即時キャンセルとして呼び出すと、実行中のガードレールがキャンセルされ、最終ターンのセッションへの書き込みは開始されません。

関数ツールの出力がそのまま最終出力になる場合、エージェントレベルの出力ガードレールが値をチェックする時点ではツールがすでに実行済みのため、追加の処理が必要です。[`Agent.tool_use_behavior`][agents.agent.Agent.tool_use_behavior] によってツールの実行結果が最終出力となり、それを出力トリップワイヤーが拒否した場合、SDK は、検証済みのフィールドから関数呼び出しと出力のペアを再構築できる場合に限り、再生可能なペアを保持します。保持される [`function_call_output`] ペイロードは、デフォルトのテキスト `"Output withheld by an output guardrail."` に置き換えられます。元のツール出力ペイロードは、セッション、`RunState`、ストリーミングされた実行結果の状態、サンドボックスのメモリ入力のいずれにも保持されません。一方、SDK は、関数の引数を含む、再生に必要な検証済みの関数呼び出しメタデータを保持します。そのため、そのメタデータに、拒否された出力にも含まれていたデータが残る場合があります。現在のレスポンスの [`OutputGuardrailResult`][agents.guardrail.OutputGuardrailResult] オブジェクトでも、`agent_output` が確定したプレースホルダーに置き換えられ、`output_info` がクリアされます。現在のレスポンスの [`ToolOutputGuardrailResult`][agents.tool_guardrails.ToolOutputGuardrailResult] オブジェクトは、許可または拒否を示す動作の種類を保持しますが、ペイロードを含む `output_info` や拒否メッセージは同じプレースホルダーに置き換えます。それ以前に受け入れられたターンやガードレールの結果は変更されません。レスポンスに推論やその他の安全にサニタイズできない形式が含まれる場合、SDK は拒否された出力ペイロードを保持せず、現在のレスポンスに対応する末尾部分をすべて破棄します。ガードレール関数が例外を発生させた場合、拒否の判定は返されていないため、関数ツールの出力で終了した完了済みのターンには、前述の例外発生時の永続化ルールが適用されます。

アプリケーションでデータを含まない別のプレースホルダーが必要な場合は、[`RunConfig.output_guardrail_blocked_message`][agents.run.RunConfig.output_guardrail_blocked_message] に空でない文字列または同期フォーマッターを設定してください。フォーマッターには、SDK のデフォルト値、ガードレール名、エージェント、現在の実行コンテキストを含む [`OutputGuardrailBlockedMessageArgs`][agents.run.OutputGuardrailBlockedMessageArgs] が渡されます。拒否されたツール出力やガードレールの `output_info` が渡されることはありません。返されたテキストは、サニタイズ済みのツール出力で終了したターンを SDK が保持する箇所で永続化され、再生されます。そのため、機密データを含めず、実行コンテキストから秘密情報をコピーしないでください。フォーマッターが例外を発生させるか、`None`、空の値、文字列以外の値、または awaitable を返す場合、SDK はデフォルトのプレースホルダーを使用します。非同期フォーマッター関数は、`RunConfig` の生成時に拒否されます。

```python
from agents import OutputGuardrailBlockedMessageArgs, RunConfig


def blocked_message(args: OutputGuardrailBlockedMessageArgs[dict[str, str]]) -> str:
    return f"Output blocked by policy: {args.guardrail_name}."


run_config = RunConfig(output_guardrail_blocked_message=blocked_message)
```

## ツールガードレール {#tool-guardrails}

ツールガードレールは **`FunctionTool` インスタンス** をラップし、そのツールの呼び出しを実行前後に検証したり、ブロックしたりできます。ツール自体に設定され、そのツールが呼び出されるたびに実行されます。

- ツール入力ガードレールはツールの実行前に動作し、呼び出しをスキップしたり、出力をメッセージに置き換えたり、トリップワイヤーを作動させたりできます。
- ツール出力ガードレールはツールの実行後に動作し、出力を置き換えたり、トリップワイヤーを作動させたりできます。
- 関数ツールに承認が必要な場合、ツール入力ガードレールは通常、承認後かつ実行直前に動作します。承認待ちによる中断が通知される前に入力チェックを実行したい場合は、[`RunConfig.tool_execution`][agents.run.RunConfig.tool_execution] に [`ToolExecutionConfig(pre_approval_tool_input_guardrails=True)`][agents.run.ToolExecutionConfig] を設定してください。この承認前チェックを通過した呼び出しも、承認後、ツールが実行される前に再度チェックされます。
- ツールガードレールは、`FunctionTool` の実行パイプラインを使用します。`tool` または [`function_tool`][agents.tool.function_tool] で作成したカスタムツールに直接設定できます。ローカル MCP サーバーで `tool_input_guardrails` と `tool_output_guardrails` を設定することもできます。この場合、SDK はサーバーが公開するすべてのツールにそれらのリストを適用します。ハンドオフは関数ツールのパイプラインではなく、SDK のハンドオフ用パイプラインを通るため、ハンドオフ呼び出し自体にツールガードレールは適用されません。ホスト型ツール (`WebSearchTool`、`FileSearchTool`、`HostedMCPTool`、`CodeInterpreterTool`、`ImageGenerationTool`) と組み込みの実行ツール (`ComputerTool`、`ShellTool`、`ApplyPatchTool`、`LocalShellTool`) は、このガードレール用パイプラインを使用しません。また、現時点で [`Agent.as_tool()`][agents.agent.Agent.as_tool] には、ツールガードレールを直接設定するためのオプションがありません。ローカル MCP の設定については、[MCP サーバーのツールガードレール](mcp.md#tool-guardrails)を参照してください。

詳しくは、以下のコード例を参照してください。

## トリップワイヤー {#tripwires}

エージェントの入力または出力がガードレールのチェックを通過しなかった場合、ガードレールはトリップワイヤーを作動させてそのことを通知できます。ランナーはただちに `InputGuardrailTripwireTriggered` または `OutputGuardrailTripwireTriggered` の例外を発生させ、エージェントの実行を停止します。ツールガードレールでは、対応する `ToolInputGuardrailTripwireTriggered` と `ToolOutputGuardrailTripwireTriggered` の例外が使用されます。

エージェントレベルのトリップワイヤーでは、例外の `guardrail_result` で、トリップワイヤーを作動させたガードレールを特定できます。ランナーが入力トリップワイヤー例外を発生させた場合、`exception.run_data.input_guardrail_results` には、トリップワイヤーを作動させた結果も含め、実行停止前に完了したすべての入力ガードレールの結果が含まれます。出力トリップワイヤーでも、同様に蓄積された結果を `exception.run_data.output_guardrail_results` から取得できます。

一方、ツールのトリップワイヤー例外では、トリップワイヤーを作動させた `guardrail` と `output` が直接公開されます。これらの例外の `run_data.tool_input_guardrail_results` と `run_data.tool_output_guardrail_results` のリストには、失敗前に完了したターンで蓄積された結果が保持されます。トリップワイヤーを作動させた結果は、例外の `output` から取得できます。`MaxTurnsExceeded` など、ランナーが管理するその他の失敗でも、完了済みのツールガードレールの結果はこれらのリストに保持されます。`stream_events()` が例外を発生させた後は、ストリーミングされた実行結果からも、蓄積されたエージェントとツールのガードレール結果の同じリストを参照できます。ランナーが管理する実行経路の外で例外が発生した場合、`run_data` は `None` になることがあります。

## ガードレールの実装 {#implementing-a-guardrail}

入力を受け取り、[`GuardrailFunctionOutput`][agents.guardrail.GuardrailFunctionOutput] を返す関数を用意する必要があります。この例では、関数の内部でエージェントを実行します。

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
2. エージェントの入力とコンテキストを受け取り、結果を返すガードレール関数です。
3. ガードレールの結果には追加情報を含めることができます。
4. ワークフローを定義するエージェント本体です。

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

1. エージェント本体の出力型です。
2. ガードレールの出力型です。
3. エージェントの出力を受け取り、結果を返すガードレール関数です。
4. ワークフローを定義するエージェント本体です。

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