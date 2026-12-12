//! Route command launches through Core's per-attempt review boundary. An
//! ordinary user approval can also authorize an unsandboxed retry. A reviewed
//! decision covers only the prepared action, so a wider retry asks again.

use std::sync::Arc;
use std::time::{SystemTime, UNIX_EPOCH};

use codex_core_api::{AskForApproval, CodexThread, Config};
use codex_extension_api::{
    ApprovalDecision, ApprovalDecisionInput, ApprovalReviewContributor, ExtensionFuture,
};
use codex_guardian_reviewer::routes_approval_policy_to_guardian;
use codex_protocol::ThreadId;
use codex_protocol::models::{PermissionProfile, SandboxPermissions};
use codex_protocol::openai_models::GuardianScope;
use codex_protocol::protocol::ReviewDecision;
use codex_shell_command::parse_command::parse_command;
use serde_json::{Value, json};
use tokio::sync::{mpsc, oneshot};

pub struct CommandReviewer {
    external: bool,
    requests: mpsc::Sender<CommandApproval>,
}

// A queued action may outlive its turn, even when a new turn reuses the call ID.
struct CommandTurn;

pub struct CommandApproval {
    pub thread_id: ThreadId,
    pub(super) id: String,
    pub(super) call_id: String,
    pub(super) details: Value,
    pub(super) reply: oneshot::Sender<ReviewDecision>,
    turn: Arc<CommandTurn>,
}

impl CommandApproval {
    pub(super) async fn belongs_to(&self, thread: &CodexThread, turn_id: &str) -> bool {
        thread
            .current_turn_extension_data::<CommandTurn>(turn_id)
            .await
            .is_some_and(|turn| Arc::ptr_eq(&self.turn, &turn))
    }
}

impl CommandReviewer {
    pub fn channel(external: bool) -> (Self, mpsc::Receiver<CommandApproval>) {
        let (requests, receiver) = mpsc::channel(1);
        (Self { external, requests }, receiver)
    }

    fn prepare(
        &self,
        input: &ApprovalDecisionInput<'_>,
        reply: oneshot::Sender<ReviewDecision>,
    ) -> Option<CommandApproval> {
        let action = input.action;
        let call_id = input.tool_call_id?;
        let environment = input.permissions?.environment_id.as_deref()?;
        let permissions: SandboxPermissions =
            serde_json::from_value(action["sandbox_permissions"].clone()).ok()?;
        let additional = action.get("additional_permissions");
        if input.approval_policy == AskForApproval::Never
            || action["environment_id"] != environment
            || !action["cwd"].is_string()
            || permissions.uses_additional_permissions() != additional.is_some()
            || additional.is_some_and(|profile| !profile.is_object())
        {
            return None;
        }
        // The SDK starts each executor with workspace-write unless the
        // executor owns its isolation. Escalation must retain denied reads.
        let config = input.turn_store.get::<Config>()?;
        let profile = config.permissions.effective_permission_profile();
        let sandbox = if self.external {
            "external"
        } else if !matches!(profile, PermissionProfile::Managed { .. }) {
            return None;
        } else {
            let policy = profile.file_system_sandbox_policy();
            match permissions {
                SandboxPermissions::RequireEscalated if policy.has_denied_read_restrictions() => {
                    "escalated-with-restrictions"
                }
                SandboxPermissions::RequireEscalated => "none",
                _ if policy.has_full_disk_write_access() => return None,
                SandboxPermissions::UseDefault => "workspace-write",
                SandboxPermissions::WithAdditionalPermissions => {
                    "workspace-write-with-additional-permissions"
                }
            }
        };
        let command: Vec<String> = serde_json::from_value(action["command"].clone()).ok()?;
        let mut details = json!({
            "kind": "command", "call_id": call_id, "environmentId": environment,
            "approval_id": input.approval_id,
            "available_decisions": [ReviewDecision::Approved, ReviewDecision::Abort],
            "command": command, "cwd": action["cwd"], "parsed_cmd": parse_command(&command),
            "started_at_ms": SystemTime::now().duration_since(UNIX_EPOCH).ok()?.as_millis(),
            "sandbox_permissions": permissions, "effective_sandbox": sandbox,
        });
        if let Some(reason) = action.get("justification") {
            details["reason"] = reason.clone();
        }
        if let Some(additional) = additional {
            details["additional_permissions"] = additional.clone();
        }
        Some(CommandApproval {
            thread_id: input.thread_id,
            id: input.approval_id.to_owned(),
            call_id: call_id.to_owned(),
            details,
            reply,
            turn: input.turn_store.get_or_init(|| CommandTurn),
        })
    }
}

impl ApprovalReviewContributor for CommandReviewer {
    fn decide<'a>(
        &'a self,
        input: &'a ApprovalDecisionInput<'_>,
    ) -> ExtensionFuture<'a, Option<ApprovalDecision>> {
        Box::pin(async move {
            if input.category != GuardianScope::Shell
                || input.action["tool"] != "exec_command"
                || input.require_guardian
                || routes_approval_policy_to_guardian(
                    input.approval_policy,
                    input.approvals_reviewer,
                )
            {
                return None;
            }
            let (reply, decision) = oneshot::channel();
            let Some(request) = self.prepare(input, reply) else {
                return Some(ApprovalDecision::Reviewed(ReviewDecision::denied(
                    "Missing command permission scope",
                )));
            };
            // Dropping the request on disconnect also closes its reply channel.
            let _ = self.requests.send(request).await;
            Some(ApprovalDecision::Reviewed(
                decision.await.unwrap_or(ReviewDecision::Abort),
            ))
        })
    }
}
