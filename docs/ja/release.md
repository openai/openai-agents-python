---
search:
  exclude: true
---
# リリースプロセスと変更履歴

このプロジェクトでは、セマンティックバージョニングを一部変更し、`0.Y.Z` 形式を採用しています。先頭の `0` は、SDK がまだ急速に進化していることを示します。各要素は、次のルールに従って繰り上げます。

## マイナー (`Y`) バージョン {#minor-y-versions}

ベータと明記されていない公開インターフェースに **破壊的変更** がある場合は、マイナーバージョン `Y` を繰り上げます。たとえば、`0.0.x` から `0.1.x` への更新には破壊的変更が含まれる可能性があります。

破壊的変更を避けたい場合は、プロジェクトの依存関係を `0.0.x` の範囲に固定することをお勧めします。

## パッチ (`Z`) バージョン {#patch-z-versions}

互換性を損なわない変更では、`Z` を繰り上げます。

- バグ修正
- 新機能
- 非公開インターフェースの変更
- ベータ機能の更新

## 破壊的変更の履歴 {#breaking-change-changelog}

### 0.28.0 {#0280}

- SDK では、Python パッケージ `openai` のバージョン `3.48.0` 以上、`4.0.0` 未満が必要になりました。
- [音声パイプライン](voice/pipeline.md#configure-openai-speech-models)では、音声合成に `gpt-realtime-2.1-mini` をデフォルトで使用するようになりました。アップグレード時は、音声と読み上げ速度の設定を確認してください。
- [Realtime セッション](realtime/guide.md#input-transcription-settings)では、入力音声の文字起こしに `gpt-live-transcribe` をデフォルトで使用するようになりました。

### 0.22.0 {#0220}

バージョン 0.22.0 では、いくつかの既存 API で失敗時の処理とデータの分離が強化されています。明示的なクライアントを指定して `OpenAIProvider` を作成し、プロバイダーにも `organization` または `project` を渡しているアプリケーションでは、これらの重複した引数を削除する必要があります。

主な変更点:

- エージェントレベルの出力ガードレールが、実行を終了させる関数ツールから直接生成された最終出力をブロックした場合、SDK は、検証済みフィールドから安全に再構築できる場合に限り、再生可能な呼び出しと出力のペアを保持します。セッション履歴、`RunState`、およびストリーミングされた実行結果の状態では、元の `function_call_output` ペイロードが固定テキスト `"Output withheld by an output guardrail."` に置き換えられます。また、ペイロードを含む現在のレスポンスのガードレールメタデータは、消去または置換されます。現在のレスポンスに推論やその他の未対応の形式が含まれる場合、SDK は現在のレスポンスに対応する末尾部分を丸ごと破棄します。それ以前に受け入れられたターンとガードレールの結果は引き続き利用できます。[出力ガードレール](guardrails.md#output-guardrails)を参照してください。
- ストリーミングを使用しないOpenAI Responses の呼び出しでも、返されたレスポンスの終了ステータスが `failed` または `incomplete` の場合は、`ModelBehaviorError` が発生するようになりました。これにより、ストリーミング時の既存の終了イベント処理と動作が揃います。この変更は、`OpenAIResponsesModel` と `AnyLLMModel` の Responses 経路に適用されます。[例外](running_agents.md#exceptions)を参照してください。
- [`OpenAIProvider`][agents.models.openai_provider.OpenAIProvider] は、`openai_client` を `organization` または `project` と併用した場合にも、`UserError` を発生させるようになりました。`api_key`、`base_url`、`websocket_base_url` との既存の競合条件に変更はありません。これらの値は、代わりに明示的に指定する `AsyncOpenAI` クライアントに設定してください。[API キーとクライアント](config.md#api-keys-and-clients)を参照してください。
- 各 `RunResult.to_state()` チェックポイントが、独立した使用量のスナップショットを保持するようになりました。再開後の実行結果は、チェックポイントの合計値を引き継いで自身のモデル呼び出し分を加算しますが、元の実行結果や同階層のチェックポイントは変更しません。ネストされた `Agent.as_tool()` の再開では、引き続き再開後の使用量が実行中の外側の実行に集計されます。[RunState チェックポイントでの使用量](usage.md#usage-in-runstate-checkpoints)を参照してください。
- エージェントの可視化では、`handoff(agent)` で登録された対象についても、ツール、MCP サーバー、その先のハンドオフを再帰的に展開するようになりました。これは、エージェントの `handoffs` リストに直接登録された `Agent` の項目と同じ動作です。[グラフの生成](visualization.md#generating-a-graph)を参照してください。
- `Agent.clone()` と `RealtimeAgent.clone()` の API ガイドでは、従来のシャローコピーの動作をより正確に説明するようになりました。上書きしないリスト属性は、元と同じリストオブジェクトを参照します。複製先でコンテナーを独立して保持する必要がある場合は、新しいリストを渡してください。[エージェントのクローンとコピー](agents.md#cloningcopying-agents)を参照してください。

### 0.21.0 {#0210}

バージョン 0.21.0 では `openai` v3 が必要になり、Agents SDK のOpenAI HTTP 連携は HTTPX2 に移行します。デフォルトのOpenAIクライアントを使うアプリケーションでは、クライアントの設定を変更する必要はありません。ただし、OpenAIの HTTP レイヤーをカスタマイズしている場合は、トランスポートを扱うコードの移行が必要になることがあります。

主な変更点:

- 必須のOpenAI依存関係は `openai>=3.0.0,<4` になりました。コアパッケージを新規インストールすると HTTPX2 が使用され、従来の `httpx` は直接依存関係としてインストールされなくなります。
- デフォルトのOpenAIプロバイダー、音声プロバイダー、Responses の WebSocket サポート、トレーシングエクスポーター、およびプロバイダーのリトライ処理の正規化で HTTPX2 が使われるようになりました。Agents SDK の既存の公開設定と実行時の動作は変わりません。
- `AsyncOpenAI` に `http_client=` を渡すアプリケーションでは、カスタムクライアント、トランスポート、認証、イベントフック、モックトランスポート、タイムアウト値、URL、リクエスト、レスポンス、およびトランスポート例外処理を `httpx` から `httpx2` に移行してください。OpenAIクライアントのデフォルト設定に独自の HTTP オプションを追加する場合は、OpenAI Python SDK の `DefaultAsyncHttpx2Client` を推奨します。[`openai` v3 でのカスタム HTTP クライアント](config.md#custom-http-clients-with-openai-v3)を参照してください。
- Agents SDK は、任意の従来の HTTPX オブジェクトを HTTPX2 に変換しません。OpenAI Python SDK が提供する従来のクライアントとの一時的な互換機能を使うには、`httpx` を明示的にインストールする必要があります。この機能は移行期間中に限って使用してください。
- ローカルMCPの HTTP カスタマイズには、引き続きインストール済みのMCPパッケージの仕様が適用されます。MCP Python SDK v1 は従来の `httpx` を提供して使用しますが、MCP Python SDK v2 は `httpx2` を使用します。通常のMCP接続では、アプリケーションを変更する必要はありません。[MCP Python SDK v1 と v2](mcp.md#mcp-python-sdk-v1-and-v2)を参照してください。
- プロバイダーに依存しない公開テストユーティリティで、エージェントのモデル、Sandbox セッション、Realtime セッション、音声パイプラインのワークフローを、プロバイダーやプロセスに依存せずテストできるようになりました。具体的な手順や、実際のプロバイダーアダプターや統合境界をテストに残すべき場合については、[テスト](testing.md)を参照してください。

### 0.20.0 {#0200}

バージョン 0.20.0 では、ローカルMCPの HTTP トランスポートをカスタマイズするアプリケーションにとって破壊的変更となり得る、MCP依存関係の移行が含まれています。また、エージェントや実行でモデルを明示的に指定しない場合に使われる SDK のデフォルトモデルも更新されます。

主な変更点:

- SDK のデフォルトモデルが `gpt-5.4-mini` から `gpt-5.6-luna` に変わりました。`reasoning.effort="none"` と `verbosity="low"` のデフォルト設定は変わりません。
- エージェントで明示的に指定したモデル、実行単位のモデルの上書き、環境変数 `OPENAI_DEFAULT_MODEL` は、引き続き SDK のデフォルトより優先されます。
- Realtime の入力音声の文字起こし設定で、`gpt-transcribe`、`gpt-live-transcribe`、`gpt-realtime-whisper` が認識されるようになりました。低レイテンシーの `gpt-live-transcribe` セッションでは、ネストされた `audio.input.transcription` 設定で `prompt`、`keywords`、および複数の想定される `languages` を指定できます。この SDK が固定しているバージョンのOpenAIクライアントでは、レイテンシーと精度のレベル `delay` は `gpt-realtime-whisper` でのみサポートされます。確定済みの音声ターンの文字起こしや、検出された言語の出力には、WebSocket 経由で `gpt-transcribe` を使用してください。`audio.input.turn_detection=None` を設定すると、自動ターン検出が明示的に無効になります。[入力音声の文字起こし設定](realtime/guide.md#input-transcription-settings)を参照してください。
- Agents SDK が作成するローカルMCP接続は、`mcp>=1.19.0,<3` による v1 互換性を維持しつつ、MCP Python SDK v2 に対応するようになりました。Agents SDK は、通常の stdio、SSE、Streamable HTTP 接続を自動的に適応させます。MCP v2 がインストールされている場合、これらの接続は `mcp.Client(mode="auto")` でサポートされている最新のプロトコルを探り、古いサーバーでは従来の `initialize` ハンドシェイクにフォールバックします。依存関係の解決でMCP v2 が選択された場合、カスタムの `httpx.Auth` オブジェクトや `httpx.AsyncClient` ファクトリーを渡すアプリケーションでは、これらの値を `httpx2` に移行するか、`mcp<2` に固定して v1 の HTTP スタックを維持する必要があります。また、`MCPServerStreamableHttp` の `params["ignore_initialized_notification_failure"] = True` オプションは引き続き v1 専用です。移行の詳細は、[MCP Python SDK v1 と v2](mcp.md#mcp-python-sdk-v1-and-v2)を参照してください。
- サンドボックスのマウント検証では、サンドボックスやマウントヘルパーによる副作用が発生する前に、安全でない認証情報の配置を拒否するようになりました。信頼されたアプリケーションは、ストレージの機能テーブルを変更せずに、コンテナー内の特定のマウントパスについて、認証情報の公開範囲がマウントに限定される場合も、より広範に及ぶ場合も、その公開を承認できます。この承認は実行時にのみ有効であり、シリアライズされたサンドボックス状態だけで認証情報を使用する権限が付与されることはありません。保護対象のマウント境界では、SDK は機密情報を除いた新しい例外を返します。元の例外の型が SDK の認識するサンドボックスエラーの型と完全に一致し、許可された構造化フィールドが検証を通過した場合、置換後の例外には同じサブタイプと、安全性を確認済みのフィールドが保持されます。認識対象の `MountConfigError` では、SDK が生成した安全な検証メッセージも保持されることがあります。それ以外の場合、SDK は機密情報を除いた新しい汎用エラーを返します。プロバイダーが制御するメッセージやその他の未承認のメッセージ、コマンドデータ、注記、コンテキスト、原因、元のトレースバックの状態は保持されません。[マウントとリモートストレージ](sandbox/clients.md#mounts-and-remote-storage)および[セッション状態からの再開](sandbox/guide.md#resume-from-session-state)を参照してください。
- リトライポリシーでは、再送の安全性に関する安定した情報を確認し、プロバイダーが安全でないと判定した非ストリーミングリクエストに対して `RetryDecision(approve_unsafe_replay=True)` を明示的に設定できるようになりました。この承認によって、中止済みであること、ストリーミング出力がすでに送出されていること、またはプログラムによるツール呼び出しなどでローカルの副作用を理由に再送が別途禁止されていることによる制約が解除されるわけではありません。[Runner が管理するリトライ](models/index.md#runner-managed-retries)を参照してください。
- 再開可能な `RunState` オブジェクトでは、次のモデル呼び出しの前に `add_input()` を使って、永続化するユーザー入力を事前に登録できるようになりました。登録した入力はシリアライズ後も保持され、入力ガードレールのチェックを受け、ローカルセッションとサーバー管理の会話のいずれでも SDK の入力として一度だけ永続的に記録されます。ただし、安全でない再送を明示的に承認した場合は、入力がプロバイダーに再送され、プロバイダー側の処理が繰り返されることがあります。[再開前の入力の追加](results.md#add-input-before-resuming)を参照してください。
- 実行時の信頼性に関する修正により、ストリーミングの有無にかかわらず[出力ガードレール適用時のセッション保存](guardrails.md#output-guardrails)の動作が揃い、コピーや名前空間の適用時に `FunctionTool` のサブクラスが保持されるようになりました。また、[未対応の Chat Completions 音声出力](models/index.md#chat-completions-compatibility-options)では、空のストリームを何も通知せずに完了するのではなく、明示的にエラーを発生させるようになりました。`OpenAIResponsesCompactionSession` ラッパーは、キャンセルが呼び出し元に伝わる前に[圧縮前の履歴の復元](sessions/index.md#auto-compaction-can-block-streaming)を試み、その完了を待ちます。[`VoicePipeline`](voice/pipeline.md#results) の利用側には、実行自体が正常に完了した場合に文字起こしセッションの終了処理の失敗が伝わるようになりました。一方、それ以前にターンが失敗していた場合は、その失敗が後続の終了処理の失敗よりも優先されます。`RunState` の往復変換では、ローカルシェルの出力、確認済みのコンピューター操作の安全性チェック、デフォルト値を持つツール出力フィールド、および辞書、リスト、タプルの走査中に見つかった Pydantic モデルやデータクラスの出力が保持されるようになりました。MCP変換では、自由形式のオブジェクトスキーマと画像出力を保持し、音声やリソースのブロックなど、その他の未加工のコンテンツブロックは有効な JSON テキストにシリアライズします。`MCPServerManager` は、重複するライフサイクル操作を順次実行し、接続とクリーンアップに有限のデフォルトタイムアウトを適用します。モデル呼び出しの再生時には、出力項目を入力として再利用する前に、サーバーが管理する `created_by` メタデータが削除されます。

### 0.19.0 {#0190}

このマイナーリリースには、破壊的変更は **含まれません**。マイナーバージョンの繰り上げは、OpenAI Responses の主要な新機能であるプログラムによるツール呼び出しの追加に伴うものです。

主な変更点:

- [`ProgrammaticToolCallingTool`][agents.tool.ProgrammaticToolCallingTool] を追加しました。対応するOpenAI Responses モデルは、JavaScript を生成し、プログラムによる呼び出しに対応したツールを連携させることができます。ツールごとの `allowed_callers`、`FunctionTool` インスタンスからの structured outputs、および Runner のストリーミング、ガードレール、承認、セッション、`RunState` との統合をサポートします。設定方法と制約については、[プログラムによるツール呼び出し](tools.md#programmatic-tool-calling)を参照してください。
- 公開モジュール `agents.decorators` を追加し、既存のガードレールデコレーターに加え、既存の `@function_tool` デコレーターの短い別名として `@tool` を追加しました。`FunctionTool` インスタンスは、非同期の呼び出し可能オブジェクトにも対応するようになりました。
- SDK の設定では、エージェント、実行、モデル、セッション、サンドボックス、音声パイプラインのいずれでも、型付きの設定オブジェクトまたは辞書を一貫して使用できるようになりました。不明な設定項目は検証で検出されます。
- モデル、ツール、MCP、Realtime、セッション、サンドボックス、トレーシングのエラーログと診断ログを強化し、デバッグに役立つコンテキストを保ちながら、機密性の高いペイロードがそのまま露出しないようにしました。
- AnyLLM、LiteLLM、Chat Completions との互換性を改善し、モデル呼び出しのリトライ時にセッション履歴を保持するようにしました。また、レスポンス開始前に WebSocket が過負荷になった場合のプロバイダーからのリトライ指針を追加しました。これにより、明示的に有効にした Runner のリトライポリシーは、許可される場合に失敗した試行を再実行できます。
- `VercelCloudBucketMountStrategy` を介して、[Vercel サンドボックスの作成時にのみ設定可能な S3 マウント](sandbox/clients.md#mounts-and-remote-storage)を追加しました。マウントを使用するセッションでは、バケットの内容はワークスペースの永続化対象から除外されます。また、マウントの動的な変更やセッションの再開には意図的に対応していません。

### 0.18.0 {#0180}

このマイナーリリースには、破壊的変更は **含まれません**。マイナーバージョンの繰り上げは、Realtime エージェントのデフォルトモデルの更新によるものです。

主な変更点:

- Realtime エージェントでは、`gpt-realtime-2.1` をデフォルトモデルとして使用するようになりました。これにより、新規の Realtime 環境では、追加設定なしで最新の推奨モデルを使用できます。

### 0.17.0 {#0170}

このバージョンでは、サンドボックスにローカルソースを展開する際、ソースパスが `Manifest.extra_path_grants` の対象でない限り、`LocalFile.src` と `LocalDir.src` は展開時の `base_dir` の範囲内に制限されます。`base_dir` は、マニフェストを適用する時点での SDK プロセスのカレントワーキングディレクトリです。ローカルソースの相対パスはこのディレクトリを基準に解決され、絶対パスはもともとこのディレクトリの配下にあるか、明示的に許可された範囲内にある必要があります。この変更により、ローカル成果物へのアクセス境界に関する問題が解消されますが、この基準ディレクトリの外にある信頼済みのホストファイルやディレクトリを意図的にサンドボックスのワークスペースにコピーしているアプリケーションには影響する可能性があります。

移行するには、`SandboxPathGrant` を使って、信頼できるホスト上のルートディレクトリへのアクセスをマニフェストレベルで許可してください。サンドボックスがファイルを読み取るだけでよい場合は、読み取り専用での許可を推奨します。

```python
from pathlib import Path

from agents.sandbox import Manifest, SandboxPathGrant
from agents.sandbox.entries import Dir, LocalDir

# This is an absolute host path outside the SDK process base_dir.
TRUSTED_DOCS_ROOT = Path("/opt/my-app/docs")

manifest = Manifest(
    extra_path_grants=(
        # This host root is outside the SDK process base_dir, so the manifest must grant it.
        SandboxPathGrant(path=str(TRUSTED_DOCS_ROOT), read_only=True),
    ),
    entries={
        # No grant is needed for local sources that stay under the SDK process base_dir.
        "fixtures": LocalDir(src=Path("fixtures"), description="Local test fixtures."),
        # This entry reads from the granted host root and copies it into the sandbox workspace.
        "docs": LocalDir(src=TRUSTED_DOCS_ROOT, description="Trusted local documents."),
        # Dir creates a sandbox workspace directory; it does not read from the host filesystem.
        "output": Dir(description="Generated artifacts."),
    },
)
```

`extra_path_grants` は、信頼されたアプリケーション設定として扱ってください。アプリケーションが該当するホストパスをすでに承認していない限り、モデルの出力やその他の信頼できないマニフェスト入力をもとにアクセス許可を設定しないでください。

### 0.16.0 {#0160}

このバージョンでは、SDK のデフォルトモデルが `gpt-4.1` から `gpt-5.4-mini` に変わりました。この変更は、モデルを明示的に指定していないエージェントや実行に影響します。新しいデフォルトは GPT-5 モデルであるため、モデル設定を明示しない場合は、`reasoning.effort="none"` や `verbosity="low"` などの GPT-5 のデフォルト設定が適用されます。

以前のデフォルトモデルの動作を維持する必要がある場合は、エージェントまたは実行設定でモデルを明示的に指定するか、環境変数 `OPENAI_DEFAULT_MODEL` を設定してください。

```python
agent = Agent(name="Assistant", model="gpt-4.1")
```

主な変更点:

- `Runner.run`、`Runner.run_sync`、`Runner.run_streamed` で `max_turns=None` を指定して、ターン数の上限を無効にできるようになりました。
- サンドボックスのワークスペースを復元する際、アーカイブのルート外を指すシンボリックリンクを含む tar アーカイブは拒否されるようになりました。絶対パスを指すシンボリックリンクも対象であり、この動作はローカル、Docker、プロバイダー提供のすべてのサンドボックス実装に適用されます。

### 0.15.0 {#0150}

このバージョンでは、モデルによる拒否を、空のテキスト出力として扱ったり、structured outputs の場合に `MaxTurnsExceeded` に達するまで実行ループをリトライしたりするのではなく、`ModelRefusalError` として明示的に通知するようになりました。

この変更は、拒否のみを含むモデルレスポンスが `final_output == ""` で完了することを前提としていたコードに影響します。例外を発生させずに拒否を処理するには、`model_refusal` の実行エラーハンドラーを指定してください。

```python
result = Runner.run_sync(
    agent,
    input,
    error_handlers={"model_refusal": lambda data: data.error.refusal},
)
```

structured outputs を使用するエージェントの場合、ハンドラーはエージェントの出力スキーマに一致する値を返すことができます。SDK は、他の実行エラーハンドラーの最終出力と同様に、その値を検証します。

### 0.14.0 {#0140}

このマイナーリリースには、破壊的変更は **含まれません**。主要な新規ベータ機能として Sandbox エージェントを追加し、ローカル環境、コンテナー環境、ホスト環境で使用するためのランタイム、バックエンド、ドキュメントも追加しました。

主な変更点:

- `SandboxAgent`、`Manifest`、`SandboxRunConfig` を中心とする、新しいベータ版のサンドボックスランタイムインターフェースを追加しました。これにより、エージェントは、ファイル、ディレクトリ、Git リポジトリ、マウント、スナップショット、再開機能を備えた、永続的で隔離されたワークスペースで作業できます。
- ローカル環境およびコンテナー環境での開発向けに、`UnixLocalSandboxClient` と `DockerSandboxClient` によるサンドボックス実行バックエンドを追加しました。また、Python パッケージのオプション依存関係である extras を通じて、Blaxel、Cloudflare、Daytona、E2B、Modal、Runloop、Vercel のホスト型プロバイダーとの連携を追加しました。
- 過去の実行で得た知見を以降の実行で再利用できるように、サンドボックスメモリを追加しました。段階的な情報開示、複数ターンのグループ化、設定可能な分離境界に対応し、S3 を利用するワークフローなど、メモリの永続化のコード例も用意しました。
- ワークスペースと再開の仕組みを拡張し、ローカルおよび合成ワークスペースエントリー、S3/R2/GCS/Azure Blob Storage/S3 Files のリモートストレージマウント、ポータブルなスナップショット、`RunState`、`SandboxSessionState`、または保存済みのスナップショットを使った再開フローを追加しました。
- `examples/sandbox/` にサンドボックスのコード例とチュートリアルを多数追加しました。スキルを使ったコーディングタスク、ハンドオフ、メモリ、プロバイダー固有の設定に加え、コードレビュー、データルームでの質疑応答、Web サイトの複製などのエンドツーエンドのワークフローを取り上げています。
- コアランタイムとトレーシング基盤を拡張し、サンドボックスを考慮したセッションの準備、機能のバインド、状態のシリアライズ、統合トレーシング、プロンプトキャッシュキーのデフォルト設定、および機密性の高いMCP出力のより安全な秘匿処理に対応しました。

### 0.13.0 {#0130}

このマイナーリリースには、破壊的変更は **含まれません**。Realtime のデフォルトに関する重要な更新のほか、新しいMCP機能とランタイムの安定性に関する修正が含まれています。

主な変更点:

- WebSocket で使用するデフォルトの Realtime モデルが `gpt-realtime-1.5` になりました。これにより、新規の Realtime エージェントでは、追加設定なしで新しいモデルを使用できます。
- `MCPServer` では `list_resources()`、`list_resource_templates()`、`read_resource()` が公開され、`MCPServerStreamableHttp` では `session_id` が公開されました。これにより、MCPの Streamable HTTP トランスポートを使用するセッションを、再接続時やステートレスなワーカー間で再開できます。
- Chat Completions 連携では、`should_replay_reasoning_content` を使用して既存の推論内容を再送するように設定できるようになりました。これにより、LiteLLM/DeepSeek などのアダプターで、プロバイダー固有の推論やツール呼び出しの継続性が向上します。
- ランタイムとセッションに関するいくつかの特殊なケースを修正しました。これには、`SQLAlchemySession` で初回の書き込みが同時に行われるケース、推論内容の除去後に対応先のないアシスタントメッセージ ID が圧縮リクエストに含まれるケース、`remove_all_tools()` がMCPや推論の項目を残してしまうケース、および `FunctionTool` インスタンスのバッチ実行処理で発生する競合が含まれます。

### 0.12.0 {#0120}

このマイナーリリースには、破壊的変更は **含まれません**。主な機能追加については、[リリースノート](https://github.com/openai/openai-agents-python/releases/tag/v0.12.0)を参照してください。

### 0.11.0 {#0110}

このマイナーリリースには、破壊的変更は **含まれません**。主な機能追加については、[リリースノート](https://github.com/openai/openai-agents-python/releases/tag/v0.11.0)を参照してください。

### 0.10.0 {#0100}

このマイナーリリースには、破壊的変更は **含まれません**。OpenAI Responses のユーザー向けの主要な新機能として、Responses API に WebSocket トランスポートのサポートが追加されました。

主な変更点:

- OpenAI Responses モデルに WebSocket トランスポートのサポートを追加しました。明示的に有効にする必要があり、デフォルトのトランスポートは引き続き HTTP です。
- 複数ターンにわたる実行で、WebSocket 対応の共有プロバイダーと `RunConfig` を再利用するための `responses_websocket_session()` ヘルパー / `ResponsesWebSocketSession` を追加しました。
- ストリーミング、ツール、承認、後続ターンを扱う新しい WebSocket ストリーミングのコード例 (`examples/basic/stream_ws.py`) を追加しました。

### 0.9.0 {#090}

Python 3.9 は 3 か月前にサポート終了を迎えたため、このバージョンからサポート対象外になりました。新しいバージョンのランタイムにアップグレードしてください。

また、`Agent#as_tool()` メソッドの戻り値の型ヒントが `Tool` から `FunctionTool` に絞り込まれました。通常、この変更で互換性の問題は発生しませんが、より広いユニオン型に依存するコードでは調整が必要になる場合があります。

### 0.8.0 {#080}

このバージョンでは、実行時の動作に 2 つの変更があり、移行作業が必要になる場合があります。

- **同期** Python 呼び出し可能オブジェクトをラップする `FunctionTool` インスタンスは、イベントループのスレッドではなく、`asyncio.to_thread(...)` を介してワーカースレッドで実行されるようになりました。ツールのロジックがスレッドローカルな状態や特定のスレッドに紐づくリソースに依存する場合は、非同期ツールの実装に移行するか、ツールのコードでスレッドへの紐づけを明示してください。
- ローカルMCPツールが失敗した場合の処理を設定できるようになりました。デフォルトでは、実行全体を失敗させる代わりに、モデルが参照できるエラー出力を返すことがあります。失敗時に即座に実行を終了する動作に依存している場合は、`mcp_config={"failure_error_function": None}` を設定してください。サーバーレベルの `failure_error_function` の値はエージェントレベルの設定よりも優先されます。そのため、ハンドラーを明示的に指定しているローカルMCPサーバーごとに `failure_error_function=None` を設定してください。

### 0.7.0 {#070}

このバージョンでは、既存のアプリケーションに影響する可能性のある動作の変更がいくつかあります。

- ネストされたハンドオフ履歴は、デフォルトでは無効になり、**明示的な有効化が必要** になりました。v0.6.x でデフォルトだったネスト動作に依存している場合は、`RunConfig(nest_handoff_history=True)` を明示的に設定してください。
- `gpt-5.1` / `gpt-5.2` のデフォルトの `reasoning.effort` が、SDK のデフォルト設定で指定されていた従来の `"low"` から `"none"` に変わりました。プロンプトや、品質とコストのバランスが `"low"` に依存していた場合は、`model_settings` で明示的に設定してください。

### 0.6.0 {#060}

このバージョンでは、デフォルトのハンドオフ履歴でユーザーとアシスタントの各ターンを個別のメッセージとして渡す代わりに、1 つのアシスタントメッセージにまとめるようになりました。これにより、引き継ぎ先のエージェントは簡潔で形式の一貫した要約を受け取れます。
- 既存の単一メッセージ形式のハンドオフ履歴では、デフォルトで `<CONVERSATION HISTORY>` ブロックの前にリテラルテキスト `For context, here is the conversation so far between the user and the previous agent:` がそのまま付くようになりました。これにより、引き継ぎ先のエージェントは、要約であることが明示された内容を受け取れます。

### 0.5.0 {#050}

このバージョンには、ユーザーから見える破壊的変更はありませんが、新機能といくつかの重要な内部更新が含まれています。

- `RealtimeRunner` に、[SIP プロトコル接続](https://platform.openai.com/docs/guides/realtime-sip)の処理を追加しました。
- Python 3.14 との互換性を確保するため、`Runner#run_sync` の内部ロジックを大幅に見直しました。

### 0.4.0 {#040}

このバージョンでは、[openai](https://pypi.org/project/openai/) パッケージの v1.x はサポートされなくなりました。この SDK では openai v2.x を使用してください。

### 0.3.0 {#030}

このバージョンでは、Realtime API のサポートが gpt-realtime モデルとその API インターフェース (一般提供版) に移行します。

### 0.2.0 {#020}

このバージョンでは、これまで引数として `Agent` を受け取っていた箇所の一部で、代わりに `AgentBase` を受け取るようになりました。たとえば、MCPサーバーの `list_tools()` メソッドのシグネチャが該当します。これは型指定のみの変更であり、実際には引き続き `Agent` オブジェクトを受け取ります。更新するには、`Agent` を `AgentBase` に置き換えて型エラーを修正するだけです。

### 0.1.0 {#010}

このバージョンでは、[`MCPServer.list_tools()`][agents.mcp.server.MCPServer] に 2 つの新しいパラメーター、`run_context` と `agent` が追加されました。`MCPServer` のサブクラスでオーバーライドしているすべての `MCPServer.list_tools()` メソッドに、これらのパラメーターを追加する必要があります。