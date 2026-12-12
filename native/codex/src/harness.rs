mod handoff;
mod hook_status;
mod mcp_results;
mod skills;
pub(crate) mod step;

use std::collections::{HashMap, HashSet};
use std::fs;
#[cfg(unix)]
use std::os::unix::fs::{DirBuilderExt, MetadataExt};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, OnceLock};

use anyhow::{Context, Result, bail, ensure};
use codex_agent_graph_store::AgentGraphStore;
use codex_app_server_protocol::{JSONRPCMessage, RequestId, ThreadItemPayload};
use codex_core::config::{
    ConfigBuilder, ConfigOverrides, LoaderOverrides, bootstrap_auth_config, find_codex_home,
    load_config_toml_with_layer_stack,
};
use codex_core::windows_sandbox::WindowsSandboxLevelExt;
use codex_core::{PromptCacheKey, PromptCacheTtl};
use codex_core_api::{
    AbsolutePathBuf, Arg0DispatchPaths, AskForApproval, AuthManager, CodexAppsToolsCache,
    CodexHomeUserInstructionsProvider, CodexThread, Config, DynamicToolSpec, EnvironmentManager,
    EventMsg, ExecServerRuntimeOptions, ExtensionRegistryBuilder, Feature, ModelCatalogSettings,
    Op, SessionSource, StartIfIdleSubmission, StartThreadOptions, ThreadManager, TurnInputRequest,
    UserInput, build_startup_models, passthrough_image_store, resolve_installation_id,
};
use codex_exec_server::RemoteEnvironmentOptions;
use codex_extension_api::{
    ExtensionFuture, ModelRequestContributor, ModelRequestInput, ModelRequestKind,
    ModelResponseError, ModelResponseInterceptor, ModelResponseStream, ResponseEvent,
    StepPreparationInput, ToolContributor,
};
use codex_history::{InitialHistory, RolloutItem};
use codex_login::{
    AuthManagerConfig, AuthRuntimeConfig, CodexAuth, ExternalAuth, ExternalAuthFuture,
    ExternalAuthRefreshContext, RefreshTokenError,
};
use codex_protocol::ThreadId;
use codex_protocol::auth::{AuthMode, RefreshTokenFailedError, RefreshTokenFailedReason};
use codex_protocol::config_types::{
    ApprovalsReviewer, EnvironmentVariablePattern, ReasoningSummary, ShellEnvironmentPolicyInherit,
    WindowsSandboxLevel,
};
use codex_protocol::hooks::HookEventsToml;
use codex_protocol::models::{
    AudioReference, BaseInstructionsProvenance, ContentItem, PermissionProfile,
    PermissionProfileSnapshot, ResponseItem,
};
use codex_protocol::openai_models::{InputModality, ModelsResponse, ReasoningEffort, ToolMode};
use codex_protocol::permissions::{FileSystemAccessMode, FileSystemSandboxEntry};
use codex_protocol::protocol::{
    CodexErrorInfo, EnvironmentConfig, EnvironmentConfigState, SkillScope, ThreadSource,
    TokenUsage, TurnAbortReason, TurnEnvironmentRequest,
};
use codex_skills::{install_system_skills, system_cache_root_dir};
use codex_skills_extension::HostSkillsSnapshot;
use codex_thread_store::InMemoryThreadStore;
use codex_utils_path_uri::PathUri;
use futures::StreamExt;
use serde::Deserialize;
use serde_json::{Value, json};

use crate::callbacks::{Callbacks, CommandApproval, CommandReviewer};
use crate::children::Children;
use crate::events::{RunFailure, TurnEvents};
use crate::graph::AgentGraph;
use crate::{Input, Output, state::ConversationState};

// Only the SDK adapter is registered in Core. The policy servers stay behind it.
#[derive(Deserialize)]
struct McpHookServers {
    python: PathBuf,
    runtime_roots: Vec<PathBuf>,
    policies: HashMap<String, String>,
}

impl McpHookServers {
    fn protect_runtime(&self, workspace: &Path, profile: &mut PermissionProfile) -> Result<()> {
        // Protect project-local packages before checking the launcher. A normal
        // virtual environment can itself contain a symlink to the base Python.
        let mut policy = profile.file_system_sandbox_policy();
        for root in &self.runtime_roots {
            if policy.can_write_local_path_with_cwd(root, workspace) {
                policy.entries.push(FileSystemSandboxEntry::new(
                    AbsolutePathBuf::from_absolute_path(root)?.into(),
                    FileSystemAccessMode::Read,
                ));
            }
        }
        let writable = |path: &Path| policy.can_write_local_path_with_cwd(path, workspace);
        for path in self.runtime_roots.iter().chain([&self.python]) {
            ensure!(
                !path
                    .ancestors()
                    .any(|part| part.is_symlink() && part.parent().is_some_and(writable)),
                "MCP hook runtime uses a replaceable symlink. Move the Python environment outside the writable workspace"
            );
        }
        // sys.executable can name a separate launcher outside both prefixes.
        ensure!(
            self.python.is_absolute()
                && self.python.parent().is_some_and(|dir| !writable(dir))
                && !writable(&self.python.canonicalize()?),
            "MCP hook launcher is writable. Run the app from a trusted Python environment"
        );
        *profile =
            PermissionProfile::from_runtime_permissions(&policy, profile.network_sandbox_policy());
        Ok(())
    }
}

#[derive(Deserialize)]
struct OpenParams {
    sdk_version: String,
    model: Option<String>,
    provider: Option<ModelProvider>,
    #[serde(default)]
    chatgpt_login: bool,
    codex_home: Option<AbsolutePathBuf>,
    base_instructions: Option<String>,
    instructions: Option<String>,
    reasoning_effort: Option<ReasoningEffort>,
    reasoning_summary: Option<ReasoningSummary>,
    prompt_cache_key: Option<String>,
    prompt_cache_ttl: Option<CacheTtl>,
    #[serde(default)]
    remote_history: bool,
    #[serde(default)]
    standard_responses: bool,
    auto_compact_token_limit: Option<i64>,
    tool_mode: Option<ToolMode>,
    code_mode_max_output_tokens: Option<usize>,
    tool_output_token_limit: Option<usize>,
    #[serde(default)]
    audio_input: bool,
    dynamic_tools: Vec<DynamicToolSpec>,
    #[serde(default)]
    handoff_tools: HashSet<String>,
    #[serde(default)]
    handoff_messages_only: bool,
    #[serde(default)]
    mcp_result_tools: HashSet<String>,
    web_search: bool,
    hooks: HookEventsToml,
    hook_python: Option<String>,
    mcp_hook_servers: Option<McpHookServers>,
    approval_policy: AskForApproval,
    guardian: bool,
    subagents: Option<bool>,
    #[serde(default)]
    subagent_roles: std::collections::BTreeMap<String, NativeAgentRole>,
    #[serde(default)]
    load_config: bool,
    #[serde(default)]
    load_user_instructions: bool,
    #[serde(default)]
    skip_project_instructions: bool,
    workspace: Option<PathBuf>,
    sandbox: Option<Sandbox>,
    #[serde(default)]
    skill_options: skills::Options,
    state: Option<ConversationState>,
}

#[derive(Clone, Copy, Deserialize)]
enum CacheTtl {
    #[serde(rename = "30m")]
    ThirtyMinutes,
    #[serde(rename = "12h")]
    TwelveHours,
}

