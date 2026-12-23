---
search:
  exclude: true
---
# ストリーミング

ストリーミングを使うと、エージェントの実行中に更新情報を受け取れます。エンドユーザーに進捗状況や応答の一部を表示するのに役立ちます。

ストリーミングを開始するには、[`Runner.run_streamed()`][agents.run.Runner.run_streamed] を呼び出します。戻り値は [`RunResultStreaming`][agents.result.RunResultStreaming] です。`result.stream_events()` を呼び出すと、以下で説明する [`StreamEvent`][agents.stream_events.StreamEvent] オブジェクトの非同期ストリームを取得できます。

非同期イテレーターが終了するまで `result.stream_events()` の読み取りを続けてください。ストリーミング実行が完了するのは、イテレーターが終了した時点です。セッションの永続化、承認状態の記録、履歴の圧縮といった後処理は、最後のトークンが表示された後に完了する場合があります。ループを抜けると、`result.is_complete` に実行の最終状態が反映されます。

## ユーザーに表示する内容の選択 {#choose-what-to-show-users}

`message_output_created` イベントは、エージェントが 1 件のメッセージを生成し終えたことを示します。その後も、エージェントはツールを呼び出し、別のメッセージを生成できます。たとえば、レポートの下書きを作成し、ツールで保存してから、保存したことを伝える場合があります。この例では、両方のメッセージがストリームに現れますが、[最終出力](results.md#final-output)は保存完了のメッセージだけです。

1 回の実行でハンドオフが発生すると、最初のエージェントと、その後の専門エージェントの両方からテキストを受け取ることがあります。アプリでルーターと専門エージェントを別々に実行する場合は、それぞれの実行が独自の最終出力を持つことがあります。クライアントに送信する前に、[チャットに表示するメッセージを選択](results.md#choose-which-messages-to-show-in-chat)してください。

UI に最終回答だけが必要な場合は、`result.stream_events()` が正常に終了するのを待ち、[保留中の承認](#streaming-and-approvals)がないか確認してから `result.final_output` を読み取ります。構造化出力の場合は、検証済みのオブジェクトから表示するフィールドを選択します。テキスト差分では、1 つの JSON フィールドが複数のイベントに分割されたり、1 つのイベントに複数のフィールドの一部が含まれたりすることがあります。

SDK イベントはサーバー内にとどめてください。raw イベントにはツール引数の断片が、実行項目にはツール引数やツールの実行結果の全体が含まれることがあります。`trace_include_sensitive_data=False` などの[トレース設定](tracing.md#sensitive-data)は、イベントストリームには影響しません。テキスト差分にも非公開データが再掲される可能性があります。現在のユーザーに表示してよいことをアプリケーションで確認した内容だけを送信してください。

進捗を通知するには、クライアント向けに別のメッセージを作成します。ツールが実行されたことをユーザーに知らせてよい場合は、ツールの名前、引数、出力を送信せずに進捗を伝えてください。次の例では、設定済みの `agent` と、アプリケーションの非同期関数 `send_to_client` を使用します。

```python
from agents import Runner

result = Runner.run_streamed(agent, input="Check the order status.")
async for event in result.stream_events():
    if event.type == "run_item_stream_event" and event.name == "tool_output":
        await send_to_client({"status": "Tool result received"})
```

クライアントが切断した場合は、[実行を停止し、クリーンアップの完了を待ってください](#stop-when-your-event-consumer-exits-early)。

関数ツールの実行*中*に進捗を通知するには、[ローカルコンテキスト](context.md#local-context)でコールバックまたはキューを渡します。ツールはそこに進捗を通知し、エージェントには単一の実行結果を返すようにします。ランナーは、ローカルコンテキストの変更やジェネレーターが yield した値をストリームイベントには変換しません。

## raw レスポンスイベント {#raw-response-events}

[`RawResponsesStreamEvent`][agents.stream_events.RawResponsesStreamEvent] オブジェクトは、モデルからの raw イベントをラップします。各オブジェクトの `data` フィールドには、`response.created` や `response.output_text.delta` などの型を持つ OpenAI Responses API のイベントが格納されます。テキスト差分はメッセージの断片です。エージェントがツールを呼び出したり、別のエージェントにハンドオフしたりする前に届く場合があります。

コンピュータ操作ツールの raw イベントでは、保存済みの実行結果と同様に、プレビュー版と GA 版が区別されます。プレビュー版のフローでは、1 つの `action` を含む `computer_call` 項目がストリーミングされます。一方、`gpt-5.5` では、`actions[]` をまとめて含む `computer_call` 項目をストリーミングできます。上位レベルの [`RunItemStreamEvent`][agents.stream_events.RunItemStreamEvent] インターフェースでは、これらにコンピュータ操作専用のイベント名を設けていません。どちらの形式も `tool_called` として公開され、スクリーンショットの実行結果は `computer_call_output` 項目をラップした `tool_output` として返されます。

次の例では、中間メッセージを含むすべてのテキスト差分をローカルのターミナルに出力します。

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

## ストリーミングと承認 {#streaming-and-approvals}

ストリーミングは、ツールの承認を待つために一時停止する実行にも対応しています。ツールに承認が必要な場合は、`result.stream_events()` が終了し、保留中の承認が [`RunResultStreaming.interruptions`][agents.result.RunResultStreaming.interruptions] に公開されます。`result.to_state()` で実行結果を [`RunState`][agents.run_state.RunState] に変換し、中断の対象となった操作を承認または拒否してから、`Runner.run_streamed(...)` で再開します。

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

一時停止から再開までの詳しい手順については、[ヒューマンインザループガイド](human_in_the_loop.md)を参照してください。

## 現在のターン終了後のストリーミングのキャンセル {#cancel-streaming-after-the-current-turn}

進行中のストリーミング実行を停止する必要がある場合は、[`result.cancel()`][agents.result.RunResultStreaming.cancel] を呼び出します。デフォルトでは、実行は即座に停止します。現在のターンを最後まで処理してから停止するには、代わりに `result.cancel(mode="after_turn")` を呼び出してください。

ストリーミング実行が完了するのは、`result.stream_events()` が終了した時点です。最後のトークンが表示された後も、SDK がセッション項目の永続化、承認状態の確定、履歴の圧縮を行っている場合があります。

[`result.to_input_list(mode="normalized")`][agents.result.RunResultBase.to_input_list] から手動で処理を続ける際に、`cancel(mode="after_turn")` がツールのターンの後で停止した場合は、正規化済みの入力を使って `result.last_agent` を再実行してください。新しいユーザーターンをすぐに追加するのではなく、未完了の既存のユーザーターンを続行します。

-   未完了の実行を再開する前に新しいユーザー入力が届いた場合は、ストリームを最後まで読み取った後の実行結果を `result.to_state()` で変換し、[`state.add_input(...)`][agents.run_state.RunState.add_input] を呼び出して、その状態から再開します。ランナーは、次のモデル呼び出しの直前に、追加待ちの入力を取り込みます。[再開前の入力の追加](results.md#add-input-before-resuming)を参照してください。
-   ツールの承認待ちでストリーミング実行が停止した場合は、それを新しいターンとして扱わないでください。ストリームを最後まで読み取り、`result.interruptions` を確認してから、`result.to_state()` から再開します。
-   [`RunConfig.session_input_callback`][agents.run.RunConfig.session_input_callback] を使うと、次のモデル呼び出しの前に、取得したセッション履歴と新しいユーザー入力をどのようにマージするかをカスタマイズできます。繰り返しのメッセージを書き換えてから保存する例については、[履歴と新しい入力のマージ方法の制御](sessions/index.md#control-how-history-and-new-input-merge)を参照してください。

### イベントコンシューマーの早期終了時の実行停止 {#stop-when-your-event-consumer-exits-early}

バックグラウンド実行とイベントコンシューマーのライフサイクルは別々です。アプリケーションがイベントを処理する `async for` ループを途中で抜けたり、イベントの処理中に例外を送出したり、イベントの処理中にコンシューマーをキャンセルしたりしても、実行がモデルやツールの呼び出しを続ける場合があります。`aclose()` でイベントイテレーターを閉じるだけでは、実行の完了を待つだけで、キャンセルは要求されません。一方、コンシューマーが次のイベントを待機している間にキャンセルされると、実行のキャンセルも要求されます。不要な処理を止めるために、キャンセルが発生する箇所に頼らないでください。

1 つのコンシューマーが実行を管理する場合は、早期終了時に明示的にキャンセルし、クリーンアップの完了を待ってください。次の例では、`agent` がエージェントで、`handle_event(event)` がサーバー上で各イベントを処理します。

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

ストリームを通常どおり最後まで読み取った場合、実行結果は変わりません。途中での `break`、ハンドラーの例外、またはコンシューマーのキャンセルによって、クリーンアップブロックに入ります。`cancel()` がキャンセルを要求し、クリーンアップ用のストリームを読み取ることで SDK のストリームクリーンアップ処理が実行されます。`result.is_complete` を実行しても、クリーンアップ用のストリームを最後まで読み取っても、ツール内のすべての非同期ファイナライザーが完了するとは限りません。これらのファイナライザーの完了に依存するアプリケーションでは、ツールのクリーンアップを個別に追跡し、完了を待つ必要があります。

この例では、コンシューマーが 1 つであり、非同期ツールがキャンセルに協調的に対応することを前提としています。クリーンアップ中に再びキャンセルされると、クリーンアップブロックが中断されることがあります。また、クリーンアップの失敗による例外が、元の例外に取って代わることもあります。こうしたケースに対応する必要があるアプリケーションでは、クリーンアップを監視下のタスクとして実行し、エラー処理方針を明確にする必要があります。キャンセルしても、すでに発生したツールの作用を取り消すことはできません。

## 実行項目イベントとエージェントイベント {#run-item-events-and-agent-events}

[`RunItemStreamEvent`][agents.stream_events.RunItemStreamEvent] は、より上位レベルのイベントです。項目の生成が完了したことを通知します。これにより、トークンごとではなく、「メッセージが生成された」「ツールが実行された」といった単位で進捗を通知できます。同様に、[`AgentUpdatedStreamEvent`][agents.stream_events.AgentUpdatedStreamEvent] は、ハンドオフなどによって現在のエージェントが切り替わったことを通知します。

### 実行項目イベント名 {#run-item-event-names}

`RunItemStreamEvent.name` では、イベントの意味に対応する次の固定の名前を使用します。

-   `message_output_created`
-   `handoff_requested`
-   `handoff_occured`
-   `tool_called`
-   `tool_search_called`
-   `tool_search_output_created`
-   `tool_output`
-   `reasoning_item_created`
-   `mcp_approval_requested`
-   `mcp_approval_response`
-   `mcp_list_tools`

`handoff_occured` のスペルミスは、後方互換性のために意図的に残しています。

ハンドオフ呼び出しでは `handoff_requested` のみが発行され、`tool_called` は発行されません。同じターン内の通常の関数ツール呼び出しでは、引き続き `tool_called` が発行されます。

ホスト型のツール検索を使う場合、モデルがツール検索リクエストを送信すると `tool_search_called` が発行され、Responses API がロードしたツールのサブセットを返すと `tool_search_output_created` が発行されます。

Programmatic Tool Calling では、生成された `program` と、プログラムが所有する通常の子ツール呼び出しに対して `tool_called` が発行されます。子ツールの出力と、生成された `program` に対応する `program_output` に対しては、`tool_output` が発行されます。プログラムが所有するホスト型 MCP の `mcp_approval_request` 項目と `mcp_list_tools` 項目は例外です。それぞれ [`MCPApprovalRequestItem`][agents.items.MCPApprovalRequestItem] と [`MCPListToolsItem`][agents.items.MCPListToolsItem] をラップした `mcp_approval_requested` と `mcp_list_tools` として発行されます。残りの項目を区別するには、raw 項目の `type` を確認してください。プログラムが所有する子呼び出しには、型が `program` の `caller` も含まれ、その呼び出し元 ID で親プログラムを識別できます。

次の例では、デバッグのために実行項目とエージェントの変更をローカルのコンソールに出力します。raw イベントはスキップしますが、ツールの実行結果や中間メッセージは出力します。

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