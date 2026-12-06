//! Transfer a root turn only after Core has recorded the entire tool batch.
use super::*;
use codex_agent_graph_store::{AgentGraphStore, ThreadSpawnEdgeStatus};
use codex_history::{ResponseItemEnvelope, RolloutItem};
use codex_protocol::dynamic_tools::{DynamicToolCallOutputContentItem, DynamicToolResponse};
use codex_protocol::models::ResponseItem;
use codex_protocol::turn_input::SuspendTurnOutcome;
use codex_thread_store::StoredThreadHistory;
use tokio::sync::oneshot;

#[derive(Debug, Default)]
pub(super) struct Handoffs {
    pub names: HashSet<String>,
    pending: Mutex<Option<(String, oneshot::Sender<()>)>>,
}

impl Handoffs {
    pub fn new(names: HashSet<String>) -> Self {
        Self {
            names,
            ..Self::default()
        }
    }
}

impl ModelRequestContributor for Handoffs {
    fn budget_exhausted<'a>(&'a self, thread_id: &'a str) -> ExtensionFuture<'a, bool> {
        Box::pin(async move {
            let pending = self
                .pending
                .lock()
                .unwrap()
                .take_if(|(root, _)| root == thread_id);
            if let Some((_, ready)) = pending
                && ready.send(()).is_ok()
            {
                // Suspending the old turn cancels this request before transport.
                std::future::pending::<()>().await;
            }
            false
        })
    }

    fn request(&self, _: ModelRequestInput<'_>) -> Option<Box<dyn ModelResponseInterceptor>> {
        None
    }
}

pub(super) struct Transfer {
    pub name: String,
    pub ready: oneshot::Receiver<()>,
}

pub struct Resume {
    pub turn_id: String,
    pub history: StoredThreadHistory,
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
        if !self.handoffs.names.contains(&call.tool) {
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
            *self.handoffs.pending.lock().unwrap() = Some((self.thread_id.to_string(), send));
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
        Ok(Resume { turn_id, history })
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