impl From<CacheTtl> for PromptCacheTtl {
    fn from(ttl: CacheTtl) -> Self {
        match ttl {
            CacheTtl::ThirtyMinutes => Self::ThirtyMinutes,
            CacheTtl::TwelveHours => Self::TwelveHours,
        }
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct NativeAgentRole {
    description: String,
    instructions: Option<String>,
    model: Option<String>,
    reasoning: Option<RoleReasoning>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RoleReasoning {
    effort: Option<ReasoningEffort>,
    summary: Option<ReasoningSummary>,
}

fn register_roles(
    config: &mut codex_core::config::Config,
    roles: std::collections::BTreeMap<String, NativeAgentRole>,
) -> Result<()> {
    for (index, (name, role)) in roles.into_iter().enumerate() {
        ensure!(
            !name.is_empty()
                && name
                    .chars()
                    .all(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '-')),
            "invalid agent role name"
        );
        ensure!(
            !role.description.trim().is_empty(),
            "agent role description is required"
        );
        let mut contents = String::new();
        for (key, value) in [
            (
                "developer_instructions",
                serde_json::to_value(role.instructions)?,
            ),
            ("model", serde_json::to_value(role.model)?),
            (
                "model_reasoning_effort",
                serde_json::to_value(role.reasoning.as_ref().and_then(|r| r.effort.as_ref()))?,
            ),
            (
                "model_reasoning_summary",
                serde_json::to_value(role.reasoning.as_ref().and_then(|r| r.summary.as_ref()))?,
            ),
        ] {
            if !value.is_null() {
                contents.push_str(&format!("{key} = {value}\n"));
            }
        }
        // Materialize a bounded role, never a caller-supplied config path.
        let path = config.codex_home.join(format!("sdk-role-{index}.toml"));
        std::fs::write(&path, contents)?;
        config.agent_roles.insert(
            name,
            codex_core::config::AgentRoleConfig {
                description: Some(role.description),
                config_file: Some(path.to_path_buf()),
                nickname_candidates: None,
            },
        );
    }
    Ok(())
}

#[derive(Deserialize)]
struct ModelProvider {
    base_url: String,
    api_key: String,
    #[serde(default)]
    input_filter: bool,
}

#[derive(Deserialize)]
pub(crate) struct Sandbox {
    id: String,
    url: String,
    cwd: PathUri,
    token: String,
    inherit_env_except: Option<Vec<String>>,
    #[serde(default)]
    external_sandbox: bool,
}

#[derive(Debug)]
pub(crate) struct SandboxCwdError(&'static str);

impl std::fmt::Display for SandboxCwdError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter.write_str(self.0)
    }
}

impl std::error::Error for SandboxCwdError {}

impl Sandbox {
    pub(crate) async fn connect(
        self,
        manager: &EnvironmentManager,
    ) -> Result<TurnEnvironmentRequest> {
        manager.upsert_environment_with_options(
            self.id.clone(),
            RemoteEnvironmentOptions {
                exec_server_url: self.url,
                connect_timeout: None,
                http_headers: [("Authorization".into(), format!("Bearer {}", self.token))].into(),
            },
            Default::default(),
        )?;
        Self::selection(manager, self.id, self.cwd).await
    }

    async fn selection(
        manager: &EnvironmentManager,
        id: String,
        requested: PathUri,
    ) -> Result<TurnEnvironmentRequest> {
        let environment = manager.get_environment(&id).context("missing sandbox")?;
        environment
            .wait_until_ready()
            .await
            .context("connect to sandbox")?;
        let fs = environment.get_filesystem();
        let cwd = fs
            .canonicalize(&requested, None)
            .await
            .context(SandboxCwdError("resolve sandbox cwd"))?;
        ensure!(
            fs.get_metadata(&cwd, Default::default(), None)
                .await
                .context(SandboxCwdError("inspect sandbox cwd"))?
                .is_directory,
            SandboxCwdError("sandbox cwd must be a directory")
        );
        let selection = TurnEnvironmentRequest {
            environment_id: id,
            workspace_roots: vec![cwd.clone()],
            cwd,
            config: EnvironmentConfigState::FromThread,
        };
        Ok(selection)
    }
}

fn sdk_cache_path() -> Result<PathBuf> {
    Ok(dirs::cache_dir()
        .context("missing user cache directory")?
        .join("openai-agents"))
}

fn prepare_sdk_cache(cache: &Path, home: &Path) -> Result<()> {
    let mut directory = fs::DirBuilder::new();
    #[cfg(unix)]
    directory.mode(0o700);
    directory.recursive(true).create(cache)?;
    let metadata = fs::symlink_metadata(cache)?;
    ensure!(metadata.is_dir(), "invalid SDK cache");
    #[cfg(unix)]
    ensure!(
        metadata.uid() == fs::metadata(home)?.uid() && metadata.mode() & 0o022 == 0,
        "unsafe SDK cache permissions"
    );
    Ok(())
}

// Core canonicalizes skill roots before rendering their paths in the prompt. Give only
// the embedded files a stable location, keeping every session's Codex home private.
fn link_bundled_skills(home: &Path) -> Result<()> {
    let cache = sdk_cache_path()?;
    prepare_sdk_cache(&cache, home)?;

    // Core checks its embedded fingerprint and repairs an incomplete installation.
    // Serialize that check across processes before linking the resulting directory.
    let lock_path = cache.join("skills.lock");
    let lock = fs::File::open(&lock_path).or_else(|_| {
        fs::File::options()
            .create(true)
            .write(true)
            .truncate(false)
            .open(&lock_path)
    })?;
    lock.lock()?;
    let revision = AbsolutePathBuf::from_absolute_path(cache.join(env!("CODEX_REVISION")))?;
    let bundles = system_cache_root_dir(&revision);
    ensure!(
        !revision.is_symlink()
            && !bundles.parent().is_some_and(|p| p.is_symlink())
            && !bundles.is_symlink(),
        "unexpected link in bundle cache"
    );
    install_system_skills(&revision)?;
    let link = system_cache_root_dir(&AbsolutePathBuf::from_absolute_path(home)?);
    fs::create_dir_all(link.parent().context("missing skills directory")?)?;
    #[cfg(unix)]
    std::os::unix::fs::symlink(&bundles, &link)?;
    #[cfg(windows)]
    junction::create(&bundles, &link)?;
    Ok(())
}

// Core's host snapshot also contains repository skills read through the selected executor.
struct RepositorySkillsOnly;

impl ToolContributor for RepositorySkillsOnly {
    fn prepare_for_step<'a>(&'a self, input: StepPreparationInput<'a>) -> ExtensionFuture<'a, ()> {
        Box::pin(async move {
            let Some(snapshot) = HostSkillsSnapshot::for_step(input.step_store, input.turn_store)
            else {
                return;
            };
            let outcome = snapshot.outcome();
            if outcome
                .skills
                .iter()
                .all(|skill| skill.scope == SkillScope::Repo)
            {
                return;
            }
            let mut scoped = outcome.clone();
            scoped
                .skills
                .retain(|skill| skill.scope == SkillScope::Repo);
            input
                .step_store
                .insert(HostSkillsSnapshot::new(Arc::new(scoped)));
        })
    }
}

// Core serializes root generations. Warmup can check the budget zero times
// and WebSockets can check it twice. Count only when transport is ready.
#[derive(Debug, Default)]
struct RootRequests {
    root: OnceLock<String>,
    failed: Arc<Mutex<Option<String>>>,
    remaining: Mutex<Option<u64>>,
    transfer: Mutex<Option<tokio::sync::oneshot::Sender<()>>>,
    stop_after_step: Mutex<Option<tokio::sync::oneshot::Sender<()>>>,
    other_usage: ThreadUsage,
    // Request-only observers need a generation tag but no reply payload.
    model_observer: OnceLock<Option<Output>>,
    remote_history: Option<CompletionReceipt>,
}

// A paused Python stream can leave completion events queued while Core starts
// the next generation. Carry the last confirmed IDs on that request instead.
#[derive(Debug, Default)]
struct StoredResponses {
    previous: Option<String>,
    call_ids: HashSet<String>,
    duplicate_call: bool,
}

type CompletionReceipt = Arc<Mutex<StoredResponses>>;

const DUPLICATE_CALL: &str = "Duplicate OpenAI tool call ID. Check stored items before retrying.";

struct Attempt {
    failed: Arc<Mutex<Option<String>>>,
    observer: Option<(String, Output)>,
    history: Option<(String, CompletionReceipt)>,
}

type ThreadUsage = Arc<Mutex<HashMap<String, Option<TokenUsage>>>>;

struct ChildAttempt {
    thread_id: String,
    usage: ThreadUsage,
}

impl ModelResponseInterceptor for ChildAttempt {
    fn intercept(self: Box<Self>, stream: ModelResponseStream) -> ModelResponseStream {
        // A child can unload before the parent drains its events.
        Box::pin(stream.inspect(move |event| {
            if let Ok(ResponseEvent::Completed { token_usage, .. }) = event {
                let mut usage = self.usage.lock().unwrap();
                let total = usage
                    .entry(self.thread_id.clone())
                    .or_insert_with(|| Some(TokenUsage::default()));
                match (total.as_mut(), token_usage) {
                    (Some(sum), Some(counts)) => sum.add_assign(counts),
                    _ => *total = None,
                }
            }
        }))
    }
}

impl ModelRequestContributor for RootRequests {
    fn budget_exhausted<'a>(&'a self, thread_id: &'a str) -> ExtensionFuture<'a, bool> {
        Box::pin(async move {
            if self.root.get().map(String::as_str) != Some(thread_id) {
                return false;
            }
            let stop = self.stop_after_step.lock().unwrap().take();
            if let Some(ready) = stop
                && ready.send(()).is_ok()
            {
                // All current tools have settled; interrupt only the pending generation.
                std::future::pending::<()>().await;
            }
            if *self.remaining.lock().unwrap() == Some(0) {
                return true;
            }
            let transfer = self.transfer.lock().unwrap().take();
            if let Some(ready) = transfer
                && ready.send(()).is_ok()
            {
                // Suspending this turn cancels the sender's pending generation.
                std::future::pending::<()>().await;
            }
            false
        })
    }

