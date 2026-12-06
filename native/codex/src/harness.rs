mod compaction;
mod mcp_results;
pub(crate) mod step;

use std::collections::HashSet;
use std::fs;
#[cfg(unix)]
use std::os::unix::fs::{DirBuilderExt, MetadataExt};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, OnceLock};

use anyhow::{Context, Result, bail, ensure};
use codex_app_server_protocol::{JSONRPCMessage, RequestId};
use codex_core::config::{ConfigBuilder, ConfigOverrides};
use codex_core::windows_sandbox::WindowsSandboxLevelExt;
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
use codex_history::InitialHistory;
use codex_login::AuthRuntimeConfig;
use codex_protocol::ThreadId;
use codex_protocol::config_types::{
    ApprovalsReviewer, EnvironmentVariablePattern, ReasoningSummary, ShellEnvironmentPolicyInherit,
    WindowsSandboxLevel,
};
use codex_protocol::hooks::HookEventsToml;
use codex_protocol::models::{
    BaseInstructionsProvenance, PermissionProfile, PermissionProfileSnapshot,
};
use codex_protocol::openai_models::{ModelsResponse, ReasoningEffort, ToolMode};
use codex_protocol::protocol::{
    CodexErrorInfo, EnvironmentConfig, EnvironmentConfigState, SkillScope, ThreadSource,
    TurnAbortReason, TurnEnvironmentRequest,
};
use codex_skills::{install_system_skills, system_cache_root_dir};
use codex_skills_extension::{
    ExecutorSkillProvider, HostSkillProvider, HostSkillsSnapshot, SkillProviders,
    SkillsExtensionConfig,
};
use codex_thread_store::InMemoryThreadStore;
use codex_utils_path_uri::PathUri;
use futures::StreamExt;
use serde::Deserialize;
use serde_json::{Value, json};

use crate::callbacks::Callbacks;
use crate::children::Children;
use crate::events::{RunFailure, TurnEvents};
use crate::graph::AgentGraph;
use crate::{Input, Output, state::ConversationState};

#[derive(Deserialize)]
struct OpenParams {
    model: String,
    provider: Option<ModelProvider>,
    base_instructions: Option<String>,
    instructions: Option<String>,
    reasoning_effort: Option<ReasoningEffort>,
    reasoning_summary: Option<ReasoningSummary>,
    dynamic_tools: Vec<DynamicToolSpec>,
    #[serde(default)]
    mcp_result_tools: HashSet<String>,
    web_search: bool,
    hooks: HookEventsToml,
    approval_policy: AskForApproval,
    guardian: bool,
    subagents: Option<bool>,
    limits: Option<compaction::Options>,
    workspace: Option<PathBuf>,
    sandbox: Option<Sandbox>,
    state: Option<ConversationState>,
}

#[derive(Deserialize)]
struct ModelProvider {
    base_url: String,
    api_key: String,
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
        let environment = manager
            .get_environment(&self.id)
            .context("missing sandbox")?;
        environment
            .wait_until_ready()
            .await
            .context("connect to sandbox")?;
        let fs = environment.get_filesystem();
        let cwd = fs
            .canonicalize(&self.cwd, None)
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
            environment_id: self.id,
            workspace_roots: vec![cwd.clone()],
            cwd,
            config: EnvironmentConfigState::FromThread,
        };
        Ok(selection)
    }
}

