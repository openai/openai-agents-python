mod command;

use std::collections::HashMap;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};

use anyhow::Result;
use codex_app_server_protocol::RequestId;
use codex_core_api::{CodexThread, EventMsg, Op};
use codex_extension_api::{
    ContextContributor, ExtensionFuture, RenderedWorldStateFragment, WorldStateContributionInput,
    WorldStateSectionContribution,
};
use codex_protocol::ThreadId;
use codex_protocol::approvals::ExecApprovalKind;
use codex_protocol::models::input_text;
use codex_protocol::protocol::ReviewDecision;
use codex_protocol::request_permissions::{
    PermissionGrantScope, RequestPermissionProfile, RequestPermissionsResponse,
};
use serde_json::{Value, json};
use tokio::sync::oneshot;

use crate::{Output, events::TurnEvents, send};
pub use command::{CommandApproval, CommandReviewer};

// Scripts can discard nested tool results. A queued notice may miss the first
// request after compaction, so render it once when preparing the next step.
#[derive(Default)]
struct InvalidArguments(AtomicBool);

pub struct ToolFeedback;

impl ContextContributor for ToolFeedback {
    fn contribute_world_state<'a>(
        &'a self,
        input: WorldStateContributionInput<'a>,
    ) -> ExtensionFuture<'a, Vec<WorldStateSectionContribution>> {
        let pending = input.turn_store.get_or_init(InvalidArguments::default);
        Box::pin(async move {
            if !pending.0.load(Ordering::Relaxed) {
                return Vec::new();
            }
            vec![WorldStateSectionContribution::new("sdk_tool_validation", move |_| {
                if !pending.0.swap(false, Ordering::Relaxed) {
                    return (None, None);
                }
                // Only SDK-owned text belongs in developer context.
                (None, Some(RenderedWorldStateFragment::new(
                    "developer",
                    ("<tool_validation>", "</tool_validation>"),
                    input_text("Invalid tool arguments. At least one requested tool did not run. Check its parameter types and constraints."),
                )))
            }).without_full_context()]
        })
    }
}

enum Action {
    Tool { root: bool },
    ReviewedCommand(oneshot::Sender<ReviewDecision>),
    Command,
    Patch,
    Permissions(RequestPermissionProfile),
}

struct Pending {
    thread: Arc<CodexThread>,
    turn_id: String,
    id: String,
    action: Action,
}

pub struct Callbacks<'a> {
    run: &'a RequestId,
    output: &'a Output,
    sequence: u64,
    pending: HashMap<RequestId, Pending>,
}

impl<'a> Callbacks<'a> {
    pub fn new(run: &'a RequestId, output: &'a Output) -> Self {
        Self {
            run,
            output,
            sequence: 0,
            pending: HashMap::new(),
        }
    }

    pub async fn handle(
        &mut self,
        msg: &EventMsg,
        thread_id: ThreadId,
        thread: &Arc<CodexThread>,
        events: Option<&TurnEvents>,
        stopping: bool,
    ) -> Result<bool> {
        let (action, kind, call_id, turn_id, details) = match msg {
            EventMsg::DynamicToolCallRequest(call) => {
                if let Some(events) = events {
                    events.tool_started(call).await?;
                }
                (
                    Action::Tool {
                        root: events.is_some(),
                    },
                    "function_tool",
                    &call.call_id,
                    &call.turn_id,
                    json!(call),
                )
            }
            EventMsg::ExecApprovalRequest(e) => {
                // Only the prepared action carries launch authority. A legacy
                // command prompt cannot safely distinguish an escalated retry.
                if e.kind != ExecApprovalKind::WriteStdin && e.network_approval_context.is_none() {
                    thread
                        .submit(Op::ExecApproval {
                            id: e.effective_approval_id(),
                            turn_id: Some(e.turn_id.clone()),
                            decision: ReviewDecision::denied("Missing command permission scope"),
                        })
                        .await?;
                    return Ok(true);
                }
                (Action::Command, "command", &e.call_id, &e.turn_id, json!(e))
            }
            EventMsg::ApplyPatchApprovalRequest(e) => {
                (Action::Patch, "patch", &e.call_id, &e.turn_id, json!(e))
            }
            EventMsg::RequestPermissions(e) => (
                Action::Permissions(e.permissions.clone()),
                "permissions",
                &e.call_id,
                &e.turn_id,
                json!(e),
            ),
            _ => {
                match msg {
                    EventMsg::DynamicToolCallResponse(e) => {
                        self.cancel(thread, Some(&e.call_id)).await?
                    }
                    EventMsg::NetworkApprovalResolved { approval_id } => {
                        self.cancel(thread, Some(approval_id)).await?
                    }
                    EventMsg::TurnComplete(_)
                    | EventMsg::TurnAborted(_)
                    | EventMsg::ShutdownComplete => self.cancel(thread, None).await?,
                    _ => {}
                }
                return Ok(false);
            }
        };
        if stopping || thread.current_turn_id().await.as_ref() != Some(turn_id) {
            return Ok(true);
        }
        let id = match msg {
            EventMsg::ExecApprovalRequest(e) => e.effective_approval_id(),
            _ => call_id.clone(),
        };
        self.cancel(thread, Some(&id)).await?;
        self.request(
            Pending {
                thread: thread.clone(),
                id,
                turn_id: turn_id.clone(),
                action,
            },
            thread_id,
            kind,
            call_id,
            details,
        )
        .await?;
        Ok(true)
    }

