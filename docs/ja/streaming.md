---
search:
  exclude: true
---
# ストリーミング

ストリーミングを使うと、エージェントの実行が進むにつれて更新を受け取れます。エンドユーザーに進捗や応答の一部を表示するのに役立ちます。

ストリーミングを開始するには、[`Runner.run_streamed()`][agents.run.Runner.run_streamed] を呼び出します。戻り値は [`RunResultStreaming`][agents.result.RunResultStreaming] です。`result.stream_events()` を呼び出すと、以下で説明する [`StreamEvent`][agents.stream_events.StreamEvent] オブジェクトの非同期ストリームを取得できます。

非同期イテレーターが終了するまで、`result.stream_events()` の読み取りを続けてください。ストリーミング実行はイテレーターが終了するまで完了しません。セッションの永続化、承認状態の記録、履歴の圧縮といった後処理は、最後に表示されるトークンが届いた後も続くことがあります。ループを抜けると、`result.is_complete` に実行の最終状態が反映されます。

## ユーザーに表示する内容の選択 {#choose-what-to-show-users}

`message_output_created` イベントは、エージェントが 1 件のメッセージを生成し終えたことを示します。その後も、エージェントはツールを呼び出し、別のメッセージを書くことができます。たとえば、レポートの下書きを作成し、ツールで保存してから、保存したことを伝える場合があります。ストリームには両方のメッセージが現れますが、この例で [最終出力](results.md#final-output) となるのは、保存を伝えるメッセージだけです。

ハンドオフを含む 1 回の実行では、最初のエージェントからテキストを受け取り、続いて専門エージェントからも受け取ることがあります。アプリがルーターと専門エージェントを別々に実行する場合は、それぞれの実行に最終出力を持たせることができます。クライアントに送信する前に、[チャットに表示するメッセージを選択してください](results.md#choose-which-messages-to-show-in-chat)。

UI に最終回答だけが必要な場合は、`result.stream_events()` が正常に終了するまで待ってください。`result.final_output` を読み取る前に、[`result.checkpoint_reason`](results.md#final-output) と [`result.interruptions`](#streaming-and-approvals) を確認してください。エージェントが一時停止した状態で、ストリームが `is_complete=True` を残して終了することがあります。

構造化出力の場合は、検証済みのオブジェクトから表示するフィールドを選択してください。テキストの差分では、1 つの JSON フィールドが複数のイベントに分割されたり、複数のフィールドの断片が 1 つのイベントに含まれたりすることがあります。

SDK のイベントはサーバー内にとどめてください。raw イベントにはツール引数の断片が含まれることがあり、実行項目には引数全体やツールの結果が含まれることがあります。`trace_include_sensitive_data=False` などの [トレース設定](tracing.md#sensitive-data) は、イベントストリームの内容を変えません。テキストの差分であっても、非公開データがそのまま現れることがあります。現在のユーザーに送ってよいとアプリで確認した内容だけを送信してください。

進捗を通知するには、クライアント向けのメッセージを別途作成します。ツールの実行自体をユーザーに知らせてもよい場合は、ツール名、引数、出力を送らずに進捗を報告してください。次の例では、設定済みの `agent` と、アプリの非同期関数 `send_to_client` を使用します。

```python
from agents import Runner

result = Runner.run_streamed(agent, input="Check the order status.")
async for event in result.stream_events():
    if event.type == "run_item_stream_event" and event.name == "tool_output":
        await send_to_client({"status": "Tool result received"})
```

クライアントが切断した場合は、[実行を停止し、クリーンアップの完了を待ってください](#stop-when-your-event-consumer-exits-early)。

関数ツールの *実行中* に進捗を報告するには、[ローカルコンテキスト](context.md#local-context) でコールバックまたはキューを渡します。ツールはそこに進捗を通知し、エージェントには結果を 1 つだけ返します。ランナーは、ローカルコンテキストの変更やジェネレーターが yield した値をストリームイベントに変換しません。

## raw レスポンスイベント {#raw-response-events}

[`RawResponsesStreamEvent`][agents.stream_events.RawResponsesStreamEvent] オブジェクトは、モデルからの raw イベントをラップします。各オブジェクトの `data` フィールドには、`response.created` や `response.output_text.delta` などのタイプを持つ OpenAI Responses API イベントが含まれます。テキストの差分は、メッセージの断片です。エージェントがツールを呼び出したり、別のエージェントにハンドオフしたりする前に届くことがあります。

コンピューターツールの raw イベントでは、保存された結果と同じように、プレビュー版と GA 版が区別されます。プレビュー版のフローでは、`action` を 1 つ含む `computer_call` 項目がストリーミングされます。一方、`gpt-5.5` では、複数の `actions[]` をまとめた `computer_call` 項目をストリーミングできます。より高レベルの [`RunItemStreamEvent`][agents.stream_events.RunItemStreamEvent] インターフェースには、コンピューターツール専用のイベント名は追加されません。どちらの形式も `tool_called` として通知され、スクリーンショットの結果は `computer_call_output` 項目をラップした `tool_output` として返されます。

この例では、中間メッセージも含め、すべてのテキストの差分をローカルの端末に出力します。

```python
import asyncio
from openai.types.responses import ResponseTextDeltaEvent
from agents import Agent, Runner


async def main():
    agent = Agent(
        name="Joker",
        instructions="You are a helpful assistant.",
    )

    result = Runner.run_streamed(agent, input="Please tell me 5 jokes.")
    async for event in result.stream_events():
        if event.type == "raw_response_event" and isinstance(event.data, ResponseTextDeltaEvent):
            print(event.data.delta, end="", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
```

## ストリーミングと推論の期限 {#streaming-and-reasoning-deadlines}

[永続的な推論](running_agents.md#persistent-reasoning) を使用すると、raw の `response.incomplete` イベントで期限が通知されることがあります。実行を再開できるかどうかは、ランナーの判定に任せてください。ストリームで例外が発生した場合は、実行結果を使う前にその例外を処理してください。

[API クライアントの移行](running_agents.md#migrate-an-api-client) の進捗をストリーミングするには、このスクリプトを `stream_migration.py` という名前で `export_tests.py` と `migration.py` と同じ場所に保存します。Docker を起動し、`python stream_migration.py` を実行します。テスト用のヘルパーは、各リビジョンとそのテストレポートを出力します。スクリプトは、期限を受信すると UTC で出力し、ストリームの終了時に最終回答または一時停止のメッセージを出力します。

```python
import asyncio

from migration import make_agent, migration_task

from agents import ProviderItem, Runner


async def main():
    task = await migration_task()
    result = Runner.run_streamed(make_agent(), task, max_turns=12)
    async for event in result.stream_events():
        if event.type == "run_item_stream_event" and isinstance(event.item, ProviderItem):
            item = event.item.raw_item
            if item["type"] == "reasoning_deadline":
                print("Deadline (UTC)", item["deadline"])
    return result


if __name__ == "__main__":
    result = asyncio.run(main())
    if result.checkpoint_reason or result.interruptions:
        saved = result.to_state().to_string()
        print("The run paused for review.")
    else:
        print(result.final_output)
```

`result.checkpoint_reason == "reasoning_deadline_exceeded"` の場合は、[`saved` を復元し、更新を準備してください](running_agents.md#resume-in-another-process)。ツールに承認が必要な場合は、[引数を確認してください](#streaming-and-approvals)。再開時には、`Runner.run()` と `Runner.run_streamed()` を切り替えられます。

## ストリーミングと承認 {#streaming-and-approvals}

ストリーミングは、ツールの承認を待って一時停止する実行にも対応しています。ツールに承認が必要な場合、`result.stream_events()` が終了し、保留中の承認が [`RunResultStreaming.interruptions`][agents.result.RunResultStreaming.interruptions] に公開されます。`result.to_state()` を使って実行結果を [`RunState`][agents.run_state.RunState] に変換し、中断の原因となった要求を承認または拒否してから、`Runner.run_streamed(...)` で再開します。

```python
result = Runner.run_streamed(agent, "Delete temporary files if they are no longer needed.")
async for _event in result.stream_events():
    pass

if result.interruptions:
    state = result.to_state()
    for interruption in result.interruptions:
        state.approve(interruption)
    result = Runner.run_streamed(agent, state)
    async for _event in result.stream_events():
        pass
```

一時停止から再開までの手順については、[人間による確認を組み込むためのガイド](human_in_the_loop.md) を参照してください。

## 現在のターン終了後のストリーミングのキャンセル {#cancel-streaming-after-the-current-turn}

エージェントが処理を続けている間にリクエストを修正するには、[実行の方向を調整してください](running_agents.md#send-input-to-an-active-run)。調整によってリクエストが中断されると、ランナーはそのリクエストの未読イベントを破棄します。UI には、それまでに受信したテキストがすでに表示されている場合があります。ストリームが終了するまでは、そのテキストを下書きとして扱ってください。

ストリーミング実行を途中で止める必要がある場合は、[`result.cancel()`][agents.result.RunResultStreaming.cancel] を呼び出します。デフォルトでは実行が即座に停止します。現在のターンが正常に終了してから停止するには、代わりに `result.cancel(mode="after_turn")` を呼び出してください。

ランナーが次の処理を準備している間にキャンセルすると、その処理の入力ガードレールのうち、まだ開始していないものはスキップされます。ローカルセッションへの書き込みがすでに始まっている場合は、キャンセルが遅れることがあります。セッションクライアントにはタイムアウトを設定してください。ストリームが終了したら、[保留中のメッセージがないか確認してください](running_agents.md#keep-messages-when-a-run-stops)。

ストリーミング実行は、`result.stream_events()` が終了するまで完了しません。最後に表示されるトークンが届いた後も、SDK はセッション項目の永続化、承認状態の確定、履歴の圧縮を続けている場合があります。

[`result.to_input_list(mode="normalized")`][agents.result.RunResultBase.to_input_list] を使って手動で実行を続ける場合に、`cancel(mode="after_turn")` がツールのターンの後で停止したときは、すぐに新しいユーザーターンを追加するのではなく、その正規化済みの入力で `result.last_agent` を再実行し、未完了のユーザーターンを続けてください。

-   未完了の実行を再開する前に新しいユーザー入力が届いた場合は、ストリームを最後まで読み取った後の実行結果を `result.to_state()` で変換し、[`state.add_input(...)`][agents.run_state.RunState.add_input] を呼び出して、その状態から再開します。ランナーは次のモデル呼び出しの直前に、追加しておいた入力を取り込みます。[再開前の入力の追加](results.md#add-input-before-resuming) を参照してください。
-   ストリーミング実行がツールの承認待ちで停止した場合は、新しいターンとして扱わないでください。ストリームを最後まで読み取り、`result.interruptions` を確認してから、代わりに `result.to_state()` から再開してください。
-   次のモデル呼び出しの前に、取得したセッション履歴と新しいユーザー入力をどのように統合するかをカスタマイズするには、[`RunConfig.session_input_callback`][agents.run.RunConfig.session_input_callback] を使用します。繰り返されたメッセージを書き換えてから保存する例については、[履歴と新しい入力の統合方法の制御](sessions/index.md#control-how-history-and-new-input-merge) を参照してください。

### イベントコンシューマーの早期終了時の停止 {#stop-when-your-event-consumer-exits-early}

バックグラウンド実行とイベントコンシューマーのライフサイクルは別々です。アプリがイベントを反復処理する `async for` ループを途中で抜けたり、イベントの処理中に例外を送出したり、イベントを処理している最中にコンシューマーをキャンセルしたりしても、バックグラウンドの実行はモデルやツールの呼び出しを続けることがあります。`aclose()` でイベントイテレーターを閉じるだけでは、実行の終了を待つことになります。キャンセルは要求されません。コンシューマーが次のイベントを待っている間にキャンセルされると、実行のキャンセルも要求されます。ただし、不要な処理を止めるために、キャンセルがどの時点で発生するかに頼らないでください。

1 つのコンシューマーが実行を管理している場合は、途中で終了するときに実行を明示的にキャンセルし、クリーンアップの完了を待ってください。この例では、`agent` が使用するエージェントで、`handle_event(event)` が各イベントをサーバー上で処理します。

```python
from agents import Runner

result = Runner.run_streamed(agent, input="Please tell me 5 jokes.")
events = result.stream_events()
exhausted = False
try:
    async for event in events:
        await handle_event(event)
    else:
        exhausted = True
finally:
    if not exhausted:
        result.cancel()
        await events.aclose()
        # Use a fresh iterator in case cancellation already closed the original.
        async for _event in result.stream_events():
            pass
```

ストリームを通常どおり最後まで読み取った場合、実行結果は変わりません。途中の `break`、ハンドラーの例外、またはコンシューマーのキャンセルによって、クリーンアップブロックに入ります。`cancel()` はキャンセルを要求します。クリーンアップ用のストリームを読み取ると、SDK のストリームクリーンアップ処理が実行されます。`result.is_complete` を呼び出しても、クリーンアップ用のストリームを最後まで読み取っても、ツール内の非同期ファイナライザーがすべて完了したことは保証されません。それらのファイナライザーに依存するアプリでは、ツールのクリーンアップを個別に追跡し、完了を待つ必要があります。

この例は、コンシューマーが 1 つで、非同期ツールが協調的にキャンセルに応じることを前提としています。クリーンアップ中にさらにキャンセルが発生すると、クリーンアップブロックが中断されることがあります。また、クリーンアップの失敗によって元の例外が置き換わることもあります。こうしたケースに対応する必要があるアプリでは、クリーンアップタスクを監督し、エラー処理の方針を明示する必要があります。キャンセルしても、すでに発生したツールの作用を取り消すことはできません。

## 実行項目イベントとエージェントイベント {#run-item-events-and-agent-events}

[`RunItemStreamEvent`][agents.stream_events.RunItemStreamEvent] は、より高レベルのイベントです。項目が完全に生成された時点で通知されます。これにより、トークンごとではなく、「メッセージが生成された」「ツールが実行された」といった単位で進捗を通知できます。同様に、[`AgentUpdatedStreamEvent`][agents.stream_events.AgentUpdatedStreamEvent] は、ハンドオフなどによって現在のエージェントが切り替わったときに通知します。

### 実行項目イベントの名前 {#run-item-event-names}

`RunItemStreamEvent.name` では、イベントの意味に応じて、次の定められた名前を使用します。

-   `message_output_created`
-   `handoff_requested`
-   `handoff_occured`
-   `tool_called`
-   `tool_search_called`
-   `tool_search_output_created`
-   `tool_output`
-   `provider_item_created`
-   `reasoning_item_created`
-   `mcp_approval_requested`
-   `mcp_approval_response`
-   `mcp_list_tools`

`handoff_occured` には、後方互換性のため、意図的に誤った綴りが使われています。

`provider_item_created` には [`ProviderItem`][agents.items.ProviderItem] が含まれます。たとえば、`event.item.raw_item["type"]` は `reasoning_deadline`、`current_time_reminder`、`clock_call`、または `clock_call_output` になります。処理のタイミングは Responses API が管理します。ツールの結果を送信する必要はありません。

ハンドオフ呼び出しは `handoff_requested` としてのみ発行され、`tool_called` として重複して発行されることはありません。同じターン内の通常の関数ツール呼び出しでは、引き続き `tool_called` が発行されます。

ホスト型のツール検索を使う場合、モデルがツール検索リクエストを発行すると `tool_search_called` が発行され、Responses API が読み込んだツールのサブセットを返すと `tool_search_output_created` が発行されます。

プログラムによるツール呼び出し（Programmatic Tool Calling）では、生成された `program` と、プログラムが所有する通常の子ツール呼び出しに対して、`tool_called` が発行されます。子ツールの出力と、生成された `program` に対応する `program_output` に対しては、`tool_output` が発行されます。ただし、プログラムが所有するホスト型MCPの `mcp_approval_request` 項目と `mcp_list_tools` 項目は例外です。それぞれ [`MCPApprovalRequestItem`][agents.items.MCPApprovalRequestItem] と [`MCPListToolsItem`][agents.items.MCPListToolsItem] をラップし、`mcp_approval_requested` と `mcp_list_tools` として発行されます。残りの項目を区別するには、raw 項目の `type` を確認してください。プログラムが所有する子呼び出しには `caller` も含まれます。そのタイプは `program` で、呼び出し元 ID で親プログラムを識別できます。

この例では、デバッグ用に実行項目とエージェントの切り替えをローカルコンソールに出力します。raw イベントはスキップしますが、ツールの結果と中間メッセージは出力します。

```python
import asyncio
import random
from agents import Agent, ItemHelpers, Runner
from agents.decorators import tool


@tool
def how_many_jokes() -> int:
    return random.randint(1, 10)


async def main():
    agent = Agent(
        name="Joker",
        instructions="First call the `how_many_jokes` tool, then tell that many jokes.",
        tools=[how_many_jokes],
    )

    result = Runner.run_streamed(
        agent,
        input="Hello",
    )
    print("=== Run starting ===")

    async for event in result.stream_events():
        # We'll ignore the raw responses event deltas
        if event.type == "raw_response_event":
            continue
        # When the agent updates, print that
        elif event.type == "agent_updated_stream_event":
            print(f"Agent updated: {event.new_agent.name}")
            continue
        # When items are generated, print them
        elif event.type == "run_item_stream_event":
            if event.item.type == "tool_call_item":
                print("-- Tool was called")
            elif event.item.type == "tool_call_output_item":
                print(f"-- Tool output: {event.item.output}")
            elif event.item.type == "message_output_item":
                print(f"-- Message output:\n {ItemHelpers.text_message_output(event.item)}")
            else:
                pass  # Ignore other event types

    print("=== Run complete ===")


if __name__ == "__main__":
    asyncio.run(main())
```