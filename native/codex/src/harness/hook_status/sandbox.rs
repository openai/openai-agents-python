//! Keep the executor connection on the SDK host. The pinned execution API takes
//! an accepted WebSocket, so its end of the connection only needs a memory pipe.

use std::collections::VecDeque;
use std::sync::Arc;
use std::time::Duration;

use anyhow::{Result, bail};
use axum::extract::FromRequestParts;
use axum::extract::ws::{WebSocket, WebSocketUpgrade};
use base64::{Engine, engine::general_purpose::STANDARD};
use codex_core_api::{Config, EnvironmentManager};
use codex_exec_server::ExecServerClientConnectOptions;
use codex_websocket_client::{
    WebSocketConnection, WebSocketConnector, WebSocketTlsMode, network_policy_denial,
};
use futures::{SinkExt, StreamExt, TryStreamExt};
use hyper_util::rt::TokioIo;
use serde_json::Value;
use tokio::io::DuplexStream;
use tokio::sync::{mpsc, watch};
use tokio::time::{Instant, timeout};
use tokio_tungstenite::tungstenite::client::IntoClientRequest;
use tokio_tungstenite::tungstenite::http::header::AUTHORIZATION;
use tokio_tungstenite::tungstenite::{Error, Message};
use tokio_tungstenite::{WebSocketStream, client_async};
use tokio_util::task::AbortOnDropHandle;
use uuid::Uuid;

use super::{HookStatus, Results, exit_code};
use crate::harness::Sandbox;

const CONNECT_TIMEOUT: Duration = Duration::from_secs(10);
// Match the pinned exec-server's session recovery window and retry cadence.
const RECOVERY_TIMEOUT: Duration = Duration::from_secs(50);
const RETRY_INTERVAL: Duration = Duration::from_millis(100);

type Pipe = WebSocketStream<DuplexStream>;

// Core accepts an axum WebSocket, whose public constructor is the HTTP upgrade.
// Both halves run in this task. The URL supplies only the upgrade's Host header.
async fn pair() -> Result<(WebSocket, Pipe)> {
    let (server, client) = tokio::io::duplex(64 * 1024);
    let (send, mut recv) = mpsc::channel(1);
    let handler =
        hyper::service::service_fn(move |request: hyper::Request<hyper::body::Incoming>| {
            let send = send.clone();
            async move {
                let upgrade =
                    WebSocketUpgrade::from_request_parts(&mut request.into_parts().0, &()).await?;
                Ok::<_, axum::extract::ws::rejection::WebSocketUpgradeRejection>(
                    upgrade.on_upgrade(move |socket| async move {
                        let _ = send.send(socket).await;
                    }),
                )
            }
        });
    let serve = hyper::server::conn::http1::Builder::new()
        .serve_connection(TokioIo::new(server), handler)
        .with_upgrades();
    let (served, connected) = tokio::join!(serve, client_async("ws://sdk/", client));
    served?;
    let (pipe, _) = connected?;
    Ok((
        recv.recv()
            .await
            .ok_or_else(|| anyhow::anyhow!("hook channel closed"))?,
        pipe,
    ))
}

async fn dial(connector: &WebSocketConnector, sandbox: &Sandbox) -> Result<WebSocketConnection> {
    let mut request = sandbox.url.as_str().into_client_request()?;
    let mut bearer = format!("Bearer {}", sandbox.token).parse::<axum::http::HeaderValue>()?;
    bearer.set_sensitive(true);
    request.headers_mut().insert(AUTHORIZATION, bearer);
    let (executor, _) = timeout(CONNECT_TIMEOUT, async {
        if request.uri().scheme_str() == Some("ws") {
            connector
                .connect_loopback_direct(request, Default::default())
                .await
        } else {
            connector.connect(request, Default::default()).await
        }
    })
    .await
    .map_err(|_| anyhow::anyhow!("sandbox connection timed out"))?
    .map_err(|err| match &err {
        Error::Http(response) => anyhow::anyhow!(
            "sandbox WebSocket upgrade rejected (HTTP {})",
            response.status()
        ),
        _ if network_policy_denial(&err).is_some() => {
            anyhow::anyhow!("sandbox connection denied by network policy")
        }
        Error::Io(io) => anyhow::anyhow!("sandbox WebSocket connection failed: {io}"),
        Error::Tls(_) => anyhow::anyhow!("sandbox TLS handshake failed"),
        _ => anyhow::anyhow!("sandbox WebSocket handshake failed"),
    })?;
    Ok(executor)
}

