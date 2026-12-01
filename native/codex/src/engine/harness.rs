use std::path::PathBuf;
use std::sync::Arc;

use anyhow::{Context, Result, bail, ensure};
use codex_app_server_protocol::{JSONRPCMessage, RequestId};
use codex_core::config::{ConfigBuilder, ConfigOverrides};
use codex_core::windows_sandbox::WindowsSandboxLevelExt;
use codex_core_api::{
    AbsolutePathBuf, Arg0DispatchPaths, AskForApproval, AuthManager, CodexAppsToolsCache,
    CodexHomeUserInstructionsProvider, CodexResult, CodexThread, Config, DynamicToolSpec,
    EnvironmentManager, EventMsg, ExecServerRuntimeOptions, ExtensionRegistryBuilder, Feature,
    ModelCatalogSettings, Op, SessionSource, StartIfIdleSubmission, StartThreadOptions,
    ThreadManager, TurnInputRequest, UserInput, WithTurnExtensionData, build_startup_models,
    passthrough_image_store, resolve_installation_id,
};
use codex_exec_server::RemoteEnvironmentOptions;
use codex_history::InitialHistory;
use codex_login::AuthRuntimeConfig;
use codex_protocol::ThreadId;
use codex_protocol::config_types::{ApprovalsReviewer, ReasoningSummary, WindowsSandboxLevel};
use codex_protocol::hooks::HookEventsToml;
use codex_protocol::models::{
    BaseInstructionsProvenance, PermissionProfile, PermissionProfileSnapshot,
};
use codex_protocol::openai_models::ReasoningEffort;
use codex_protocol::protocol::{
    EnvironmentConfig, EnvironmentConfigState, Event, ThreadSource, TurnAbortReason,
    TurnEnvironmentRequest,
};
use codex_thread_store::InMemoryThreadStore;
use codex_utils_path_uri::PathUri;
use serde::Deserialize;
use serde_json::{Value, json};
use tokio::sync::{Mutex, broadcast};

use super::callbacks::Callbacks;
pub(crate) use super::callbacks::EventKind;
use super::children::Children;
use super::events::{RunFailure, TurnEvents};
use super::{Input, state::ConversationState};

#[derive(Deserialize)]
struct OpenParams {
    model: String,
    instructions: Option<String>,
    reasoning_effort: Option<ReasoningEffort>,
    reasoning_summary: Option<ReasoningSummary>,
    dynamic_tools: Vec<DynamicToolSpec>,
    web_search: bool,
    hooks: HookEventsToml,
    approval_policy: AskForApproval,
    guardian: bool,
    subagents: Option<bool>,
    workspace: Option<PathBuf>,
    sandbox: Option<SandboxParams>,
    state: Option<ConversationState>,
}

#[derive(Deserialize)]
struct SandboxParams {
    id: String,
    url: String,
    cwd: Value,
    original_cwd: Option<PathBuf>,
    token: String,
}

impl SandboxParams {
    async fn connect(
        self,
        config: &Config,
    ) -> Result<(EnvironmentManager, TurnEnvironmentRequest)> {
        let manager = EnvironmentManager::without_environments(config.http_client_factory());
        manager.upsert_environment_with_options(
            self.id.clone(),
            RemoteEnvironmentOptions {
                exec_server_url: self.url,
                connect_timeout: None,
                http_headers: [("Authorization".into(), format!("Bearer {}", self.token))].into(),
            },
            Default::default(),
        )?;
        let sandbox = crate::sandbox::Sandbox {
            manager: &manager,
            id: &self.id,
        };
        let selection = if let Some(original) = self.original_cwd {
            let anchored = crate::config::remote_cwd_path(&self.cwd).map_err(anyhow::Error::msg)?;
            sandbox
                .connect(
                    async |env| crate::sandbox::requested_cwd(env, &anchored, &original).await,
                    None,
                )
                .await
        } else {
            // The original protocol sends a PathUri without a separate host path.
            let requested: PathUri = serde_json::from_value(self.cwd)?;
            sandbox
                .connect(async move |_| Ok((requested, Vec::new())), None)
                .await
        }
        .map_err(anyhow::Error::msg)?;
        Ok((manager, selection))
    }
}

