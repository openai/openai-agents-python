---
search:
  exclude: true
---
# ヒューマン・イン・ザ・ループ

ヒューマン・イン・ザ・ループ (HITL) フローを使用すると、機密性の高いツール呼び出しを人が承認または拒否するまで、エージェントの実行を一時停止できます。ツールは承認が必要な条件を宣言し、実行結果には保留中の承認が割り込みとして表示されます。`RunState` を使用すると、一時停止した実行をシリアライズし、承認または拒否の決定後に再開できます。

承認が提示される範囲は実行全体であり、現在のトップレベルエージェントに限定されません。ツールが現在のエージェントに属する場合も、ハンドオフ先のエージェントに属する場合も、ネストされた [`Agent.as_tool()`][agents.agent.Agent.as_tool] の実行に属する場合も、同じパターンが適用されます。ネストされた `Agent.as_tool()` の場合も割り込みは外側の実行に表示されるため、外側の `RunState` で承認または拒否し、元のトップレベルの実行を再開します。

`Agent.as_tool()` では、2 つの階層で承認が必要になることがあります。エージェントツール自体が `Agent.as_tool(..., needs_approval=...)` によって承認を要求できるほか、ネストされた実行が始まった後、そのエージェント内のツールも個別に承認を要求できます。どちらも外側の実行で同じ割り込みフローを通じて処理します。

このページでは、`interruptions` を使った手動承認フローを中心に説明します。アプリがコードで判断できる場合、一部のツールタイプではプログラムによる承認コールバックもサポートされており、実行を一時停止せずに続行できます。

## 承認が必要なツールの指定 {#marking-tools-that-need-approval}

常に承認を求めるには `needs_approval` を `True` に設定します。呼び出しごとに判断するには、非同期関数を渡します。この関数は、実行コンテキスト、パース済みのツールパラメーター、ツール呼び出し ID を受け取ります。

SDK が引数を安全に検査できない場合、関数による承認ルールはフェイルクローズします。引数が欠落している、空である、空白文字のみである、不正な形式の JSON である、有効な JSON でもオブジェクトではない（`null` やリストなど）、または `NaN`、`Infinity`、`-Infinity` などの非標準の定数を含む場合、関数は呼び出されず、手動承認が必要になります。この動作は Runner と Realtime のツール呼び出しで共通です。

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

`needs_approval` は、[`function_tool`][agents.tool.function_tool]、[`Agent.as_tool`][agents.agent.Agent.as_tool]、[`ShellTool`][agents.tool.ShellTool]、[`ApplyPatchTool`][agents.tool.ApplyPatchTool] で使用できます。ローカル MCP サーバーも、[`MCPServerStdio`][agents.mcp.server.MCPServerStdio]、[`MCPServerSse`][agents.mcp.server.MCPServerSse]、[`MCPServerStreamableHttp`][agents.mcp.server.MCPServerStreamableHttp] の `require_approval` を通じて承認をサポートします。ホスト型 MCP サーバーでは、[`HostedMCPTool`][agents.tool.HostedMCPTool] の `tool_config={"require_approval": "always"}` と、オプションの `on_approval_request` コールバックを使用して承認できます。シェルツールと apply_patch ツールでは、割り込みを発生させずに自動で承認または拒否するための `on_approval` コールバックを指定できます。

