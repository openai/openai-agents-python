//! Private, asynchronous Core bindings for the opt-in Codex model provider.
mod approval_files;
mod children;
mod config;
mod live;
mod mcp_results;
mod native_approval;
mod nested;
mod operation_tracing;
mod state;
mod tool_hooks;

use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Once, OnceLock};

use codex_core_api::{
    CodexThread, StartIfIdleSubmission, StartThreadOptions, TurnInputRequest, TurnStartOptions,
    WithTurnExtensionData,
};
use codex_protocol::ThreadId;
use codex_protocol::dynamic_tools::normalize_dynamic_tool_specs;
use codex_protocol::models::{BaseInstructionsProvenance, ResponseItem};
use codex_protocol::openai_models::TruncationPolicyConfig;
use codex_protocol::protocol::{EventMsg, Op, ThreadSource, TokenUsageInfo};
use codex_protocol::user_input::UserInput;
use futures::FutureExt;
use futures::future::{BoxFuture, Shared, join_all};
use pyo3::exceptions::{PyConnectionError, PyRuntimeError};
use pyo3::prelude::*;
use pyo3::types::PyString;
use tokio::sync::{mpsc, oneshot, watch};

use config::{CoreServices, build_services, create_manager, prepare_config};

const CODEX_REVISION: &str = "6ff1e1ca3b30fc8b914720681fcf5fe62e95f856";

type NativeResult<T> = Result<T, String>;
type Cleanup = Shared<BoxFuture<'static, NativeResult<()>>>;

fn py_error(message: impl Into<String>) -> PyErr {
    PyRuntimeError::new_err(message.into())
}

fn runtime() -> &'static tokio::runtime::Runtime {
    static INIT: Once = Once::new();
    INIT.call_once(|| {
        let mut builder = tokio::runtime::Builder::new_multi_thread();
        builder.enable_all().thread_stack_size(16 * 1024 * 1024);
        pyo3_async_runtimes::tokio::init(builder);
    });
    pyo3_async_runtimes::tokio::get_runtime()
}

/// A detached cleanup task keeps running when a Python awaitable is cancelled.
struct ThreadRecord {
    role_files: std::sync::Mutex<Option<tempfile::TempDir>>,
    services: Arc<CoreServices>,
    thread: Arc<CodexThread>,
    id: ThreadId,
    model: String,
    operations: Arc<operation_tracing::Root>,
    approval_hooks: Vec<codex_hooks::HookListEntry>,
    live: Option<live::Live>,
    cleanup: OnceLock<Cleanup>,
}

impl ThreadRecord {
    fn begin_close(&self) -> Cleanup {
        self.cleanup
            .get_or_init(|| {
                let reader = self.live.as_ref().map(live::Live::joined);
                let thread = self.thread.clone();
                let services = self.services.clone();
                let id = self.id;
                let role_files = self.role_files.lock().unwrap().take();
                let operations = self.operations.clone();
                let task = runtime().spawn(async move {
                    let _role_files = role_files;
                    let result = async {
                        // Each fresh root owns an independent local agent runtime. Fence that
                        // exact tree before waiting, so native subagents cannot outlive an attempt.
                        let shutdown = services.manager.request_agent_tree_shutdown(id).await;
                        let result = match shutdown {
                            Ok(shutdown) => shutdown.wait().await,
                            Err(error) => {
                                let _ = thread.shutdown_and_wait().await;
                                Err(error)
                            }
                        };
                        if result.is_ok() {
                            let ids = services
                                .manager
                                .list_agent_subtree_thread_ids(id)
                                .await
                                .map_err(|_| {
                                    "Unable to release the Codex agent tree.".to_owned()
                                })?;
                            for id in ids {
                                if let Ok(current) = services.manager.get_thread(id).await {
                                    services
                                        .manager
                                        .remove_thread_if_matches(&id, &current)
                                        .await;
                                }
                            }
                        }
                        result.map_err(|_| "Unable to shut down the Codex agent tree.".to_owned())
                    }
                    .await;
                    let result = match reader {
                        Some(reader) => result.and(reader.await),
                        None => result,
                    };
                    // Detach even when a joined shutdown returns an error; the buffer remains drainable.
                    operations.close();
                    services.mcp_results.close(&id.to_string());
                    result
                });
                async move {
                    task.await
                        .map_err(|_| "Codex thread cleanup failed.".to_owned())?
                }
                .boxed()
                .shared()
            })
            .clone()
    }

