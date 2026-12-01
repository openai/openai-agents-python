use std::collections::HashMap;
use std::sync::Arc;

use anyhow::{Result, bail, ensure};
use codex_app_server_protocol::RequestId;
use codex_core_api::{CodexThread, EventMsg, Op};
use codex_protocol::ThreadId;
use codex_protocol::protocol::ReviewDecision;
use codex_protocol::request_permissions::{
    PermissionGrantScope, RequestPermissionProfile, RequestPermissionsResponse,
};
use serde_json::{Value, json};

use super::{events::TurnEvents, send};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum EventKind {
    DynamicTool,
    ExecApproval,
    PatchApproval,
    Permissions,
    Interactive,
    Complete,
    Aborted,
    Other,
}

enum Action {
    Tool { root: bool },
    Command,
    Patch,
    Permissions(RequestPermissionProfile),
}

pub(super) struct Pending {
    thread: Arc<CodexThread>,
    turn_id: String,
    id: String,
    action: Action,
}

#[derive(Hash, Eq, PartialEq)]
enum Key {
    Protocol(RequestId),
    Native(String),
}

#[derive(Default)]
pub(super) struct Callbacks {
    sequence: u64,
    pending: HashMap<Key, Pending>,
}

impl Callbacks {
    // Parse the actual callback once, before projecting either wire. Never
    // serialize an SDK request or wait after taking its event from Core.
    pub(super) fn dispatch(
        &mut self,
        msg: &EventMsg,
        thread_id: ThreadId,
        thread: &Arc<CodexThread>,
        root: bool,
        protocol: Option<(&RequestId, &TurnEvents, bool)>,
    ) -> Result<EventKind> {
        let (kind, action, call_id, turn_id) = match msg {
            EventMsg::DynamicToolCallRequest(call) => (
                EventKind::DynamicTool,
                Action::Tool { root },
                &call.call_id,
                &call.turn_id,
            ),
            EventMsg::ExecApprovalRequest(e) => (
                EventKind::ExecApproval,
                Action::Command,
                &e.call_id,
                &e.turn_id,
            ),
            EventMsg::ApplyPatchApprovalRequest(e) => (
                EventKind::PatchApproval,
                Action::Patch,
                &e.call_id,
                &e.turn_id,
            ),
            EventMsg::RequestPermissions(e) => (
                EventKind::Permissions,
                Action::Permissions(e.permissions.clone()),
                &e.call_id,
                &e.turn_id,
            ),
            EventMsg::RequestUserInput(_) | EventMsg::ElicitationRequest(_) => {
                return Ok(EventKind::Interactive);
            }
            EventMsg::TurnComplete(_) => {
                self.cancel(thread, None)?;
                return Ok(EventKind::Complete);
            }
            EventMsg::TurnAborted(_) => {
                self.cancel(thread, None)?;
                return Ok(EventKind::Aborted);
            }
            _ => {
                match msg {
                    EventMsg::DynamicToolCallResponse(e) => {
                        self.cancel(thread, Some(&e.call_id))?
                    }
                    EventMsg::NetworkApprovalResolved { approval_id } => {
                        self.cancel(thread, Some(approval_id))?
                    }
                    EventMsg::ShutdownComplete => self.cancel(thread, None)?,
                    _ => {}
                }
                return Ok(EventKind::Other);
            }
        };
        if let Some((_, events, live)) = protocol {
            if root && let EventMsg::DynamicToolCallRequest(call) = msg {
                events.tool_started(call)?;
            }
            if !live {
                return Ok(kind);
            }
        }
        let id = match msg {
            EventMsg::ExecApprovalRequest(e) => e.effective_approval_id(),
            _ => call_id.clone(),
        };
        self.cancel(thread, Some(&id))?;
        let key = if let Some((run, _, _)) = protocol {
            let (name, details) = match msg {
                EventMsg::DynamicToolCallRequest(e) => ("function_tool", json!(e)),
                EventMsg::ExecApprovalRequest(e) => ("command", json!(e)),
                EventMsg::ApplyPatchApprovalRequest(e) => ("patch", json!(e)),
                EventMsg::RequestPermissions(e) => ("permissions", json!(e)),
                _ => unreachable!(),
            };
            self.sequence += 1;
            let key = RequestId::String(format!("{}:{}", run, self.sequence));
            send(json!({"method": "callback/request", "id": key, "params": {
                "kind": name, "thread_id": thread_id, "turn_id": turn_id,
                "call_id": call_id, "details": details,
            }}))?;
            Key::Protocol(key)
        } else {
            Key::Native(call_id.clone())
        };
        self.pending.insert(
            key,
            Pending {
                thread: thread.clone(),
                id,
                turn_id: turn_id.clone(),
                action,
            },
        );
        Ok(kind)
    }