pub(crate) struct Session {
    pub(crate) thread: Arc<CodexThread>,
    pub(crate) thread_id: ThreadId,
    pub(crate) model: String,
    pub(crate) manager: Arc<ThreadManager>,
    _scratch: Option<tempfile::TempDir>,
    turn: std::sync::Mutex<Turn>,
    reader: Mutex<Reader>,
}

pub(crate) struct Restore {
    pub(crate) state: ConversationState,
    pub(crate) store: Arc<InMemoryThreadStore>,
    pub(crate) clear_tools: bool,
}

pub(crate) struct Opening {
    pub(crate) initial_history: InitialHistory,
}

pub(crate) struct Open {
    pub(crate) manager: Arc<ThreadManager>,
    pub(crate) config: Config,
    pub(crate) environments: Option<Vec<TurnEnvironmentRequest>>,
    pub(crate) dynamic_tools: Vec<DynamicToolSpec>,
    pub(crate) scratch: Option<tempfile::TempDir>,
}

// Restore before connecting to an executor. An invalid saved conversation must
// fail at the original boundary, before startup has any external side effects.
pub(crate) async fn open(restore: Option<Restore>) -> Result<Opening> {
    let initial_history = match restore {
        Some(Restore {
            state,
            store,
            clear_tools: true,
        }) => state.restore_with_tool_reset(&store, true).await?,
        Some(Restore { state, store, .. }) => state.restore(&store).await?,
        None => InitialHistory::New,
    };
    Ok(Opening { initial_history })
}

impl Opening {
    pub(crate) async fn start(
        self,
        request: Open,
        configure: impl FnOnce(&mut StartThreadOptions) -> Result<()>,
    ) -> Result<Session> {
        let mut options = StartThreadOptions::new(request.config);
        options.initial_history = self.initial_history;
        options.environments = request.environments;
        options.dynamic_tools = request.dynamic_tools;
        configure(&mut options)?;
        let manager = request.manager;
        let session = Box::pin(manager.start_thread(options)).await?;
        let reader = Mutex::new(Reader {
            created: manager.subscribe_thread_created(),
            children: Children::new(manager.clone(), session.thread_id),
            refresh: true,
        });
        Ok(Session {
            turn: std::sync::Mutex::new(Turn::default()),
            reader,
            thread: session.thread,
            thread_id: session.thread_id,
            model: session.session_configured.model,
            manager,
            _scratch: request.scratch,
        })
    }
}

impl Session {
    pub(crate) async fn capture(&self, turn_id: Option<&str>) -> Result<ConversationState> {
        if let Some(id) = turn_id {
            let turn = self.turn.lock().unwrap();
            ensure!(
                turn.completed && turn.id.as_deref() == Some(id),
                "missing matching completed turn"
            );
        }
        ConversationState::capture(&self.thread, turn_id).await
    }

    pub(crate) async fn run_turn(
        &self,
        request: WithTurnExtensionData<TurnInputRequest>,
    ) -> Result<StartIfIdleSubmission> {
        let submission = Box::pin(self.thread.start_turn_if_idle(request)).await?;
        if let StartIfIdleSubmission::Started { turn_id, .. } = &submission {
            let mut turn = self.turn.lock().unwrap();
            turn.begin(turn_id);
        }
        Ok(submission)
    }

    // Control must stay available while the single reader is blocked on Core.
    pub(crate) async fn submit(&self, op: Op) -> Result<()> {
        if matches!(op, Op::Interrupt) {
            self.turn.lock().unwrap().stopping = true;
            self.thread.submit(op).await?;
            return Ok(());
        }
        let target = self.turn.lock().unwrap().callbacks.native_reply(&op)?;
        target.respond_native(op).await
    }

    pub(crate) async fn next_event(&self) -> Result<Delivery> {
        self.drive(&mut Output::Raw)
            .await?
            .context("missing root event")
    }

