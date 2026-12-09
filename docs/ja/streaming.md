---
search:
  exclude: true
---
# ストリーミング

ストリーミングを使用すると、進行中のエージェント実行の更新をサブスクライブできます。これは、エンドユーザーに進捗の更新や部分的なレスポンスを表示する際に役立ちます。

ストリーミングするには、[`Runner.run_streamed()`][agents.run.Runner.run_streamed] を呼び出します。これにより、[`RunResultStreaming`][agents.result.RunResultStreaming] が返されます。`result.stream_events()` を呼び出すと、以下で説明する [`StreamEvent`][agents.stream_events.StreamEvent] オブジェクトの非同期ストリームが得られます。

非同期イテレーターが終了するまで、`result.stream_events()` を消費し続けてください。ストリーミング実行は、イテレーターが終了するまで完了しません。また、セッションの永続化、承認状態の記録、履歴の圧縮などの後処理が完了するのは、最後に表示されるトークンの到着後になる場合があります。ループが終了すると、`result.is_complete` に最終的な実行状態が反映されます。

## raw レスポンスイベント {#raw-response-events}

[`RawResponsesStreamEvent`][agents.stream_events.RawResponsesStreamEvent] オブジェクトは、LLM から直接渡される raw イベントをラップします。各オブジェクトの `data` フィールドには、`response.created` や `response.output_text.delta` などの型を持つ OpenAI Responses API イベントが含まれます。これらのイベントは、生成されたレスポンスメッセージをすぐにユーザーへストリーミングする場合に便利です。

コンピュータツールの raw イベントでは、保存済みの結果と同様に、プレビュー版と GA 版の区別が維持されます。プレビュー版のフローでは、1 つの `action` を含む `computer_call` 項目がストリーミングされる一方、`gpt-5.5` では、複数の `actions[]` を一括した `computer_call` 項目がストリーミングされることがあります。上位レベルの [`RunItemStreamEvent`][agents.stream_events.RunItemStreamEvent] インターフェースでは、これに対してコンピュータ専用の特別なイベント名は追加されません。どちらの形式も引き続き `tool_called` として公開され、スクリーンショットの結果は `computer_call_output` 項目をラップする `tool_output` として返されます。

たとえば、次のコードは LLM が生成したテキストをトークンごとに出力します。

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

ストリーミングは、ツールの承認待ちで一時停止する実行にも対応しています。ツールに承認が必要な場合、`result.stream_events()` が終了し、保留中の承認が [`RunResultStreaming.interruptions`][agents.result.RunResultStreaming.interruptions] に公開されます。`result.to_state()` を使用して実行結果を [`RunState`][agents.run_state.RunState] に変換し、中断を承認または拒否してから、`Runner.run_streamed(...)` で再開します。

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

一時停止と再開の詳しい手順については、[ヒューマンインザループガイド](human_in_the_loop.md)を参照してください。

## 現在のターン後のストリーミング停止 {#cancel-streaming-after-the-current-turn}

ストリーミング実行を途中で停止する必要がある場合は、[`result.cancel()`][agents.result.RunResultStreaming.cancel] を呼び出します。デフォルトでは、実行が直ちに停止します。現在のターンを正常に完了してから停止するには、代わりに `result.cancel(mode="after_turn")` を呼び出します。

ストリーミング実行は、`result.stream_events()` が終了するまで完了しません。最後に表示されるトークンの後も、SDK がセッション項目の永続化、承認状態の確定、履歴の圧縮を続けている場合があります。

[`result.to_input_list(mode="normalized")`][agents.result.RunResultBase.to_input_list] から手動で処理を続行しており、`cancel(mode="after_turn")` がツールターンの後で停止した場合は、新しいユーザーターンをすぐに追加するのではなく、その正規化済み入力を指定して `result.last_agent` を再実行し、未完了の既存ユーザーターンを続行してください。

