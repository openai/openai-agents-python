//! Transfer a root turn only after Core has recorded the entire tool batch.
use super::*;
use codex_agent_graph_store::{AgentGraphStore, ThreadSpawnEdgeStatus};
use codex_history::{CompactedItem, ResponseItemEnvelope, RetainedContext, RolloutItem};
use codex_protocol::dynamic_tools::{DynamicToolCallOutputContentItem, DynamicToolResponse};
use codex_protocol::models::ResponseItem;
use codex_protocol::turn_input::SuspendTurnOutcome;
use codex_thread_store::StoredThreadHistory;
use tokio::sync::oneshot;

pub(super) struct Transfer {
    pub name: String,
    pub ready: oneshot::Receiver<()>,
}

pub struct Resume {
    pub turn_id: String,
    pub history: StoredThreadHistory,
    pub remaining: Option<u64>,
    messages: Vec<ResponseItemEnvelope>,
    retained_context: Option<RetainedContext>,
}

impl Resume {
    pub fn into_history(mut self, messages_only: bool) -> StoredThreadHistory {
        if messages_only {
            // Use Core's replay checkpoint: preserve originals for audit without replaying their protocol.
            self.history
                .items
                .push(RolloutItem::Compacted(Box::new(CompactedItem {
                    message: String::new(),
                    replacement_history: Some(self.messages),
                    guardian_history: None,
                    retained_context: self.retained_context,
                    mcp_resource_origins: None,
                    window_number: None,
                    first_window_id: None,
                    previous_window_id: None,
                    window_id: None,
                    compaction_response_id: None,
                    latest_token_usage_record: None,
                    resume_metadata: None,
                })));
        }
        self.history
    }
}

impl Session {
    async fn has_children(&self) -> Result<bool> {
        Ok(!self
            .graph
            .list_thread_spawn_descendants(self.thread_id, Some(ThreadSpawnEdgeStatus::Open))
            .await?
            .is_empty())
    }

    pub(super) async fn select_handoff(
        &self,
        msg: &EventMsg,
        source: &CodexThread,
        events: Option<&TurnEvents>,
        transfer: &mut Option<Transfer>,
    ) -> Result<bool> {
        let EventMsg::DynamicToolCallRequest(call) = msg else {
            return Ok(false);
        };
        if !self.handoff_tools.contains(&call.tool) {
            return Ok(false);
        }
        if source.current_turn_id().await.as_ref() != Some(&call.turn_id) {
            return Ok(true);
        }
        let error = if events.is_none() {
            Some("Only the main agent can transfer the conversation.")
        } else if call.namespace.is_some() || call.arguments != json!({}) {
            Some("Call this handoff directly with no arguments.")
        } else if transfer.is_some() {
            Some("A handoff is already pending.")
        } else if self.has_children().await? {
            Some("Close native subagents before handing off.")
        } else {
            let (send, ready) = oneshot::channel();
            *self.requests.transfer.lock().unwrap() = Some(send);
            *transfer = Some(Transfer {
                name: call.tool.clone(),
                ready,
            });
            None
        };
        let response = DynamicToolResponse {
            success: error.is_none(),
            content_items: vec![DynamicToolCallOutputContentItem::InputText {
                text: error.unwrap_or("Transferring the conversation.").into(),
            }],
        };
        if let Some(events) = events {
            events.tool_started(call).await?;
            events.tool_response(&call.call_id, &response).await?;
        }
        source
            .submit(Op::DynamicToolResponse {
                id: call.call_id.clone(),
                response,
            })
            .await?;
        Ok(true)
    }

    pub(super) async fn suspend_handoff(&self, turn_id: String) -> Result<Resume> {
        ensure!(
            !self.has_children().await?,
            "Cannot transfer open native subagents"
        );
        self.thread.flush_rollout().await?;
        let mut history = self.thread.load_history(false).await?;
        let snapshot = self.thread.conversation_history_snapshot().await;
        let messages = snapshot
            .items()
            .filter_map(|item| {
                if !matches!(item, ResponseItem::Message { .. }) {
                    return None;
                }
                let mut row = ResponseItemEnvelope::new(item.clone());
                if !keep_message(&row) {
                    return None;
                }
                if let ResponseItem::Message {
                    role,
                    encrypted_content,
                    ..
                } = &mut row.item
                    && role == "assistant"
                {
                    // Only the visible assistant content belongs in the projected conversation.
                    *encrypted_content = None;
                }
                Some(row)
            })
            .collect();
        let retained_context = snapshot.retained_context().cloned();
        let outcome = self.thread.suspend_turn_and_shutdown().await?;
        ensure!(
            matches!(outcome, SuspendTurnOutcome::Suspended { turn_id: id } if id == turn_id),
            "Failed to suspend the handoff turn"
        );
        history.items.retain_mut(|item| {
            match item {
                RolloutItem::ResponseItem(response) => return keep_message(response),
                RolloutItem::Compacted(c) => {
                    if let Some(items) = &mut c.replacement_history {
                        items.retain(keep_message);
                    }
                }
                // Ask Core to render the new agent's instructions and full catalog.
                RolloutItem::WorldState(snapshot) => {
                    snapshot.state.remove("model");
                    snapshot.state.remove("top_level_tools");
                }
                _ => {}
            }
            true
        });
        Ok(Resume {
            turn_id,
            history,
            remaining: *self.requests.remaining.lock().unwrap(),
            messages,
            retained_context,
        })
    }
}

// Incremental model catalogs and base instructions live in the transcript.
// Match harness tags, never text written by the user or a tool.
fn keep_message(row: &ResponseItemEnvelope) -> bool {
    match &row.item {
        ResponseItem::AdditionalTools { role, .. } => role != "developer",
        ResponseItem::Message {
            role,
            internal_chat_message_metadata_passthrough: Some(meta),
            ..
        } if role == "developer" => !meta.content_item_kinds.as_ref().is_some_and(|kinds| {
            !kinds.is_empty()
                && kinds.iter().all(|kind| {
                    matches!(
                        kind.as_str(),
                        "model.base_instructions"
                            | "model.instructions"
                            | "model_switch.instructions"
                            | "tools.incremental_update"
                    )
                })
        }),
        _ => true,
    }
}