    fn request(&self, input: ModelRequestInput<'_>) -> Option<Box<dyn ModelResponseInterceptor>> {
        if input.kind != ModelRequestKind::Generation {
            return None;
        }
        if self.root.get()?.as_str() != input.thread_id {
            return Some(Box::new(ChildAttempt {
                thread_id: input.thread_id.to_owned(),
                usage: self.other_usage.clone(),
            }));
        }
        if let Some(left) = self.remaining.lock().unwrap().as_mut() {
            *left = left.saturating_sub(1);
        }
        let mut history = None;
        let observer = self.model_observer.get().and_then(|output| {
            // HTTP retries can share a generation. The private relay assigns an
            // attempt ID on each send and removes this key before forwarding.
            let generation = ThreadId::new().to_string();
            let metadata = input.client_metadata.get_or_insert_default();
            metadata.insert("agents_sdk_generation".into(), generation.clone());
            if let Some(receipt) = &self.remote_history {
                if let Some(previous) = receipt.lock().unwrap().previous.take() {
                    metadata.insert("agents_sdk_completion".into(), previous);
                }
                history = Some((generation.clone(), receipt.clone()));
            }
            output.as_ref().map(|output| (generation, output.clone()))
        });
        Some(Box::new(Attempt {
            failed: self.failed.clone(),
            observer,
            history,
        }))
    }
}

impl ModelResponseInterceptor for Attempt {
    fn intercept(self: Box<Self>, stream: ModelResponseStream) -> ModelResponseStream {
        let mut id = None;
        let failed = self.failed;
        let history = self.history;
        let mut calls = Vec::new();
        let stream = stream.map(move |event| {
            match &event {
                Ok(ResponseEvent::Created { response_id }) => id.clone_from(response_id),
                Ok(ResponseEvent::OutputItemDone(item)) if history.is_some() => {
                    // Reserve the outer call before Core can run a cell. Its nested
                    // Python calls have their own IDs and may already have side effects
                    // by the time the provider finishes streaming this response.
                    let call = match item {
                        ResponseItem::FunctionCall { call_id, .. } => {
                            Some(("function_call", call_id))
                        }
                        ResponseItem::CustomToolCall { call_id, .. } => {
                            Some(("custom_tool_call", call_id))
                        }
                        _ => None,
                    };
                    if let (Some((_, receipt)), Some((kind, call_id))) = (&history, call) {
                        let mut stored = receipt.lock().unwrap();
                        if !stored.call_ids.insert(call_id.clone()) {
                            stored.duplicate_call = true;
                            return Err(ModelResponseError::InvalidRequest {
                                message: DUPLICATE_CALL.into(),
                            });
                        }
                        calls.push((kind, call_id.clone()));
                    }
                }
                Ok(ResponseEvent::Completed { response_id, .. }) => {
                    if let Some((generation, receipt)) = &history {
                        receipt.lock().unwrap().previous = Some(
                            json!({
                                "generation": generation, "response_id": response_id, "calls": calls
                            })
                            .to_string(),
                        );
                    }
                }
                Err(ModelResponseError::CyberPolicy { .. }) => {
                    if let Ok(mut failed) = failed.lock() {
                        *failed = id.take();
                    }
                }
                _ => {}
            }
            event
        });
        let Some((generation, output)) = self.observer else {
            return Box::pin(stream);
        };
        // Keep only completed model items from this stream. A failed
        // attempt drops its partial reply when Core drops the stream.
        let mut items = Vec::new();
        Box::pin(stream.then(move |event| {
            let mut completed = None;
            match &event {
                Ok(ResponseEvent::OutputItemDone(item)) => {
                    if let Some(item) = model_output(item) {
                        items.push(item);
                    }
                }
                Ok(ResponseEvent::Completed {
                    response_id,
                    token_usage,
                    ..
                }) => {
                    let reply = json!({
                        "method": "model/response",
                        "params": {
                            "generation": generation, "response_id": response_id,
                            "token_usage": token_usage, "items": std::mem::take(&mut items)
                        }
                    });
                    completed = Some((output.clone(), reply));
                }
                _ => {}
            }
            async move {
                if let Some((output, reply)) = completed {
                    // A closed channel means the Python engine has shut down.
                    let _ = crate::send(&output, reply).await;
                }
                event
            }
        }))
    }
}

fn model_output(item: &ResponseItem) -> Option<Value> {
    match item {
        ResponseItem::FunctionCall { .. }
        | ResponseItem::CustomToolCall { .. }
        | ResponseItem::LocalShellCall { .. }
        | ResponseItem::ToolSearchCall { .. } => Some(json!(item)),
        ResponseItem::Message { role, .. } if role != "assistant" => None,
        ResponseItem::Message { .. } | ResponseItem::WebSearchCall { .. } => {
            codex_core::parse_turn_item(item).map(|item| json!(ThreadItemPayload::from(item)))
        }
        _ => None,
    }
}

pub struct Session {
    requests: Arc<RootRequests>,
    command_approvals: tokio::sync::mpsc::Receiver<CommandApproval>,
    handoff_tools: HashSet<String>,
    pub suspended: Option<handoff::Resume>,
    resume_turn: Option<String>,
    prompt_cache_ttl: Option<PromptCacheTtl>,
    pub(crate) thread: Arc<CodexThread>,
    pub thread_id: ThreadId,
    pub(crate) manager: Arc<ThreadManager>,
    graph: Arc<AgentGraph>,
    _hook_status: Option<hook_status::HookStatus>,
    _scratch: tempfile::TempDir,
    restored_items: usize,
}

impl Session {
    pub async fn take_subagent_usage(&self) -> Result<Vec<Option<TokenUsage>>> {
        let mut usage = std::mem::take(&mut *self.requests.other_usage.lock().unwrap());
        if usage.is_empty() {
            return Ok(vec![]);
        }
        // Spawn edges include unloaded descendants and exclude private reviewers.
        let descendants = self
            .graph
            .list_thread_spawn_descendants(self.thread_id, None)
            .await?;
        Ok(descendants
            .iter()
            .filter_map(|id| usage.remove(&id.to_string()))
            .collect())
    }

    pub async fn prepare(&self) -> Result<Value> {
        self.thread.checkpoint_preparation().await?;
        Ok(json!(
            ConversationState::capture(&self.thread, None, &self.manager, &self.graph).await?
        ))
    }

    pub async fn import_messages(&self, params: Value) -> Result<Value> {
        #[derive(Deserialize)]
        #[serde(deny_unknown_fields)]
        struct Request {
            messages: Vec<ResponseItem>,
        }
        let request: Request = serde_json::from_value(params)?;
        ensure!(
            !request.messages.is_empty()
                && request
                    .messages
                    .iter()
                    .all(crate::state::plain_import_message),
            "import requires plain user and assistant text messages"
        );
        self.thread.flush_rollout().await?;
        let history = self.thread.load_history(false).await?;
        ensure!(
            matches!(
                history.items.as_slice(),
                [codex_history::RolloutItem::SessionMeta(_)]
            ),
            "import requires a fresh session"
        );
        self.thread.inject_response_items(request.messages).await?;
        Ok(json!(
            ConversationState::capture(&self.thread, None, &self.manager, &self.graph).await?
        ))
    }

