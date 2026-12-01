//! Each request task owns its protocol channel. Core's child tasks never call send.
use super::{Environment, serve};
use crate::runtime;
use anyhow::{Context, Result};
use codex_core_api::Arg0DispatchPaths;
use codex_login::default_client::{
    CODEX_INTERNAL_ORIGINATOR_OVERRIDE_ENV_VAR, DEFAULT_ORIGINATOR, Originator,
    is_first_party_originator,
};
use futures::{
    FutureExt,
    future::{BoxFuture, Shared},
};
use pyo3::{exceptions::PyOSError, prelude::*};
use serde_json::Value;
use std::path::PathBuf;
use std::sync::Arc;
use tokio::sync::{Mutex, mpsc, watch};

// The standalone engine inherited its originator at startup. Core may further
// restrict prompts, but a previous engine must never opt this one in.
fn skill_install_eligible(originator_override: Option<String>) -> bool {
    let Some(value) = originator_override else {
        return false;
    };
    // Match Core's fallback for an override that is not a valid HTTP header.
    let Ok(header_value) = value.parse() else {
        return is_first_party_originator(DEFAULT_ORIGINATOR);
    };
    let originator = Originator {
        value,
        header_value,
    };
    is_first_party_originator(&originator.value)
}

pub(crate) struct Input {
    rx: mpsc::UnboundedReceiver<String>,
    closing: watch::Receiver<bool>,
}

impl Input {
    pub(crate) async fn closed(&mut self) {
        let _ = self.closing.wait_for(|closed| *closed).await;
    }

    pub(crate) fn is_closed(&self) -> bool {
        *self.closing.borrow() || self.closing.has_changed().is_err()
    }

    pub(crate) async fn next_line(&mut self) -> Result<Option<String>> {
        Ok(tokio::select! {
            biased;
            _ = self.closing.wait_for(|closed| *closed) => None,
            line = self.rx.recv() => line,
        })
    }
}

struct Output {
    tx: mpsc::Sender<String>,
    closing: watch::Receiver<bool>,
}

tokio::task_local! { static OUTPUT: Output; }

pub(crate) fn send(message: Value) -> Result<()> {
    let line = serde_json::to_string(&message)?;
    OUTPUT
        .try_with(|out| -> Result<()> {
            if *out.closing.borrow() {
                return Ok(());
            }
            // Most sends never block. If Python pauses a stream, keep bounded read-ahead.
            let line = match out.tx.try_send(line) {
                Ok(()) => return Ok(()),
                Err(mpsc::error::TrySendError::Full(line)) => line,
                Err(mpsc::error::TrySendError::Closed(_)) => anyhow::bail!("engine reader closed"),
            };
            let mut closing = out.closing.clone();
            tokio::task::block_in_place(|| {
                tokio::runtime::Handle::current().block_on(async {
                    tokio::select! {
                        biased;
                        _ = closing.wait_for(|closed| *closed) => Ok(()),
                        sent = out.tx.send(line) => sent.context("engine reader closed"),
                    }
                })
            })
        })
        .context("outside engine request task")?
}

type Done = Shared<BoxFuture<'static, std::result::Result<(), String>>>;

#[pyclass(frozen, name = "_Transport", module = "agents.models._codex_native")]
pub(crate) struct Transport {
    tx: mpsc::UnboundedSender<String>,
    rx: Arc<Mutex<mpsc::Receiver<String>>>,
    close_tx: watch::Sender<bool>,
    done: Done,
}

impl Drop for Transport {
    fn drop(&mut self) {
        self.close_tx.send_replace(true);
    }
}

#[pymethods]
impl Transport {
    #[new]
    #[pyo3(signature = (helper, api_key, base_url))]
    fn new(helper: PathBuf, api_key: Option<String>, base_url: Option<String>) -> PyResult<Self> {
        let (tx, input) = mpsc::unbounded_channel();
        let (output, rx) = mpsc::channel(16);
        let (close_tx, closing) = watch::channel(false);
        let paths = Arg0DispatchPaths {
            codex_linux_sandbox_exe: cfg!(target_os = "linux")
                .then(|| helper.with_file_name("codex-linux-sandbox")),
            codex_self_exe: Some(helper),
            ..Default::default()
        };
        let actor = serve(
            paths,
            Input {
                rx: input,
                closing: closing.clone(),
            },
            Environment {
                api_key,
                base_url,
                scratch_root: std::path::absolute(std::env::temp_dir())?,
                skill_install_eligible: skill_install_eligible(
                    std::env::var(CODEX_INTERNAL_ORIGINATOR_OVERRIDE_ENV_VAR).ok(),
                ),
            },
        );
        // Core starts background connections. Joining the request task alone
        // does not wait for their destructors. Own and drop the whole runtime
        // before completing close, just as the standalone engine does on exit.
        let task = runtime().spawn_blocking(move || -> Result<()> {
            let core = tokio::runtime::Builder::new_multi_thread()
                .enable_all()
                .thread_stack_size(16 * 1024 * 1024)
                .build()?;
            let worker = core.spawn(OUTPUT.scope(
                Output {
                    tx: output,
                    closing,
                },
                actor,
            ));
            let result = core.block_on(worker)?;
            drop(core);
            result
        });
        let done = async move {
            task.await
                .map_err(|e| e.to_string())?
                .map_err(|e| format!("{e:#}"))
        }
        .boxed()
        .shared();
        Ok(Self {
            tx,
            rx: Arc::new(Mutex::new(rx)),
            close_tx,
            done,
        })
    }

    fn send(&self, line: String) -> PyResult<()> {
        if *self.close_tx.borrow() {
            return Err(PyOSError::new_err("engine closed"));
        }
        self.tx
            .send(line)
            .map_err(|_| PyOSError::new_err("engine disconnected"))
    }

    fn receive<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let rx = self.rx.clone();
        let done = self.done.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            let line = rx.lock().await.recv().await;
            if line.is_none() {
                done.await.map_err(PyOSError::new_err)?;
            }
            Ok(line)
        })
    }

    fn close<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        // Request shutdown before making an awaitable. Cancelling its waiter cannot
        // cancel the actor or hide its eventual shutdown result from another waiter.
        self.close_tx.send_replace(true);
        let done = self.done.clone();
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            done.await.map_err(PyOSError::new_err)
        })
    }
}