    fn ensure_open(&self) -> NativeResult<()> {
        if self.cleanup.get().is_some() {
            Err("The Codex thread is closed.".to_owned())
        } else {
            Ok(())
        }
    }
}

/// The manager retains the cleanup record without retaining this user lease.
/// Dropping a cancelled startup result therefore closes the thread, while manager
/// shutdown can still wait for the detached cleanup task to finish.
struct ThreadLease {
    snapshot_policy: Option<TruncationPolicyConfig>,
    saved_prefix: Option<state::SavedPrefix>,
    initial_usage: Option<TokenUsageInfo>,
    observed_usage: AtomicBool,
    mcp_results: Option<tokio::sync::Mutex<mpsc::UnboundedReceiver<mcp_results::PendingResult>>>,
    record: Arc<ThreadRecord>,
}

impl std::ops::Deref for ThreadLease {
    type Target = ThreadRecord;
    fn deref(&self) -> &Self::Target {
        &self.record
    }
}

impl ThreadLease {
    fn live(&self) -> NativeResult<&live::Live> {
        self.ensure_open()?;
        self.live
            .as_ref()
            .ok_or_else(|| "This is not a live Codex session.".to_owned())
    }

    async fn live_snapshot(&self, turn_id: Option<&str>) -> NativeResult<serde_json::Value> {
        self.live()?;
        let snapshot =
            state::capture_live(&self.thread, turn_id, self.saved_prefix.as_ref()).await?;
        self.ensure_open()?;
        Ok(snapshot)
    }
}

// Core may already own the input when the submit future is cancelled. In that
// case close the tree so an unobserved turn cannot run beside a later submission.
struct PendingLiveSubmission<'a>(Option<&'a ThreadRecord>);

impl Drop for PendingLiveSubmission<'_> {
    fn drop(&mut self) {
        if let Some(record) = self.0 {
            drop(record.begin_close());
        }
    }
}

impl Drop for ThreadLease {
    fn drop(&mut self) {
        drop(self.begin_close());
    }
}

struct Settings {
    cwd: PathBuf,
    helper: PathBuf,
    overrides: Vec<String>,
    api_key: Option<String>,
    children: Option<Arc<children::Children>>,
}

enum StartError {
    Runtime(String),
    SandboxUnavailable,
}

impl From<String> for StartError {
    fn from(message: String) -> Self {
        Self::Runtime(message)
    }
}

impl From<&str> for StartError {
    fn from(message: &str) -> Self {
        Self::Runtime(message.to_owned())
    }
}

struct StartRequest {
    mcp_tools: Vec<(String, String)>,
    tools: String,
    instructions: Option<String>,
    settings: serde_json::Value,
    closing: watch::Receiver<()>,
    reply: mpsc::UnboundedSender<Result<Arc<ThreadLease>, StartError>>,
}

enum ManagerCommand {
    Start(StartRequest),
    Close(oneshot::Sender<NativeResult<()>>),
}

/// Cleanup records outlive abandoned Python leases until shutdown finishes.
#[derive(Default)]
struct ActorThreads(Vec<Arc<ThreadRecord>>);

impl ActorThreads {
    async fn close(&self) -> NativeResult<()> {
        let results = join_all(self.0.iter().map(|thread| thread.begin_close())).await;
        results
            .into_iter()
            .collect::<Result<Vec<_>, _>>()
            .map(|_| ())
    }
}

impl Drop for ActorThreads {
    fn drop(&mut self) {
        for thread in &self.0 {
            drop(thread.begin_close());
        }
    }
}