    pub async fn close(self) -> Result<()> {
        self.manager
            .request_agent_tree_shutdown(self.thread_id)
            .await?
            .wait()
            .await
            .context("shut down Codex threads")
    }
}

pub async fn open(
    params: Value,
    paths: &Arg0DispatchPaths,
    stopped: &mut tokio::sync::oneshot::Receiver<()>,
    resume: Option<handoff::Resume>,
) -> Result<Session> {
    let params: OpenParams = serde_json::from_value(params).map_err(|e| {
        RunFailure::new("invalid_input", format!("invalid session parameters: {e}"))
    })?;
    open_inner(params, paths, stopped, None, resume).await
}

async fn open_inner(
    mut params: OpenParams,
    paths: &Arg0DispatchPaths,
    stopped: &mut tokio::sync::oneshot::Receiver<()>,
    step: Option<step::Options<'_>>,
    resume: Option<handoff::Resume>,
) -> Result<Session> {
    if params.chatgpt_login {
        ensure!(
            params.provider.is_none() && params.sandbox.is_none() && !params.remote_history,
            "ChatGPTProvider requires local execution without provider overrides or remote history"
        );
        ensure!(
            !codex_login::is_workload_identity_selected(),
            "ChatGPTProvider cannot use workload identity"
        );
        for name in [
            "OPENAI_BASE_URL",
            "CODEX_REFRESH_TOKEN_URL_OVERRIDE",
            "CODEX_REVOKE_TOKEN_URL_OVERRIDE",
            "CODEX_APP_SERVER_LOGIN_CLIENT_ID",
        ] {
            ensure!(
                std::env::var_os(name).is_none(),
                "ChatGPTProvider does not support endpoint or login overrides"
            );
        }
    }
    // Codex needs host scratch space for runtime files, even with a remote executor.
    let scratch = tempfile::tempdir()?;
    let local_workspace = params.workspace.is_some();
    let workspace = match (params.workspace, &params.sandbox) {
        (Some(workspace), None) if workspace.is_dir() => workspace,
        (Some(workspace), None) => {
            return Err(RunFailure::new(
                "invalid_input",
                format!("invalid workspace {}", workspace.display()),
            )
            .into());
        }
        (None, _) => scratch.path().to_owned(),
        _ => {
            return Err(
                RunFailure::new("invalid_input", "provide either workspace or sandbox").into(),
            );
        }
    };
    // Let Core resolve project trust and file precedence. Copy only defaults
    // that do not grant an executor, run commands, or route credentials.
    let personal_home = || {
        params
            .codex_home
            .clone()
            .map(Ok)
            .unwrap_or_else(find_codex_home)
    };
    let mut defaults = Vec::new();
    if params.load_config {
        let cwd = AbsolutePathBuf::from_absolute_path(&workspace)?;
        let file = load_config_toml_with_layer_stack(
            scratch.path(),
            local_workspace.then_some(&cwd),
            Vec::new(),
            LoaderOverrides {
                user_config_path: Some(personal_home()?.join("config.toml")),
                ignore_user_and_project_exec_policy_rules: true,
                ..Default::default()
            },
        )
        .await
        .map_err(|_| RunFailure::new("invalid_input", "could not load config.toml"))?;
        if file
            .config_layer_stack
            .project_trust
            .as_ref()
            .is_some_and(|p| {
                p.trust_level == Some(codex_protocol::config_types::TrustLevel::Untrusted)
            })
        {
            params.skip_project_instructions = true;
        }
        let settings = file.config_toml;
        params.model = params.model.or(settings.model);
        params.reasoning_effort = params.reasoning_effort.or(settings.model_reasoning_effort);
        params.reasoning_summary = params
            .reasoning_summary
            .or(settings.model_reasoning_summary);
        params.subagents = params.subagents.or(settings.agents.and_then(|a| a.enabled));
        // Core accepts individual skill rules only from user and session layers.
        // A trusted project must not be able to revive a user-disabled skill.
        if let Some(rules) = file
            .config_layer_stack
            .get_active_user_layer()
            .and_then(|layer| layer.config.get("skills"))
            .and_then(|skills| skills.get("config"))
        {
            defaults.push(("skills.config".into(), rules.clone()));
        }
        if let Some(size) = settings.project_doc_max_bytes {
            defaults.push(("project_doc_max_bytes".into(), i64::try_from(size)?.into()));
        }
        if let Some(skills) = settings.skills {
            if let Some(include) = skills.include_instructions {
                defaults.push(("skills.include_instructions".into(), include.into()));
            }
            if skills.bundled.is_some_and(|s| !s.enabled) {
                defaults.push(("skills.bundled.enabled".into(), false.into()));
            }
        }
    }
    let model = params
        .model
        .filter(|m| !m.trim().is_empty())
        .ok_or_else(|| RunFailure::new("invalid_input", "model is required"))?;
    let mut profile = PermissionProfile::workspace_write();
    let hook_root = if local_workspace {
        hook_status::local_status_root(
            scratch.path(),
            &workspace,
            &mut profile,
            params.hook_python.is_some(),
        )?
    } else {
        None
    };
    // The alpha.4 digest covers skills rendered under the temporary Codex home.
    // Use Core's original layout for that prefix, without linking the shared cache.
    let legacy_context = step.as_ref().is_some_and(|s| s.legacy_context);
    let skills = &params.skill_options;
    let bundled_skills = skills.discover()
        && skills.bundled != Some(false)
        && (legacy_context
            || (local_workspace
                && tokio::task::block_in_place(|| link_bundled_skills(scratch.path())).is_ok()));
    let search = if params.web_search {
        "live"
    } else {
        "disabled"
    };
    let mut overrides = vec![
        ("web_search".into(), search.into()),
        ("skills.bundled.enabled".into(), bundled_skills.into()),
        ("allow_login_shell".into(), false.into()),
        ("shell_environment_policy.inherit".into(), "core".into()),
        (
            "features.multi_agent_v2".into(),
            params.subagents.unwrap_or(false).into(),
        ),
        ("features.hooks".into(), (!params.hooks.is_empty()).into()),
        ("features.guardian_approval".into(), params.guardian.into()),
    ];
    overrides.extend(defaults);
    if let Some(hooks) = params.mcp_hook_servers {
        ensure!(local_workspace, "MCP hooks require a local environment");
        hooks.protect_runtime(&workspace, &mut profile)?;
        // Never reopen a workspace copy of the adapter when the server restarts.
        const ADAPTER: &str = include_str!("../../../src/openai_agents/codex/_mcp_hook.py");
        let mut servers = serde_json::Map::new();
        for (name, policy) in hooks.policies {
            servers.insert(
                name,
                json!({
                    "command": hooks.python,
                    "args": ["-I", "-B", "-c", ADAPTER],
                    "env": {"AGENTS_MCP_HOOK": policy},
                    "required": true,
                }),
            );
        }
        overrides.push((
            "mcp_servers".into(),
            serde_json::from_value(Value::Object(servers))?,
        ));
    }
    if params.skip_project_instructions {
        overrides.push(("project_doc_max_bytes".into(), 0.into()));
    }
    if let Some(enabled) = params.subagents {
        overrides.push(("agents.enabled".into(), enabled.into()));
    }
    if skills.bundled.is_some() {
        overrides.push(("skills.bundled.enabled".into(), bundled_skills.into()));
    }
    if let Some(include) = skills.include_instructions {
        overrides.push(("skills.include_instructions".into(), include.into()));
    }
    if let Some(provider) = &params.provider {
        overrides.push(("openai_base_url".into(), provider.base_url.clone().into()));
    } else if let Ok(base_url) = std::env::var("OPENAI_BASE_URL") {
        overrides.push(("openai_base_url".into(), base_url.into()));
    }
    let mut config = ConfigBuilder::default()
        .codex_home(scratch.path().to_owned())
        .without_project_context()
        .cli_overrides(overrides)
        .harness_overrides(ConfigOverrides {
            model: Some(model.clone()),
            workspace_roots: Some(vec![AbsolutePathBuf::from_absolute_path(&workspace)?]),
            cwd: Some(workspace),
            approval_policy: Some(params.approval_policy),
            approvals_reviewer: Some(if params.guardian {
                ApprovalsReviewer::AutoReview
            } else {
                ApprovalsReviewer::User
            }),
            permission_profile: Some(profile),
            codex_self_exe: paths.codex_self_exe.clone(),
            codex_linux_sandbox_exe: paths.codex_linux_sandbox_exe.clone(),
            ..Default::default()
        })
        .build()
        .await?;
    if params.chatgpt_login {
        ensure!(
            config.model_provider_id == "openai"
                && config.model_provider.base_url.is_none()
                && config.model_provider.model_catalog_url.is_none()
                && config.model_provider.requires_openai_auth
                && config.model_provider.env_key.is_none()
                && config.model_provider.experimental_bearer_token.is_none()
                && config.model_provider.auth.is_none()
                && config.model_provider.gateway_oauth.is_none()
                && config.model_provider.aws.is_none()
                && config.chatgpt_base_url == "https://chatgpt.com/backend-api/",
            "ChatGPTProvider requires the built-in OpenAI endpoints"
        );
        config.model_provider.env_http_headers = None;
    }
    skills.configure(&mut config)?;
    let role_instructions = params
        .subagent_roles
        .iter()
        .map(|(name, role)| (name.clone(), role.instructions.clone()))
        .collect();
    register_roles(&mut config, params.subagent_roles)?;
    if let Some(provider) = &params.provider {
        // A managed provider override must never receive a different endpoint's key.
        ensure!(
            config.model_provider_id == "openai"
                && config.model_provider.base_url.as_ref() == Some(&provider.base_url),
            "the configured provider does not match the requested endpoint"
        );
        // The built-in provider reads organization and project headers from the process.
        config.model_provider.env_http_headers = None;
        if provider.input_filter {
            ensure!(
                !config.http_client_factory().network_policy().is_managed()
                    && !config.respect_system_proxy,
                "model input filters and model hooks cannot forward requests under managed network routing"
            );
            // A WebSocket continuation could reuse an earlier filtered prompt.
            config.model_provider.supports_websockets = false;
        }
    }
    if !params.chatgpt_login {
        // Lead with the same SDK token as Classic and retain Codex's runtime details.
        let headers = config.model_provider.http_headers.get_or_insert_default();
        if !headers
            .keys()
            .any(|key| key.eq_ignore_ascii_case("user-agent"))
        {
            let codex = codex_login::default_client::get_codex_user_agent();
            headers.insert(
                "User-Agent".into(),
                format!("Agents/Python {} {codex}", params.sdk_version).into(),
            );
        }
        config.model_providers.insert(
            config.model_provider_id.clone(),
            config.model_provider.clone(),
        );
    }
    if params.dynamic_tools.iter().any(|spec| {
        matches!(spec, DynamicToolSpec::Namespace(namespace) if namespace.name == "direct_tools")
    }) {
        // Strict third-party mode would undo the direct-only exposure override.
        ensure!(
            !config.features.enabled(Feature::CodeModeOnlyStrictThirdPartyTools),
            "direct_only tools cannot use code_mode_only_strict_3p_tools"
        );
        if !config.code_mode.direct_only_tool_namespaces.iter().any(|name| name == "direct_tools") {
            config.code_mode.direct_only_tool_namespaces.push("direct_tools".into());
        }
    }
    let store = Arc::new(InMemoryThreadStore::default());
    let graph = Arc::new(AgentGraph::default());
    let step_tools = step.as_ref().map(|s| s.tools);
    let resume_turn = resume.as_ref().map(|r| r.turn_id.clone());
    let remaining = resume.as_ref().and_then(|r| r.remaining);
    let initial_history = if let Some(resume) = resume {
        ensure!(params.state.is_none(), "Handoffs use only the live history");
        crate::state::restore_step(
            resume.into_history(params.handoff_messages_only),
            &store,
            &config,
            &params.dynamic_tools,
        )
        .await?
    } else {
        match params.state {
            Some(state) => state
                .restore(
                    &store,
                    &graph,
                    &config,
                    &params.dynamic_tools,
                    &role_instructions,
                )
                .await
                .map_err(|e| RunFailure::new("invalid_state", format!("{e:#}")))?,
            None => InitialHistory::New,
        }
    };

    config.model_reasoning_effort = params.reasoning_effort;
    config.model_reasoning_summary = params.reasoning_summary;
    config.experimental_request_user_input_enabled = false;
    config.features.set_enabled(
        Feature::MultiAgentV2DynamicTools,
        params.subagents != Some(false) && !params.dynamic_tools.is_empty(),
    )?;
    config.features.set_enabled(
        Feature::RequestPermissionsTool,
        params.approval_policy != AskForApproval::Never,
    )?;
    // Prefer V2 collaboration and disable features that need persistent host state.
    for feature in [
        Feature::Collab,
        Feature::Goals,
        Feature::MemoryTool,
        Feature::ShellSnapshot,
        Feature::Plugins,
        Feature::Apps,
    ] {
        config.features.set_enabled(feature, false)?;
    }

    let external_profile = if params.sandbox.as_ref().is_some_and(|s| s.external_sandbox) {
        // Only the attached executor owns isolation. Check managed requirements
        // before connecting and retain the controller's network policy.
        let external = PermissionProfile::External {
            network: config
                .permissions
                .permission_profile()
                .network_sandbox_policy(),
        };
        if !config.is_permission_profile_allowed("external-sandbox", &external) {
            return Err(RunFailure::new(
                "sandbox_unavailable",
                "external sandbox isolation is disallowed by managed requirements",
            )
            .into());
        }
        Some(external)
    } else {
        None
    };
    let (reviewer, command_approvals) = CommandReviewer::channel(external_profile.is_some());
    let inherit_env_except = params
        .sandbox
        .as_ref()
        .and_then(|s| s.inherit_env_except.clone());
    let mut hook_status = hook_status::HookStatus::install(
        &mut params.hooks,
        params.hook_python.as_deref(),
        hook_root.as_deref(),
    )?;
    let (environments, mut selection) = match params.sandbox {
        Some(sandbox) => {
            let connect = async {
                let (manager, selection) = if let Some(status) = &mut hook_status {
                    let (id, cwd) = (sandbox.id.clone(), sandbox.cwd.clone());
                    let manager = status.connect(sandbox, &config).await?;
                    let selection = Sandbox::selection(&manager, id, cwd).await?;
                    (manager, selection)
                } else {
                    let manager = Arc::new(EnvironmentManager::without_environments(
                        config.http_client_factory(),
                    ));
                    let selection = sandbox.connect(&manager).await?;
                    (manager, selection)
                };
                Ok::<_, anyhow::Error>((manager, Some(selection)))
            };
            tokio::select! {
                _ = stopped => bail!("engine closed while connecting"),
                result = connect => result.map_err(|err| {
                    RunFailure::new("sandbox_unavailable", format!("{err:#}"))
                })?,
            }
        }
        None if !local_workspace => (
            Arc::new(EnvironmentManager::without_environments(
                config.http_client_factory(),
            )),
            None,
        ),
        None => {
            let local = ExecServerRuntimeOptions::from_optional_paths(
                config.codex_self_exe.clone(),
                config.codex_linux_sandbox_exe.clone(),
            )?;
            let environments = EnvironmentManager::from_codex_home(
                config.codex_home.clone(),
                Some(local),
                config.http_client_factory(),
            )
            .await?;
            let cwd = PathUri::from_abs_path(&config.cwd);
            (
                Arc::new(environments),
                Some(TurnEnvironmentRequest {
                    environment_id: "local".into(),
                    workspace_roots: vec![cwd.clone()],
                    cwd,
                    config: EnvironmentConfigState::FromThread,
                }),
            )
        }
    };
    if !params.hooks.is_empty() || inherit_env_except.is_some() || external_profile.is_some() {
        let selection = selection.as_mut().ok_or_else(|| {
            RunFailure::new("invalid_input", "command hooks require an environment")
        })?;
        let profile = config.permissions.permission_profile().clone();
        let permission_profile = if let Some(external) = external_profile {
            PermissionProfileSnapshot::legacy(external)
        } else if let Some(active) = config.permissions.active_permission_profile() {
            PermissionProfileSnapshot::active_with_profile_workspace_roots(
                profile,
                active,
                config.permissions.profile_workspace_roots().to_vec(),
            )
        } else {
            PermissionProfileSnapshot::legacy(profile)
        };
        let mut shell_environment_policy = config.permissions.shell_environment_policy.clone();
        if let Some(excluded) = inherit_env_except {
            shell_environment_policy.inherit = ShellEnvironmentPolicyInherit::All;
            shell_environment_policy.exclude.extend(
                excluded
                    .iter()
                    .map(|name| EnvironmentVariablePattern::new_case_insensitive(name)),
            );
        }
        selection.config = EnvironmentConfigState::Ready(EnvironmentConfig {
            environment_hooks: params.hooks,
            allow_login_shell: config.permissions.allow_login_shell,
            workspace_roots: selection.workspace_roots.clone(),
            permission_profile,
            shell_environment_policy,
            windows_sandbox_level: WindowsSandboxLevel::from_config(&config),
            windows_sandbox_type: config.windows_sandbox_type_from_config(),
            use_legacy_landlock: config.features.enabled(Feature::UseLegacyLandlock),
            exec_policy: None,
            mcp_policy: None,
            network_policy: None,
            selected_capability_roots: Vec::new(),
        });
    }
    if selection.is_none() {
        // Children inherit feature settings, but not the root thread's tool policy.
        config.features.set_enabled(Feature::ShellTool, false)?;
        config.features.set_enabled(Feature::ViewImage, false)?;
    }
    let requests = Arc::new(RootRequests {
        remaining: Mutex::new(remaining),
        remote_history: params.remote_history.then(CompletionReceipt::default),
        ..Default::default()
    });
    let manager = thread_manager(
        &config,
        params.provider,
        params.chatgpt_login,
        skills,
        params.codex_home.as_ref(),
        store.clone(),
        graph.clone(),
        environments,
        requests.clone(),
        reviewer,
        params.mcp_result_tools,
        params.code_mode_max_output_tokens,
        hook_status.as_ref(),
        step.as_ref(),
    )
    .await?;
    // Set the prompt on open so a resumed session gets this agent's instructions.
    let model_info = manager
        .models_manager_for_config(&config)
        .get_model_info(&model, &config.to_models_manager_config())
        .await;
    if let Some(limit) = params.tool_output_token_limit {
        config.tool_output_token_limit = Some(limit);
    }
    if let Some(limit) = params.auto_compact_token_limit {
        config.model_auto_compact_token_limit = Some(
            model_info
                .auto_compact_token_limit()
                .map_or(limit, |default| limit.min(default)),
        );
    }
    let bundled = params.base_instructions.is_none()
        && config.base_instructions.is_none()
        && config.model_catalog.is_none()
        && config.model_provider.model_catalog_url.is_none();
    let mut custom = params.base_instructions.is_some() || params.instructions.is_some();
    let mut prompt = params
        .base_instructions
        .unwrap_or_else(|| codex_prompts::render_model_instructions(&model_info));
    if bundled && let Some(end) = prompt.find(". ") {
        prompt.replace_range(..end, "You are an AI agent");
        if !config.update_plan_enabled {
            prompt = codex_prompts::without_update_plan_instructions(&prompt);
        }
        custom = true; // Keep the opening when Codex renders later turns.
    }
    if let Some(instructions) = params.instructions {
        if !prompt.is_empty() {
            prompt.push_str("\n\n");
        }
        prompt.push_str(&instructions);
    }
    config.base_instructions_provenance = Some(if custom {
        BaseInstructionsProvenance::Custom
    } else {
        BaseInstructionsProvenance::Model {
            model: model_info.slug.clone(),
        }
    });
    config.base_instructions = Some(prompt);
    let direct_step = !legacy_context
        && step_tools.is_some_and(|tools| !tools.is_empty())
        && model_info.tool_mode == Some(ToolMode::CodeModeOnly);
    if direct_step {
        // Steps replay direct calls. Send the fixed tool list with each request
        // so incremental catalog updates stay out of the replay history.
        config
            .features
            .set_enabled(Feature::IncrementalTools, false)?;
    }
    // The catalog takes precedence over feature flags. Override it only in
    // this thread's config, retaining the selected model's other settings.
    // Stored history needs standard top-level tools and item IDs from the
    // first request, before the relay can project the next tool outputs.
    let standard = params.remote_history || params.standard_responses;
    if direct_step || params.tool_mode == Some(ToolMode::Direct) || params.audio_input || standard {
        let mut model = Arc::unwrap_or_clone(model_info.model);
        if standard {
            model.use_responses_lite = false;
            // Send effort on the request. A Lite configuration update is not a stored item.
            model.supports_reasoning_effort_updates = false;
        }
        if direct_step || params.tool_mode == Some(ToolMode::Direct) {
            model.tool_mode = Some(ToolMode::Direct);
        }
        if params.audio_input && !model.input_modalities.contains(&InputModality::Audio) {
            model.input_modalities.push(InputModality::Audio);
        }
        config.model_catalog = Some(ModelsResponse {
            models: vec![model],
        });
    }
    let tool_policy = selection.is_none().then(|| match step_tools {
        Some(names) => codex_extension_api::ToolPolicy {
            allowed_tools: Some(
                names
                    .iter()
                    .map(|name| codex_extension_api::ToolName::plain(name.as_str()))
                    .collect(),
            ),
            ..Default::default()
        },
        None => conversation_tools(&config, &params.dynamic_tools, !skills.discover()),
    });
    let mut options = StartThreadOptions::new(config);
    if let Some(key) = params.prompt_cache_key {
        options.prompt_cache_key = PromptCacheKey::Custom(key);
    }
    if params.remote_history {
        // The provider owns the transcript. Local compaction would replace items
        // that the next generation needs to match to the provider's stored calls.
        options
            .thread_extension_init
            .insert(codex_core::compact::AutoCompactionDisabled);
    }
    if params.load_user_instructions {
        use codex_extension_api::UserInstructionsProvider;
        let source = CodexHomeUserInstructionsProvider::new(personal_home()?);
        options.user_instructions = Some(source.load_user_instructions().await);
    }
    options.environments = Some(selection.into_iter().collect());
    options.thread_source = Some(ThreadSource::User);
    options.dynamic_tools = params.dynamic_tools;
    options.initial_history = match step.and_then(|s| s.history) {
        Some(transcript) => {
            let history = step::restore(
                transcript,
                &manager,
                &options.config,
                &options.dynamic_tools,
                tool_policy.clone(),
            )
            .await?;
            crate::state::restore_step(history, &store, &options.config, &options.dynamic_tools)
                .await?
        }
        None => initial_history,
    };
    if let Some(mut policy) = tool_policy {
        // Core only exposes search when a registered tool is deferred.
        if params.tool_mode == Some(ToolMode::Direct)
            && let Some(allowed) = &mut policy.allowed_tools
        {
            allowed.push(codex_extension_api::ToolName::plain("tool_search"));
        }
        options.thread_extension_init.insert(policy);
    }
    let restored_items = match &options.initial_history {
        InitialHistory::Resumed(history) => {
            // Core would silently replace unsupported recordings with an omission message.
            if !params.audio_input {
                for entry in history.history.iter() {
                    if let RolloutItem::ResponseItem(row) = entry
                        && let ResponseItem::Message { content, .. } = &row.item
                    {
                        ensure!(
                            !content
                                .iter()
                                .any(|part| matches!(part, ContentItem::InputAudio { .. })),
                            "WAV history requires a ChatCompletionsProvider"
                        );
                    }
                }
            }
            history.history.len()
        }
        _ => 0,
    };
    let session = manager
        .start_thread(options)
        .await
        .context("start Codex thread")?;
    let _ = requests.root.set(session.thread_id.to_string());
    Ok(Session {
        requests,
        command_approvals,
        handoff_tools: params.handoff_tools,
        suspended: None,
        resume_turn,
        prompt_cache_ttl: params.prompt_cache_ttl.map(Into::into),
        thread: session.thread,
        thread_id: session.thread_id,
        manager,
        graph,
        _hook_status: hook_status,
        _scratch: scratch,
        restored_items,
    })
}

// Codex advertises shell and file tools even with no executor selected.
// Limit the registry to tools that can run in a conversation.
fn conversation_tools(
    config: &Config,
    functions: &[DynamicToolSpec],
    selected_skills: bool,
) -> codex_extension_api::ToolPolicy {
    use codex_extension_api::{ToolName, ToolPolicy};
    let mut allowed = ["web_search", "update_plan", "exec", "wait"]
        .map(ToolName::plain)
        .to_vec();
    for name in [
        "spawn_agent",
        "wait_agent",
        "list_agents",
        "send_message",
        "followup_task",
        "interrupt_agent",
    ] {
        allowed.push(ToolName::plain(name));
        if let Some(namespace) = &config.multi_agent_v2.tool_namespace {
            allowed.push(ToolName::namespaced(namespace, name));
        }
    }
    for spec in functions {
        match spec {
            DynamicToolSpec::Function(function) => allowed.push(ToolName::plain(&function.name)),
            DynamicToolSpec::Namespace(namespace) => {
                for tool in &namespace.tools {
                    let codex_protocol::dynamic_tools::DynamicToolNamespaceTool::Function(function) =
                        tool;
                    allowed.push(ToolName::namespaced(&namespace.name, &function.name));
                }
            }
        }
    }
    if selected_skills {
        allowed.extend(["list", "read"].map(|name| ToolName::namespaced("skills", name)));
    }
    ToolPolicy {
        allowed_tools: Some(allowed),
        ..Default::default()
    }
}

// A session has one fixed key. Returning it again on a 401 makes Codex spend
// the model-call budget retrying the same rejected credential.
struct SessionKey(CodexAuth);

impl ExternalAuth for SessionKey {
    fn resolve(&self) -> ExternalAuthFuture<'_, CodexAuth> {
        Box::pin(async { Ok(self.0.clone()) })
    }

