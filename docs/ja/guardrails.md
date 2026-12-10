---
search:
  exclude: true
---
# ガードレール

ガードレールを使用すると、ユーザー入力とエージェント出力のチェックおよび検証を行えます。たとえば、非常に高性能で、その分低速かつ高コストなモデルを使用して顧客のリクエストに対応するエージェントがあるとします。悪意のあるユーザーに、数学の宿題を手伝うようモデルへ依頼されることは避けたいでしょう。そのため、高速で低コストなモデルを使用してガードレールを実行できます。ガードレールが悪意のある使用を検出した場合、即座にエラーを発生させ、時間とコストを節約できます。ブロッキング実行では、高コストなモデルが起動しないことが保証されます。一方、並列実行では、ガードレールが完了する前に高コストなモデルがすでに起動している可能性があります。詳細については、以下の「実行モード」を参照してください。

ガードレールには 2 種類あります。

1. 入力ガードレールは、最初のユーザー入力をチェックし、ハンドオフ後の入力もチェックできます。
2. 出力ガードレールは、エージェントの最終出力に対して実行されます。

## ワークフローの境界 {#workflow-boundaries}

ガードレールはエージェントとツールに関連付けられますが、ワークフロー内で実行されるタイミングはすべて同じではありません。

-   **入力ガードレール** は、デフォルトでは最初のエージェントに対してのみ実行されます。また、[各ハンドオフ後に宛先エージェントの入力をチェック](#input-guardrails-after-a-handoff)することもできます。
-   **出力ガードレール** は、最終出力を生成するエージェントに対してのみ実行されます。
-   **ツールガードレール** は、ガードレールが設定された関数ツールが呼び出されるたびに実行されます。これには、サーバーでガードレールが構成されているローカル MCP ツールも含まれ、入力ガードレールは実行前、出力ガードレールは実行後に実行されます。

マネージャー、ハンドオフ、または委任先のスペシャリストを含むワークフローで、カスタム関数ツールの各呼び出し前後にチェックが必要な場合は、エージェントレベルの入力／出力ガードレールだけに依存せず、ツールガードレールを使用してください。

## 入力ガードレール {#input-guardrails}

ガードレールは外部分類器を直接呼び出すことができ、別のエージェントを実行する必要はありません。ネイティブの OpenAI Decisions クライアントの例については、[Decisions API](models/index.md#decisions-api) を参照してください。

入力ガードレールは、次の 3 ステップで実行されます。

1. まず、ガードレールはエージェントに渡されたものと同じ入力を受け取ります。
2. 次に、ガードレール関数が実行されて [`GuardrailFunctionOutput`][agents.guardrail.GuardrailFunctionOutput] を生成し、それが [`InputGuardrailResult`][agents.guardrail.InputGuardrailResult] にラップされます。
3. 最後に、[`.tripwire_triggered`][agents.guardrail.GuardrailFunctionOutput.tripwire_triggered] が true かどうかを確認します。true の場合は [`InputGuardrailTripwireTriggered`][agents.exceptions.InputGuardrailTripwireTriggered] 例外が発生するため、ユーザーに適切に応答するか、例外を処理できます。

### 実行モード {#execution-modes}

最初の入力に対して、ガードレールは 2 つの実行モードをサポートします。

- **並列実行** （デフォルト、`run_in_parallel=True`）: ガードレールは、エージェントの実行と同時に実行されます。両方が同時に開始されるため、レイテンシーを最小限に抑えられます。ただし、ガードレールのトリップワイヤーが作動した場合、キャンセルされる前にエージェントがすでにトークンを消費し、ツールを実行している可能性があります。

- **ブロッキング実行** （`run_in_parallel=False`）: ガードレールは、エージェントが起動する *前に* 実行され、完了します。ガードレールのトリップワイヤーが作動した場合、エージェントは一切実行されないため、トークンの消費とツールの実行を防止できます。コストを最適化したい場合や、ツール呼び出しによる潜在的な副作用を回避したい場合に最適です。

ランナーに[セッション](sessions/index.md)を渡した場合、入力ガードレールによって拒否された場合でも、デフォルトではユーザー入力が保存されます。これは、ストリーミングの有無にかかわらず、どちらのモードにも適用されます。同じセッションを使用した後続の実行で、拒否された入力がモデルに送信される可能性があります。その入力をセッション履歴に残さないようにするには、アプリでチェックし、チェックに合格した場合のみランナーを呼び出してください。

### ハンドオフ後の入力ガードレール {#input-guardrails-after-a-handoff}

各宛先エージェントが受け取る内容をチェックするには、それらのエージェントに `input_guardrails` を設定し、ランナーに `RunConfig(run_handoff_input_guardrails=True)` を渡します。各ハンドオフ後、ランナーは宛先エージェントの最初のモデル呼び出しを行う前に、そのエージェントのチェックが成功するまで待機します。これは、`run_in_parallel=True` で構成されたガードレールにも適用されます。ランナーは `RunConfig.input_guardrails` を再実行しません。

トリップワイヤーが作動すると、宛先モデルの呼び出しが停止します。ソースエージェント上のツール、ハンドオフコールバック、宛先のセットアップは、すでに実行されている可能性があります。

ローカル履歴を使用する場合、チェックはハンドオフとモデル入力フィルターの適用後の入力項目を受け取ります。新しい `auto_previous_response_id=True` チェーンを使用する場合、チェックには、サーバーへすでに送信されたツールの実行結果など、同じ実行内の以前の項目も含まれます。ランナーは、カスタムモデルから提供される追加コンテキストをチェックできません。

ランナーはサーバー履歴を取得しません。`conversation_id` を使用する場合、初期 `previous_response_id` を指定する場合、またはサーバー管理履歴を再開する場合、ガードレール付きハンドオフは `UserError` を発生させます。このオプションをサーバー管理履歴および `call_model_input_filter` と組み合わせると、実行開始前に `UserError` が発生します。入力と履歴に関するその他の制限については、[`RunConfig.run_handoff_input_guardrails`][agents.run.RunConfig.run_handoff_input_guardrails] を参照してください。

承認待ちで一時停止する実行では、ローカル履歴を使用し、開始時と再開のたびにこのオプションを有効にしてください。再開時にこのオプションを省略すると、ランナーは `UserError` を発生させます。このオプションを有効にして、同じ `RunState` を再試行してください。ガードレール付きハンドオフ中、宛先から最初のモデル応答が正常に返される前に取得されたチェックポイントは再開できません。

## 出力ガードレール {#output-guardrails}

出力ガードレールは、次の 3 ステップで実行されます。

1. まず、ガードレールはエージェントが生成した出力を受け取ります。
2. 次に、ガードレール関数が実行されて [`GuardrailFunctionOutput`][agents.guardrail.GuardrailFunctionOutput] を生成し、それが [`OutputGuardrailResult`][agents.guardrail.OutputGuardrailResult] にラップされます。
3. 最後に、[`.tripwire_triggered`][agents.guardrail.GuardrailFunctionOutput.tripwire_triggered] が true かどうかを確認します。true の場合は [`OutputGuardrailTripwireTriggered`][agents.exceptions.OutputGuardrailTripwireTriggered] 例外が発生するため、ユーザーに適切に応答するか、例外を処理できます。

!!! Note

    出力ガードレールはエージェントの最終出力に対して実行することを意図しているため、エージェントのガードレールは、そのエージェントが *最後の* エージェントである場合にのみ実行されます。入力ガードレールと同様に、このような設計になっているのは、ガードレールが実際のエージェントに関連する傾向があるためです。エージェントごとに異なるガードレールを実行するため、コードを同じ場所に配置すると可読性が向上します。

    出力ガードレールは常にエージェントの完了後に実行されるため、`run_in_parallel` パラメーターはサポートされません。

出力トリップワイヤーと、ガードレール関数によって発生した例外とでは、セッションの動作が異なります。トリップワイヤーは、最終出力の候補を拒否します。トリップワイヤーが作動すると、ランナーは構成済みセッションに対して、すでに完了したツール呼び出し項目とツール出力項目を、それらの呼び出しの再実行に必要な推論コンテキストとともに永続化するよう要求しますが、拒否された最終出力候補は除外します。ランナーは、このトリップワイヤーの規則をストリーミング実行と非ストリーミング実行の両方に適用します。ガードレール関数がトリップワイヤーの実行結果を返す代わりに例外を発生させた場合、ランナーは判定を不明として扱い、ガードレール例外を表面化する前に、完了した最終ターンの項目を永続化するよう構成済みセッションに要求します。そのセッションへの書き込みも失敗した場合は、セッション書き込みエラーが優先されます。ストリーミング実行では、非ストリーミング実行と同じ永続化順序が使用され、`stream_events()` から終端例外が発生します。出力ガードレールの実行中に [`RunResultStreaming.cancel()`][agents.result.RunResultStreaming.cancel] を即座に呼び出すと、実行中のガードレールがキャンセルされ、最終ターンのセッション書き込みは開始されません。

終端となる関数ツール出力には追加の処理が必要です。これは、エージェントレベルの出力ガードレールが値をチェックする前に、ツールがすでに実行されているためです。[`Agent.tool_use_behavior`][agents.agent.Agent.tool_use_behavior] によってそのツールの実行結果が最終出力になり、出力トリップワイヤーによって拒否された場合、SDK は検証済みフィールドから呼び出しと出力のペアを再構築できる場合に限り、再実行可能な関数呼び出し／出力のペアを保持します。保持される `function_call_output` ペイロードは、デフォルトテキスト `"Output withheld by an output guardrail."` に置き換えられます。元のツール出力ペイロードは、セッション、`RunState`、ストリーミングされた実行結果の状態、サンドボックスメモリ入力には保持されません。SDK は、関数引数を含め、再実行に必要な検証済み関数呼び出しメタデータを保持します。そのため、このメタデータには、拒否された出力にも含まれていたデータが含まれる可能性があります。現在の応答の [`OutputGuardrailResult`][agents.guardrail.OutputGuardrailResult] オブジェクトでも、`agent_output` が解決済みのプレースホルダーに置き換えられ、`output_info` がクリアされます。現在の応答の [`ToolOutputGuardrailResult`][agents.tool_guardrails.ToolOutputGuardrailResult] オブジェクトでは、許可／拒否の動作タイプは維持されますが、ペイロードを含む `output_info` と拒否メッセージは同じプレースホルダーに置き換えられます。以前に受理されたターンとガードレールの実行結果は変更されません。応答に推論や、SDK が安全にサニタイズできない別の形式が含まれている場合、SDK は拒否された出力ペイロードを保持せず、現在の応答のサフィックス全体を破棄します。例外を発生させたガードレール関数は拒否判定を返していないため、完了した終端ツールのターンには、前述の例外発生時の永続化動作が適用されます。

アプリケーションで別のデータを含まないプレースホルダーが必要な場合は、[`RunConfig.output_guardrail_blocked_message`][agents.run.RunConfig.output_guardrail_blocked_message] に空でない文字列または同期フォーマッターを設定してください。フォーマッターは、SDK のデフォルト値、ガードレール名、エージェント、アクティブな実行コンテキストを含む [`OutputGuardrailBlockedMessageArgs`][agents.run.OutputGuardrailBlockedMessageArgs] を受け取ります。拒否されたツール出力やガードレールの `output_info` を受け取ることはありません。返されたテキストは、SDK がサニタイズ済みの終端ツールのターンを保持するすべての場所で永続化および再実行されるため、機密データを含めず、実行コンテキストからシークレットをコピーしないでください。フォーマッターが例外を発生させる場合、`None` を返す場合、空または文字列以外の値を返す場合、あるいは awaitable を生成する場合、SDK はデフォルトのプレースホルダーを使用します。`RunConfig` の構築時、非同期フォーマッター関数は拒否されます。

```python
from agents import OutputGuardrailBlockedMessageArgs, RunConfig


def blocked_message(args: OutputGuardrailBlockedMessageArgs[dict[str, str]]) -> str:
    return f"Output blocked by policy: {args.guardrail_name}."


run_config = RunConfig(output_guardrail_blocked_message=blocked_message)
```

## ツールガードレール {#tool-guardrails}

ツールガードレールは **`FunctionTool` インスタンス** をラップし、それらのツールの呼び出しを実行前後に検証またはブロックできるようにします。ツール自体に構成され、そのツールが呼び出されるたびに実行されます。

- 入力ツールガードレールは、ツールの実行前に実行され、呼び出しをスキップする、出力をメッセージに置き換える、またはトリップワイヤーを作動させることができます。
- 出力ツールガードレールは、ツールの実行後に実行され、出力を置き換える、またはトリップワイヤーを作動させることができます。
- 関数ツールに承認が必要な場合、通常、入力ツールガードレールは承認後、実行直前に実行されます。保留中の承認による中断が通知される前にこれらの入力チェックを実行する場合は、[`RunConfig.tool_execution`][agents.run.RunConfig.tool_execution] を [`ToolExecutionConfig(pre_approval_tool_input_guardrails=True)`][agents.run.ToolExecutionConfig] に設定してください。この承認前チェックに合格した呼び出しも、ツール実行前の承認後に再度チェックされます。
- ツールガードレールは、`FunctionTool` 実行パイプラインを使用します。`tool` または [`function_tool`][agents.tool.function_tool] で作成されたカスタムツールに直接設定できます。ローカル MCP サーバーで `tool_input_guardrails` と `tool_output_guardrails` を設定することもできます。SDK は、それらのリストをそのサーバーが公開するすべてのツールに設定します。ハンドオフは関数ツールのパイプラインではなく SDK のハンドオフパイプラインを経由するため、ツールガードレールはハンドオフ呼び出し自体には適用されません。ホスト型ツール（`WebSearchTool`、`FileSearchTool`、`HostedMCPTool`、`CodeInterpreterTool`、`ImageGenerationTool`）と組み込み実行ツール（`ComputerTool`、`ShellTool`、`ApplyPatchTool`、`LocalShellTool`）では、このガードレールパイプラインは使用されません。また、[`Agent.as_tool()`][agents.agent.Agent.as_tool] は現在、ツールガードレールのオプションを直接公開していません。ローカル MCP の構成については、[MCP サーバーのツールガードレール](mcp.md#tool-guardrails)を参照してください。

詳細については、以下のコードスニペットを参照してください。

## トリップワイヤー {#tripwires}

エージェントの入力または出力がガードレールに合格しなかった場合、ガードレールはトリップワイヤーによってそのことを通知できます。ランナーは即座に `InputGuardrailTripwireTriggered` または `OutputGuardrailTripwireTriggered` 例外を発生させ、エージェントの実行を停止します。ツールガードレールでは、対応する `ToolInputGuardrailTripwireTriggered` および `ToolOutputGuardrailTripwireTriggered` 例外が使用されます。

エージェントレベルのトリップワイヤーでは、例外の `guardrail_result` によって、トリップワイヤーを作動させたガードレールを特定できます。ランナーが発生させた入力トリップワイヤーの場合、`exception.run_data.input_guardrail_results` には、実行が停止する前に完了したすべての入力ガードレールの実行結果が含まれ、トリップワイヤーを作動させた実行結果も含まれます。出力トリップワイヤーでは、同等の累積実行結果が `exception.run_data.output_guardrail_results` を通じて提供されます。

一方、ツールトリップワイヤー例外では、トリガーとなった `guardrail` と `output` が直接公開されます。その `run_data.tool_input_guardrail_results` および `run_data.tool_output_guardrail_results` リストには、失敗前に完了したターンから累積された実行結果が保持されます。トリガーとなった実行結果は、例外の `output` から取得できます。`MaxTurnsExceeded` など、ランナーが管理するその他の失敗でも、完了したツールガードレールの実行結果がこれらのリストに保持されます。`stream_events()` が例外を発生させた後、ストリーミングされた実行結果には、累積された同じエージェントおよびツールガードレールの実行結果リストが公開されます。ランナーが管理する実行パスの外部で例外が発生した場合、`run_data` は `None` になる可能性があります。

## ガードレールの実装 {#implementing-a-guardrail}

入力を受け取り、[`GuardrailFunctionOutput`][agents.guardrail.GuardrailFunctionOutput] を返す関数を用意する必要があります。この例では、内部でエージェントを実行することで実装します。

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
2. これは、エージェントの入力／コンテキストを受け取り、実行結果を返すガードレール関数です。
3. ガードレールの実行結果には追加情報を含めることができます。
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
3. これは、エージェントの出力を受け取り、実行結果を返すガードレール関数です。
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