async fn start_thread(
    services: Arc<CoreServices>,
    request: &StartRequest,
    mut snapshot: Option<state::Snapshot>,
    closed: &AtomicBool,
) -> Result<Arc<ThreadLease>, StartError> {
    let settings = &request.settings;
    let mut config = prepare_config(&services, settings).await?;
    let live = settings.get("_live_session").is_some();
    if !live && let Some(instructions) = &request.instructions {
        config.developer_instructions = Some(instructions.clone());
    }
    let role_files = services
        .children
        .as_ref()
        .map(|profile| profile.install(&mut config))
        .transpose()?;
    let values = serde_json::from_str(&request.tools)
        .map_err(|_| "Invalid Codex dynamic tools.".to_owned())?;
    // Live sessions need the current prompt. Only paired SDK snapshots compare budgets.
    let snapshot_policy = if live
        || (services.snapshot_store.is_some()
            && Box::pin(state::allows_snapshot(&services.manager, &config)).await?)
    {
        let models = services.manager.get_models_manager();
        if live && config.model.is_none() {
            config.model = Some(
                models
                    .get_default_model(
                        &config.model,
                        false,
                        codex_models_manager::manager::RefreshStrategy::OnlineIfUncached,
                        config.http_client_factory(),
                    )
                    .await,
            );
        }
        let model = config
            .model
            .as_deref()
            .ok_or("Missing configured Codex model.")?;
        let info = models
            .get_model_info(model, &config.to_models_manager_config())
            .await;
        if live {
            if let Some(snapshot) = &mut snapshot {
                snapshot.bind_live_model(&config, info.multi_agent_version)?;
            }
            let mut prompt = codex_core::review_prompts::render_model_instructions(&info);
            config.base_instructions_provenance =
                Some(if let Some(instructions) = &request.instructions {
                    prompt.push_str("\n\n");
                    prompt.push_str(instructions);
                    BaseInstructionsProvenance::Custom
                } else {
                    BaseInstructionsProvenance::Model { model: info.slug }
                });
            config.base_instructions = Some(prompt);
            None
        } else {
            Some(info.truncation_policy)
        }
    } else {
        None
    };
    if closed.load(Ordering::Acquire) || request.reply.is_closed() {
        return Err("The Codex startup was cancelled.".into());
    }
    let snapshot = snapshot
        .filter(|s| live || snapshot_policy.is_some_and(|p| s.matches_truncation_policy(p)));
    // Core skips all persistence for ephemeral threads, including in-memory stores.
    if live || snapshot_policy.is_some() {
        config.ephemeral = false;
    }
    let mut options = StartThreadOptions::new(config);
    if live {
        options.thread_source = Some(ThreadSource::User);
    }
    let initial_usage = snapshot.as_ref().and_then(state::Snapshot::initial_usage);
    let saved_prefix = if let Some(snapshot) = snapshot {
        let store = services
            .snapshot_store
            .as_deref()
            .ok_or("Missing Codex snapshot store.")?;
        let (history, prefix) = snapshot
            .restore(
                store,
                options.config.developer_instructions.as_deref(),
                options.config.base_instructions.as_deref(),
            )
            .await?;
        options.initial_history = history;
        Some(prefix)
    } else {
        None
    };
    if let Some(key) = settings
        .get("prompt_cache_key")
        .and_then(serde_json::Value::as_str)
    {
        options.prompt_cache_key = codex_core_api::PromptCacheKey::Custom(key.to_owned());
    }
    // Only the lookup can be dropped safely. Once Core starts, the actor owns its cleanup.
    let mut closing = request.closing.clone();
    options.environments = tokio::select! {
        biased;
        _ = closing.changed() => return Err("The Codex provider is closed.".into()),
        _ = request.reply.closed() => return Err("The Codex startup was cancelled.".into()),
        result = config::thread_environments(&services, &options.config, settings) => result?,
    };
    options.dynamic_tools = normalize_dynamic_tool_specs(values)
        .map_err(|_| "Invalid Codex dynamic tools.".to_owned())?;
    config::configure_thread_tools(&services, settings, &mut options)?;
    let mcp_results = if request.mcp_tools.is_empty() {
        None
    } else {
        mcp_results::check_recording()?;
        let (requests, receiver) = mpsc::unbounded_channel();
        options
            .thread_extension_init
            .insert(mcp_results::Selection {
                tools: request.mcp_tools.clone(),
                requests,
            });
        Some(tokio::sync::Mutex::new(receiver))
    };
    if closing.has_changed().unwrap_or(true) || request.reply.is_closed() {
        return Err("The Codex startup was cancelled.".into());
    }
    let created = Box::pin(services.manager.start_thread(options))
        .await
        .map_err(|_| "Unable to start the Codex thread.".to_owned())?;
    let operations = services.operations.root(created.thread_id.to_string());
    if mcp_results.is_some() && settings["sdk_tool_hooks"]["prepare_tool_output"] == true {
        services
            .mcp_results
            .guard_calls(created.thread_id.to_string());
    }
    // Check the hooks Core actually loaded, including its selected environments.
    let snapshot_policy =
        snapshot_policy.filter(|_| !state::has_session_start(created.thread.list_hooks()));
    let lease = Arc::new(ThreadLease {
        snapshot_policy,
        saved_prefix,
        initial_usage,
        observed_usage: AtomicBool::new(false),
        mcp_results,
        record: Arc::new(ThreadRecord {
            live: live.then(live::Live::new),
            approval_hooks: settings["sdk_tool_hooks"]["server"]
                .as_str()
                .map(|name| tool_hooks::trusted(&created.thread, name))
                .unwrap_or_default(),
            role_files: std::sync::Mutex::new(role_files),
            model: created.session_configured.model,
            id: created.thread_id,
            thread: created.thread,
            services,
            operations,
            cleanup: OnceLock::new(),
        }),
    });
    if !live && lease.saved_prefix.is_some() && snapshot_policy.is_none() {
        lease.begin_close().await?;
        return Err("Codex session hooks changed during startup.".into());
    }
    Ok(lease)
}