    fn refresh(&self, _: ExternalAuthRefreshContext) -> ExternalAuthFuture<'_, CodexAuth> {
        Box::pin(async {
            Err(std::io::Error::other(
                "The model provider rejected authentication.",
            ))
        })
    }

    fn classify_error(&self, error: std::io::Error) -> RefreshTokenError {
        RefreshTokenError::Permanent(RefreshTokenFailedError::new(
            RefreshTokenFailedReason::Other,
            error.to_string(),
        ))
    }
}

async fn thread_manager(
    config: &Config,
    provider: Option<ModelProvider>,
    chatgpt_login: bool,
    skills: &skills::Options,
    codex_home: Option<&AbsolutePathBuf>,
    store: Arc<InMemoryThreadStore>,
    graph: Arc<AgentGraph>,
    environments: Arc<EnvironmentManager>,
    requests: Arc<RootRequests>,
    reviewer: CommandReviewer,
    mcp_result_tools: HashSet<String>,
    code_mode_max_output_tokens: Option<usize>,
    hook_status: Option<&hook_status::HookStatus>,
    step: Option<&step::Options<'_>>,
) -> Result<Arc<ThreadManager>> {
    let auth = if chatgpt_login {
        let login_required = || {
            RunFailure::new(
                "unauthorized",
                "ChatGPTProvider requires a local ChatGPT login. Run `python -I -m openai_agents.codex login` \
                 with the same CODEX_HOME. API keys are not used.",
            )
        };
        let home = codex_home
            .cloned()
            .map(Ok)
            .unwrap_or_else(find_codex_home)?;
        // Read login policy from the same home and keyring backend as the CLI.
        // Never let a project layer select the account, keyring or auth route.
        let login = load_config_toml_with_layer_stack(
            home.as_path(),
            None,
            Vec::new(),
            LoaderOverrides {
                ignore_user_and_project_exec_policy_rules: true,
                ..Default::default()
            },
        )
        .await
        .map_err(|_| RunFailure::new("invalid_input", "Could not load the Codex login settings"))?;
        ensure!(
            login
                .config_toml
                .model_provider
                .as_deref()
                .is_none_or(|id| id == "openai")
                && !login.config_toml.model_providers.contains_key("openai"),
            "ChatGPTProvider requires the built-in OpenAI provider"
        );
        let auth_config = bootstrap_auth_config(home.as_path(), &login)
            .map_err(|_| RunFailure::new("invalid_input", "Invalid Codex login settings"))?;
        ensure!(
            auth_config
                .chatgpt_base_url
                .as_deref()
                .is_none_or(|url| url == config.chatgpt_base_url),
            "ChatGPTProvider requires the built-in OpenAI endpoints"
        );
        let auth = AuthManager::shared_from_auth_config_with_auth_modes(
            auth_config,
            false,
            vec![AuthMode::Chatgpt],
        )
        .await
        .map_err(|_| login_required())?;
        // The store can retain the sign-in mode even when its tokens are missing.
        if !matches!(auth.auth().await, Some(login @ CodexAuth::Chatgpt(_))
            if login.get_token().is_ok_and(|token| !token.trim().is_empty()))
        {
            return Err(login_required().into());
        }
        auth
    } else {
        let key = match provider {
            Some(provider) => provider.api_key,
            None => std::env::var("OPENAI_API_KEY").context("set OPENAI_API_KEY to run a turn")?,
        };
        ensure!(!key.trim().is_empty(), "OPENAI_API_KEY is empty");
        let auth = AuthManager::from_api_key(
            &key,
            AuthRuntimeConfig {
                codex_home: config.codex_home.to_path_buf(),
                auth_route_config: config.auth_route_config(),
            },
        );
        auth.set_external_auth(Arc::new(SessionKey(CodexAuth::from_api_key(&key))))
            .await?;
        auth
    };
    let startup = build_startup_models(
        config,
        auth,
        resolve_installation_id(&config.codex_home).await?,
        Arc::new(ModelCatalogSettings::default()),
    );

    let mut extensions = ExtensionRegistryBuilder::<Config>::new();
    extensions.model_request_contributor(requests);
    extensions.approval_review_contributor(Arc::new(reviewer));
    if let Some(status) = hook_status {
        status.register(&mut extensions);
    }
    extensions.prompt_contributor(Arc::new(crate::callbacks::ToolFeedback));
    if let Some(step) = step {
        extensions.model_request_contributor(Arc::new(step::OneGeneration::default()));
        extensions.tool_contributor(step.strict.clone());
    }
    let local = environments.try_local_environment().is_some();
    if skills.discover() && !local && !step.is_some_and(|s| s.legacy_context) {
        // Scope the step snapshot before the skills extension builds its catalog.
        extensions.tool_contributor(Arc::new(RepositorySkillsOnly));
    }
    skills.install(&mut extensions, config, local).await?;
    // Core's default discovery would look beside the Python interpreter.
    let executable = config
        .codex_self_exe
        .as_ref()
        .context("missing Codex helpers")?;
    let host = executable.with_file_name(format!(
        "codex-code-mode-host{}",
        std::env::consts::EXE_SUFFIX
    ));
    let provider = codex_core::ProcessOwnedGrpcCodeModeSessionProvider::with_host_program(host);
    let manager = Arc::new_cyclic(|manager| {
        codex_guardian_v2::install_reviewer(&mut extensions, manager.clone());
        ThreadManager::new(
            config,
            startup,
            CodexAppsToolsCache::default(),
            SessionSource::Exec,
            environments,
            Arc::new(extensions.build()),
            Arc::new(CodexHomeUserInstructionsProvider::new(
                config.codex_home.clone(),
            )),
            None,
            passthrough_image_store(),
            store,
            Some(graph),
            None,
            None,
        )
        .with_code_mode_session_provider(mcp_results::provider(
            provider,
            mcp_result_tools,
            code_mode_max_output_tokens,
        ))
    });
    if local && step.is_none() && skills.discover() {
        manager
            .skills_service()
            .set_extra_roots(skills::legacy_roots(config, codex_home));
    }
    Ok(manager)
}

