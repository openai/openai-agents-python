//! Raw pipes for an application-owned MCP session. Python owns the MCP protocol.
use std::collections::HashMap;
use std::sync::{Arc, Mutex as StdMutex};
use std::time::Duration;

use codex_core::config::resolve_bootstrap_http_client_factory;
use codex_exec_server::{
    EnvironmentManager, ExecEnvPolicy, ExecOutputStream, ExecParams, ExecProcess, ExecProcessEvent,
    ExecProcessEventReceiver, ProcessId, WriteStatus,
};
use codex_protocol::config_types::ShellEnvironmentPolicyInherit;
use pyo3::exceptions::PyRuntimeError;
use pyo3::prelude::*;
use pyo3_async_runtimes::tokio as py_async;
use tokio::sync::Mutex;

use crate::{
    check_runtime,
    harness::{Sandbox, SandboxCwdError},
};

const STARTUP_STDERR_BYTES: usize = 8 * 1024;

struct Output {
    events: ExecProcessEventReceiver,
    seq: u64,
    exit_code: Option<i32>,
}

#[pyclass(module = "openai_agents.codex._native")]
struct McpStdio {
    process: Option<Arc<dyn ExecProcess>>,
    output: Arc<Mutex<Output>>,
    startup_stderr: Arc<StdMutex<Option<Vec<u8>>>>,
}

#[pyfunction]
#[pyo3(signature = (sandbox, argv, env, startup_stderr=false))]
pub(crate) fn open_mcp_stdio<'py>(
    py: Python<'py>,
    sandbox: String,
    argv: Vec<String>,
    env: HashMap<String, String>,
    startup_stderr: bool,
) -> PyResult<Bound<'py, PyAny>> {
    check_runtime()?;
    py_async::future_into_py(py, async move {
        // Executor errors can contain the address, command or other launch data.
        launch(sandbox, argv, env, startup_stderr).await
    })
}

async fn launch(
    sandbox: String,
    argv: Vec<String>,
    env: HashMap<String, String>,
    startup_stderr: bool,
) -> PyResult<McpStdio> {
    let connection_error = || {
        PyRuntimeError::new_err("Cannot start MCP server on sandbox: executor connection failed")
    };
    let sandbox: Sandbox = serde_json::from_str(&sandbox).map_err(|_| connection_error())?;
    let factory = resolve_bootstrap_http_client_factory(&Default::default(), None)
        .map_err(|_| connection_error())?;
    let manager = EnvironmentManager::without_environments(factory);
    let selection = sandbox.connect(&manager).await.map_err(|error| {
        if error.is::<SandboxCwdError>() {
            PyRuntimeError::new_err(
                "Cannot start MCP server on sandbox: working directory unavailable",
            )
        } else {
            connection_error()
        }
    })?;
    let environment = manager
        .get_environment(&selection.environment_id)
        .ok_or_else(connection_error)?;
    if !environment.is_remote() {
        return Err(connection_error());
    }

    // Once start is in flight, finish acquiring the handle even if Python cancels.
    // Dropping the unclaimed result then terminates the process.
    tokio::spawn(async move {
        let started = environment
            .get_exec_backend()
            .start(ExecParams {
                process_id: ProcessId::from("mcp-stdio".to_owned()),
                metadata: None,
                argv,
                cwd: selection.cwd,
                shell_snapshot: None,
                env_policy: Some(ExecEnvPolicy {
                    inherit: ShellEnvironmentPolicyInherit::Core,
                    ignore_default_excludes: false,
                    exclude: vec![],
                    r#set: env.clone(),
                    include_only: vec![],
                }),
                env,
                tty: false,
                pipe_stdin: true,
                arg0: None,
                sandbox: None,
                enforce_managed_network: false,
                managed_network: None,
                network_proxy: None,
            })
            .await
            .map_err(|_| {
                PyRuntimeError::new_err("Cannot start MCP server on sandbox: process launch failed. Check the executable and its permissions.")
            })?;
        let events = started.process.subscribe_events();
        Ok(McpStdio {
            output: Arc::new(Mutex::new(Output {
                events,
                seq: 0,
                exit_code: None,
            })),
            startup_stderr: Arc::new(StdMutex::new(startup_stderr.then(Vec::new))),
            process: Some(started.process),
        })
    })
    .await
    .map_err(|_| {
        PyRuntimeError::new_err("Cannot start MCP server on sandbox: process launch failed")
    })?
}