-   未完了の実行を再開する前に新しいユーザー入力が届いた場合は、最後まで消費した実行結果を `result.to_state()` で変換し、[`state.add_input(...)`][agents.run_state.RunState.add_input] を呼び出してから、その状態から再開します。Runner は、次のモデル呼び出しの直前に保留中の入力を取り込みます。書き換え後に重複メッセージを保存する例については、[履歴と新しい入力のマージ方法の制御](sessions/index.md#control-how-history-and-new-input-merge)を参照してください。
-   ストリーミング実行がツールの承認待ちで停止した場合、それを新しいターンとして扱わないでください。ストリームを最後まで消費し、`result.interruptions` を確認してから、`result.to_state()` から再開します。
-   取得したセッション履歴と新しいユーザー入力を次のモデル呼び出しの前にどのようにマージするかをカスタマイズするには、[`RunConfig.session_input_callback`][agents.run.RunConfig.session_input_callback] を使用します。書き換え後に重複メッセージを保存する例については、[履歴と新しい入力のマージ方法の制御](sessions/index.md#control-how-history-and-new-input-merge)を参照してください。

### イベントコンシューマーの早期終了時の停止 {#stop-when-your-event-consumer-exits-early}

バックグラウンド実行とイベントコンシューマーのライフタイムは別々です。アプリケーションがイベントの `async for` ループを途中で抜けた場合、イベントの処理中に例外を送出した場合、またはイベントの処理中にコンシューマーをキャンセルした場合でも、実行はモデルやツールの呼び出しを続ける可能性があります。`aclose()` だけでイベントイテレーターを閉じると、実行が完了するまで待機しますが、キャンセルは要求されません。コンシューマーが次のイベントを待機している間のキャンセルでは実行のキャンセルが要求されるため、不要な処理を停止する目的で、キャンセルが発生するタイミングに依存しないでください。

1 つのコンシューマーが実行を管理する場合は、早期終了時に明示的にキャンセルし、クリーンアップを待機してください。次の例では、`agent` がエージェントで、`forward(event)` がアプリケーションの非同期イベントハンドラーです。

```python
from agents import Runner

result = Runner.run_streamed(agent, input="Please tell me 5 jokes.")
events = result.stream_events()
exhausted = False
try:
    async for event in events:
        await forward(event)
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

通常どおり最後まで消費した場合、実行結果は変更されません。早期の `break`、ハンドラーの例外、またはコンシューマーのキャンセルが発生すると、クリーンアップブロックに入ります。`cancel()` はキャンセルを要求し、クリーンアップストリームを消費すると SDK のストリームクリーンアップ処理が実行されます。`result.is_complete` も、クリーンアップストリームの完了も、ツール内のすべての非同期ファイナライザーが完了したことを保証しません。これらのファイナライザーに依存するアプリケーションでは、ツールのクリーンアップを個別に追跡して待機する必要があります。

この例では、コンシューマーが 1 つであり、非同期ツールが協調的に動作することを前提としています。クリーンアップ中にさらにキャンセルが発生すると、クリーンアップブロックが中断される可能性があります。また、クリーンアップの失敗によって元の例外が置き換えられる可能性があります。これらのケースを処理する必要があるアプリケーションでは、監視下のクリーンアップタスクと明示的なエラー処理ポリシーが必要です。キャンセルしても、すでに発生したツールの作用を元に戻すことはできません。

## 実行項目イベントとエージェントイベント {#run-item-events-and-agent-events}

[`RunItemStreamEvent`][agents.stream_events.RunItemStreamEvent] は、より上位レベルのイベントです。項目の生成が完全に完了したときに通知されます。これにより、トークンごとではなく、「メッセージが生成された」「ツールが実行された」などの単位で進捗の更新を送信できます。同様に、[`AgentUpdatedStreamEvent`][agents.stream_events.AgentUpdatedStreamEvent] は、現在のエージェントが変更されたとき、たとえばハンドオフの結果として変更されたときに更新を通知します。

### 実行項目イベント名 {#run-item-event-names}

`RunItemStreamEvent.name` は、固定された一連のセマンティックイベント名を使用します。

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

`handoff_occured` は、後方互換性のために意図的にスペルが誤っています。

ハンドオフ呼び出しは `handoff_requested` としてのみ生成され、`tool_called` として重複して生成されることはありません。同じターン内の通常の関数ツール呼び出しでは、引き続き `tool_called` が生成されます。

ホスト型ツール検索を使用する場合、モデルがツール検索リクエストを発行すると `tool_search_called` が生成され、Responses API が読み込まれたサブセットを返すと `tool_search_output_created` が生成されます。

プログラムによるツール呼び出しでは、生成された `program` と、通常のプログラム所有の子ツール呼び出しに対して `tool_called` が生成されます。子ツールの出力と、生成された `program` に対応する `program_output` に対しては、`tool_output` が生成されます。プログラム所有のホスト型 MCP の `mcp_approval_request` 項目と `mcp_list_tools` 項目は例外です。これらはそれぞれ [`MCPApprovalRequestItem`][agents.items.MCPApprovalRequestItem] と [`MCPListToolsItem`][agents.items.MCPListToolsItem] をラップし、`mcp_approval_requested` と `mcp_list_tools` として生成されます。残りの項目を区別するには、raw 項目の `type` を確認してください。プログラム所有の子呼び出しには、型が `program` で、呼び出し元 ID が親プログラムを識別する `caller` も含まれます。

たとえば、次のコードは raw イベントを無視し、ユーザーに更新をストリーミングします。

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