pub async fn compact(
    session: &Session,
    request_id: &RequestId,
    input: &mut Input,
) -> Result<Value> {
    let thread = &session.thread;
    // Manual compaction runs outside a user turn. The next turn sets its own budget.
    *session.requests.remaining.lock().unwrap() = None;
    let turn_id = thread.submit(Op::Compact).await?;
    let mut compacted = false;
    loop {
        tokio::select! {
            event = thread.next_event() => match event?.msg {
                EventMsg::TurnStarted(event) => {
                    ensure!(event.turn_id == turn_id, "unexpected compaction turn");
                }
                EventMsg::ItemCompleted(event) => {
                    if event.turn_id == turn_id
                        && matches!(event.item, codex_protocol::items::TurnItem::ContextCompaction(_))
                    {
                        compacted = true;
                    }
                }
                EventMsg::Error(error) => return Err(RunFailure::from(error).into()),
                EventMsg::TurnAborted(event) => {
                    return Err(event.error.map(RunFailure::from).unwrap_or_else(|| {
                        RunFailure::new("turn_aborted", "Compaction interrupted")
                    }).into());
                }
                EventMsg::TurnComplete(event) => {
                    ensure!(event.turn_id == turn_id, "unexpected completed compaction");
                    if let Some(error) = event.error {
                        return Err(RunFailure::from(error).into());
                    }
                    ensure!(compacted, "compaction did not replace history");
                    return Ok(json!(ConversationState::capture(
                        thread, Some(&turn_id), &session.manager, &session.graph,
                    ).await?));
                }
                _ => {}
            },
            line = input.recv() => {
                let line = line.context("client disconnected during compaction")?;
                match serde_json::from_str(&line)? {
                    JSONRPCMessage::Notification(n) => {
                        if n.method == "interrupt" && n.params.unwrap_or_default()["request_id"] == json!(request_id) {
                            thread.submit(Op::Interrupt).await?;
                        }
                    }
                    _ => bail!("unexpected message during compaction"),
                }
            }
        }
    }
}