impl McpStdio {
    fn shutdown(&mut self) -> Option<tokio::task::JoinHandle<PyResult<()>>> {
        let process = self.process.take()?;
        // The task also owns the final handle if the caller cancels close().
        Some(py_async::get_runtime().spawn(async move {
            match tokio::time::timeout(Duration::from_secs(5), process.terminate()).await {
                Ok(Ok(())) => Ok(()),
                _ => Err(PyRuntimeError::new_err("Cannot stop sandbox MCP server")),
            }
        }))
    }
}

impl Drop for McpStdio {
    fn drop(&mut self) {
        self.shutdown();
    }
}

#[pymethods]
impl McpStdio {
    fn receive<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        check_runtime()?;
        let output = self.output.clone();
        let startup_stderr = self.startup_stderr.clone();
        py_async::future_into_py(py, async move {
            let mut output = output.lock().await;
            loop {
                match output.events.recv().await {
                    Ok(ExecProcessEvent::Output(chunk)) if chunk.seq == output.seq + 1 => {
                        output.seq = chunk.seq;
                        if chunk.stream == ExecOutputStream::Stdout {
                            return Ok(Some(Arc::unwrap_or_clone(chunk.chunk.0)));
                        }
                        let mut stderr = startup_stderr
                            .lock()
                            .unwrap_or_else(|error| error.into_inner());
                        if let Some(tail) = stderr.as_mut() {
                            let bytes = &chunk.chunk.0;
                            if bytes.len() >= STARTUP_STDERR_BYTES {
                                tail.clear();
                                tail.extend_from_slice(
                                    &bytes[bytes.len() - STARTUP_STDERR_BYTES..],
                                );
                            } else {
                                let overflow =
                                    (tail.len() + bytes.len()).saturating_sub(STARTUP_STDERR_BYTES);
                                tail.drain(..overflow);
                                tail.extend_from_slice(bytes);
                            }
                        }
                    }
                    Ok(ExecProcessEvent::Exited { seq, exit_code, .. })
                        if seq == output.seq + 1 =>
                    {
                        output.seq = seq;
                        // Descendants can still hold stdout open after the launcher exits.
                        output.exit_code = Some(exit_code);
                    }
                    Ok(ExecProcessEvent::Closed { .. }) => {
                        return match output.exit_code {
                            Some(exit_code) => Err(PyRuntimeError::new_err(format!(
                                "Sandbox MCP process exited with code {exit_code}"
                            ))),
                            None => Ok(None),
                        };
                    }
                    // A missing chunk could turn two partial JSON messages into a different one.
                    _ => return Err(PyRuntimeError::new_err("Lost sandbox MCP output")),
                }
            }
        })
    }

    /// Stop retaining diagnostics at the initialization boundary and transfer the tail.
    fn finish_startup_stderr(&self) -> Vec<u8> {
        self.startup_stderr
            .lock()
            .unwrap_or_else(|error| error.into_inner())
            .take()
            .unwrap_or_default()
    }

    fn write<'py>(&self, py: Python<'py>, data: Vec<u8>) -> PyResult<Bound<'py, PyAny>> {
        check_runtime()?;
        let process = self
            .process
            .clone()
            .ok_or_else(|| PyRuntimeError::new_err("MCP server closed"))?;
        py_async::future_into_py(py, async move {
            match process.write(data).await {
                Ok(reply) if reply.status == WriteStatus::Accepted => Ok(()),
                _ => Err(PyRuntimeError::new_err(
                    "Cannot write to sandbox MCP server",
                )),
            }
        })
    }

    fn close<'py>(&mut self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        check_runtime()?;
        let shutdown = self.shutdown();
        py_async::future_into_py(py, async move {
            if let Some(task) = shutdown {
                task.await
                    .map_err(|_| PyRuntimeError::new_err("MCP shutdown failed"))??;
            }
            Ok(())
        })
    }
}