async fn manager_actor(
    mut commands: mpsc::UnboundedReceiver<ManagerCommand>,
    settings: Settings,
    closed: Arc<AtomicBool>,
) {
    let mut provider = None;
    let mut services: Option<Arc<CoreServices>> = None;
    let mut threads = ActorThreads::default();
    while let Some(command) = commands.recv().await {
        match command {
            ManagerCommand::Start(mut request) => {
                if closed.load(Ordering::Acquire) || request.reply.is_closed() {
                    let _ = request
                        .reply
                        .send(Err("The Codex provider is closed.".into()));
                    continue;
                }
                let snapshot = match state::take(&mut request.settings) {
                    Ok(snapshot) => snapshot,
                    Err(error) => {
                        let _ = request.reply.send(Err(error.into()));
                        continue;
                    }
                };
                // A live root owns its configuration, thread registry and store.
                let live = request.settings.get("_live_session").is_some();
                if live && (settings.children.is_some() || !request.mcp_tools.is_empty()) {
                    let _ = request.reply.send(Err(
                        "Live sessions cannot share bounded children or SDK result transforms."
                            .into(),
                    ));
                    continue;
                }
                let mut dedicated = None;
                let provider = if live { &mut dedicated } else { &mut provider };
                if provider.is_none() {
                    match build_services(
                        settings.cwd.clone(),
                        settings.helper.clone(),
                        settings.overrides.clone(),
                        settings.api_key.clone(),
                        settings.children.clone(),
                        &request.settings,
                    )
                    .await
                    {
                        Ok(host) => *provider = Some(Arc::new(host)),
                        Err(error) => {
                            let _ = request.reply.send(Err(error.into()));
                            continue;
                        }
                    }
                }
                // V1 owns a fresh provider per tree. Snapshots isolate only the thread registry.
                let owner = if settings.children.is_some() {
                    provider.take()
                } else {
                    provider.clone()
                };
                let capture = request.settings.get("_thread_state").is_some();
                let mut private = None;
                let slot = if settings.children.is_some() || capture {
                    &mut private
                } else {
                    &mut services
                };
                if slot.is_none() {
                    match create_manager(owner.expect("initialized provider"), capture).await {
                        Ok(host) => *slot = Some(Arc::new(host)),
                        Err(error) => {
                            let _ = request.reply.send(Err(error.into()));
                            continue;
                        }
                    }
                }
                let host = slot.clone();
                if closed.load(Ordering::Acquire) || request.reply.is_closed() {
                    let _ = request
                        .reply
                        .send(Err("The Codex provider is closed.".into()));
                    continue;
                }
                let result = start_thread(
                    host.expect("initialized services"),
                    &request,
                    snapshot,
                    &closed,
                )
                .await;
                if let Ok(thread) = &result {
                    threads.0.retain(|entry| {
                        entry.cleanup.get().is_none_or(|cleanup| {
                            !matches!(cleanup.clone().now_or_never(), Some(Ok(())))
                        })
                    });
                    threads.0.push(thread.record.clone());
                    if closed.load(Ordering::Acquire) || request.reply.is_closed() {
                        let _ = thread.begin_close().await;
                        let _ = request
                            .reply
                            .send(Err("The Codex startup was cancelled.".into()));
                        continue;
                    }
                }
                // A cancelled receiver drops the lease, whose Drop starts cleanup.
                let _ = request.reply.send(result);
            }
            ManagerCommand::Close(reply) => {
                let _ = reply.send(threads.close().await);
                return;
            }
        }
    }
    let _ = threads.close().await;
}

