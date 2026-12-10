---
search:
  exclude: true
---
# ヒューマン・イン・ザ・ループ

ヒューマン・イン・ザ・ループ（HITL）フローを使用すると、機密性の高いツール呼び出しを人が承認または拒否するまで、エージェントの実行を一時停止できます。ツールは承認が必要なタイミングを宣言し、実行結果は保留中の承認を中断として提示します。また、`RunState` を使用すると、一時停止した実行をシリアライズし、決定後に再開できます。

この承認機構は実行全体に適用され、現在のトップレベルエージェントだけに限定されません。ツールが現在のエージェントに属する場合、ハンドオフを通じて到達したエージェントに属する場合、またはネストされた [`Agent.as_tool()`][agents.agent.Agent.as_tool] の実行に属する場合も、同じパターンが適用されます。ネストされた `Agent.as_tool()` の場合でも、中断は外側の実行に提示されるため、外側の `RunState` で承認または拒否し、元のトップレベルの実行を再開します。

`Agent.as_tool()` では、承認が 2 つの異なるレイヤーで発生する可能性があります。エージェントツール自体が `Agent.as_tool(..., needs_approval=...)` を通じて承認を要求する場合と、ネストされた実行の開始後に、ネストされたエージェント内のツールが独自の承認を要求する場合です。どちらも、同じ外側の実行の中断フローを通じて処理されます。

このページでは、`interruptions` を使用した手動承認フローを中心に説明します。アプリがコード内で決定できる場合、一部のツールタイプではプログラムによる承認コールバックもサポートされており、実行を一時停止せずに続行できます。

## 承認が必要なツールの指定 {#marking-tools-that-need-approval}

常に承認を要求するには `needs_approval` を `True` に設定します。または、呼び出しごとに判断する非同期関数を指定します。この callable は、実行コンテキスト、解析済みのツールパラメーター、およびツール呼び出し ID を受け取ります。

SDK が引数を安全に検査できない場合、callable の承認ルールは安全側に倒して承認を必須とします。引数が欠落している、空である、空白のみを含む、不正な JSON である、有効な JSON でもオブジェクトではない（たとえば、`null` やリスト）、または `NaN`、`Infinity`、`-Infinity` などの非標準定数を含む場合、callable は呼び出されず、手動承認が必要になります。この動作は、Runner と Realtime のツール呼び出しで同じです。

```python
from agents import Agent
from agents.decorators import tool


@tool(needs_approval=True)
async def cancel_order(order_id: int) -> str:
    return f"Cancelled order {order_id}"


async def requires_review(_ctx, params, _call_id) -> bool:
    return "refund" in params.get("subject", "").lower()


@tool(needs_approval=requires_review)
async def send_email(subject: str, body: str) -> str:
    return f"Sent '{subject}'"


agent = Agent(
    name="Support agent",
    instructions="Handle tickets and ask for approval when needed.",
    tools=[cancel_order, send_email],
)
```

`needs_approval` は、[`function_tool`][agents.tool.function_tool]、[`Agent.as_tool`][agents.agent.Agent.as_tool]、[`ShellTool`][agents.tool.ShellTool]、および [`ApplyPatchTool`][agents.tool.ApplyPatchTool] で使用できます。ローカル MCP サーバーも、[`MCPServerStdio`][agents.mcp.server.MCPServerStdio]、[`MCPServerSse`][agents.mcp.server.MCPServerSse]、および [`MCPServerStreamableHttp`][agents.mcp.server.MCPServerStreamableHttp] の `require_approval` を通じて承認をサポートします。ホスト型 MCP サーバーでは、[`HostedMCPTool`][agents.tool.HostedMCPTool] を `tool_config={"require_approval": "always"}` および任意の `on_approval_request` コールバックとともに使用することで承認をサポートします。Shell ツールと apply_patch ツールは、中断を提示せずに自動承認または自動拒否する場合、`on_approval` コールバックを受け付けます。