    pub async fn prepare(&self) -> Result<Value> {
        self.thread.checkpoint_preparation().await?;
        Ok(json!(self.capture(None).await?))
    }

    pub(crate) async fn close(&self) -> CodexResult<()> {
        match self
            .manager
            .request_agent_tree_shutdown(self.thread_id)
            .await
        {
            Ok(shutdown) => shutdown.wait().await,
            Err(error) => {
                let _ = self.thread.shutdown_and_wait().await;
                Err(error)
            }
        }
    }
}

pub(super) async fn open_private(
    params: Value,
    paths: &Arg0DispatchPaths,
    env: &super::Environment,
    input: &mut Input,
) -> Result<Session> {
    let params: OpenParams = serde_json::from_value(params).map_err(|e| {
        RunFailure::new("invalid_input", format!("invalid session parameters: {e}"))
    })?;
    if params.model.trim().is_empty() {
        return Err(RunFailure::new("invalid_input", "model is required").into());
    }
    // Codex needs host scratch space for runtime files, even with a remote executor.
    let scratch = tempfile::tempdir_in(&env.scratch_root)?;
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
    let store = Arc::new(InMemoryThreadStore::default());
    let opening = open(params.state.map(|state| Restore {
        state,
        store: store.clone(),
        clear_tools: params.dynamic_tools.is_empty(),
    }))
    .await
    .map_err(|e| RunFailure::new("invalid_state", format!("{e:#}")))?;

    let search = if params.web_search {
        "live"
    } else {
        "disabled"
    };
    let mut overrides = vec![
        ("web_search".into(), search.into()),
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
    if let Some(base_url) = env.base_url.clone() {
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
    if !env.skill_install_eligible {
        config
            .features
            .set_enabled(Feature::SkillMcpDependencyInstall, false)?;
    }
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

    let (environments, mut selection) = match params.sandbox {
        Some(sandbox) => {
            let (environments, selection) = tokio::select! {
                biased;
                _ = input.closed() => bail!("engine closed while connecting to sandbox"),
                result = sandbox.connect(&config) => result
                    .map_err(|err| RunFailure::new("sandbox_unavailable", format!("{err:#}")))?,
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
    if !params.hooks.is_empty() {
        let selection = selection.as_mut().ok_or_else(|| {
            RunFailure::new("invalid_input", "command hooks require an environment")
        })?;
        let profile = config.permissions.permission_profile().clone();
        let permission_profile = match config.permissions.active_permission_profile() {
            Some(active) => PermissionProfileSnapshot::active_with_profile_workspace_roots(
                profile,
                active,
                config.permissions.profile_workspace_roots().to_vec(),
            ),
            None => PermissionProfileSnapshot::legacy(profile),
        };
        selection.config = EnvironmentConfigState::Ready(EnvironmentConfig {
            environment_hooks: params.hooks,
            allow_login_shell: config.permissions.allow_login_shell,
            workspace_roots: selection.workspace_roots.clone(),
            permission_profile,
            shell_environment_policy: config.permissions.shell_environment_policy.clone(),
            windows_sandbox_level: WindowsSandboxLevel::from_config(&config),
            windows_sandbox_type: config.windows_sandbox_type_from_config(),
            use_legacy_landlock: config.features.enabled(Feature::UseLegacyLandlock),
            exec_policy: None,
            mcp_policy: None,
            network_policy: None,
            selected_capability_roots: Vec::new(),
        });
    }
    let manager = thread_manager(&config, store, environments, env).await?;
    // Set the prompt on open so a resumed session gets this agent's instructions.
    let model_info = manager
        .models_manager_for_config(&config)
        .get_model_info(&params.model, &config.to_models_manager_config())
        .await;
    let mut prompt = codex_prompts::render_model_instructions(&model_info);
    if let Some(instructions) = params.instructions {
        prompt.push_str("\n\n");
        prompt.push_str(&instructions);
        config.base_instructions_provenance = Some(BaseInstructionsProvenance::Custom);
    } else {
        config.base_instructions_provenance = Some(BaseInstructionsProvenance::Model {
            model: model_info.slug.clone(),
        });
    }
    config.base_instructions = Some(prompt);
    let tool_policy = selection
        .is_none()
        .then(|| conversation_tools(&config, &params.dynamic_tools));
    // After startup begins, keep ownership of its result. The outer request
    // loop closes any resulting thread before acknowledging shutdown.
    ensure!(!input.is_closed(), "engine closed before thread startup");
    opening
        .start(
            Open {
                manager,
                config,
                environments: Some(selection.into_iter().collect()),
                dynamic_tools: params.dynamic_tools,
                scratch: Some(scratch),
            },
            |options| {
                if let Some(policy) = tool_policy {
                    options.thread_extension_init.insert(policy);
                }
                options.thread_source = Some(ThreadSource::User);
                Ok(())
            },
        )
        .await
        .context("start Codex thread")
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
    store: Arc<InMemoryThreadStore>,
    environments: EnvironmentManager,
    env: &super::Environment,
) -> Result<Arc<ThreadManager>> {
    let key = env
        .api_key
        .as_deref()
        .context("set OPENAI_API_KEY to run a turn")?;
    ensure!(!key.trim().is_empty(), "OPENAI_API_KEY is empty");
    let auth = AuthManager::from_api_key(
        key,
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
    crate::config::install_skills(&mut extensions);
    Ok(Arc::new_cyclic(|manager| {
        codex_guardian_v2::install_reviewer(&mut extensions, manager.clone());
        let manager = ThreadManager::new(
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
            None,
            None,
            None,
        );
        // In an extension current_exe() points at the interpreter. Use the
        // original sibling supplied by the wheel and keep Core's provider settings.
        if config.features.enabled(Feature::CodeModeHost)
            || config.code_mode.disable_in_process_fallback
        {
            let helper = config
                .codex_self_exe
                .as_ref()
                .expect("installed engine helper");
            let host = helper.with_file_name(format!(
                "codex-code-mode-host{}",
                std::env::consts::EXE_SUFFIX
            ));
            codex_core::test_support::with_code_mode_host_program(manager, host, config)
        } else {
            manager
        }
    }))
}

#[derive(Default)]
struct Turn {
    id: Option<String>,
    stopping: bool,
    completed: bool,
    callbacks: Callbacks,
}

impl Turn {
    fn begin(&mut self, id: &str) {
        if self.id.as_deref() != Some(id) {
            *self = Self {
                id: Some(id.to_owned()),
                ..Self::default()
            };
        }
    }

    fn observe_terminal(&mut self, msg: &EventMsg) -> bool {
        let id = match msg {
            EventMsg::TurnComplete(end) if end.error.is_none() => &end.turn_id,
            EventMsg::TurnAborted(end)
                if end.reason == TurnAbortReason::Interrupted && end.error.is_none() =>
            {
                let Some(id) = &end.turn_id else { return false };
                id
            }
            _ => return false,
        };
        if self.id.as_ref() != Some(id) {
            return false;
        }
        self.completed = true;
        true
    }
}

pub(crate) struct Delivery {
    pub(crate) event: Event,
    pub(crate) kind: EventKind,
}

struct Reader {
    created: broadcast::Receiver<ThreadId>,
    children: Children,
    refresh: bool,
}

enum Output<'a> {
    Raw,
    Protocol {
        request_id: &'a RequestId,
        input: &'a mut Input,
        events: TurnEvents,
        completed: Option<Value>,
    },
}

impl Output<'_> {
    async fn next_line(&mut self) -> Result<String> {
        match self {
            Self::Raw => futures::future::pending().await,
            Self::Protocol { input, .. } => input
                .next_line()
                .await?
                .context("client disconnected during turn"),
        }
    }
}

impl Session {
    // The protocol drives this loop to settlement. A raw consumer returns at
    // the first root event and resumes at precisely the same point on demand.
    async fn drive(&self, output: &mut Output<'_>) -> Result<Option<Delivery>> {
        let mut reader = self.reader.lock().await;
        let reader = &mut *reader;
        let protocol = matches!(output, Output::Protocol { .. });
        loop {
            let (stopping, settling) = {
                let turn = self.turn.lock().unwrap();
                (turn.stopping, turn.completed)
            };
            if protocol && reader.refresh {
                reader.children.refresh(stopping).await?;
                reader.refresh = false;
            }
            let (id, source, event) = tokio::select! {
                _ = reader.created.recv(), if protocol => {
                    reader.refresh = true;
                    continue;
                }
                event = self.thread.next_event(), if !protocol || !settling =>
                    (self.thread_id, self.thread.clone(), event?),
                child = reader.children.next(settling), if protocol => {
                    match child {
                        Some(event) => event,
                        None if !reader.created.is_empty() => continue,
                        None => return Ok(None),
                    }
                }
                line = output.next_line() => {
                    let Output::Protocol { request_id, events, .. } = output else { unreachable!() };
                    match serde_json::from_str(&line?)? {
                        JSONRPCMessage::Notification(n) if n.method == "interrupt" => {
                            if !stopping && n.params.unwrap_or_default()["request_id"] == json!(request_id) {
                                self.submit(Op::Interrupt).await?;
                                reader.refresh = true;
                            }
                        }
                        JSONRPCMessage::Response(reply) => {
                            if !stopping {
                                let pending = self.turn.lock().unwrap().callbacks.protocol_reply(reply.id);
                                if let Some(pending) = pending {
                                    pending.respond(reply.result, events).await?;
                                }
                            }
                        }
                        _ => bail!("unexpected message during turn"),
                    }
                    continue;
                }
            };
            let root = id == self.thread_id;
            let wire = match &*output {
                Output::Raw => None,
                Output::Protocol {
                    request_id, events, ..
                } => {
                    let live = match &event.msg {
                        EventMsg::DynamicToolCallRequest(e) => Some(&e.turn_id),
                        EventMsg::ExecApprovalRequest(e) => Some(&e.turn_id),
                        EventMsg::ApplyPatchApprovalRequest(e) => Some(&e.turn_id),
                        EventMsg::RequestPermissions(e) => Some(&e.turn_id),
                        _ => None,
                    };
                    let live = if let Some(turn) = live {
                        !stopping && source.current_turn_id().await.as_ref() == Some(turn)
                    } else {
                        false
                    };
                    Some((*request_id, events, live))
                }
            };
            let (kind, terminal) = {
                let mut turn = self.turn.lock().unwrap();
                let kind = turn
                    .callbacks
                    .dispatch(&event.msg, id, &source, root, wire)?;
                let terminal = root && turn.observe_terminal(&event.msg);
                if terminal {
                    reader.refresh = true;
                }
                (kind, terminal)
            };
            // Never await between receiving an SDK event and handing it back.
            // Its lease owns child shutdown and its caller handles approvals.
            let Output::Protocol {
                events, completed, ..
            } = output
            else {
                return Ok(Some(Delivery { event, kind }));
            };
            if matches!(
                kind,
                EventKind::DynamicTool
                    | EventKind::ExecApproval
                    | EventKind::PatchApproval
                    | EventKind::Permissions
            ) {
                continue;
            }
            match event.msg {
                EventMsg::RequestUserInput(_) | EventMsg::ElicitationRequest(_) => {
                    return Err(RunFailure::new(
                        "input_required",
                        "turn requires interactive input",
                    )
                    .into());
                }
                EventMsg::TurnStarted(_) if !root && stopping => {
                    source.submit(Op::Interrupt).await?;
                }
                EventMsg::TurnComplete(event) if root => {
                    if let Some(error) = event.error {
                        return Err(RunFailure::from(error).into());
                    }
                    ensure!(
                        events.turn_id.as_ref() == Some(&event.turn_id) && terminal,
                        "unexpected completed turn"
                    );
                    *completed = Some(json!({"final_output": event.last_agent_message}));
                }
                EventMsg::Error(error) if root => return Err(RunFailure::from(error).into()),
                EventMsg::TurnAborted(event) if root => {
                    if stopping
                        && event.reason == TurnAbortReason::Interrupted
                        && event.error.is_none()
                    {
                        ensure!(terminal, "unexpected interrupted turn");
                        *completed = Some(json!({"interrupted": true}));
                        continue;
                    }
                    let error = event.error.map(RunFailure::from).unwrap_or_else(|| {
                        RunFailure::new("turn_aborted", format!("turn aborted: {:?}", event.reason))
                    });
                    return Err(error.into());
                }
                msg => events.publish(msg, &id.to_string(), root)?,
            }
        }
    }
}

pub(super) async fn run_private(
    session: &Session,
    request_id: &RequestId,
    params: Value,
    input: &mut Input,
) -> Result<Value> {
    let text = params["text"]
        .as_str()
        .filter(|text| !text.trim().is_empty())
        .ok_or_else(|| RunFailure::new("invalid_input", "turn input is required"))?
        .to_owned();
    let request = TurnInputRequest::user_input(vec![UserInput::Text {
        text,
        text_elements: Vec::new(),
    }]);
    let turn_id = match session.run_turn(request.into()).await? {
        StartIfIdleSubmission::Started { turn_id, .. } => turn_id,
        StartIfIdleSubmission::NotSubmitted { reason } => bail!("turn rejected: {reason:?}"),
    };
    let mut output = Output::Protocol {
        request_id,
        input,
        events: TurnEvents::default(),
        completed: None,
    };
    session.drive(&mut output).await?;
    let Output::Protocol { completed, .. } = output else {
        unreachable!()
    };
    let state = session.capture(Some(&turn_id)).await?;
    let mut result = completed.context("missing terminal event")?;
    result["turn_id"] = json!(turn_id);
    result["thread_usage"] = json!(state.thread_usage());
    result["model_context_window"] = json!(
        session
            .thread
            .token_usage_info()
            .await
            .and_then(|info| info.model_context_window)
    );
    result["state"] = json!(state);
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn private_child_reader_leaves_another_roots_events_for_its_owner() -> Result<()> {
        let runtime = crate::runtime();
        runtime.block_on(runtime.spawn(check_roots()))?
    }

    async fn check_roots() -> Result<()> {
        let home = tempfile::tempdir()?;
        let config = ConfigBuilder::default()
            .codex_home(home.path().to_owned())
            .without_project_context()
            .cli_overrides(vec![(
                "openai_base_url".into(),
                "http://127.0.0.1:0".into(),
            )])
            .harness_overrides(ConfigOverrides {
                cwd: Some(home.path().to_owned()),
                codex_self_exe: Some(std::env::current_exe()?),
                ..Default::default()
            })
            .build()
            .await?;
        let manager = thread_manager(
            &config,
            Arc::new(InMemoryThreadStore::default()),
            EnvironmentManager::without_environments(config.http_client_factory()),
            &super::super::Environment {
                api_key: Some("test".into()),
                base_url: None,
                scratch_root: home.path().to_owned(),
                skill_install_eligible: false,
            },
        )
        .await?;
        let request = || Open {
            manager: manager.clone(),
            config: config.clone(),
            environments: Some(vec![]),
            dynamic_tools: vec![],
            scratch: None,
        };
        let first = open(None).await?.start(request(), |_| Ok(())).await?;
        let second = open(None).await?.start(request(), |_| Ok(())).await?;

        // This local catalog request queues a real event without a model call.
        let id = second
            .thread
            .submit(Op::RealtimeConversationListVoices)
            .await?;
        let mut children = Children::new(manager.clone(), first.thread_id);
        children.refresh(true).await?;
        tokio::time::timeout(std::time::Duration::from_secs(10), async {
            while second.thread.queued_event_count() == 0 {
                tokio::task::yield_now().await;
            }
            assert!(children.next(true).await.is_none());
            loop {
                let event = second.next_event().await?.event;
                if event.id == id {
                    assert!(matches!(
                        event.msg,
                        EventMsg::RealtimeConversationListVoicesResponse(_)
                    ));
                    return Ok::<(), anyhow::Error>(());
                }
            }
        })
        .await??;
        first.close().await?;
        second.close().await?;
        Ok(())
    }
}