ローカルの `ShellTool` と `ApplyPatchTool` では、承認は明示的に有効にする必要があります。`needs_approval` のデフォルト値は `False` です。`on_approval` コールバックを指定するだけでは、承認は有効になりません。`needs_approval=True` または関数による承認ポリシーも設定してください。SDK がコールバックを呼び出すのは、承認が必要で、まだ決定がない呼び出しに限られます。実行時の責任分担と設定例については、[ローカルシェルとファイル編集の承認](tools.md#approval-for-local-shell-and-file-edits)を参照してください。

`ComputerTool` では、Responses API が返す安全性チェックを承認または拒否するために `on_safety_check` を使用します。このコールバックは、保留中のチェックがあるコンピュータ呼び出しに対してのみ実行され、このページで説明する一時停止と再開による承認フローは使用しません。詳細と例については、[コンピュータの安全性チェック](tools.md#pending-computer-safety-checks)を参照してください。

## 承認フローの仕組み {#how-the-approval-flow-works}

1. モデルがツール呼び出しを発行すると、ランナーはその承認ルール（`needs_approval`、`require_approval`、またはホスト型 MCP の同等の設定）を評価します。
2. そのツール呼び出しの承認に関する決定がすでに [`RunContextWrapper`][agents.run_context.RunContextWrapper] に保存されている場合、ランナーは確認を求めずに処理を進めます。呼び出し単位の決定は特定の呼び出し ID にのみ適用されます。同じツール ID に対する今後の呼び出しにも同じ決定を適用するには、`always_approve=True` または `always_reject=True` を渡してください。
3. 承認ルールによって承認が必要になり、そのツール呼び出しに対する決定が保存されていない場合、実行は一時停止します。`RunResult.interruptions`（または `RunResultStreaming.interruptions`）には、`agent.name`、`tool_name`、`arguments` などの詳細を持つ [`ToolApprovalItem`][agents.items.ToolApprovalItem] エントリーが含まれます。ハンドオフ後や、ネストされた `Agent.as_tool()` の実行中に発生した承認要求も含まれます。
4. `result.to_state()` を使用して実行結果を `RunState` に変換し、`state.approve(...)` または `state.reject(...)` を呼び出してから、`Runner.run(agent, state)` または `Runner.run_streamed(agent, state)` で再開します。ここで `agent` は、その実行の元のトップレベルエージェントです。
5. 再開した実行は一時停止した箇所から続行され、新たな承認が必要になればこのフローに戻ります。

`ScriptedModel` を使って承認と拒否の両方を確認できるテストについては、[ツールの承認と拒否のテスト](testing.md#test-tool-approval-and-rejection)を参照してください。

`always_approve=True` または `always_reject=True` で作成した継続的な決定は、承認情報を保持する `RunContextWrapper` を再利用する限り有効です。個別の `Runner.run(...)` や `Runner.run_streamed(...)` の呼び出し間でも維持されます。新しい実行に通常のアプリケーションコンテキストオブジェクトを渡すと、新しいラッパーが作成されます。そのオブジェクトを再利用するだけでは、承認は引き継がれません。`RunState` にも継続的な決定が保存されるため、後で一時停止した実行を再開する際に、`state.to_string()` / `RunState.from_string(...)` や `state.to_json()` / `RunState.from_json(...)` を使用しても決定は保持されます。

呼び出し ID に対する明示的な決定は、そのツールのデフォルトの決定よりも優先されます。たとえば、呼び出し A を拒否した後、同じツールの呼び出し B を `always_approve=True` で承認しても、呼び出し A は拒否されたままです。デフォルトを再度変更しても、どちらの決定も変わりません。

関数ツールの場合、継続的な決定は承認を要求したエージェントにのみ適用されます。別のエージェントの関数ツールは、名前が同じというだけでは決定を引き継ぎません。

!!! warning "シェルとファイル編集の継続的な決定はエージェント単位ではありません"

    ローカルの [`ShellTool`][agents.tool.ShellTool] と [`ApplyPatchTool`][agents.tool.ApplyPatchTool] では、継続的な決定の照合にツールの種類と名前が使われ、所有するエージェント、実行基盤、エディターは考慮されません。エージェント間で承認状態を共有している場合、ハンドオフ後に、別のエージェントが持つ同じ種類・同じ名前のツールにも `always_approve=True` の決定が適用されることがあります。実行基盤やエディターの権限が異なる場合も同様です。デフォルト名はそれぞれ `shell` と `apply_patch` です。継続的な承認が適用される場合、SDK は再度確認を求めず、ハンドオフ先のツールの `needs_approval` ポリシーや `on_approval` コールバックも再評価しません。`always_reject=True` の決定も同様に共有されます。

    実行基盤やエディターの権限が異なる場合は、呼び出し単位で決定してください。`state.approve(interruption)` または `state.reject(interruption)` を呼び出し、`always_approve` と `always_reject` はデフォルト値の `False` のままにします。シェルやファイル編集の新しい呼び出しごとに人の判断を求めるには、さらに `needs_approval=True` を設定し、`on_approval` は指定しません。呼び出し単位で決定しても、既存の継続的な決定は解除されません。

    異なる実行権限で新しい実行を開始する場合は、承認を保持しているラッパーを再利用せず、新しい `RunContextWrapper` を使用してください。既存の `RunState` を再開する場合は、新しいコンテキストオブジェクトやラッパーを渡しても承認は保持されます。コンテキストを上書きしても、承認状態はリセットされません。

[`HostedMCPTool`][agents.tool.HostedMCPTool] からの承認要求では、Agents SDK は `server_label` とツール名の組み合わせで、ツールに対する継続的な決定を識別します。あるホスト型 MCP サーバー上の `lookup_account` を常に承認するようにしても、別のサーバーにある同名のツールは承認されません。Agents SDK が常に承認または常に拒否する決定を保持するのは、ホスト型 MCP の承認要求に 2 つの識別フィールドが含まれ、どちらも空でない場合に限られます。

保留中の承認を一度にすべて処理する必要はありません。`interruptions` には、通常の関数ツール、ホスト型 MCP の承認要求、ネストされた `Agent.as_tool()` の承認要求が混在することがあります。一部だけを承認または拒否して実行を再開すると、決定済みの呼び出しは進行できますが、未決定の項目は `interruptions` に残り、実行は再び一時停止します。

## カスタム拒否メッセージ {#custom-rejection-messages}

デフォルトでは、ツール呼び出しを拒否すると、SDK の標準の拒否メッセージが実行に返されます。このメッセージは 2 つのレベルでカスタマイズできます。

- 実行全体のフォールバック: [`RunConfig.tool_error_formatter`][agents.run.RunConfig.tool_error_formatter] を設定すると、その実行全体で承認が拒否されたときにモデルに表示されるデフォルトメッセージを指定できます。
- 呼び出し単位の上書き: 特定のツール呼び出しが拒否されたときに別のメッセージを表示するには、`state.reject(...)` に `rejection_message=...` を渡します。

両方を指定した場合は、呼び出し単位の `rejection_message` が実行全体のフォーマッターより優先されます。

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

両方を組み合わせた完全な例については、[`examples/agent_patterns/human_in_the_loop_custom_rejection.py`](https://github.com/openai/openai-agents-python/tree/main/examples/agent_patterns/human_in_the_loop_custom_rejection.py) を参照してください。

## 自動承認の決定 {#automatic-approval-decisions}

手動の `interruptions` が最も汎用的なパターンですが、ほかの方法もあります。

- ローカルの [`ShellTool`][agents.tool.ShellTool] と [`ApplyPatchTool`][agents.tool.ApplyPatchTool] では、`on_approval` を使用してコード内で即座に承認または拒否できます。
- [`HostedMCPTool`][agents.tool.HostedMCPTool] では、`tool_config={"require_approval": "always"}` と `on_approval_request` を組み合わせて、同様にプログラムで判断できます。
- 通常の [`function_tool`][agents.tool.function_tool] ツールと [`Agent.as_tool()`][agents.agent.Agent.as_tool] では、このページで説明する手動の割り込みフローを使用します。

これらのコールバックが決定を返すと、人の応答を待って一時停止することなく、実行が続行されます。Realtime と音声セッションの API については、[Realtime ガイド](realtime/guide.md)の承認フローを参照してください。

## ストリーミングとセッション {#streaming-and-sessions}

ストリーミング実行でも同じ割り込みフローが機能します。ストリーミング実行が一時停止したら、イテレーターが終了するまで [`RunResultStreaming.stream_events()`][agents.result.RunResultStreaming.stream_events] を読み取り続けます。その後、[`RunResultStreaming.interruptions`][agents.result.RunResultStreaming.interruptions] を確認して承認または拒否し、再開後の出力もストリーミングする場合は [`Runner.run_streamed(...)`][agents.run.Runner.run_streamed] で再開します。このパターンのストリーミング版については、[ストリーミング](streaming.md)を参照してください。

セッションも併用している場合は、`RunState` から再開するときも同じセッションインスタンスを渡すか、同じセッション ID とバックエンドストアを使用するように構成された別のセッションオブジェクトを渡してください。再開したターンは、保存されている同じ会話履歴に追加されます。セッションのライフサイクルの詳細については、[セッション](sessions/index.md)を参照してください。

## 例: 一時停止、承認、再開 {#example-pause-approve-resume}

次のスニペットは、JavaScript の HITL ガイドと同じ流れを示しています。ツールに承認が必要になると実行を一時停止し、状態をディスクに保存します。その状態を再読み込みし、承認または拒否の決定を受け取ってから実行を再開します。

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

この例では、`prompt_approval` は `input()` を使用するため同期関数であり、`run_in_executor(...)` で実行します。承認の取得処理がすでに非同期の場合（HTTP リクエストや非同期データベースクエリなど）は、代わりに `async def` 関数を使用し、直接 `await` できます。

承認のために一時停止する可能性のある実行でストリーミングを使用するには、`Runner.run_streamed` を呼び出し、完了するまで `result.stream_events()` を読み取ってから、上記と同じ `result.to_state()` と再開の手順に従ってください。

## リポジトリ内のパターンとコード例 {#repository-patterns-and-examples}

- **ストリーミングでの承認**: `examples/agent_patterns/human_in_the_loop_stream.py` では、`stream_events()` を最後まで読み取り、保留中のツール呼び出しを承認してから `Runner.run_streamed(agent, state)` で再開する方法を示します。
- **カスタム拒否メッセージ**: `examples/agent_patterns/human_in_the_loop_custom_rejection.py` では、承認要求を拒否するときに、実行全体の `tool_error_formatter` と呼び出し単位の `rejection_message` による上書きを組み合わせる方法を示します。
- **エージェントをツールとして使う場合の承認**: `Agent.as_tool(..., needs_approval=...)` では、委任されたエージェントのタスクにレビューが必要な場合に、同じ割り込みフローを適用します。ネストされた実行の割り込みも外側の実行に表示されるため、ネストされたエージェントではなく、元のトップレベルエージェントを再開してください。
- **ローカルシェルと apply_patch ツール**: `ShellTool` と `ApplyPatchTool` でも `needs_approval` がサポートされています。呼び出し単位の決定には `state.approve(interruption)` または `state.reject(interruption)` を使用します。`always_approve=True` と `always_reject=True` オプションは、`RunContextWrapper` と `RunState` に決定を保持します。これらのオプションを使用する前に、[承認の適用範囲に関する警告](#how-the-approval-flow-works)を確認してください。コールバック内で承認または拒否を決めるには、`on_approval` を渡します。`examples/tools/shell.py` では、デフォルトでオペレーターに確認を求める対話型コールバックを示します。承認に関する決定がまだないシェル呼び出しを自動的に拒否するには、`ShellTool` に `needs_approval=True` と `on_approval=lambda _context, _item: {"approve": False, "reason": "Disabled by policy"}` を設定します。代わりにアプリケーションで一時停止した実行をレビューするには、割り込みを処理します（`examples/tools/shell_human_in_the_loop.py` を参照）。ホスト型シェル環境では `needs_approval` と `on_approval` はサポートされていません。[ツールガイド](tools.md)を参照してください。
- **ローカル MCP サーバー**: `MCPServerStdio` / `MCPServerSse` / `MCPServerStreamableHttp` の `require_approval` を使用して、MCP ツールの呼び出しを制御します（`examples/mcp/get_all_mcp_tools_example/main.py` と `examples/mcp/tool_filter_example/main.py` を参照）。
- **ホスト型 MCP サーバー**: HITL を必須にするには、`HostedMCPTool` に `tool_config={"require_approval": "always"}` を設定します。オプションで `on_approval_request` を指定すると、自動で承認または拒否できます（`examples/hosted_mcp/human_in_the_loop.py` と `examples/hosted_mcp/on_approval.py` を参照）。信頼できるサーバーには `"never"` を使用します（`examples/hosted_mcp/simple.py`）。
- **セッションとメモリ**: ターンをまたいで会話履歴を保持するには、`Runner.run` にセッションを渡します。一時停止した実行を再開する際に承認に関する決定を保持するには、`RunState` を使用します。SQLite セッションと OpenAI Conversations セッションを使った例は、それぞれ `examples/memory/memory_session_hitl_example.py` と `examples/memory/openai_session_hitl_example.py` にあります。
- **Realtime エージェント**: Realtime のデモでは、`RealtimeSession` の `approve_tool_call` / `reject_tool_call` を介してツール呼び出しを承認または拒否する WebSocket メッセージを公開しています（サーバー側のハンドラーは `examples/realtime/app/server.py`、API の仕様は [Realtime ガイド](realtime/guide.md#tool-approvals)を参照）。

## タイマーによる実行の再開 {#resume-a-run-on-a-timer}

リマインダーを設定する場合、アプリはツール承認を利用して、通知時刻まで実行を一時停止できます。アプリが待機している間、ワーカーは終了してもかまいません。このパターンは、[永続的な推論](running_agents.md#persistent-reasoning)を使わなくても機能します。

リポジトリのルートから[スケジュール待機のコード例](https://github.com/openai/openai-agents-python/blob/main/examples/agent_patterns/scheduled_wait.py)を実行してください。この例では、スクリプトで動作するモデルとシミュレートされた時計を使用するため、API キーは不要です。

```bash
uv run python examples/agent_patterns/scheduled_wait.py
```

エージェントは 6 時間の待機を要求します。2 時間後、別のワーカーが保存された再開時刻を読み取り、`4 hours left.` と表示します。ユーザーがすでにレポートを確認したと伝えると、ワーカーはリマインダーをキャンセルします。

このエージェントでは、`wait_for` を唯一のツールとしてください。このツールには承認が必要です。実行が一時停止したら、`schedule_wait(result.to_state(), now=...)` を呼び出します。[ストリーミング実行](streaming.md#streaming-and-approvals)の場合は、先にストリームを最後まで読み取ってください。

この例では、保留中の `wait_for` 呼び出しが 1 件だけであること、待機時間が 1 ～ 86,400 秒であること、モデルのターンが残っていることを確認します。返された `ScheduledWait` をサーバーに保存してください。これにはシリアライズされた状態、ツール呼び出し ID、Unix 時間（秒）で表された `wake_at` が含まれます。`wake_at` にタイマーを設定します。

| 発生したイベント | ワーカーの処理 |
| --- | --- |
| タイマーが予定より早く発火 | レコードを保持し、当初の再開時刻にタイマーを設定し直します。モデルは呼び出しません。 |
| 再開時刻より前にユーザーメッセージが到着 | レコードの処理権を取得し、待機を拒否して、メッセージを状態に追加します。 |
| 再開時刻以降にタイマーが発火、またはメッセージが到着 | レコードの処理権を取得し、待機を承認します。メッセージがあれば状態に追加します。 |

この例では、インメモリの辞書を使用しています。本番環境では、レコードの所有権確認と処理権の取得を 1 つのトランザクションで行い、1 つのワーカーだけが処理を再開できるようにしてください。実行結果を保存するまではレコードを保持します。

`claim_wait()` と `prepare_resume()` には、同じ時刻とメッセージを渡します。`prepare_resume()` を呼び出すのは、レコードの処理権を取得したワーカーだけにしてください。返された `RunState` を、元のガードレール、フック、セッションとともにランナーに渡します。

再開時刻より前に届いたメッセージがガードレールでブロックされた場合、セッションにはすでに待機の拒否が記録されていることがあります。再試行する前に、[保存済みの結果を確認](#recovering-after-a-crash)してください。すでに結果がある呼び出しは、決して承認しないでください。

## 長期間にわたる承認 {#long-running-approvals}

`RunState` は、永続化できるように設計されています。`state.to_json()` または `state.to_string()` を使用して保留中の処理をデータベースやキューに保存し、後で `RunState.from_json(...)` または `RunState.from_string(...)` を使用して復元できます。

### サーバー側での承認状態の保持 {#keep-approval-state-on-the-server}

シリアライズされた `RunState` には、承認に関する決定、保留中のツール呼び出し、ツールの引数などの実行状態が含まれます。SDK はこの状態を復元しますが、`RunState.from_json()` と `RunState.from_string()` は、スナップショットの真正性や、提出した人の本人性を確認しません。デシリアライズするのは、信頼できるストレージから取得したスナップショットか、スナップショット全体の完全性と所有権をアプリケーションが検証済みのものに限ってください。スキーマの確認やツール呼び出しのフィンガープリントでは、スナップショットの真正性は確認できません。

ブラウザーやモバイルの承認インターフェースでは、完全なスナップショットをアプリケーションが管理するサーバーストレージに保持してください。レビュー担当者には、閲覧権限のあるツールの詳細と、保留中の決定を参照するための不透明な識別子だけを送信します。ツール名や引数は信頼できない表示用コンテンツとして扱い、HTML に表示する際はエスケープしてください。

決定を受け取ったサーバーは、以下の処理を行う必要があります。

1. アプリケーションのセッションまたは認証ミドルウェアを使って、レビュー担当者を認証します。承認リクエストの本文からレビュー担当者の身元を取得しないでください。
2. レビュー担当者が、保存された実行と選択された保留中の呼び出しに対して判断を下す権限を持っていることを確認します。実行 ID や決定 ID を知っていることは、権限を持っていることを意味しません。
3. 送信された決定の識別子と真偽値を、サーバーに保存された保留中の要求と照合して検証します。サーバーが管理するスナップショットを読み込み、`state.get_interruptions()` を使用して保留中の項目を取得してください。ツール呼び出し、引数、承認レコード、シリアライズ済みの状態を置き換えるデータをクライアントから受け取らないでください。
4. サーバーが管理するそれらの項目に `state.approve(...)` または `state.reject(...)` を適用してから、実行を再開します。同時送信や再送信によって同じスナップショットが 2 回再開されないよう、各保留中の要求を処理済みにする操作をストレージと連携させます。共有ストレージを使用する場合は、所有者の確認と状態の遷移をアトミックに行ってから実行を再開してください。

[サーバー側での承認のコード例](https://github.com/openai/openai-agents-python/blob/main/examples/agent_patterns/human_in_the_loop_server.py)では、CLI クライアントのシミュレーションと、1 つのプロセス内の単一のイベントループに限定されたストアを使って、このパターンを示します。この例では、バッチ内の保留中の呼び出しすべてについて、それぞれ 1 件の決定が必要です。また、デシリアライズや実行の再開よりも前に要求を消費するため、処理が失敗またはキャンセルされた場合でも要求は消費されます。本番アプリケーションでは、認証、リクエストの保護、保存データの保持管理に加え、再試行前にツールの副作用を照合できる復旧処理が必要です。この例は、そのままデプロイできる HTTP サービスではありません。

`context` を `context_override` に置き換えたり、`strict_context=True` を設定したり、シリアライズされた承認レコードだけを削除したりしても、信頼できないスナップショットが安全になるわけではありません。ほかのフィールドも、再開後の実行を制御するためです。アプリケーションが完全なスナップショットをクライアント経由で受け渡す場合は、デシリアライズする前に、完全性を検証し、権限を持つユーザーと対象の実行に紐づけ、リプレイを防止する必要があります。このような検証は、スナップショットを暗号化したり、クライアントからその内容を隠したりするものではありません。

### クラッシュ後の復旧 {#recovering-after-a-crash}

承認はツール呼び出しの実行を許可するものであり、その実行が厳密に 1 回だけ行われることを保証するものではありません。ツールが外部操作を行った後、アプリケーションが更新後の実行状態を保存する前にプロセスが停止すると、以前の承認済みスナップショットから再開した際にツールが再度実行される可能性があります。たとえば、保存済みのスナップショットに決済結果の記録がなくても、決済自体は完了していることがあります。

重大な副作用を伴うツールでは、アプリケーションは論理的に同一の操作ごとに変わらない冪等性キーを割り当て、重複した作用をアトミックに防止できる処理先にそのキーを渡してください。再試行時も同じキーと操作パラメーターを使用し、処理先のキー保持期間と再試行ルールに従ってください。承認に関する決定やローカルの完了フラグだけでは、外部操作と実行状態の保存を 1 つのアトミックな処理にはできません。

処理先で冪等性を保証できない場合や、その保証がすでに失効している場合は、再試行前に処理先と結果を照合してください。通常の照会で結果が見つからなくても、安全に再試行できる証拠にはなりません。読み取りに遅延が生じることがあり、以前のリクエストがその後に完了する可能性もあるためです。以前の試行がその操作を実行しておらず、今後も実行し得ないことを、信頼できる照合によって確認してから再試行してください。結果が確定できない場合、アプリケーションは結果を不明として記録し、自動での再実行を避けてください。

### シリアライズオプション {#serialization-options}

便利なシリアライズオプション:

- `context_serializer`: マッピングではないコンテキストオブジェクトのシリアライズ方法をカスタマイズします。
- `context_deserializer`: `RunState.from_json(...)` または `RunState.from_string(...)` で状態を読み込む際に、マッピングではないコンテキストオブジェクトを再構築します。
- `strict_context=True`: コンテキストがすでにマッピングであるか、`context_serializer` が指定されていない限り、シリアライズを失敗させます。同様に、コンテキストがすでにマッピングであるか、`context_deserializer` が指定されていない限り、デシリアライズを失敗させます。
- `context_override`: 状態を読み込む際に、シリアライズされたコンテキストを置き換えます。元のコンテキストオブジェクトを復元したくない場合に役立ちますが、すでにシリアライズされたペイロードからそのコンテキストを削除するものではありません。
- `include_tracing_api_key=True`: 再開した処理でも同じ認証情報を使ってトレースのエクスポートを続ける必要がある場合に、シリアライズされたトレースペイロードにトレーシング用の API キーを含めます。

シリアライズされた実行状態には、アプリのコンテキストに加えて、承認、使用量、シリアライズされた `tool_input`、ツールとして実行されるネストされたエージェントの再開情報、トレースのメタデータ、サーバーが管理する会話設定といった、SDK が管理するランタイムメタデータが含まれます。シリアライズされた状態を保存または送信する場合は、`RunContextWrapper.context` を永続化されるデータとして扱い、意図的に状態と一緒に保存または送信するのでない限り、機密情報を含めないでください。

## 保留中のタスクのバージョン管理 {#versioning-pending-tasks}

承認が長期間保留される可能性がある場合は、エージェント定義や SDK のバージョンを示すマーカーを、シリアライズされた状態と一緒に保存してください。これにより、モデル、プロンプト、ツール定義が変わったときに、対応するコードパスでデシリアライズするよう振り分け、互換性の問題を回避できます。

モデルのチェックポイント、ターンに関する決定、プロバイダーのタイミング記録、または保存済みの推論労力の更新を含むスナップショットには、`RunState` のスキーマ `1.29` を読み取れるワーカーが必要です。ネストされた実行でそのスキーマが必要な場合も同様です。古いワーカーはスナップショットを拒否します。

ローリングアップグレードでは、新しい書き込み側を有効にする前にチェックポイントを読み取るワーカーを更新するか、チェックポイントを互換性のあるワーカーに振り分けてください。たとえば、SDK `0.26.2` は `0.26.1` のスキーマ `1.22` を読み取れますが、`0.26.2` で保存すると常にスキーマ `1.26` で書き込まれます。古いチェックポイントを読み込み、承認を一切変更せずに保存した場合も同様です。`0.26.1` にロールバックすると、そのバージョンのワーカーは新たに保存されたチェックポイントから実行を再開できません。