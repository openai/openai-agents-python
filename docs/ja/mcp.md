---
search:
  exclude: true
---
# Model context protocol (MCP)

[Model context protocol](https://modelcontextprotocol.io/introduction) (MCP) は、アプリケーションが言語モデルにツールやコンテキストを公開する方法を標準化します。
公式ドキュメントでは、次のように説明されています。

> MCPは、アプリケーションがLLMにコンテキストを提供する方法を標準化するオープンプロトコルです。AI アプリケーションの USB-C のようなものだと考えてください。USB-C がデバイスをさまざまな周辺機器やアクセサリーに接続する標準的な方法を提供するように、MCPはAI モデルをさまざまなデータソースやツールに接続する標準的な方法を提供します。

Agents Python SDK は複数のMCPトランスポートに対応しています。既存のMCPサーバーを再利用することも、独自のサーバーを構築して、ファイルシステム、HTTP、コネクターを利用するツールをエージェントに公開することもできます。

!!! warning "信頼できるMCPサーバーにのみ接続"

    MCPツールは、モデルのコンテキストに含まれるデータを公開したり、指定された認証情報を使って操作を実行したりできます。信頼できるサーバーにのみ接続し、必要最小限の権限を持つ認証情報を使用してください。アクセストークンは URL ではなく認証フィールドやヘッダーに格納し、機密性の高い操作には承認を必須にしてください。[OpenAIのMCPセキュリティガイダンス](https://developers.openai.com/api/docs/guides/tools-connectors-mcp#risks-and-safety)を参照してください。

## MCP統合方式の選択 {#choosing-an-mcp-integration}

MCPサーバーをエージェントに接続する前に、ツール呼び出しの実行場所と、利用可能なトランスポートを確認してください。次の表は、Python SDK が対応している選択肢をまとめたものです。

| 要件 | 推奨オプション |
| ------------------------------------------------------------------------------------ | ----------------------------------------------------- |
| モデルに代わって、OpenAIの Responses API から公開アクセス可能なMCPサーバーを呼び出す | [`HostedMCPTool`][agents.tool.HostedMCPTool] による **ホスト型MCPサーバーツール** |
| ローカルまたはリモートで運用している Streamable HTTP サーバーに接続する | [`MCPServerStreamableHttp`][agents.mcp.server.MCPServerStreamableHttp] による **Streamable HTTP MCPサーバー** |
| Server-Sent Events を使った HTTP を実装するサーバーと通信する | [`MCPServerSse`][agents.mcp.server.MCPServerSse] による **HTTP with SSE MCPサーバー** |
| ローカルプロセスを起動し、標準入力と標準出力で通信する | [`MCPServerStdio`][agents.mcp.server.MCPServerStdio] による **stdio MCPサーバー** |

以下の各セクションでは、各方式の概要、設定方法、適した用途を説明します。

リモートMCPサーバーを利用する場合は、サーバープロバイダーのドキュメントでエンドポイント URL と認証要件を確認してください。公開されているサーバーは、[公式MCPレジストリ](https://registry.modelcontextprotocol.io/)でも探せます。SDK にはプロバイダーのMCPエンドポイント URL を設定してください。プロバイダーの Web サイトの URL とは異なる場合があります。

## MCP Python SDK v1 と v2 {#mcp-python-sdk-v1-and-v2}

Agents SDKは、依存関係のバージョン範囲 `mcp>=1.19.0,<3` を通じて、`mcp` Python パッケージの両方のメジャーバージョンに対応しています。インストールされている `mcp` パッケージのバージョンと、サーバーとのネゴシエーションで決まるMCPプロトコルのバージョンは別のものです。Agents SDKは、インストール済みパッケージのメジャーバージョンを検出し、stdio、SSE、Streamable HTTP の接続を自動的に調整します。そのため、通常のサーバー設定にバージョン切り替えは不要です。

MCP Python SDK v2 がインストールされている場合、Agents SDKは、設定されたローカルトランスポートを `mode="auto"` でラップし、v2 の `mcp.Client` を作成します。クライアントはまず、インストール済みのMCP SDK が対応する最新のプロトコルバージョンで `server/discover` プローブを送信します。新しいサーバーはこのプローブに応答し、クライアントはその結果を採用します。古いサーバーが `server/discover` に対応していない場合、クライアントは従来の `initialize` ハンドシェイクにフォールバックし、そこでネゴシエーションされたプロトコルバージョンを使用します。このため、MCP Python SDK v2 をインストールしても、すべての接続で最新のMCPプロトコルバージョンが使われるわけではありません。MCP Python SDK の[プロトコルバージョンのネゴシエーションガイド](https://py.sdk.modelcontextprotocol.io/protocol-versions/)を参照してください。

ほとんどのアプリケーションでは、依存関係リゾルバーに互換性のあるバージョンを選択させることをおすすめします。特定のメジャーバージョンに固定する必要があるアプリケーションでは、`openai-agents` とともに明示的な制約を追加してください。

```bash
# MCP Python SDK v1
pip install "mcp>=1.19.0,<2"

# MCP Python SDK v2
pip install "mcp>=2,<3"
```

HTTP トランスポートをカスタマイズする場合は、インストール済みのMCPパッケージが使用する HTTP スタックを使う必要があります。

| カスタマイズ項目 | MCP Python SDK v1 | MCP Python SDK v2 |
| --- | --- | --- |
| `params["auth"]` | `httpx.Auth` | `httpx2.Auth` |
| `params["httpx_client_factory"]` の戻り値 | `httpx.AsyncClient` | `httpx2.AsyncClient` |
| `MCPServerStreamableHttp` の `params["ignore_initialized_notification_failure"] = True` | 対応 | 非対応。接続前に拒否されます |

可能であれば、後述の Streamable HTTP の例にあるように `Authorization` ヘッダーを使用してください。`Authorization` ヘッダーは、どちらのパッケージバージョンでも変更せずに使えます。アプリケーションで `params["auth"]` または `params["httpx_client_factory"]` を指定する場合は、インストール済みの `mcp` パッケージのメジャーバージョンに対応する HTTP 型を使用してください。`MCPServerStreamableHttp` の `params["ignore_initialized_notification_failure"] = True` を設定している場合は、`mcp<2` を使い続けるか、アップグレードの前にそのオプションを無効にしてください。

[`HostedMCPTool`][agents.tool.HostedMCPTool] ではOpenAIの Responses API がリモートMCP接続を管理するため、ローカルの `mcp` に関するこれらの依存関係の要件は適用されません。

## エージェントレベルのMCP設定 {#agent-level-mcp-configuration}

トランスポートの選択に加えて、`Agent.mcp_config` を設定することで、MCPツールの準備方法を調整できます。

```python
from agents import Agent

agent = Agent(
    name="Assistant",
    mcp_servers=[server],
    mcp_config={
        # Try to convert MCP tool schemas to strict JSON schema.
        "convert_schemas_to_strict": True,
        # If None, MCP tool failures are raised as exceptions instead of
        # returning model-visible error text.
        "failure_error_function": None,
        # Prefix local MCP tool names with their server name.
        "include_server_in_tool_names": True,
    },
)
```

注意事項:

- `convert_schemas_to_strict` は可能な範囲で変換を行います。スキーマを変換できない場合は、元のスキーマが使われます。
- `failure_error_function` は、MCPツールの呼び出し失敗をモデルに伝える方法を制御します。
- `failure_error_function` が設定されていない場合、SDK は既定のツールエラーフォーマッターを使用します。
- サーバーレベルの `failure_error_function` は、そのサーバーに対する `Agent.mcp_config["failure_error_function"]` より優先されます。
- `include_server_in_tool_names` は、明示的に有効にするオプションです。有効にすると、各ローカルMCPツールは、サーバー名を接頭辞に持つ決定的な名前でモデルに公開されます。複数のMCPサーバーが同じ名前のツールを公開する場合に、名前の衝突を避けるのに役立ちます。生成される名前は ASCII 文字のみで構成され、`FunctionTool` インスタンスの名前の長さ制限に収まり、同じエージェントで設定されているローカルの `FunctionTool` インスタンスや有効なハンドオフの名前とも衝突しません。SDK は引き続き、元のサーバー上のツールを元のMCPツール名で呼び出します。

## トランスポート共通のパターン {#shared-patterns-across-transports}

トランスポートを選んだ後は、多くの統合で次の項目を検討する必要があります。

- 一部のツールだけを公開する方法（[ツールのフィルタリング](#tool-filtering)）。
- サーバーが再利用可能なプロンプトも提供するかどうか（[プロンプト](#prompts)）。
- `list_tools()` をキャッシュするかどうか（[キャッシュ](#caching)）。
- MCPのアクティビティがトレースにどのように表示されるか（[トレーシング](#tracing)）。

ローカルMCPサーバー（`MCPServerStdio`、`MCPServerSse`、`MCPServerStreamableHttp`）では、承認ポリシーと呼び出しごとの `_meta` ペイロードも共通の概念です。Streamable HTTP のセクションに最も詳しい例があり、同じパターンをほかのローカルトランスポートにも適用できます。

## 1. ホスト型MCPサーバーツール {#1-hosted-mcp-server-tools}

ホスト型ツールでは、ツール呼び出しの一連のやり取りがすべてOpenAIのインフラストラクチャー上で行われます。コードでツールの一覧を取得して呼び出す代わりに、[`HostedMCPTool`][agents.tool.HostedMCPTool] がサーバーラベルと、必要に応じてコネクターのメタデータを Responses API に渡します。モデルは、Python プロセスへの追加のコールバックなしに、リモートサーバーのツールの一覧を取得して呼び出します。現在、ホスト型ツールは、Responses API のホスト型MCP統合に対応するOpenAIモデルで使用できます。

### ホスト型MCPツールの基本設定 {#basic-hosted-mcp-tool}

ホスト型ツールを作成するには、エージェントの `tools` リストに [`HostedMCPTool`][agents.tool.HostedMCPTool] を追加します。`tool_config` の辞書は、
REST API に送信する JSON と同じ構造です。

```python
import asyncio

from agents import Agent, HostedMCPTool, Runner


async def main() -> None:
    agent = Agent(
        name="Assistant",
        instructions="Use the DeepWiki hosted MCP server to inspect openai/openai-agents-python.",
        tools=[
            HostedMCPTool(
                tool_config={
                    "type": "mcp",
                    "server_label": "deepwiki",
                    "server_url": "https://mcp.deepwiki.com/mcp",
                    "require_approval": "never",
                }
            )
        ],
    )

    result = await Runner.run(
        agent,
        "Which language is the repository openai/openai-agents-python written in?",
    )
    print(result.final_output)


asyncio.run(main())
```

ホスト型サーバーはツールを自動的に公開します。`mcp_servers` に追加する必要はありません。

ホスト型ツール検索でホスト型MCPサーバーを遅延読み込みするには、`tool_config["defer_loading"] = True` を設定し、[`ToolSearchTool`][agents.tool.ToolSearchTool] をエージェントに追加します。この機能は、OpenAIの Responses API 対応モデルでのみ利用できます。ツール検索の設定手順と制約については、[ツール](tools.md#hosted-tool-search)を参照してください。

### ホスト型MCPの結果のストリーミング {#streaming-hosted-mcp-results}

ホスト型ツールは、関数ツールとまったく同じ方法で結果のストリーミングに対応しています。`Runner.run_streamed` を使うと、
モデルが処理を続けている間に、順次届くMCPの出力を受け取れます。

```python
result = Runner.run_streamed(agent, "Summarise this repository's top languages")
async for event in result.stream_events():
    if event.type == "run_item_stream_event":
        print(f"Received: {event.item}")
print(result.final_output)
```

### オプションの承認フロー {#optional-approval-flows}

サーバーが機密性の高い操作を実行できる場合は、ツールを実行するたびに、人による承認やプログラムによる承認を必須にできます。`tool_config` の `require_approval` に、単一のポリシー（`"always"`、`"never"`）か、ツール名をポリシーに対応付ける辞書を設定します。Python 内で承認を判断するには、`on_approval_request` コールバックを指定します。

```python
from agents import MCPToolApprovalFunctionResult, MCPToolApprovalRequest

SAFE_TOOLS = {"read_wiki_structure", "read_wiki_contents", "ask_wiki_question"}


def approve_tool(request: MCPToolApprovalRequest) -> MCPToolApprovalFunctionResult:
    if request.data.name in SAFE_TOOLS:
        return {"approve": True}
    return {"approve": False, "reason": "Escalate to a human reviewer"}


agent = Agent(
    name="Assistant",
    tools=[
        HostedMCPTool(
            tool_config={
                "type": "mcp",
                "server_label": "deepwiki",
                "server_url": "https://mcp.deepwiki.com/mcp",
                "require_approval": "always",
            },
            on_approval_request=approve_tool,
        )
    ],
)
```

コールバックは同期でも非同期でもよく、モデルが処理を続けるために承認情報を必要とするたびに呼び出されます。

### コネクターを利用するホスト型サーバー {#connector-backed-hosted-servers}

ホスト型MCPはOpenAIコネクターにも対応しています。`server_url` を指定する代わりに、`connector_id` とアクセストークンを指定します。Responses API が認証を処理し、ホスト型サーバーがコネクターのツールを公開します。

```python
import os

HostedMCPTool(
    tool_config={
        "type": "mcp",
        "server_label": "google_calendar",
        "connector_id": "connector_googlecalendar",
        "authorization": os.environ["GOOGLE_CALENDAR_AUTHORIZATION"],
        "require_approval": "never",
    }
)
```

ストリーミング、承認、コネクターを含む、実行可能なホスト型ツールのサンプルコードは、[`examples/hosted_mcp`](https://github.com/openai/openai-agents-python/tree/main/examples/hosted_mcp) にあります。

## 2. Streamable HTTP MCPサーバー {#2-streamable-http-mcp-servers}

ネットワーク接続を自分で管理する場合は、[`MCPServerStreamableHttp`][agents.mcp.server.MCPServerStreamableHttp] を使用します。Streamable HTTP サーバーは、トランスポートを自分で制御したい場合や、レイテンシーを抑えながら自社のインフラストラクチャー内でサーバーを運用したい場合に適しています。

ローカルサーバーを起動せずに Streamable HTTP を試すには、信頼できるリモートサーバーに接続します。次の例ではMCPトークンを送信しないため、サーバーが匿名リクエストを受け付けることを確認してください。このスクリプトは、ツールやモデルを呼び出さずに、ツール名を出力します。

```python
import asyncio

from agents.mcp import MCPServerStreamableHttp


async def main() -> None:
    async with MCPServerStreamableHttp(
        name="DeepWiki",
        params={"url": "https://mcp.deepwiki.com/mcp", "timeout": 15},
        client_session_timeout_seconds=15,
    ) as server:
        print([tool.name for tool in await server.list_tools()])


asyncio.run(main())
```

`await server.list_tools()` は、OpenAIの API キーなしで呼び出せます。[DeepWiki の完全なサンプルコード](https://github.com/openai/openai-agents-python/tree/main/examples/mcp/streamable_http_remote_example)ではエージェントを実行するため、`OPENAI_API_KEY` が必要です。

ベアラートークンを必要とするローカルサーバーでエージェントを実行するには、`OPENAI_API_KEY` と `MCP_SERVER_TOKEN` の両方を設定します。MCPトークンは `Authorization` ヘッダーで渡します。

```python
import asyncio
import os

from agents import Agent, Runner
from agents.mcp import MCPServerStreamableHttp
from agents.model_settings import ModelSettings


async def main() -> None:
    token = os.environ["MCP_SERVER_TOKEN"]
    async with MCPServerStreamableHttp(
        name="Streamable HTTP Python Server",
        params={
            "url": "http://localhost:8000/mcp",
            "headers": {"Authorization": f"Bearer {token}"},
            "timeout": 10,
        },
        cache_tools_list=True,
    ) as server:
        agent = Agent(
            name="Assistant",
            instructions="Use the MCP tools to answer the questions.",
            mcp_servers=[server],
            model_settings=ModelSettings(tool_choice="required"),
        )

        result = await Runner.run(agent, "Add 7 and 22.")
        print(result.final_output)


asyncio.run(main())
```

コンストラクターでは、次の追加オプションを指定できます。

- `client_session_timeout_seconds` はMCP ClientSession の読み取りタイムアウトを制御します。`MCPServerStdio`、`MCPServerSse`、`MCPServerStreamableHttp` では、既定値は `5` 秒です。`datetime.timedelta` で表現可能な、1 マイクロ秒以上の正の有限値を指定すると、有限のタイムアウトが設定されます。`None` または `0` を指定すると、タイムアウトは無効になります。それ以外の値は、サーバーオブジェクトの構築時に拒否されます。
- `use_structured_content` は、テキスト出力より `tool_result.structured_content` を優先するかどうかを切り替えます。
- `max_retry_attempts` は、このサーバーで SDK が `list_tools()` と `call_tool()` を再試行する回数を制限します。既定値（`0`）では、再試行は無効です。`-1` を指定すると、回数制限がなくなります。

    ツールが返金を処理した後で応答が失われた場合、再試行によって二重に返金されることがあります。サーバーで呼び出すすべてのツールを安全に繰り返し実行できる場合にのみ、再試行を有効にしてください。たとえば、決済サービスがキーごとに一度しか返金を行わない場合、返金ツールは毎回同じ冪等性キーを使用できます。それ以外の場合は、再試行を無効のままにしてください。再度試す前に、サービス側で最初のリクエストの処理が完了し、変更が適用されていないことを確認してください。

- `retry_backoff_seconds_base` は、指数バックオフの基本待機時間を秒単位で設定します。
- `retry_backoff_seconds_max` は、再試行間の待機時間の上限を秒単位で設定します。`None`（既定値）では、指数バックオフに上限はありません。
- `max_list_pages` は、自動の `list_tools()` または `list_prompts()` の 1 回の呼び出しで正常に取得できるページ数を制限します。`None`（既定値）では、ページ数の制限はありません。正の整数を指定した場合、上限のページで取得が完了すれば成功します。さらにページが続く場合は、部分的な一覧を返したりキャッシュしたりせずに `UserError` を送出します。
- `tool_filter` を使うと、一部のツールだけを公開できます（[ツールのフィルタリング](#tool-filtering)を参照）。
- `require_approval` は、ローカルMCPツールで人間が介在する承認ポリシーを有効にします。
- `failure_error_function` は、モデルに表示されるMCPツールの失敗メッセージをカスタマイズします。代わりにエラーを送出するには、`None` に設定します。
- `tool_meta_resolver` は、`call_tool()` の前に、呼び出しごとのMCP `_meta` ペイロードを挿入します。
- `custom_data_extractor` は `MCPToolCustomDataContext` を受け取り、出力されるMCPツールの出力項目に付加する、SDK 内でのみ使用されるカスタムデータを返します。

### ローカルMCPサーバーの承認ポリシー {#approval-policies-for-local-mcp-servers}

`MCPServerStdio`、`MCPServerSse`、`MCPServerStreamableHttp` は、いずれも `require_approval` を受け付けます。

対応する形式は、次のとおりです。

- すべてのツールに適用する `"always"` または `"never"`。
- `True` はすべてのツールに承認を求め、`False` はどのツールにも承認を求めません（それぞれ `"always"` と `"never"` に相当します）。
- ツールごとのマッピング。例: `{"delete_file": "always", "read_file": "never"}`。
- グループ化したオブジェクト: `{"always": {"tool_names": [...]}, "never": {"tool_names": [...]}}`。
- `(run_context, agent, tool) -> bool | Awaitable[bool]` のシグネチャーを持つ同期または非同期の呼び出し可能オブジェクト。承認を必須にするには `True` を、承認なしで呼び出しを許可するには `False` を返します。

ツールごとのマッピングとグループ化したオブジェクトは、どちらもMCPツール名の完全一致で判定します。指定しなかったツールは、サーバーが後から追加したものも含め、承認なしで実行できます。`"*"` は、`*` という名前のツールにのみ一致します。

すべてのツールに承認を必須にするには、`require_approval="always"` を設定します。例外を設けるには、呼び出し可能オブジェクトを使用します。次の例では、`list_files` 以外のすべてのツールに承認を求めます。

```python
from agents.mcp import MCPServerStreamableHttp

server = MCPServerStreamableHttp(
    name="Filesystem MCP",
    params={"url": "http://localhost:8000/mcp"},
    require_approval=lambda run_context, agent, tool: tool.name not in {"list_files"},
)
```

呼び出し可能オブジェクトは、現在の `RunContextWrapper`、エージェント、および `tool.annotations` を含む元のMCP SDK の `Tool` を受け取ります。アプリケーションのコンテキストやツールのメタデータを使って、承認が必要かどうかを判断できます。サーバーが提供するアノテーションは参考情報です。アプリケーションがサーバーの分類を信頼している場合にのみ、承認を省略するために使用してください。

`FunctionTool.needs_approval` の呼び出し可能オブジェクトとは異なり、ローカルMCPの `require_approval` の呼び出し可能オブジェクトは、個々の呼び出しの引数や呼び出し ID を受け取りません。

`agent` を指定せずに `MCPUtil.to_function_tool()` を直接呼び出した場合、呼び出し可能なポリシーは実行されず、変換されたツールには承認が必要になります。このフェイルクローズのフォールバックは、従来の変換 API を直接呼び出す場合に適用されます。

一時停止から再開までの完全なフローについては、[人間による介入](human_in_the_loop.md)と `examples/mcp/get_all_mcp_tools_example/main.py` を参照してください。

### `tool_meta_resolver` による呼び出しごとのメタデータ {#per-call-metadata-with-tool_meta_resolver}

MCPサーバーが `_meta` にリクエストのメタデータ（テナント ID やトレースコンテキストなど）を必要とする場合は、`tool_meta_resolver` を使用します。次の例では、`Runner.run(...)` の `context` として `dict` を渡すことを前提としています。

```python
from agents.mcp import MCPServerStreamableHttp, MCPToolMetaContext


def resolve_meta(context: MCPToolMetaContext) -> dict[str, str] | None:
    run_context_data = context.run_context.context or {}
    tenant_id = run_context_data.get("tenant_id")
    if tenant_id is None:
        return None
    return {"tenant_id": str(tenant_id), "source": "agents-sdk"}


server = MCPServerStreamableHttp(
    name="Metadata-aware MCP",
    params={"url": "http://localhost:8000/mcp"},
    tool_meta_resolver=resolve_meta,
)
```

実行コンテキストが Pydantic モデル、データクラス、またはカスタムクラスの場合は、代わりに属性アクセスでテナント ID を取得します。

### ハンドオフ前後の認証情報 {#credentials-across-handoffs}

2 つのエージェントが `params["headers"]` に固定の `Authorization` ヘッダーを持つ `MCPServerStreamableHttp` インスタンスを共有する場合、MCPサーバーはハンドオフの前後で同じ認証情報を受け取ります。

サーバーでエージェントを区別する必要がある場合は、エージェントごとに別々の `MCPServerStreamableHttp` インスタンスを作成します。両方のインスタンスで同じ URL を使用できます。各インスタンスには、サーバーがそのエージェントのものだと確認できる認証情報を指定します。各インスタンスは、対応するエージェントの `mcp_servers` リストに渡します。

MCPサーバーはツール呼び出しのたびに認証情報を検証し、呼び出し元に、要求されたリソースに対してそのツールを使用する権限があるか確認する必要があります。クライアントは `tool_meta_resolver` を通じて、`_meta` に任意のエージェント名を指定できます。この署名のないラベルはログ記録にのみ使用し、これを根拠にアクセスを許可しないでください。

### MCPツールの出力: テキスト、画像、その他のコンテンツ {#mcp-tool-outputs-text-images-and-other-content}

MCPの結果がコンテンツブロックを使っている場合、SDK はテキストコンテンツをテキスト出力として転送し、画像コンテンツはツール出力内の画像型の項目に変換します。音声ブロックやリソースブロックなど、その他の種類のMCPコンテンツブロックは、そのブロックを有効な JSON にシリアライズした値を持つテキスト出力として転送します。複数のコンテンツブロックを含む応答は、出力項目のリストとして転送されます。`use_structured_content=True` が、空ではなくエラーでもない `structuredContent` ペイロードを選択した場合は、その構造化ペイロードがコンテンツブロックより優先されます。構造化コンテンツがないか空の場合は、コンテンツブロックにフォールバックします。

`custom_data_extractor` コールバックでは、`context.tool_output` を使って SDK が選択した結果を確認できます。たとえば、SDK が配列 `["sale", "clearance"]` を選択した場合、このフィールドにはその配列が JSON 文字列として格納されます。SDK が代わりにコンテンツブロックを使用した場合は、変換後のブロックが格納されます。

`context.structured_content` には、JSON オブジェクトの読み取り専用コピーが格納されます。配列、スカラー、または値がない場合は `None` になります。

## 3. HTTP with SSE MCPサーバー {#3-http-with-sse-mcp-servers}

!!! warning

    MCPプロジェクトでは、Server-Sent Events トランスポートは非推奨です。新しい統合では Streamable HTTP または stdio を優先し、SSE は従来のサーバーに対してのみ使用してください。

MCPサーバーが HTTP with SSE トランスポートを実装している場合は、[`MCPServerSse`][agents.mcp.server.MCPServerSse] をインスタンス化します。トランスポートを除き、API は Streamable HTTP サーバーと同じです。

```python
from agents import Agent, Runner
from agents.model_settings import ModelSettings
from agents.mcp import MCPServerSse

workspace_id = "demo-workspace"

async with MCPServerSse(
    name="SSE Python Server",
    params={
        "url": "http://localhost:8000/sse",
        "headers": {"X-Workspace": workspace_id},
    },
    cache_tools_list=True,
) as server:
    agent = Agent(
        name="Assistant",
        mcp_servers=[server],
        model_settings=ModelSettings(tool_choice="required"),
    )
    result = await Runner.run(agent, "What's the weather in Tokyo?")
    print(result.final_output)
```

## 4. stdio MCPサーバー {#4-stdio-mcp-servers}

ローカルのサブプロセスとして実行するMCPサーバーには、[`MCPServerStdio`][agents.mcp.server.MCPServerStdio] を使用します。SDK はプロセスを起動してパイプを開いたままにし、コンテキストマネージャーを抜けると自動的にパイプを閉じます。この方式は、簡単な概念実証を行う場合や、サーバーがコマンドラインのエントリーポイントのみを公開している場合に便利です。

```python
from pathlib import Path
from agents import Agent, Runner
from agents.mcp import MCPServerStdio

current_dir = Path(__file__).parent
samples_dir = current_dir / "sample_files"

async with MCPServerStdio(
    name="Filesystem Server via npx",
    params={
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-filesystem", str(samples_dir)],
    },
    client_session_timeout_seconds=30,
) as server:
    agent = Agent(
        name="Assistant",
        instructions="Use the files in the sample directory to answer questions.",
        mcp_servers=[server],
    )
    result = await Runner.run(agent, "List the files available to you.")
    print(result.final_output)
```

!!! tip "パッケージランナーのコールドスタート"

    `npx -y` や `uvx` などのパッケージランナーは、MCPサーバーを起動する前にパッケージをダウンロードすることがあります。接続のセットアップ中にダウンロードを待たずに済むよう、接続前にパッケージをインストールしてください。

    この例では、初期化とその後のセッションリクエストにより多くの時間を確保するために、`client_session_timeout_seconds` を引き上げています。MCP Python SDK v1 では、これにより初期化中のパッケージのダウンロード時間も確保できます。MCP Python SDK v2 では、最初の `server/discover` リクエストに別のタイムアウトがあり、この設定では変更されません。v2 のコールドスタートに時間がかかる場合は、パッケージを事前にインストールしてください。セッションのタイムアウトを延ばすだけでは、接続のセットアップの全段階を制御できません。

## 5. MCPサーバーマネージャー {#5-mcp-server-manager}

複数のMCPサーバーがある場合は、`MCPServerManager` を使用して事前に接続し、接続に成功したサーバーだけをエージェントに公開できます。コンストラクターのオプションと再接続時の動作については、[MCPServerManager API リファレンス](ref/mcp/manager.md)を参照してください。

```python
from agents import Agent, Runner
from agents.mcp import MCPServerManager, MCPServerStreamableHttp

servers = [
    MCPServerStreamableHttp(name="calendar", params={"url": "http://localhost:8000/mcp"}),
    MCPServerStreamableHttp(name="docs", params={"url": "http://localhost:8001/mcp"}),
]

async with MCPServerManager(servers) as manager:
    agent = Agent(
        name="Assistant",
        instructions="Use MCP tools when they help.",
        mcp_servers=manager.active_servers,
    )
    result = await Runner.run(agent, "Which MCP tools are available?")
    print(result.final_output)
```

主な動作:

- `drop_failed_servers=True`（既定値）の場合、`active_servers` に含まれるのは接続に成功したサーバーのみです。
- 入力のイテラブルに同じサーバーオブジェクトが複数回含まれている場合でも、マネージャーはそのサーバーを 1 つとして管理します。`all_servers` と `active_servers` にはそれぞれ 1 件だけ登録され、そのサーバーの接続とクリーンアップはそれぞれ 1 回だけ実行されます。
- 失敗は `failed_servers` と `errors` で追跡されます。
- 最初の接続失敗時に例外を送出するには、`strict=True` を設定します。
- 接続に失敗したサーバーで再試行するには `reconnect(failed_only=True)` を、すべてのサーバーを再起動するには `reconnect(failed_only=False)` を呼び出します。
- `connect_all()`、`reconnect()`、`cleanup_all()` の呼び出しは順番に実行されます。ライフサイクル操作がすでに進行中の場合、別のライフサイクル操作は、同じサーバーの接続やクリーンアップを同時に実行せず、先の操作が完了するまで待機します。
- ライフサイクルの動作を調整するには、`connect_timeout_seconds`、`cleanup_timeout_seconds`、`connect_in_parallel` を設定します。2 つのライフサイクルタイムアウトの既定値は、どちらも 10 秒です。秒単位の正の有限値、またはタイムアウトを無効にする `None` を指定できます。値は構築時と代入時の両方で検証されます。0 を指定すると即座に期限に達するため、拒否されます。

## サーバーの共通機能 {#common-server-capabilities}

以下のセクションは、MCPサーバーの各トランスポートに共通して適用されます。利用できる API の詳細はサーバークラスによって異なります。

## ツールのフィルタリング {#tool-filtering}

各MCPサーバーはツールフィルターに対応しており、エージェントに必要な機能だけを公開できます。フィルタリングは、サーバーオブジェクトの構築時に設定することも、実行ごとに動的に行うこともできます。

### 静的なツールフィルタリング {#static-tool-filtering}

単純な許可リストやブロックリストを設定するには、[`create_static_tool_filter`][agents.mcp.create_static_tool_filter] を使用します。

```python
from pathlib import Path

from agents.mcp import MCPServerStdio, create_static_tool_filter

samples_dir = Path("/path/to/files")

filesystem_server = MCPServerStdio(
    params={
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-filesystem", str(samples_dir)],
    },
    tool_filter=create_static_tool_filter(allowed_tool_names=["read_file", "write_file"]),
)
```

`allowed_tool_names` と `blocked_tool_names` の両方を指定すると、SDK は先に許可リストを適用し、残ったツールからブロック対象のツールを除外します。

### 動的なツールフィルタリング {#dynamic-tool-filtering}

より複雑な条件が必要な場合は、[`ToolFilterContext`][agents.mcp.ToolFilterContext] を受け取る呼び出し可能オブジェクトを渡します。このオブジェクトは同期でも非同期でもよく、ツールを公開する場合は `True` を返します。

```python
from pathlib import Path

from agents.mcp import MCPServerStdio, ToolFilterContext

samples_dir = Path("/path/to/files")


async def context_aware_filter(context: ToolFilterContext, tool) -> bool:
    if context.agent.name == "Code Reviewer" and tool.name.startswith("danger_"):
        return False
    return True


async with MCPServerStdio(
    params={
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-filesystem", str(samples_dir)],
    },
    tool_filter=context_aware_filter,
) as server:
    ...
```

フィルターコンテキストでは、現在の `run_context`、ツールを要求している `agent`、および `server_name` を参照できます。

## ツールのガードレール {#tool-guardrails}

ローカルMCPサーバークラスは、`tool_input_guardrails` と `tool_output_guardrails` を受け付けます。SDK は、フィルタリング後に残ったすべてのMCPツールに、このサーバー共通のガードレールを適用します。入力ガードレールはMCPサーバーへの呼び出しを阻止して代替コンテンツを返すことができます。出力ガードレールは、SDK がモデルに返す前に、変換されたMCPの結果を検査します。これらのガードレールは、[ツールのガードレール](guardrails.md#tool-guardrails)で説明されているものと同じ、関数ツールの実行パイプライン、承認の順序、結果の追跡、トリップワイヤー例外を使用します。

```python
import json

from agents import ToolGuardrailFunctionOutput
from agents.decorators import tool_input_guardrail
from agents.mcp import MCPServerStdio


@tool_input_guardrail
def block_secret_arguments(data):
    arguments = json.loads(data.context.tool_arguments or "{}")
    if "secret" in arguments:
        return ToolGuardrailFunctionOutput.reject_content(
            "Remove secrets before calling this MCP tool."
        )
    return ToolGuardrailFunctionOutput.allow()


filesystem_server = MCPServerStdio(
    params={
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-filesystem", "."],
    },
    tool_input_guardrails=[block_secret_arguments],
)
```

この設定は、`MCPServerStdio`、`MCPServerSse`、`MCPServerStreamableHttp` などのローカルMCPサーバーオブジェクトが公開するツールにのみ適用されます。Responses API がホスト型ツールとして実行する [`HostedMCPTool`][agents.tool.HostedMCPTool] に、クライアント側のツールガードレールが追加されるわけではありません。

## プロンプト {#prompts}

MCPサーバーは、エージェントへの指示を動的に生成するプロンプトも提供できます。プロンプトに対応するサーバーは、次の
2 つのメソッドを公開します。

- `list_prompts()` は、使用可能なプロンプトテンプレートを列挙します。
- `get_prompt(name, arguments)` は、具体的なプロンプトを取得します。必要に応じてパラメーターを指定できます。

```python
from agents import Agent

prompt_result = await server.get_prompt(
    "generate_code_review_instructions",
    {"focus": "security vulnerabilities", "language": "python"},
)
instructions = prompt_result.messages[0].content.text

agent = Agent(
    name="Code Reviewer",
    instructions=instructions,
    mcp_servers=[server],
)
```

## ページネーション {#pagination}

組み込みのローカルMCPサーバークラスは、ツールやプロンプトの一覧を取得する際に `nextCursor` を自動的にたどります。`list_tools()` は、フィルターを適用したりキャッシュに保存したりする前に、ツールの完全な一覧を取得します。`list_prompts()` は、`nextCursor=None` を含む 1 つの統合結果を返します。後続ページの取得に失敗した場合や、サーバーが同じカーソルを繰り返し返した場合は、部分的な結果を公開したりキャッシュしたりせず、エラーを送出します。

リソースについては、引き続き明示的にページを指定する必要があります。次のページを取得するには、`list_resources()` または `list_resource_templates()` が返した `nextCursor` を `cursor` 引数として渡します。

## キャッシュ {#caching}

エージェントは実行のたびに、各MCPサーバーで `list_tools()` を呼び出します。リモートサーバーでは無視できないレイテンシーが発生することがあるため、すべてのMCPサーバークラスに `cache_tools_list` オプションが用意されています。ツール定義が頻繁には変更されないと確信できる場合にのみ、`True` に設定してください。後で最新の一覧を強制的に取得するには、サーバーインスタンスで `invalidate_tools_cache()` を呼び出します。

`cache_tools_list=False` を使用している場合でも、`call_tool()` は直近のツール一覧を利用して必須の引数を確認できます。同じサーバーインスタンスに再接続した場合は、`server.call_tool()` を直接呼び出す前に `await server.list_tools()` を実行してください。動的なツールフィルターを使用する場合は、`run_context` と `agent` を `list_tools()` に渡してください。

キャッシュが有効な場合、`list_tools()` の各結果には、ネストされた入力スキーマも含め、キャッシュ内のツール定義から独立したコピーが格納されます。動的なツールフィルターのコールバックも、独立したコピーを検査します。そのため、返されたツールやフィルターが受け取ったツールを変更しても、サーバーにキャッシュされたスキーマや、その後の `list_tools()` の結果は変わりません。

## トレーシング {#tracing}

[トレーシング](./tracing.md)は、以下を含むMCPのアクティビティを自動的に記録します。

1. ツールの一覧を取得するためのMCPサーバーへの呼び出し。
2. ツール呼び出しに関するMCP関連情報。

![MCPトレーシングのスクリーンショット](../assets/images/mcp-tracing.jpg)

## 関連資料 {#further-reading}

- [Model Context Protocol](https://modelcontextprotocol.io/) – 仕様と設計ガイド。
- [examples/mcp](https://github.com/openai/openai-agents-python/tree/main/examples/mcp) – 実行可能な stdio、SSE、Streamable HTTP のサンプルコード。
- [examples/hosted_mcp](https://github.com/openai/openai-agents-python/tree/main/examples/hosted_mcp) – 承認やコネクターを含む、ホスト型MCPの完全なサンプルコード。