    fn cancel(&mut self, thread: &Arc<CodexThread>, id: Option<&str>) -> Result<()> {
        for (key, _) in self
            .pending
            .extract_if(|_, p| Arc::ptr_eq(thread, &p.thread) && id.is_none_or(|id| id == p.id))
        {
            if let Key::Protocol(key) = key {
                send(json!({"method": "callback/cancel", "params": {"id": key}}))?;
            }
        }
        Ok(())
    }

    pub(super) fn protocol_reply(&mut self, key: RequestId) -> Option<Pending> {
        self.pending.remove(&Key::Protocol(key))
    }

    pub(super) fn native_reply(&mut self, op: &Op) -> Result<Pending> {
        let id = match op {
            Op::DynamicToolResponse { id, .. }
            | Op::ExecApproval { id, .. }
            | Op::PatchApproval { id, .. }
            | Op::RequestPermissionsResponse { id, .. } => id,
            _ => bail!("expected a callback reply"),
        };
        let key = Key::Native(id.clone());
        let Some(target) = self.pending.get(&key) else {
            bail!("no matching pending callback")
        };
        if !matches!(
            (&target.action, op),
            (Action::Tool { .. }, Op::DynamicToolResponse { .. })
                | (Action::Command, Op::ExecApproval { .. })
                | (Action::Patch, Op::PatchApproval { .. })
                | (
                    Action::Permissions(_),
                    Op::RequestPermissionsResponse { .. }
                )
        ) {
            bail!("unexpected callback reply")
        }
        Ok(self.pending.remove(&key).unwrap())
    }
}

impl Pending {
    async fn submit(
        self,
        build: impl FnOnce(String, String, Action) -> Result<Op>,
    ) -> Result<bool> {
        let Self {
            thread,
            id,
            turn_id,
            action,
        } = self;
        if thread.current_turn_id().await.as_ref() != Some(&turn_id) {
            return Ok(false);
        }
        thread.submit(build(id, turn_id, action)?).await?;
        Ok(true)
    }

    pub(super) async fn respond_native(self, mut op: Op) -> Result<()> {
        let sent = self
            .submit(|id, turn_id, _| {
                if let Op::ExecApproval {
                    id: target,
                    turn_id: turn,
                    ..
                } = &mut op
                {
                    *target = id;
                    *turn = Some(turn_id);
                }
                Ok(op)
            })
            .await?;
        ensure!(sent, "callback turn is no longer active");
        Ok(())
    }

    pub(super) async fn respond(self, result: Value, events: &TurnEvents) -> Result<()> {
        self.submit(|id, turn_id, action| {
            let approved = result.as_bool() == Some(true);
            let decision = if approved {
                ReviewDecision::Approved
            } else {
                ReviewDecision::denied("Rejected by application")
            };
            Ok(match action {
                Action::Tool { root } => {
                    let response = serde_json::from_value(result)?;
                    if root {
                        events.tool_response(&id, &response)?;
                    }
                    Op::DynamicToolResponse { id, response }
                }
                Action::Command => Op::ExecApproval {
                    id,
                    turn_id: Some(turn_id),
                    decision,
                },
                Action::Patch => Op::PatchApproval { id, decision },
                Action::Permissions(permissions) => Op::RequestPermissionsResponse {
                    id,
                    response: RequestPermissionsResponse {
                        permissions: if approved {
                            permissions
                        } else {
                            Default::default()
                        },
                        scope: PermissionGrantScope::Turn,
                        strict_auto_review: false,
                    },
                },
            })
        })
        .await
        .map(|_| ())
    }
}
