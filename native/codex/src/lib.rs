//! Private PyO3 bridge. Each engine owns its queue, Codex thread tree and scratch directory.
mod callbacks;
mod catalog;
mod children;
mod events;
mod graph;
mod guardian;
mod harness;
mod mcp;
mod state;

use std::path::PathBuf;
use std::sync::{Arc, OnceLock, Weak};

use anyhow::{Context, Result, bail};
use codex_app_server_protocol::JSONRPCMessage;
use codex_core_api::{
    Arg0DispatchPaths, CodexThread, SteerSubmission, ThreadManager, TurnInputRequest, UserInput,
};
use pyo3::exceptions::PyRuntimeError;
use pyo3::prelude::*;
use pyo3_async_runtimes::tokio as py_async;
use serde_json::{Value, json};
use tokio::sync::{Mutex, mpsc, oneshot};
use tokio::task::JoinHandle;

type Input = mpsc::UnboundedReceiver<String>;
type Output = mpsc::Sender<String>;
// Callback work runs while serve() is busy driving the actor turn.
#[derive(Default)]
struct ActiveSession {
    thread: Weak<CodexThread>,
    manager: Weak<ThreadManager>,
}
type Active = Arc<std::sync::Mutex<ActiveSession>>;

fn check_runtime() -> PyResult<()> {
    static PID: OnceLock<u32> = OnceLock::new();
    let pid = PID.get_or_init(|| {
        let mut builder = tokio::runtime::Builder::new_multi_thread();
        builder
            .enable_all()
            .thread_stack_size(codex_async_utils::THREAD_STACK_SIZE_BYTES);
        py_async::init(builder);
        codex_utils_rustls_provider::ensure_rustls_crypto_provider();
        let _ = codex_core_api::set_default_originator("agents_codex_sdk".to_owned());
        std::process::id()
    });
    if *pid != std::process::id() {
        return Err(PyRuntimeError::new_err(
            "Start workers before opening Codex sessions, or use spawn",
        ));
    }
    Ok(())
}

#[pyclass(module = "openai_agents.codex._native")]
struct Engine {
    input: mpsc::UnboundedSender<String>,
    active: Active,
    output: Arc<Mutex<mpsc::Receiver<String>>>,
    stop: Option<oneshot::Sender<()>>,
    worker: Option<JoinHandle<Result<()>>>,
}

#[pymethods]
impl Engine {
    #[new]
    fn new(executable: PathBuf) -> PyResult<Self> {
        check_runtime()?;
        let paths = Arg0DispatchPaths {
            codex_self_exe: Some(executable.clone()),
            codex_linux_sandbox_exe: cfg!(target_os = "linux").then_some(executable),
            ..Default::default()
        };
        let (input, requests) = mpsc::unbounded_channel();
        let (replies, output) = mpsc::channel(16);
        let (stop, stopped) = oneshot::channel();
        let active = Arc::new(std::sync::Mutex::new(ActiveSession::default()));
        let worker =
            py_async::get_runtime().spawn(serve(paths, requests, replies, stopped, active.clone()));
        Ok(Self {
            input,
            active,
            output: Arc::new(Mutex::new(output)),
            stop: Some(stop),
            worker: Some(worker),
        })
    }

    fn send(&self, message: String) -> PyResult<()> {
        check_runtime()?;
        self.input
            .send(message)
            .map_err(|_| PyRuntimeError::new_err("Codex engine is closed"))
    }

    fn steer<'py>(
        &self,
        py: Python<'py>,
        text: String,
        turn_id: String,
    ) -> PyResult<Bound<'py, PyAny>> {
        check_runtime()?;
        let thread = self.active.lock().unwrap().thread.upgrade();
        py_async::future_into_py(py, async move {
            let Some(thread) = thread else {
                return Ok(false);
            };
            let submission = thread
                .steer_turn(
                    TurnInputRequest::user_input(vec![UserInput::Text {
                        text,
                        text_elements: Vec::new(),
                    }]),
                    turn_id.clone(),
                )
                .await
                .map_err(|_| PyRuntimeError::new_err("Could not submit correction"))?;
            Ok(
                matches!(submission, SteerSubmission::Steered { turn_id: accepted } if accepted == turn_id),
            )
        })
    }

    fn review_mcp<'py>(&self, py: Python<'py>, request: String) -> PyResult<Bound<'py, PyAny>> {
        check_runtime()?;
        let manager = self.active.lock().unwrap().manager.upgrade();
        py_async::future_into_py(py, async move {
            let Some(manager) = manager else {
                return Ok(false);
            };
            // No reviewer errors, events or rationale cross the actor boundary.
            Ok(guardian::review(&manager, &request).await.unwrap_or(false))
        })
    }

    fn receive<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        check_runtime()?;
        let output = Arc::clone(&self.output);
        py_async::future_into_py(py, async move {
            output
                .lock()
                .await
                .recv()
                .await
                .ok_or_else(|| PyRuntimeError::new_err("Codex engine is closed"))
        })
    }

    fn close<'py>(&mut self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        check_runtime()?;
        // Dropping the sender also signals shutdown if Python drops the engine without closing it.
        *self.active.lock().unwrap() = ActiveSession::default();
        self.stop.take();
        let worker = self.worker.take();
        py_async::future_into_py(py, async move {
            if let Some(worker) = worker {
                worker
                    .await
                    .map_err(|_| PyRuntimeError::new_err("Codex worker failed"))?
                    .map_err(|e| PyRuntimeError::new_err(format!("{e:#}")))?;
            }
            Ok(())
        })
    }
}