    pub async fn command(
        &mut self,
        mut request: CommandApproval,
        thread: Arc<CodexThread>,
    ) -> Result<()> {
        let Some(turn_id) = thread.current_turn_id().await else {
            return Ok(());
        };
        if !request.belongs_to(&thread, &turn_id).await {
            return Ok(());
        }
        request.details["turn_id"] = json!(turn_id);
        self.request(
            Pending {
                thread,
                id: request.id,
                turn_id,
                action: Action::ReviewedCommand(request.reply),
            },
            request.thread_id,
            "command",
            &request.call_id,
            request.details,
        )
        .await
    }

    async fn request(
        &mut self,
        pending: Pending,
        thread_id: ThreadId,
        kind: &str,
        call_id: &str,
        details: Value,
    ) -> Result<()> {
        // Tool call IDs can repeat across threads and across turns.
        self.sequence += 1;
        let key = RequestId::String(format!("{}:{}", self.run, self.sequence));
        send(
            self.output,
            json!({"method": "callback/request", "id": key, "params": {
                "kind": kind, "thread_id": thread_id, "turn_id": pending.turn_id,
                "call_id": call_id, "details": details,
            }}),
        )
        .await?;
        self.pending.insert(key, pending);
        Ok(())
    }

    async fn cancel(&mut self, thread: &Arc<CodexThread>, id: Option<&str>) -> Result<()> {
        for (key, _) in self
            .pending
            .extract_if(|_, p| Arc::ptr_eq(thread, &p.thread) && id.is_none_or(|id| id == p.id))
        {
            send(
                self.output,
                json!({"method": "callback/cancel", "params": {"id": key}}),
            )
            .await?;
        }
        Ok(())
    }

    pub async fn respond(
        &mut self,
        key: RequestId,
        result: Value,
        events: &TurnEvents,
    ) -> Result<()> {
        let Some(Pending {
            thread,
            id,
            turn_id,
            action,
        }) = self.pending.remove(&key)
        else {
            return Ok(()); // Reply raced with cancellation.
        };
        if thread.current_turn_id().await.as_ref() != Some(&turn_id) {
            return Ok(());
        }
        let approved = result.as_bool() == Some(true);
        let decision = if approved {
            ReviewDecision::Approved
        } else {
            ReviewDecision::denied("Rejected by application")
        };
        let op = match action {
            Action::Tool { root } => {
                if result["invalidArguments"] == true
                    && (!root || events.is_nested_call(&id))
                    && let Some(pending) = thread
                        .current_turn_extension_data::<InvalidArguments>(&turn_id)
                        .await
                {
                    pending.0.store(true, Ordering::Relaxed);
                }
                let response = serde_json::from_value(result)?;
                if root {
                    events.tool_response(&id, &response).await?;
                }
                Op::DynamicToolResponse { id, response }
            }
            Action::ReviewedCommand(reply) => {
                let _ = reply.send(decision);
                return Ok(());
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
        };
        thread.submit(op).await?;
        Ok(())
    }
}