struct ManagerState {
    commands: mpsc::UnboundedSender<ManagerCommand>,
    closed: Arc<AtomicBool>,
    closing: watch::Sender<()>,
    cleanup: OnceLock<Cleanup>,
}

impl ManagerState {
    fn begin_close(&self) -> Cleanup {
        self.cleanup
            .get_or_init(|| {
                self.closed.store(true, Ordering::Release);
                self.closing.send_replace(());
                let (reply, result) = oneshot::channel();
                let sent = self.commands.send(ManagerCommand::Close(reply)).is_ok();
                async move {
                    if !sent {
                        return Err("The Codex manager stopped unexpectedly.".to_owned());
                    }
                    result
                        .await
                        .map_err(|_| "The Codex manager stopped unexpectedly.".to_owned())?
                }
                .boxed()
                .shared()
            })
            .clone()
    }
}

impl Drop for ManagerState {
    fn drop(&mut self) {
        drop(self.begin_close());
    }
}

#[pyclass]
struct Manager {
    state: ManagerState,
}

#[pymethods]
impl Manager {
    #[new]
    #[pyo3(signature = (cwd, helper_executable, config_overrides, api_key=None, *, children=None))]
    fn new(
        cwd: &Bound<'_, PyString>,
        helper_executable: String,
        config_overrides: Vec<String>,
        api_key: Option<String>,
        children: Option<children::Children>,
    ) -> PyResult<Self> {
        let cwd = cwd.extract::<PathBuf>()?;
        let (commands, receiver) = mpsc::unbounded_channel();
        let closed = Arc::new(AtomicBool::new(false));
        runtime().spawn(manager_actor(
            receiver,
            Settings {
                cwd,
                helper: PathBuf::from(helper_executable),
                overrides: config_overrides,
                api_key,
                children: children.map(Arc::new),
            },
            closed.clone(),
        ));
        Ok(Self {
            state: ManagerState {
                commands,
                closed,
                closing: watch::channel(()).0,
                cleanup: OnceLock::new(),
            },
        })
    }

