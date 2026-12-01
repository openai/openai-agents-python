mod callbacks;
mod children;
mod events;
pub(crate) mod harness;
pub(crate) mod state;

mod transport;

use anyhow::{Context, Result, bail};
use codex_app_server_protocol::JSONRPCMessage;
use codex_core_api::Arg0DispatchPaths;
use codex_models_manager::client_version_to_whole;
use serde_json::{Value, json};

pub(crate) use transport::Transport;
use transport::{Input, send};

struct Environment {
    api_key: Option<String>,
    base_url: Option<String>,
    scratch_root: std::path::PathBuf,
    skill_install_eligible: bool,
}

async fn serve(paths: Arg0DispatchPaths, mut input: Input, env: Environment) -> Result<()> {
    let mut session = None;
    let result = requests(&paths, &mut session, &mut input, &env).await;
    if let Some(session) = session {
        session.close().await.context("shut down Codex threads")?;
    }
    result
}

async fn requests(
    paths: &Arg0DispatchPaths,
    session: &mut Option<harness::Session>,
    input: &mut Input,
    env: &Environment,
) -> Result<()> {
    let mut initialized = false;
    while let Some(line) = input.next_line().await? {
        let request = match serde_json::from_str(&line)? {
            JSONRPCMessage::Request(request) => request,
            // The turn may have completed before the interrupt arrived.
            JSONRPCMessage::Notification(n) if n.method == "interrupt" => continue,
            // A cancelled callback can finish concurrently with the terminal event.
            JSONRPCMessage::Response(_) => continue,
            _ => bail!("expected a request"),
        };
        let params = request.params.unwrap_or_default();
        let result =
            match (request.method.as_str(), session.as_ref()) {
                ("initialize", _) if !initialized => {
                    initialized = true;
                    Ok(json!({"protocol_version": 8, "codex_version": client_version_to_whole()}))
                }
                ("open", None) if initialized => harness::open(params, paths, env, input)
                    .await
                    .map(|opened| {
                        let result = json!({"thread_id": opened.thread_id});
                        *session = Some(opened);
                        result
                    }),
                ("prepare", Some(opened)) => opened.prepare().await,
                ("run", Some(opened)) => {
                    let result = harness::run_turn(opened, &request.id, params, input).await;
                    if result.is_err() {
                        // A failed exchange may have left pending events on this thread.
                        session
                            .take()
                            .unwrap()
                            .close()
                            .await
                            .context("shut down Codex threads")?;
                    }
                    result
                }
                ("close", _) if initialized => {
                    if let Some(opened) = session.take() {
                        opened.close().await.context("shut down Codex threads")?;
                    }
                    Ok(Value::Null)
                }
                _ => Err(anyhow::anyhow!("unexpected method {}", request.method)),
            };
        let reply = match result {
            Ok(result) => json!({"id": request.id, "result": result}),
            Err(error) => json!({"id": request.id, "error": {
                "code": -32000, "message": format!("{error:#}"),
                "data": error.downcast_ref::<events::RunFailure>().map(|failure| &failure.info)
            }}),
        };
        send(reply)?;
    }
    Ok(())
}