#[pyfunction]
fn tool_schema_survives_compaction(schema: &str) -> bool {
    use codex_extension_api::{
        parse_tool_input_schema, parse_tool_input_schema_without_compaction,
    };

    let Ok(value) = serde_json::from_str(schema) else {
        return false;
    };
    let (Ok(visible), Ok(full)) = (
        parse_tool_input_schema(&value),
        parse_tool_input_schema_without_compaction(&value),
    ) else {
        return false;
    };
    visible == full
}

#[pyfunction]
fn pending_tool_call(snapshot: &str, turn_id: &str, call_id: &str) -> PyResult<String> {
    // Snapshot parse failures can contain private values. Return only a fixed
    // error across the Python boundary, with no original exception attached.
    let result = (|| -> Result<String> {
        let state: state::ConversationState = serde_json::from_str(snapshot)?;
        Ok(serde_json::to_string(
            &state.pending_tool_call(turn_id, call_id)?,
        )?)
    })();
    result.map_err(|_| pyo3::exceptions::PyValueError::new_err("Invalid pending approval snapshot"))
}

#[pymodule]
fn _native(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_class::<Engine>()?;
    module.add_function(wrap_pyfunction!(tool_schema_survives_compaction, module)?)?;
    module.add_function(wrap_pyfunction!(pending_tool_call, module)?)?;
    module.add_function(wrap_pyfunction!(mcp::open_mcp_stdio, module)?)?;
    module.add(
        "codex_version",
        codex_models_manager::client_version_to_whole(),
    )
}

async fn send(output: &Output, message: Value) -> Result<()> {
    output
        .send(serde_json::to_string(&message)?)
        .await
        .map_err(|_| anyhow::anyhow!("Codex engine is closed"))
}

async fn serve(
    paths: Arg0DispatchPaths,
    mut input: Input,
    output: Output,
    mut stopped: oneshot::Receiver<()>,
    active: Active,
) -> Result<()> {
    let mut session: Option<harness::Session> = None;
    let result = async {
        loop {
            let message = tokio::select! {
                biased;
                _ = &mut stopped => break,
                message = input.recv() => message.context("engine disconnected")?,
            };
            let request = match serde_json::from_str(&message)? {
                JSONRPCMessage::Request(request) => request,
                // An interrupt or callback may arrive after the terminal event.
                JSONRPCMessage::Notification(n) if n.method == "interrupt" || n.method == "stop_after_step" => continue,
                JSONRPCMessage::Response(_) => continue,
                _ => bail!("expected a request"),
            };
            let params = request.params.unwrap_or_default();
            let mut subagent_usage = Vec::new();
            let result = match (request.method.as_str(), session.as_mut()) {
                ("open", None) | ("handoff", Some(_)) => {
                    let resume = if let Some(mut previous) = session.take() {
                        let resume = previous.suspended.take();
                        previous.close().await?;
                        Some(resume.context("no pending handoff")?)
                    } else { None };
                    harness::open(params, &paths, &mut stopped, resume).await.map(|opened| {
                        let reply = json!({"thread_id": opened.thread_id});
                        *active.lock().unwrap() = ActiveSession {
                            thread: Arc::downgrade(&opened.thread),
                            manager: Arc::downgrade(&opened.manager),
                        };
                        session = Some(opened);
                        reply
                    })
                }
                ("model_step", None) => harness::step::run(params, &paths, &mut stopped, &output).await,
                ("catalog", None) => catalog::run(params, &paths, &mut stopped).await,
                ("prepare", Some(opened)) => opened.prepare().await,
                ("import_messages", Some(opened)) => opened.import_messages(params).await,
                ("compact", Some(opened)) => {
                    let result = tokio::select! {
                        _ = &mut stopped => break,
                        result = harness::compact(opened, &request.id, &mut input) => result,
                    };
                    if result.is_err() {
                        session.take().unwrap().close().await?;
                    }
                    result
                }
                ("finish_guarded_turn", Some(opened)) => {
                    let id = params["turn_id"].as_str().context("missing guarded turn ID")?;
                    harness::capture_turn(opened, id, json!({}), params["accepted"] == true).await
                }
                ("run" | "run_guarded", Some(opened)) => {
                    let guarded = request.method == "run_guarded";
                    // A full event queue must never prevent shutdown.
                    let result = tokio::select! {
                        _ = &mut stopped => break,
                        result = harness::run_turn(opened, &request.id, params, guarded, &mut input, &output) => result,
                    };
                    subagent_usage = opened.take_subagent_usage().await?;
                    if result.is_err() {
                        *active.lock().unwrap() = ActiveSession::default();
                        session.take().unwrap().close().await?;
                    }
                    result
                }
                ("close", _) => {
                    *active.lock().unwrap() = ActiveSession::default();
                    if let Some(opened) = session.take() {
                        opened.close().await?;
                    }
                    Ok(Value::Null)
                }
                _ => bail!("unexpected method {}", request.method),
            };
            if stopped.is_terminated() {
                break;
            }
            let mut reply = match result {
                Ok(result) => json!({"id": request.id, "result": result}),
                Err(error) => json!({"id": request.id, "error": {
                    "message": format!("{error:#}"),
                    "data": error.downcast_ref::<events::RunFailure>().map(|failure| &failure.info)
                }}),
            };
            if !subagent_usage.is_empty() {
                reply["subagent_usage"] = json!(subagent_usage);
            }
            tokio::select! {
                _ = &mut stopped => break,
                result = send(&output, reply) => result?,
            }
        }
        Ok(())
    }.await;
    if let Some(opened) = session {
        opened.close().await?;
    }
    result
}