    #[pyo3(signature = (dynamic_tools_json, instructions, settings_json, *, mcp_tools=None))]
    fn start_thread<'py>(
        &self,
        py: Python<'py>,
        dynamic_tools_json: String,
        instructions: Option<String>,
        settings_json: String,
        mcp_tools: Option<Vec<(String, String)>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        if self.state.closed.load(Ordering::Acquire) {
            return Err(py_error("The Codex provider is closed."));
        }
        let (reply, mut result) = mpsc::unbounded_channel();
        self.state
            .commands
            .send(ManagerCommand::Start(StartRequest {
                closing: self.state.closing.subscribe(),
                mcp_tools: mcp_tools.clone().unwrap_or_default(),
                tools: dynamic_tools_json,
                instructions,
                settings: serde_json::from_str(&settings_json)
                    .map_err(|_| py_error("Invalid Codex attempt settings."))?,
                reply,
            }))
            .map_err(|_| py_error("The Codex manager stopped unexpectedly."))?;
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            let lease = result
                .recv()
                .await
                .ok_or_else(|| py_error("The Codex manager stopped unexpectedly."))?
                .map_err(|error| match error {
                    StartError::Runtime(message) => py_error(message),
                    StartError::SandboxUnavailable => {
                        PyConnectionError::new_err("Unable to attach the private Codex executor.")
                    }
                })?;
            if let Some(tools) = mcp_tools {
                mcp_results::verify(&lease.thread, &tools).await?;
            }
            Python::attach(|py| Py::new(py, Thread { lease }))
        })
    }

    fn close<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let cleanup = self.state.begin_close();
        // asyncio.run joins its executor before interpreter shutdown. A Tokio
        // callback can wake the caller while still attached to Python.
        let wait = pyo3::types::PyCFunction::new_closure(py, None, None, move |args, _| {
            args.py()
                .detach(|| runtime().block_on(cleanup.clone()))
                .map_err(py_error)
        })?;
        py.import("asyncio")?.call_method1("to_thread", (wait,))
    }
}

// The Python attempt owns joined close in its finally block. Native lease Drop
// and the manager's retained cleanup records cover abandoned startup/results.
#[pyclass]
struct Thread {
    lease: Arc<ThreadLease>,
}

impl Drop for Thread {
    fn drop(&mut self) {
        // A pending live read can retain its own lease after Python drops the thread.
        if self.lease.live.is_some() {
            drop(self.lease.begin_close());
        }
    }
}

#[pymethods]
impl Thread {
    #[getter]
    fn _thread_id(&self) -> String {
        self.lease.id.to_string()
    }