impl HookStatus {
    pub(in crate::harness) async fn connect(
        &mut self,
        sandbox: Sandbox,
        config: &Config,
    ) -> Result<Arc<EnvironmentManager>> {
        let factory = config.http_client_factory();
        let connector =
            WebSocketConnector::new_with_tls_mode(&factory, WebSocketTlsMode::TungsteniteDefault)?;
        let executor = dial(&connector, &sandbox).await?;
        let (socket, engine) = pair().await?;
        let results = self.completions.results.subscribe();
        let mut forwarding = Box::pin(forward(engine, executor, results.clone(), VecDeque::new()));
        let options = ExecServerClientConnectOptions {
            client_name: "codex-environment".into(),
            initialize_timeout: CONNECT_TIMEOUT,
            resume_session_id: None,
        };
        let manager = Arc::new(tokio::select! {
            init = EnvironmentManager::from_accepted_websocket(sandbox.id.clone(), socket, options, factory) => init?,
            _ = &mut forwarding => bail!("sandbox disconnected during initialization"),
        });
        let owner = Arc::downgrade(&manager);
        self.forwarding = Some(AbortOnDropHandle::new(tokio::spawn(async move {
            let mut hooks = forwarding.await;
            // Core owns the resume handshake and in-flight process recovery.
            // It asks its host for a replacement transport on disconnect.
            let mut until = Instant::now() + RECOVERY_TIMEOUT;
            while Instant::now() < until {
                tokio::time::sleep(RETRY_INTERVAL).await;
                let Ok(executor) = dial(&connector, &sandbox).await else {
                    continue;
                };
                let Ok((socket, engine)) = pair().await else {
                    break;
                };
                let Some(manager) = owner.upgrade() else {
                    break;
                };
                if manager
                    .replace_accepted_websocket(&sandbox.id, socket)
                    .await
                    .is_err()
                {
                    break;
                }
                drop(manager);
                hooks = forward(engine, executor, results.clone(), hooks).await;
                until = Instant::now() + RECOVERY_TIMEOUT;
            }
        })));
        Ok(manager)
    }
}

async fn forward(
    engine: Pipe,
    executor: WebSocketConnection,
    mut results: watch::Receiver<Results>,
    mut hooks: VecDeque<Hook>,
) -> VecDeque<Hook> {
    let (to_engine, mut requests) = engine.split();
    let (mut to_executor, responses) = executor.split();
    let send = async {
        while let Some(frame) = requests.try_next().await? {
            let update = match &frame {
                Message::Text(raw) => enrich(raw, &mut hooks, &mut results).await,
                _ => None,
            };
            to_executor.send(update.unwrap_or(frame)).await?;
        }
        Ok::<_, anyhow::Error>(())
    };
    tokio::select! {
        _ = send => {},
        _ = responses.forward(to_engine) => {},
    }
    // A resumed session can replay the write without repeating process/start.
    hooks
}

struct Hook {
    pid: String,
    write: Option<(String, Option<i32>)>,
}

async fn enrich(
    raw: &str,
    hooks: &mut VecDeque<Hook>,
    results: &mut watch::Receiver<Results>,
) -> Option<Message> {
    if !raw.contains("process/start") && !raw.contains("process/write") {
        return None;
    }
    let mut request: Value = serde_json::from_str(raw).ok()?;
    let params = request.get("params")?;
    let pid = params.get("processId")?.as_str()?;
    let uuid = pid.strip_prefix("hook-")?;
    if uuid.len() != 36 || Uuid::parse_str(uuid).is_err() {
        return None;
    }
    match request.get("method")?.as_str()? {
        "process/start" => {
            // Only the pinned command hook executor uses a piped hook-UUID
            // process without command metadata. Never inspect ordinary stdin.
            if params["pipeStdin"] == true
                && params["metadata"].is_null()
                && !hooks.iter().any(|hook| hook.pid == pid)
            {
                hooks.push_back(Hook {
                    pid: pid.to_owned(),
                    write: None,
                });
                if hooks.len() > 128 {
                    hooks.pop_front();
                }
            }
            return None;
        }
        "process/write" => {}
        _ => return None,
    }
    let hook = hooks.iter_mut().find(|hook| hook.pid == pid)?;
    let bytes = STANDARD.decode(params.get("chunk")?.as_str()?).ok()?;
    let body = bytes.strip_suffix(b"}\n")?;
    let input: Value = serde_json::from_slice(&bytes).ok()?;
    if input["hook_event_name"] != "PostToolUse"
        || input["tool_name"] != "Bash"
        || input.get("tool_exit_code").is_some()
    {
        return None;
    }
    let thread = input
        .get("agent_id")
        .unwrap_or(&input["session_id"])
        .as_str()?;
    let call = input.get("tool_use_id")?.as_str()?;
    let id = params.get("writeId")?.as_str()?;
    // Replays of the same write must see the same answer, including unknown.
    let code = match &hook.write {
        Some((first, code)) if first == id => *code,
        Some(_) => return None,
        None => {
            let code = exit_code(results, thread, call).await;
            hook.write = Some((id.to_owned(), code));
            code
        }
    }?;
    let mut line = body.to_vec();
    line.extend_from_slice(format!(",\"tool_exit_code\":{code}}}\n").as_bytes());
    request["params"]["chunk"] = STANDARD.encode(line).into();
    Some(Message::Text(serde_json::to_string(&request).ok()?.into()))
}