pub async fn run_turn(
    session: &mut Session,
    request_id: &RequestId,
    params: Value,
    guarded: bool,
    input: &mut Input,
    output: &Output,
) -> Result<Value> {
    let thread = &session.thread;
    if let Some(responses) = params["observe_model_responses"].as_bool() {
        session
            .requests
            .model_observer
            .get_or_init(|| responses.then(|| output.clone()));
    }
    let mut created = session.manager.subscribe_thread_created();
    let mut children = Children::new(&session.manager, session.thread_id).await?;
    // Clear before submission. A response can arrive before the submitter wakes up.
    if let Ok(mut failed) = session.requests.failed.lock() {
        *failed = None;
    }
    *session.requests.stop_after_step.lock().unwrap() = None;
    let (stop_ready, mut stop_requested) = tokio::sync::oneshot::channel();
    let mut stop_ready = Some(stop_ready);
    let mut gracefully_stopped = false;
    let continuing = session.resume_turn.is_some();
    let submission = if let Some(turn_id) = session.resume_turn.take() {
        thread
            .recover_turn_if_idle(codex_core_api::RecoverTurnRequest {
                turn_id,
                thread_settings: Default::default(),
                trace: None,
                prompt_cache_ttl: session.prompt_cache_ttl,
                cyber_access_program: None,
            })
            .await?
    } else {
        *session.requests.remaining.lock().unwrap() =
            serde_json::from_value(params["max_turns"].clone())?;
        let text = params["text"]
            .as_str()
            .filter(|text| !text.trim().is_empty())
            .ok_or_else(|| RunFailure::new("invalid_input", "turn input is required"))?
            .to_owned();
        let mut input = vec![UserInput::Text {
            text,
            text_elements: Vec::new(),
        }];
        if let Some(audio_url) = params.get("audio_url") {
            let audio_url = audio_url.as_str().context("audio_url must be text")?;
            ensure!(
                audio_url.starts_with("data:audio/wav;base64,"),
                "audio input must be inline WAV"
            );
            input.push(UserInput::Audio {
                audio: AudioReference::Inline {
                    audio_url: audio_url.to_owned(),
                },
            });
        }
        let mut turn = TurnInputRequest::user_input(input);
        turn.start.prompt_cache_ttl = session.prompt_cache_ttl;
        turn.start.final_output_json_schema = params.get("output_schema").cloned();
        thread.start_turn_if_idle(turn).await?
    };
    let turn_id = match submission {
        StartIfIdleSubmission::Started { turn_id, .. } => turn_id,
        StartIfIdleSubmission::NotSubmitted { reason } => bail!("turn rejected: {reason:?}"),
    };

    let mut events = TurnEvents::new(output.clone());
    if continuing {
        events.turn_id = Some(turn_id.clone());
    }
    let mut transfer: Option<handoff::Transfer> = None;
    let mut callbacks = Callbacks::new(request_id, output);
    let mut completed = None;
    let mut policy_error = None;
    let mut stopping = false;
    loop {
        let (id, source, msg) = tokio::select! {
            Ok(()) = &mut stop_requested, if !stopping && completed.is_none() => {
                gracefully_stopped = true;
                stopping = true;
                thread.submit(Op::Interrupt).await?;
                children.refresh(true).await?;
                continue;
            }
            _ = created.recv() => {
                children.refresh(stopping).await?;
                continue;
            }
            Some(request) = session.command_approvals.recv() => {
                if !stopping && let Ok(thread) = session.manager.get_thread(request.thread_id).await {
                    callbacks.command(request, thread).await?;
                }
                continue;
            }
            event = async {
                // Drain the first agent's queued results and usage before switching.
                tokio::select! {
                    biased;
                    event = thread.next_event() => Some(event),
                    Ok(()) = async { (&mut transfer.as_mut().unwrap().ready).await },
                        if transfer.is_some() && !stopping => None,
                }
            }, if completed.is_none() => {
                let Some(event) = event else {
                    session.suspended = Some(session.suspend_handoff(turn_id.clone()).await?);
                    return Ok(json!({"handoff": transfer.unwrap().name, "turn_id": turn_id}));
                };
                (session.thread_id, thread.clone(), event?.msg)
            }
            child = children.next(completed.is_some()) => {
                match child {
                    Some(event) => event,
                    None if !created.is_empty() => continue,
                    None => break,
                }
            }
            line = input.recv() => {
                let line = line.context("client disconnected during turn")?;
                match serde_json::from_str(&line)? {
                    JSONRPCMessage::Notification(n) if n.method == "stop_after_step" => {
                        if !stopping && completed.is_none() && n.params.unwrap_or_default()["request_id"] == json!(request_id) {
                            if let Some(ready) = stop_ready.take() {
                                *session.requests.stop_after_step.lock().unwrap() = Some(ready);
                            }
                        }
                    }
                    JSONRPCMessage::Notification(n) if n.method == "interrupt" => {
                        if !stopping && n.params.unwrap_or_default()["request_id"] == json!(request_id) {
                            stopping = true;
                            thread.submit(Op::Interrupt).await?;
                            children.refresh(true).await?;
                        }
                    }
                    JSONRPCMessage::Response(reply) => {
                        if !stopping {
                            callbacks.respond(reply.id, reply.result, &events).await?;
                        }
                    }
                    _ => bail!("unexpected message during turn"),
                }
                continue;
            }
        };
        let root = id == session.thread_id;
        if !stopping
            && session
                .select_handoff(&msg, &source, root.then_some(&events), &mut transfer)
                .await?
        {
            continue;
        }
        if params["checkpoint_during_turn"] == true
            && root
            && matches!(
                &msg,
                EventMsg::UserMessage(_) | EventMsg::DynamicToolCallRequest(_)
            )
        {
            let state = ConversationState::capture_progress(&source, &turn_id).await?;
            crate::send(
                output,
                json!({"method": "turn/checkpoint", "params": {
                    "state": state, "turn_id": turn_id
                }}),
            )
            .await?;
        }
        if callbacks
            .handle(&msg, id, &source, root.then_some(&events), stopping)
            .await?
        {
            continue;
        }
        match msg {
            EventMsg::TurnStarted(event) if root && continuing => {
                ensure!(event.turn_id == turn_id, "unexpected handoff turn");
            }
            EventMsg::RequestUserInput(_) | EventMsg::ElicitationRequest(_) => {
                return Err(
                    RunFailure::new("input_required", "turn requires interactive input").into(),
                );
            }
            EventMsg::TurnStarted(_) if !root && stopping => {
                source.submit(Op::Interrupt).await?;
            }
            EventMsg::TurnComplete(event) if root => {
                ensure!(
                    events.turn_id.as_ref() == Some(&event.turn_id) && event.turn_id == turn_id,
                    "unexpected completed turn"
                );
                completed = Some(if let Some(error) = event.error {
                    refusal(session, error)?
                } else if let Some(error) = policy_error.take() {
                    return Err(RunFailure::from(error).into());
                } else {
                    json!({"final_output": event.last_agent_message})
                });
                children.refresh(stopping).await?;
            }
            EventMsg::Error(error) if root => {
                if session
                    .requests
                    .remote_history
                    .as_ref()
                    .is_some_and(|history| history.lock().unwrap().duplicate_call)
                {
                    return Err(RunFailure::new("duplicate_tool_call", DUPLICATE_CALL).into());
                }
                if matches!(
                    error.codex_error_info,
                    Some(CodexErrorInfo::SessionBudgetExceeded)
                ) && *session.requests.remaining.lock().unwrap() == Some(0)
                {
                    return Err(
                        RunFailure::new("max_turns_exceeded", "Model call limit reached").into(),
                    );
                }
                if !matches!(error.codex_error_info, Some(CodexErrorInfo::CyberPolicy)) {
                    return Err(RunFailure::from(error).into());
                }
                // Wait for the matching terminal event before capturing a snapshot.
                policy_error = Some(error);
            }
            EventMsg::TurnAborted(event) if root => {
                if stopping && event.reason == TurnAbortReason::Interrupted && event.error.is_none()
                {
                    ensure!(
                        event.turn_id.as_ref() == Some(&turn_id),
                        "unexpected interrupted turn"
                    );
                    completed = Some(if gracefully_stopped {
                        json!({"stopped": true})
                    } else {
                        json!({"interrupted": true})
                    });
                    children.refresh(true).await?;
                    continue;
                }
                let error = event.error.map(RunFailure::from).unwrap_or_else(|| {
                    RunFailure::new("turn_aborted", format!("turn aborted: {:?}", event.reason))
                });
                return Err(error.into());
            }
            msg => events.publish(msg, &id.to_string(), root).await?,
        }
    }
    let mut result = completed.context("missing terminal event")?;
    if guarded {
        // Python decides whether to include the answer before we export any history.
        result["turn_id"] = json!(turn_id);
        return Ok(result);
    }
    finish_turn(session, turn_id, result).await
}