    fn _prepare_live<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let lease = self.lease.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            lease
                .live_snapshot(None)
                .await
                .map(|s| s.to_string())
                .map_err(py_error)
        })
    }

    fn _next_live_event<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let lease = self.lease.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            lease
                .live()
                .map_err(py_error)?
                .next()
                .await
                .map_err(py_error)
        })
    }

    fn _respond_live<'py>(
        &self,
        py: Python<'py>,
        key: String,
        answer_json: String,
    ) -> PyResult<Bound<'py, PyAny>> {
        let lease = self.lease.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            lease
                .live()
                .map_err(py_error)?
                .respond(key, answer_json)
                .await
                .map_err(py_error)
        })
    }

    #[pyo3(signature=(mode=None))]
    fn enable_tracing(&self, mode: Option<&str>) -> PyResult<()> {
        self.lease.ensure_open().map_err(py_error)?;
        self.lease
            .operations
            .enable(self.lease.thread.thread_extension_data(), mode)
            .map_err(|message| py_error(message.to_owned()))
    }

    fn wait_for_operations<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let buffer = self.lease.operations.buffer.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            buffer.updates.notified().await;
            Ok(())
        })
    }

    fn drain_operations(&self) -> Option<String> {
        // Draining a closed lease is intentional: shutdown can finish or cancel observations.
        self.lease.operations.buffer.drain()
    }

    #[getter]
    fn _restored(&self) -> bool {
        self.lease.saved_prefix.is_some()
    }

    #[getter]
    fn model(&self) -> String {
        self.lease.model.clone()
    }

    fn tool_hook_orders(&self, server: &str) -> PyResult<Vec<(&'static str, i64)>> {
        self.lease.ensure_open().map_err(py_error)?;
        Ok(tool_hooks::registered(&self.lease.thread, server))
    }

    #[getter]
    fn delegation_error(&self) -> Option<children::Denial> {
        self.lease.services.budget.as_ref()?.denial()
    }

    fn inject_items<'py>(
        &self,
        py: Python<'py>,
        items_json: String,
    ) -> PyResult<Bound<'py, PyAny>> {
        let lease = self.lease.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            let result = async {
                lease.ensure_open()?;
                let items: Vec<ResponseItem> = serde_json::from_str(&items_json)
                    .map_err(|_| "Invalid Codex replay items.".to_owned())?;
                lease
                    .thread
                    .inject_response_items(items)
                    .await
                    .map_err(|_| "Unable to replay Codex input history.".to_owned())
            }
            .await;
            result.map_err(py_error)
        })
    }

    #[pyo3(signature=(input_json, output_schema_json, recover_approvals=false))]
    fn start_turn<'py>(
        &self,
        py: Python<'py>,
        input_json: String,
        output_schema_json: String,
        recover_approvals: bool,
    ) -> PyResult<Bound<'py, PyAny>> {
        let lease = self.lease.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            let result = async {
                lease.ensure_open()?;
                let input: Vec<UserInput> = serde_json::from_str(&input_json)
                    .map_err(|_| "Invalid Codex turn input.".to_owned())?;
                let schema: Option<serde_json::Value> =
                    serde_json::from_str(&output_schema_json)
                        .map_err(|_| "Invalid Codex output schema.".to_owned())?;
                let request = TurnInputRequest::user_input(input).on_start(TurnStartOptions {
                    final_output_json_schema: schema,
                    ..Default::default()
                });
                let request = if recover_approvals {
                    native_approval::capture(request, lease.approval_hooks.clone())
                } else {
                    WithTurnExtensionData::from(request)
                };
                let _reservation = lease
                    .live
                    .as_ref()
                    .map(|live| live.reserve(&lease))
                    .transpose()?;
                let mut pending =
                    PendingLiveSubmission(lease.live.as_ref().map(|_| &*lease.record));
                match Box::pin(lease.thread.start_turn_if_idle(request))
                    .await
                    .map_err(|_| "Unable to start the Codex turn.".to_owned())?
                {
                    StartIfIdleSubmission::Started { turn_id, .. } => {
                        if let Some(live) = &lease.live {
                            if let Err(error) = live.begin(&lease, &turn_id).await {
                                let _ = lease.begin_close().await;
                                return Err(error);
                            }
                        }
                        pending.0 = None;
                        Ok(turn_id)
                    }
                    StartIfIdleSubmission::NotSubmitted { .. } => {
                        pending.0 = None;
                        Err("The Codex thread could not accept a new turn.".to_owned())
                    }
                }
            }
            .await;
            result.map_err(py_error)
        })
    }

    fn _snapshot<'py>(&self, py: Python<'py>, turn_id: String) -> PyResult<Bound<'py, PyAny>> {
        let lease = self.lease.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            lease.ensure_open().map_err(py_error)?;
            if lease.live.is_some() || lease.services.snapshot_store.is_none() {
                return Err(py_error("This Codex thread does not capture state."));
            }
            let Some(policy) = lease.snapshot_policy else {
                return Ok(None);
            };
            let state =
                state::capture(&lease.thread, &turn_id, lease.saved_prefix.as_ref(), policy)
                    .await
                    .map_err(py_error)?;
            lease.ensure_open().map_err(py_error)?;
            Ok(state)
        })
    }

    fn next_event<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let lease = self.lease.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            lease.ensure_open().map_err(py_error)?;
            if lease.live.is_some() {
                return Err(py_error("Use the live session event reader."));
            }
            let next = lease.thread.next_event();
            let mut event = if let Some(requests) = &lease.mcp_results {
                let mut receiver = requests.lock().await;
                tokio::select! {
                    Some(request) = receiver.recv() => {
                        return Python::attach(|py| Py::new(py, request).map(Py::into_any));
                    }
                    event = next => event,
                }
            } else {
                next.await
            }
            .map_err(|_| py_error("The Codex event stream ended unexpectedly."))?;
            let encode =
                |text: String| Python::attach(|py| pyo3::IntoPyObjectExt::into_py_any(text, py));
            match &mut event.msg {
                EventMsg::RawResponseCompleted(response) if response.token_usage.is_some() => {
                    // A reported zero is still a measurement, even if the count did not change.
                    lease.observed_usage.store(true, Ordering::Relaxed);
                }
                EventMsg::TokenCount(count) => {
                    if let (Some(info), Some(initial)) = (&mut count.info, &lease.initial_usage) {
                        // Core also emits the previous count when this response omitted usage.
                        if !lease.observed_usage.load(Ordering::Relaxed) && info == initial {
                            count.info = None;
                        } else {
                            state::rebase_usage(
                                &mut info.total_token_usage,
                                &initial.total_token_usage,
                            );
                        }
                    }
                }
                EventMsg::ExecApprovalRequest(_) | EventMsg::ApplyPatchApprovalRequest(_) => {
                    let (preconditions, input_hash) = native_approval::checkpoint(&lease.thread, &mut event)
                        .await.ok_or_else(|| py_error(
                            "Cannot save this Codex approval. Use session=ResumableSession with a supported local command or file edit."
                        ))?;
                    return encode(
                        serde_json::json!({
                            "id": event.id, "msg": event.msg, "preconditions": preconditions,
                            "input_hash": input_hash,
                        })
                        .to_string(),
                    );
                }
                EventMsg::RequestPermissions(_)
                | EventMsg::RequestUserInput(_)
                | EventMsg::ElicitationRequest(_) => {
                    return Err(py_error(
                        "Codex requested an unsupported kind of interactive approval.",
                    ));
                }
                EventMsg::RawResponseItem(raw) => lease.operations.observe_item(&raw.item),
                _ => {}
            }
            encode(
                serde_json::to_string(&event)
                    .map_err(|_| py_error("Unable to decode the Codex event."))?,
            )
        })
    }

    fn _hold_tool(&self, outer: &str, call_id: &str) -> PyResult<bool> {
        self.lease.ensure_open().map_err(py_error)?;
        Ok(nested::hold(
            self.lease.thread.thread_extension_data(),
            outer,
            call_id,
        ))
    }

    fn _respond_tool<'py>(
        &self,
        py: Python<'py>,
        call_id: String,
        response_json: String,
    ) -> PyResult<Bound<'py, PyAny>> {
        let lease = self.lease.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            lease.ensure_open().map_err(py_error)?;
            let response = serde_json::from_str(&response_json)
                .map_err(|_| py_error("Invalid Codex tool result."))?;
            lease
                .thread
                .submit(Op::DynamicToolResponse {
                    id: call_id,
                    response,
                })
                .await
                .map(|_| ())
                .map_err(|_| py_error("Unable to return the Codex tool result."))
        })
    }

    fn resolve_approval<'py>(
        &self,
        py: Python<'py>,
        call_json: String,
        request_json: String,
        preconditions_json: String,
    ) -> PyResult<Bound<'py, PyAny>> {
        let call =
            serde_json::from_str(&call_json).map_err(|_| py_error("Invalid saved Codex call."))?;
        let request = serde_json::from_str(&request_json)
            .map_err(|_| py_error("Invalid saved Codex request."))?;
        let preconditions = serde_json::from_str(&preconditions_json)
            .map_err(|_| py_error("Invalid saved Codex preconditions."))?;
        let lease = self.lease.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            lease.ensure_open().map_err(py_error)?;
            native_approval::resolve(
                &lease.thread,
                call,
                request,
                preconditions,
                &lease.operations,
                lease.approval_hooks.clone(),
            )
            .await
            .map_err(py_error)
        })
    }

    fn interrupt<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let lease = self.lease.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            let result = async {
                lease.ensure_open()?;
                if let Some(live) = &lease.live {
                    return live.interrupt().await;
                }
                lease
                    .thread
                    .submit(Op::Interrupt)
                    .await
                    .map(|_| ())
                    .map_err(|_| "Unable to interrupt the Codex turn.".to_owned())
            }
            .await;
            result.map_err(py_error)
        })
    }

    fn close<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let cleanup = self.lease.begin_close();
        pyo3_async_runtimes::tokio::future_into_py(
            py,
            async move { cleanup.await.map_err(py_error) },
        )
    }
}

#[pymodule]
fn _codex_native(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("CODEX_VERSION", "0.166.0")?;
    m.add("CODEX_REVISION", CODEX_REVISION)?;
    m.add_class::<Manager>()?;
    m.add_class::<Thread>()
}