// Core canonicalizes skill roots before rendering their paths in the prompt. Give only
// the embedded files a stable location, keeping every session's Codex home private.
fn link_bundled_skills(home: &Path) -> Result<()> {
    let cache = dirs::cache_dir()
        .context("missing user cache directory")?
        .join("openai-agents");
    let mut directory = fs::DirBuilder::new();
    #[cfg(unix)]
    directory.mode(0o700);
    directory.recursive(true).create(&cache)?;
    let metadata = fs::symlink_metadata(&cache)?;
    ensure!(metadata.is_dir(), "invalid bundle cache");
    #[cfg(unix)]
    ensure!(
        metadata.uid() == fs::metadata(home)?.uid() && metadata.mode() & 0o022 == 0,
        "unsafe bundle cache permissions"
    );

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

// Each session has one root and at most one active root turn. Keep only the
// ID observed on the same generation stream as the terminal policy error.
#[derive(Debug, Default)]
struct RefusalIds {
    root: OnceLock<String>,
    failed: Arc<Mutex<Option<String>>>,
}

struct Attempt(Arc<Mutex<Option<String>>>);

impl ModelRequestContributor for RefusalIds {
    fn request(&self, input: ModelRequestInput<'_>) -> Option<Box<dyn ModelResponseInterceptor>> {
        if input.kind != ModelRequestKind::Generation
            || self.root.get()?.as_str() != input.thread_id
        {
            return None;
        }
        Some(Box::new(Attempt(self.failed.clone())))
    }
}

impl ModelResponseInterceptor for Attempt {
    fn intercept(self: Box<Self>, stream: ModelResponseStream) -> ModelResponseStream {
        let mut id = None;
        Box::pin(stream.inspect(move |event| match event {
            Ok(ResponseEvent::Created { response_id }) => id.clone_from(response_id),
            Err(ModelResponseError::CyberPolicy { .. }) => {
                if let Ok(mut failed) = self.0.lock() {
                    *failed = id.take();
                }
            }
            _ => {}
        }))
    }
}

pub struct Session {
    refusals: Arc<RefusalIds>,
    thread: Arc<CodexThread>,
    pub thread_id: ThreadId,
    manager: Arc<ThreadManager>,
    graph: Arc<AgentGraph>,
    _scratch: tempfile::TempDir,
    restored_items: usize,
}

impl Session {
    pub async fn prepare(&self) -> Result<Value> {
        self.thread.checkpoint_preparation().await?;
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
) -> Result<Session> {
    let params: OpenParams = serde_json::from_value(params).map_err(|e| {
        RunFailure::new("invalid_input", format!("invalid session parameters: {e}"))
    })?;
    open_inner(params, paths, stopped, None).await
}

async fn open_inner(
    params: OpenParams,
    paths: &Arg0DispatchPaths,
    stopped: &mut tokio::sync::oneshot::Receiver<()>,
    step: Option<step::Options<'_>>,
) -> Result<Session> {
    if params.model.trim().is_empty() {
        return Err(RunFailure::new("invalid_input", "model is required").into());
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
    // The alpha.4 digest covers skills rendered under the temporary Codex home.
    // Use Core's original layout for that prefix, without linking the shared cache.
    let legacy_context = step.as_ref().is_some_and(|s| s.legacy_context);
    let bundled_skills = legacy_context
        || (local_workspace
            && tokio::task::block_in_place(|| link_bundled_skills(scratch.path())).is_ok());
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
    if let Some(enabled) = params.subagents {
        overrides.push(("agents.enabled".into(), enabled.into()));
    }
    if let Some(limits) = &params.limits {
        limits
            .validate()
            .map_err(|error| RunFailure::new("invalid_input", error.to_string()))?;
        if let Some(tokens) = limits.auto_compact_token_limit {
            overrides.push(("model_auto_compact_token_limit".into(), tokens.into()));
        }
        if let Some(window) = limits.context_window {
            overrides.push(("model_context_window".into(), window.into()));
        }
        if let Some(prompt) = &limits.compact_prompt {
            overrides.push(("compact_prompt".into(), prompt.clone().into()));
        }
        if let Some(percent) = limits.post_turn_compact_threshold_percent {
            overrides.push((
                "model_post_turn_compact_threshold_percent".into(),
                i64::from(percent).into(),
            ));
        }
        if let Some(tokens) = limits.context_reminder_tokens {
            overrides.extend([
                ("features.token_budget.enabled".into(), true.into()),
                (
                    "features.token_budget.use_history_notes_extension".into(),
                    false.into(),
                ),
                (
                    "features.token_budget.reminder_threshold_tokens".into(),
                    tokens.into(),
                ),
            ]);
        }
        // Keep requested compaction and its terminal history capture on the same task.
        overrides.push(("features.async_compaction".into(), false.into()));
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
            model: Some(params.model.clone()),
            workspace_roots: Some(vec![AbsolutePathBuf::from_absolute_path(&workspace)?]),
            cwd: Some(workspace),
            approval_policy: Some(params.approval_policy),
            approvals_reviewer: Some(if params.guardian {
                ApprovalsReviewer::AutoReview
            } else {
                ApprovalsReviewer::User
            }),
            permission_profile: Some(PermissionProfile::workspace_write()),
            codex_self_exe: paths.codex_self_exe.clone(),
            codex_linux_sandbox_exe: paths.codex_linux_sandbox_exe.clone(),
            ..Default::default()
        })
        .build()
        .await?;
    if let Some(limits) = &params.limits {
        ensure!(
            limits
                .context_window
                .is_none_or(|window| config.model_context_window == Some(window))
                && limits
                    .auto_compact_token_limit
                    .is_none_or(|tokens| config.model_auto_compact_token_limit == Some(tokens))
                && limits
                    .compact_prompt
                    .as_ref()
                    .is_none_or(|prompt| config.compact_prompt.as_ref() == Some(prompt))
                && limits
                    .post_turn_compact_threshold_percent
                    .is_none_or(
                        |percent| config.model_post_turn_compact_threshold_percent == percent
                    ),
            RunFailure::new(
                "unsupported_compaction",
                "core did not honor the requested compaction configuration"
            )
        );
    }
    if let Some(provider) = &params.provider {
        // A managed provider override must never receive a different endpoint's key.
        ensure!(
            config.model_provider_id == "openai"
                && config.model_provider.base_url.as_ref() == Some(&provider.base_url),
            "the configured provider does not match the requested endpoint"
        );
        // The built-in provider reads organization and project headers from the process.
        config.model_provider.env_http_headers = None;
        config.model_providers.insert(
            config.model_provider_id.clone(),
            config.model_provider.clone(),
        );
    }
    let store = Arc::new(InMemoryThreadStore::default());
    let graph = Arc::new(AgentGraph::default());
    let step_tools = step.as_ref().map(|s| s.tools);
    let initial_history = match params.state {
        Some(state) => state
            .restore(&store, &graph, &config, &params.dynamic_tools)
            .await
            .map_err(|e| RunFailure::new("invalid_state", format!("{e:#}")))?,
        None => InitialHistory::New,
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
    let inherit_env_except = params
        .sandbox
        .as_ref()
        .and_then(|s| s.inherit_env_except.clone());
    let (environments, mut selection) = match params.sandbox {
        Some(sandbox) => {
            let environments =
                EnvironmentManager::without_environments(config.http_client_factory());
            let selection = tokio::select! {
                _ = stopped => bail!("engine closed while connecting"),
                result = sandbox.connect(&environments) => result.map_err(|err|
                    RunFailure::new("sandbox_unavailable", format!("{err:#}")))?,
            };
            (environments, Some(selection))
        }
        None if !local_workspace => (
            EnvironmentManager::without_environments(config.http_client_factory()),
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
                environments,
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
    let refusals = Arc::new(RefusalIds::default());
    let manager = thread_manager(
        &config,
        params.provider,
        store.clone(),
        graph.clone(),
        environments,
        refusals.clone(),
        params.mcp_result_tools,
        step.as_ref(),
        params.limits.as_ref().map(|limits| limits.auto_compact),
    )
    .await?;
    // Set the prompt on open so a resumed session gets this agent's instructions.
    let model_info = manager
        .models_manager_for_config(&config)
        .get_model_info(&params.model, &config.to_models_manager_config())
        .await;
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
    if !legacy_context
        && step_tools.is_some_and(|tools| !tools.is_empty())
        && model_info.tool_mode == Some(ToolMode::CodeModeOnly)
    {
        // Steps replay direct calls. Send the fixed tool list with each request
        // so incremental catalog updates stay out of the replay history.
        config
            .features
            .set_enabled(Feature::IncrementalTools, false)?;
        let mut model = Arc::unwrap_or_clone(model_info.model);
        model.tool_mode = Some(ToolMode::Direct);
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
        None => conversation_tools(&config, &params.dynamic_tools),
    });
    let mut options = StartThreadOptions::new(config);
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
    if let Some(policy) = tool_policy {
        options.thread_extension_init.insert(policy);
    }
    let restored_items = match &options.initial_history {
        InitialHistory::Resumed(history) => history.history.len(),
        _ => 0,
    };
    let session = manager
        .start_thread(options)
        .await
        .context("start Codex thread")?;
    let _ = refusals.root.set(session.thread_id.to_string());
    Ok(Session {
        refusals,
        thread: session.thread,
        thread_id: session.thread_id,
        manager,
        graph,
        _scratch: scratch,
        restored_items,
    })
}

// Codex advertises shell and file tools even with no executor selected.
// Limit the registry to tools that can run in a conversation.
fn conversation_tools(
    config: &Config,
    functions: &[DynamicToolSpec],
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
        if let DynamicToolSpec::Function(function) = spec {
            allowed.push(ToolName::plain(&function.name));
        }
    }
    ToolPolicy {
        allowed_tools: Some(allowed),
        ..Default::default()
    }
}

async fn thread_manager(
    config: &Config,
    provider: Option<ModelProvider>,
    store: Arc<InMemoryThreadStore>,
    graph: Arc<AgentGraph>,
    environments: EnvironmentManager,
    refusals: Arc<RefusalIds>,
    mcp_result_tools: HashSet<String>,
    step: Option<&step::Options<'_>>,
    auto_compact: Option<bool>,
) -> Result<Arc<ThreadManager>> {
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
    let startup = build_startup_models(
        config,
        auth,
        resolve_installation_id(&config.codex_home).await?,
        Arc::new(ModelCatalogSettings::default()),
    );

    let mut extensions = ExtensionRegistryBuilder::<Config>::new();
    extensions.model_request_contributor(refusals);
    extensions.prompt_contributor(Arc::new(crate::callbacks::ToolFeedback));
    if let Some(step) = step {
        extensions.model_request_contributor(Arc::new(step::OneGeneration::default()));
        extensions.tool_contributor(step.strict.clone());
    }
    if environments.try_local_environment().is_none() && !step.is_some_and(|s| s.legacy_context) {
        // Scope the step snapshot before the skills extension builds its catalog.
        extensions.tool_contributor(Arc::new(RepositorySkillsOnly));
    }
    let providers = SkillProviders::new()
        .with_executor_provider(Arc::new(
            ExecutorSkillProvider::new_with_restriction_product(
                SessionSource::Exec.restriction_product(),
            ),
        ))
        .with_host_provider(Arc::new(HostSkillProvider::new()));
    codex_skills_extension::install_with_providers(&mut extensions, providers, |config| {
        SkillsExtensionConfig {
            include_instructions: config.include_skill_instructions,
            catalog_deltas_enabled: config.features.enabled(Feature::SkillCatalogDeltas),
            omit_descriptions: config.features.enabled(Feature::OmitSkillDescriptions),
            max_context_tokens: config.skill_max_context_tokens,
            bundled_skills_enabled: config.bundled_skills_enabled(),
            cloud_skill_enabled: config.cloud_skill_enabled,
            shadow_selection_enabled: config.features.enabled(Feature::SkillSearch),
        }
    });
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
    Ok(Arc::new_cyclic(|manager| {
        if auto_compact == Some(false) {
            let policy = Arc::new(compaction::Policy(manager.clone()));
            extensions.thread_lifecycle_contributor(policy.clone());
            if step.is_none() {
                extensions.model_request_contributor(policy);
            }
        }
        codex_guardian_v2::install_reviewer(&mut extensions, manager.clone());
        ThreadManager::new(
            config,
            startup,
            CodexAppsToolsCache::default(),
            SessionSource::Exec,
            Arc::new(environments),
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
        .with_code_mode_session_provider(mcp_results::provider(provider, mcp_result_tools))
    }))
}

pub async fn run_turn(
    session: &Session,
    request_id: &RequestId,
    params: Value,
    input: &mut Input,
    output: &Output,
) -> Result<Value> {
    let thread = &session.thread;
    let mut created = session.manager.subscribe_thread_created();
    let mut children = Children::new(&session.manager, session.thread_id).await?;
    // Clear before submission. A response can arrive before the submitter wakes up.
    if let Ok(mut failed) = session.refusals.failed.lock() {
        *failed = None;
    }
    let manual = params.get("compact") == Some(&Value::Bool(true));
    if !compaction::can_submit(thread, manual).await {
        // Keep the current checkpoint and do not admit the rejected prompt.
        return Ok(compaction::pause());
    }
    let turn_id = if manual {
        thread.submit(Op::Compact).await?
    } else {
        let text = params["text"]
            .as_str()
            .filter(|text| !text.trim().is_empty())
            .ok_or_else(|| RunFailure::new("invalid_input", "turn input is required"))?
            .to_owned();
        let submission = thread
            .start_turn_if_idle(TurnInputRequest::user_input(vec![UserInput::Text {
                text,
                text_elements: Vec::new(),
            }]))
            .await?;
        match submission {
            StartIfIdleSubmission::Started { turn_id, .. } => turn_id,
            StartIfIdleSubmission::NotSubmitted { reason } => bail!("turn rejected: {reason:?}"),
        }
    };

    let mut events = TurnEvents::new(output.clone());
    let mut callbacks = Callbacks::new(request_id, output);
    let mut completed = None;
    let mut policy_error = None;
    let mut stopping = false;
    loop {
        let (id, source, msg) = tokio::select! {
            _ = created.recv() => {
                children.refresh(stopping).await?;
                continue;
            }
            event = thread.next_event(), if completed.is_none() => (session.thread_id, thread.clone(), event?.msg),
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
        if callbacks
            .handle(&msg, id, &source, root.then_some(&events), stopping)
            .await?
        {
            continue;
        }
        match msg {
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
                    if compaction::paused(thread, &error) {
                        compaction::pause()
                    } else {
                        refusal(session, error)?
                    }
                } else if let Some(error) = policy_error.take() {
                    return Err(RunFailure::from(error).into());
                } else {
                    json!({"final_output": event.last_agent_message})
                });
                children.refresh(stopping).await?;
            }
            EventMsg::Error(error) if root => {
                if compaction::paused(thread, &error) {
                    // Wait for the terminal event before saving the tool results and usage.
                    continue;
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
                    completed = Some(json!({"interrupted": true}));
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
    finish_turn(
        session,
        turn_id,
        completed.context("missing terminal event")?,
    )
    .await
}

fn refusal(session: &Session, error: codex_protocol::protocol::ErrorEvent) -> Result<Value> {
    if !matches!(error.codex_error_info, Some(CodexErrorInfo::CyberPolicy)) {
        return Err(RunFailure::from(error).into());
    }
    let response_id = session
        .refusals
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

async fn finish_turn(session: &Session, turn_id: String, mut result: Value) -> Result<Value> {
    let thread = &session.thread;
    let state =
        ConversationState::capture(thread, Some(&turn_id), &session.manager, &session.graph)
            .await?;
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