fn refusal(session: &Session, error: codex_protocol::protocol::ErrorEvent) -> Result<Value> {
    if !matches!(error.codex_error_info, Some(CodexErrorInfo::CyberPolicy)) {
        return Err(RunFailure::from(error).into());
    }
    let response_id = session
        .requests
        .failed
        .lock()
        .ok()
        .and_then(|mut id| id.take());
    Ok(json!({"refusal": {
        "message": error.message,
        "code": error.codex_error_info,
        "response_id": response_id,
    }}))
}

async fn finish_turn(session: &Session, turn_id: String, result: Value) -> Result<Value> {
    capture_turn(session, &turn_id, result, true).await
}

pub async fn capture_turn(
    session: &Session,
    turn_id: &str,
    mut result: Value,
    include_output: bool,
) -> Result<Value> {
    let thread = &session.thread;
    let mut state =
        ConversationState::capture(thread, Some(turn_id), &session.manager, &session.graph).await?;
    if !include_output {
        state.discard_output(turn_id)?;
    }
    result["turn_id"] = json!(turn_id);
    result["thread_usage"] = json!(state.thread_usage());
    result["model_context_window"] = json!(
        thread
            .token_usage_info()
            .await
            .and_then(|info| info.model_context_window)
    );
    result["state"] = json!(state);
    Ok(result)
}