ローカルの `ShellTool` と `ApplyPatchTool` では、承認はオプトインです。`needs_approval` のデフォルトは `False` です。`on_approval` コールバックだけでは承認は有効になりません。`needs_approval=True` または callable の承認ポリシーも設定してください。SDK は、承認が必要で、既存の承認決定がない呼び出しに対してのみコールバックを呼び出します。実行に関する責任と設定例については、[ローカル Shell とファイル編集の承認](tools.md#approval-for-local-shell-and-file-edits)を参照してください。

`ComputerTool` では、Responses API が返す安全性チェックを受け入れるか拒否するために `on_safety_check` を使用します。このコールバックは、保留中のチェックがあるコンピュータ呼び出しに対してのみ実行され、このページで説明する一時停止と再開の承認フローは使用しません。詳細と例については、[コンピュータの安全性チェック](tools.md#pending-computer-safety-checks)を参照してください。

## 承認フローの仕組み {#how-the-approval-flow-works}

1. モデルがツール呼び出しを出力すると、ランナーはその承認ルール（`needs_approval`、`require_approval`、またはホスト型 MCP の同等機能）を評価します。
2. そのツール呼び出しに対する承認決定が [`RunContextWrapper`][agents.run_context.RunContextWrapper] にすでに保存されている場合、ランナーは確認を求めずに続行します。呼び出しごとの承認は、特定の呼び出し ID に限定されます。同じツール ID に対する今後の呼び出しでも同じ決定を維持するには、`always_approve=True` または `always_reject=True` を渡します。
3. 承認ルールで承認が必要とされ、そのツール呼び出しに対する決定が保存されていない場合、実行は一時停止します。`RunResult.interruptions`（または `RunResultStreaming.interruptions`）には、`agent.name`、`tool_name`、`arguments` などの詳細を持つ [`ToolApprovalItem`][agents.items.ToolApprovalItem] エントリが含まれます。これには、ハンドオフ後またはネストされた `Agent.as_tool()` の実行内で発生した承認も含まれます。
4. `result.to_state()` を使用して実行結果を `RunState` に変換し、`state.approve(...)` または `state.reject(...)` を呼び出してから、`Runner.run(agent, state)` または `Runner.run_streamed(agent, state)` で再開します。ここで、`agent` はその実行の元のトップレベルエージェントです。
5. 再開された実行は中断した箇所から続行し、新たな承認が必要になった場合は、このフローに再度入ります。

`ScriptedModel` を使用して両方の決定を実行可能な形でテストする方法については、[ツールの承認と拒否のテスト](testing.md#test-tool-approval-and-rejection)を参照してください。

`always_approve=True` または `always_reject=True` で作成された固定決定は、承認情報を保持する `RunContextWrapper` が再利用される間、個別の `Runner.run(...)` または `Runner.run_streamed(...)` 呼び出しをまたいでも有効なままです。新しい実行に通常のアプリケーションコンテキストオブジェクトを渡すと、新しいラッパーが作成されます。そのオブジェクトだけを再利用しても、承認は引き継がれません。`RunState` も固定決定を保存するため、後で一時停止した実行を再開するときに、`state.to_string()` / `RunState.from_string(...)` および `state.to_json()` / `RunState.from_json(...)` を行っても決定が維持されます。

呼び出し ID に対する明示的な決定は、ツールのデフォルトより優先されます。たとえば、呼び出し A を拒否した後、同じツールの呼び出し B を `always_approve=True` で承認しても、呼び出し A は拒否されたままです。デフォルトを再度変更しても、両方の決定は維持されます。

関数ツールの場合、固定決定は承認を要求したエージェントに限定されます。別のエージェントの関数ツールは、ツール名が同じという理由だけで決定を継承することはありません。

!!! warning "永続化された Shell とファイル編集の決定はエージェント単位ではありません"

    ローカルの [`ShellTool`][agents.tool.ShellTool] と [`ApplyPatchTool`][agents.tool.ApplyPatchTool] では、固定決定は所有するエージェント、executor、editor ではなく、ツールのタイプと名前に一致します。エージェントが承認状態を共有している場合、`always_approve=True` の決定は、executor や editor の権限が異なる場合でも、ハンドオフ後に別のエージェントが持つ同じタイプおよび名前のツールへ適用される可能性があります。デフォルト名は、それぞれ `shell` と `apply_patch` です。この固定承認が適用される場合、SDK は再度確認を求めず、移行先ツールの `needs_approval` ポリシーや `on_approval` コールバックも再評価しません。`always_reject=True` の決定も同じように共有されます。

    executor や editor の権限が異なる場合は、呼び出しごとの決定を使用してください。`always_approve` と `always_reject` をデフォルトの `False` のままにして、`state.approve(interruption)` または `state.reject(interruption)` を呼び出します。新しい Shell またはファイル編集の呼び出しごとに人による決定を必須にするには、`needs_approval=True` も設定し、`on_approval` は省略します。呼び出しごとの決定によって、既存の固定決定が消去されることはありません。

    異なる実行権限で新しい実行を開始する場合は、承認を保持しているラッパーを再利用せず、新しい `RunContextWrapper` を使用してください。既存の `RunState` を再開すると、新しいコンテキストオブジェクトまたはラッパーを渡した場合でも、その承認は維持されます。コンテキストを上書きしても、承認状態はリセットされません。

[`HostedMCPTool`][agents.tool.HostedMCPTool] からの承認リクエストでは、Agents SDK は `server_label` とツール名の組み合わせによって固定ツール決定を識別します。あるホスト型 MCP サーバー上の `lookup_account` に対する常時承認の決定によって、別のサーバー上の同名ツールが承認されることはありません。Agents SDK は、ホスト型 MCP の承認リクエストに空でない両方の識別フィールドが含まれる場合にのみ、常時承認または常時拒否の決定を永続化します。

同じ処理内ですべての保留中の承認を解決する必要はありません。`interruptions` には、通常の関数ツール、ホスト型 MCP の承認、ネストされた `Agent.as_tool()` の承認を混在させることができます。一部の項目だけを承認または拒否して再実行すると、解決済みの呼び出しは続行できますが、未解決の呼び出しは `interruptions` に残り、実行は再び一時停止します。

## カスタム拒否メッセージ {#custom-rejection-messages}

デフォルトでは、拒否されたツール呼び出しに対して SDK の標準的な拒否テキストが実行へ返されます。このメッセージは、次の 2 つのレイヤーでカスタマイズできます。

-   実行全体のフォールバック：実行全体にわたる承認拒否について、モデルに表示されるデフォルトメッセージを制御するには、[`RunConfig.tool_error_formatter`][agents.run.RunConfig.tool_error_formatter] を設定します。
-   呼び出しごとの上書き：特定の拒否されたツール呼び出しに別のメッセージを提示する場合は、`state.reject(...)` に `rejection_message=...` を渡します。

両方が指定されている場合は、呼び出しごとの `rejection_message` が実行全体のフォーマッターより優先されます。

```python
from agents import RunConfig, ToolErrorFormatterArgs


def format_rejection(args: ToolErrorFormatterArgs[None]) -> str | None:
    if args.kind != "approval_rejected":
        return None
    return "Publish action was canceled because approval was rejected."


run_config = RunConfig(tool_error_formatter=format_rejection)

# Later, while resolving a specific interruption:
state.reject(
    interruption,
    rejection_message="Publish action was canceled because the reviewer denied approval.",
)
```

両方のレイヤーを組み合わせた完全な例については、[`examples/agent_patterns/human_in_the_loop_custom_rejection.py`](https://github.com/openai/openai-agents-python/tree/main/examples/agent_patterns/human_in_the_loop_custom_rejection.py) を参照してください。

## 自動承認の決定 {#automatic-approval-decisions}

手動の `interruptions` は最も汎用的なパターンですが、唯一の方法ではありません。

-   ローカルの [`ShellTool`][agents.tool.ShellTool] と [`ApplyPatchTool`][agents.tool.ApplyPatchTool] では、`on_approval` を使用してコード内で即座に承認または拒否できます。
-   [`HostedMCPTool`][agents.tool.HostedMCPTool] では、`tool_config={"require_approval": "always"}` を `on_approval_request` とともに使用することで、同様にプログラムによる決定を行えます。
-   通常の [`function_tool`][agents.tool.function_tool] ツールと [`Agent.as_tool()`][agents.agent.Agent.as_tool] は、このページの手動中断フローを使用します。

これらのコールバックが決定を返すと、人による応答を待つために一時停止することなく実行が続行されます。Realtime および音声セッション API については、[Realtime ガイド](realtime/guide.md)の承認フローを参照してください。

## ストリーミングとセッション {#streaming-and-sessions}

同じ中断フローは、ストリーミング実行でも機能します。ストリーミング実行が一時停止した後、イテレーターが完了するまで [`RunResultStreaming.stream_events()`][agents.result.RunResultStreaming.stream_events] の消費を続け、[`RunResultStreaming.interruptions`][agents.result.RunResultStreaming.interruptions] を確認して解決します。再開後の出力でもストリーミングを続ける場合は、[`Runner.run_streamed(...)`][agents.run.Runner.run_streamed] で再開します。このパターンのストリーミング版については、[ストリーミング](streaming.md)を参照してください。

セッションも使用している場合は、`RunState` から再開するときに同じセッションインスタンスを渡し続けるか、同じセッション ID とバッキングストア向けに設定された別のセッションオブジェクトを渡します。再開されたターンは、同じ保存済み会話履歴に追加されます。セッションのライフサイクルの詳細については、[セッション](sessions/index.md)を参照してください。

## 例：一時停止、承認、再開 {#example-pause-approve-resume}

以下のスニペットは、JavaScript の HITL ガイドと同じ流れを示します。ツールに承認が必要な場合に一時停止し、状態をディスクへ永続化して再読み込みし、決定を収集した後に再開します。

```python
import asyncio
import json
from pathlib import Path

from agents import Agent, Runner, RunState
from agents.decorators import tool


async def needs_oakland_approval(_ctx, params, _call_id) -> bool:
    return "Oakland" in params.get("city", "")


@tool(needs_approval=needs_oakland_approval)
async def get_temperature(city: str) -> str:
    return f"The temperature in {city} is 20° Celsius"


agent = Agent(
    name="Weather assistant",
    instructions="Answer weather questions with the provided tools.",
    tools=[get_temperature],
)

STATE_PATH = Path(".cache/hitl_state.json")


def prompt_approval(tool_name: str, arguments: str | None) -> bool:
    answer = input(f"Approve {tool_name} with {arguments}? [y/N]: ").strip().lower()
    return answer in {"y", "yes"}


async def main() -> None:
    result = await Runner.run(agent, "What is the temperature in Oakland?")

    while result.interruptions:
        # Persist the paused state.
        state = result.to_state()
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        STATE_PATH.write_text(state.to_string())

        # Load the state later (could be a different process).
        stored = json.loads(STATE_PATH.read_text())
        state = await RunState.from_json(agent, stored)

        for interruption in result.interruptions:
            approved = await asyncio.get_running_loop().run_in_executor(
                None, prompt_approval, interruption.name or "unknown_tool", interruption.arguments
            )
            if approved:
                state.approve(interruption, always_approve=False)
            else:
                state.reject(interruption)

        result = await Runner.run(agent, state)

    print(result.final_output)


if __name__ == "__main__":
    asyncio.run(main())
```

この例では、`prompt_approval` は `input()` を使用し、`run_in_executor(...)` で実行されるため同期処理です。承認元がすでに非同期である場合（たとえば、HTTP リクエストや非同期データベースクエリ）、`async def` 関数を使用し、それを直接 `await` できます。

承認のために一時停止する可能性がある実行でストリーミングを使用するには、`Runner.run_streamed` を呼び出し、完了するまで `result.stream_events()` を消費してから、上記と同じ `result.to_state()` および再開の手順に従います。

## リポジトリのパターンとコード例 {#repository-patterns-and-examples}

- **ストリーミング承認**：`examples/agent_patterns/human_in_the_loop_stream.py` は、`stream_events()` を最後まで処理し、保留中のツール呼び出しを承認してから `Runner.run_streamed(agent, state)` で再開する方法を示します。
- **カスタム拒否テキスト**：`examples/agent_patterns/human_in_the_loop_custom_rejection.py` は、承認が拒否された場合に、実行レベルの `tool_error_formatter` と呼び出しごとの `rejection_message` の上書きを組み合わせる方法を示します。
- **ツールとしてのエージェントの承認**：`Agent.as_tool(..., needs_approval=...)` は、委任されたエージェントタスクにレビューが必要な場合に、同じ中断フローを適用します。ネストされた中断も外側の実行に提示されるため、ネストされたエージェントではなく、元のトップレベルエージェントを再開します。
- **ローカルの Shell および apply_patch ツール**：`ShellTool` と `ApplyPatchTool` も `needs_approval` をサポートします。呼び出しごとの決定には、`state.approve(interruption)` または `state.reject(interruption)` を使用します。`always_approve=True` と `always_reject=True` のオプションは、決定を `RunContextWrapper` と `RunState` に永続化します。これらのオプションを使用する前に、[承認スコープに関する警告](#how-the-approval-flow-works)を確認してください。コールバック内で承認を解決するには、`on_approval` を指定します。`examples/tools/shell.py` は、デフォルトで Operator に確認を求める対話型コールバックを示します。既存の承認決定がない Shell 呼び出しを自動的に拒否するには、`ShellTool` で `needs_approval=True` と `on_approval=lambda _context, _item: {"approve": False, "reason": "Disabled by policy"}` を設定します。代わりにアプリケーションが一時停止した実行をレビューできるようにするには、中断を処理します（`examples/tools/shell_human_in_the_loop.py` を参照）。ホスト型 Shell 環境は、`needs_approval` または `on_approval` をサポートしません。[ツールガイド](tools.md)を参照してください。
- **ローカル MCP サーバー**：MCP ツール呼び出しを制御するには、`MCPServerStdio` / `MCPServerSse` / `MCPServerStreamableHttp` で `require_approval` を使用します（`examples/mcp/get_all_mcp_tools_example/main.py` と `examples/mcp/tool_filter_example/main.py` を参照）。
- **ホスト型 MCP サーバー**：HITL を強制するには、`HostedMCPTool` で `tool_config={"require_approval": "always"}` を設定します。任意で `on_approval_request` を指定し、自動承認または自動拒否できます（`examples/hosted_mcp/human_in_the_loop.py` と `examples/hosted_mcp/on_approval.py` を参照）。信頼できるサーバーには `"never"` を使用します（`examples/hosted_mcp/simple.py`）。
- **セッションとメモリ**：ターン間で会話履歴を維持するには、`Runner.run` にセッションを渡します。一時停止した実行を再開するときに承認決定を維持するには、`RunState` を使用します。SQLite および OpenAI Conversations のセッションバリアントは、`examples/memory/memory_session_hitl_example.py` と `examples/memory/openai_session_hitl_example.py` にあります。
- **Realtime エージェント**：Realtime デモでは、`RealtimeSession` 上の `approve_tool_call` / `reject_tool_call` を通じてツール呼び出しを承認または拒否する WebSocket メッセージを公開しています（サーバー側のハンドラーについては `examples/realtime/app/server.py`、API サーフェスについては [Realtime ガイド](realtime/guide.md#tool-approvals)を参照）。

## 長時間実行される承認 {#long-running-approvals}

`RunState` は、永続性を持つように設計されています。保留中の作業をデータベースまたはキューに保存するには、`state.to_json()` または `state.to_string()` を使用し、後で `RunState.from_json(...)` または `RunState.from_string(...)` を使用して再作成します。

### サーバーでの承認状態の保持 {#keep-approval-state-on-the-server}

シリアライズされた `RunState` には、承認決定、保留中のツール呼び出し、ツール引数を含む実行状態が格納されています。SDK はこの状態を復元しますが、`RunState.from_json()` と `RunState.from_string()` は、スナップショットまたはそれを送信した人物を認証しません。信頼できるストレージから取得したスナップショット、またはアプリケーションが完全性と所有権をすべて検証したスナップショットだけをデシリアライズしてください。スキーマチェックやツール呼び出しのフィンガープリントでは、スナップショットを認証できません。

ブラウザーまたはモバイルの承認インターフェースでは、完全なスナップショットをアプリケーションが管理するサーバーストレージに保持してください。レビュアーには、表示権限のあるツールの詳細と、保留中の決定を表す不透明な識別子だけを送信します。ツール名と引数は信頼できない表示コンテンツとして扱い、HTML へレンダリングするときにエスケープしてください。

決定を受信したら、サーバーは次の処理を行う必要があります。

1. アプリケーションのセッションまたは認証ミドルウェアを使用して、レビュアーを認証します。承認リクエストの本文からレビュアーの ID を取得しないでください。
2. 保存された実行と選択された保留中の呼び出しに対して、そのレビュアーが操作する権限を持つことを確認します。実行 ID または決定 ID を所持しているだけでは、認可されたことにはなりません。
3. 送信された決定の識別子とブール値の決定を、サーバーに保存されている保留中のリクエストと照合して検証します。サーバーが所有するスナップショットを読み込み、`state.get_interruptions()` で保留中の項目を取得します。クライアントから置換用のツール呼び出し、引数、承認レコード、またはシリアライズされた状態を受け入れないでください。
4. サーバーが所有する項目に `state.approve(...)` または `state.reject(...)` を適用してから、実行を再開します。並行送信や再送信によって同じスナップショットが 2 回再開されないように、保留中の各リクエストの消費をストレージと連携させます。共有ストレージでは、再開後の実行を開始する前に、所有者を確認するアトミックな状態遷移を使用してください。

[サーバー側の承認例](https://github.com/openai/openai-agents-python/blob/main/examples/agent_patterns/human_in_the_loop_server.py)は、CLI クライアントのシミュレーションと、単一プロセス内の 1 つのイベントループに限定されたストアを使用して、このパターンを示します。バッチ内の保留中の呼び出しごとに 1 つの決定が必要です。この例では、デシリアライズおよび再開後の実行より前にリクエストを消費するため、失敗やキャンセルが発生した場合もリクエストが消費されます。本番アプリケーションでは、認証、リクエスト保護、ストレージ保持、および再試行前にツールの副作用を整合させる復旧処理を提供する必要があります。この例は、デプロイ可能な HTTP サービスではありません。

`context` を `context_override` に置き換えたり、`strict_context=True` を設定したり、シリアライズされた承認レコードだけを削除したりしても、信頼できないスナップショットが安全になるわけではありません。ほかのフィールドも、再開後の実行を引き続き制御します。アプリケーションが完全なスナップショットをクライアント経由で転送する場合は、デシリアライズ前に完全性を検証し、認可されたユーザーおよび実行に関連付け、再送を防止する必要があります。この検証によって、スナップショットが暗号化されたり、その内容がクライアントから隠されたりすることはありません。

### クラッシュ後の復旧 {#recovering-after-a-crash}

承認によってツール呼び出しの実行が許可されますが、厳密に 1 回だけ実行されることは保証されません。ツールが外部アクションを実行し、アプリケーションが更新済みの実行状態を保存する前にプロセスが停止した場合、以前の承認済みスナップショットから再開すると、そのツールが再び実行される可能性があります。たとえば、保存されたスナップショットに支払い結果の記録がなくても、支払いが完了している可能性があります。

重大な副作用があるツールでは、アプリケーションは論理アクションごとに安定した冪等性キーを割り当て、重複する効果をアトミックに防止する宛先へそのキーを渡す必要があります。再試行の際は同じキーとアクションパラメーターを再利用し、宛先のキー保持期間と再試行ルールに従ってください。承認決定またはローカルの完了フラグだけでは、外部アクションと保存済みの実行状態を単一のアトミック操作にすることはできません。

宛先側で強制される冪等性を利用できない、またはその有効性が失われている場合は、再試行する前に宛先と結果を照合してください。通常の検索で結果が見つからないことは、再試行が安全である証拠にはなりません。読み取りには遅延が生じる可能性があり、以前のリクエストがまだ完了する可能性もあります。以前の試行でアクションが実行されておらず、今後も実行されないことを、信頼できる照合によって確認した場合にのみ再試行してください。結果が不明なままである場合、アプリケーションはそれを不明として記録し、自動的な再実行を避ける必要があります。

### シリアライズオプション {#serialization-options}

便利なシリアライズオプションは次のとおりです。

-   `context_serializer`：マッピングではないコンテキストオブジェクトのシリアライズ方法をカスタマイズします。
-   `context_deserializer`：`RunState.from_json(...)` または `RunState.from_string(...)` で状態を読み込む際に、マッピングではないコンテキストオブジェクトを再構築します。
- `strict_context=True`：コンテキストがすでにマッピングであるか、`context_serializer` を指定しない限り、シリアライズを失敗させます。また、コンテキストがすでにマッピングであるか、`context_deserializer` を指定しない限り、デシリアライズを失敗させます。
- `context_override`：状態を読み込むときに、シリアライズされたコンテキストを置き換えます。元のコンテキストオブジェクトを復元しない場合に便利ですが、すでにシリアライズされたペイロードからそのコンテキストを削除するものではありません。
- `include_tracing_api_key=True`：再開後の作業で同じ認証情報を使用してトレースをエクスポートし続ける必要がある場合に、シリアライズされたトレースペイロードへトレーシング API キーを含めます。

シリアライズされた実行状態には、アプリのコンテキストに加えて、承認、使用量、シリアライズされた `tool_input`、ネストされたツールとしてのエージェントの再開情報、トレースメタデータ、サーバー管理の会話設定など、SDK が管理するランタイムメタデータが含まれます。シリアライズされた状態を保存または転送する場合は、`RunContextWrapper.context` を永続化データとして扱い、意図的に状態とともに転送する場合を除いて、そこに機密情報を含めないでください。

## 保留中タスクのバージョン管理 {#versioning-pending-tasks}

承認が長期間保留される可能性がある場合は、エージェント定義または SDK のバージョンマーカーを、シリアライズされた状態とともに保存してください。これにより、モデル、プロンプト、またはツール定義が変更された際の非互換性を避けるため、対応するコードパスへデシリアライズ処理を振り分けられます。

ローリングアップグレード中は、新しい writer を有効にする前にチェックポイントを読み取る worker を更新するか、チェックポイントを互換性のある worker へ振り分けてください。たとえば、SDK `0.26.2` は `0.26.1` のスキーマ `1.22` を読み取れますが、`0.26.2` で保存するたびに、承認を変更せずに古いチェックポイントを読み込んで保存した場合でも、スキーマ `1.26` が書き込まれます。`0.26.1` にロールバックすると、それらの worker は新たに保存されたチェックポイントを再開できません。