use std::sync::Arc;

use anyhow::{Context, Result, bail, ensure};
use codex_core_api::{AbsolutePathBuf, CodexThread, EventMsg};
use codex_history::{InitialHistory, ResumedHistory, RolloutItem, latest_dynamic_tools};
use codex_protocol::protocol::{SessionMeta, ThreadMemoryMode, TokenUsage, TurnAbortReason};
use codex_thread_store::{
    AppendThreadItemsParams, CreateThreadParams, InMemoryThreadStore, StoredThreadHistory,
    ThreadPersistenceMetadata, ThreadStore,
};
use serde::{Deserialize, Serialize};

const STATE_VERSION: u32 = 1;

#[derive(Serialize, Deserialize)]
pub struct ConversationState {
    version: u32,
    #[serde(default)]
    codex_revision: String,
    #[serde(flatten)]
    pub(crate) history: StoredThreadHistory,
}

impl ConversationState {
    pub fn thread_usage(&self) -> Option<&TokenUsage> {
        self.history.items.iter().rev().find_map(|item| match item {
            RolloutItem::TokenUsageRecord(record) => Some(&record.thread_token_usage),
            _ => None,
        })
    }

    pub async fn capture(thread: &CodexThread, turn_id: Option<&str>) -> Result<Self> {
        thread
            .flush_rollout()
            .await
            .context("flush thread history")?;
        let history = thread
            .load_history(false)
            .await
            .context("read thread history")?;
        match turn_id {
            Some(id) => ensure!(
                resumable_turn(&history.items) == Some(id),
                "missing resumable turn {id} in history"
            ),
            None => ensure!(prepared(&history.items), "expected a prepared thread"),
        }
        Ok(Self {
            version: STATE_VERSION,
            codex_revision: crate::CODEX_REVISION.to_owned(),
            history,
        })
    }

    pub(crate) fn validate(&self) -> Result<(&SessionMeta, Option<&str>)> {
        ensure!(
            self.version == STATE_VERSION,
            "unsupported state version {}",
            self.version
        );
        let StoredThreadHistory {
            thread_id, items, ..
        } = &self.history;
        let Some(RolloutItem::SessionMeta(header)) = items.first() else {
            bail!("missing matching session metadata for thread {thread_id}");
        };
        ensure!(
            header.meta.id == *thread_id,
            "thread ID does not match session metadata"
        );
        let turn = resumable_turn(items);
        ensure!(
            prepared(items) || turn.is_some(),
            "state must end at a completed or interrupted turn"
        );
        Ok((&header.meta, turn))
    }

    pub async fn restore(self, store: &InMemoryThreadStore) -> Result<InitialHistory> {
        self.restore_with_tool_reset(store, false).await
    }

    pub(super) async fn restore_with_tool_reset(
        self,
        store: &InMemoryThreadStore,
        clear_tools: bool,
    ) -> Result<InitialHistory> {
        let (meta, _) = self.validate()?;
        let params = creation_params(meta)?;
        let StoredThreadHistory {
            thread_id,
            mut items,
            ..
        } = self.history;
        // Core falls back to the saved catalog when the current one is empty. Record
        // the explicit clear after the validated prefix, before Core can prewarm a request.
        if clear_tools && latest_dynamic_tools(&items).is_some_and(|tools| !tools.is_empty()) {
            items.push(RolloutItem::DynamicToolsUpdated {
                thread_id,
                tools: Vec::new(),
            });
        }
        // InMemoryThreadStore keeps a creation record for metadata writes, and a
        // rollout for replay. create_thread seeds the rollout with the session header.
        store.create_thread(params).await?;
        store
            .append_items(AppendThreadItemsParams {
                thread_id,
                items: items[1..].to_vec(),
            })
            .await?;
        Ok(InitialHistory::Resumed(ResumedHistory {
            conversation_id: thread_id,
            history: Arc::new(items),
            history_revision: None,
            rollout_path: None,
        }))
    }
}

fn prepared(items: &[RolloutItem]) -> bool {
    matches!(items, [RolloutItem::SessionMeta(_)])
}

fn resumable_turn(items: &[RolloutItem]) -> Option<&str> {
    for item in items.iter().rev() {
        match item {
            RolloutItem::EventMsg(EventMsg::TurnComplete(event)) if event.error.is_none() => {
                return Some(&event.turn_id);
            }
            RolloutItem::EventMsg(EventMsg::TurnAborted(event))
                if event.reason == TurnAbortReason::Interrupted && event.error.is_none() =>
            {
                return event.turn_id.as_deref();
            }
            RolloutItem::EventMsg(
                EventMsg::TurnStarted(_) | EventMsg::TurnAborted(_) | EventMsg::TurnComplete(_),
            ) => return None,
            _ => {}
        }
    }
    None
}

fn creation_params(meta: &SessionMeta) -> Result<CreateThreadParams> {
    let roots = meta
        .runtime_workspace_roots
        .as_ref()
        .map(|roots| {
            roots
                .iter()
                .map(AbsolutePathBuf::from_absolute_path)
                .collect::<Result<Vec<_>, _>>()
        })
        .transpose()?;
    Ok(CreateThreadParams {
        thread_id: meta.id,
        session_id: meta.session_id,
        originator: meta.originator.clone(),
        source: meta.source.clone(),
        thread_source: meta.thread_source.clone(),
        parent_thread_id: meta.parent_thread_id,
        forked_from_id: meta.forked_from_id,
        attached_thread: meta.attached_thread,
        creator_account_id: meta.creator_account_id.clone(),
        creator_user_id: meta.creator_user_id.clone(),
        extra_config: None,
        base_instructions: meta
            .base_instructions
            .clone()
            .context("missing base instructions")?,
        dynamic_tools: meta.dynamic_tools.clone().unwrap_or_default(),
        selected_capability_roots: meta.selected_capability_roots.clone(),
        multi_agent_version: meta.multi_agent_version,
        history_mode: meta.history_mode,
        history_base: meta.history_base,
        subagent_history_start_ordinal: meta.subagent_history_start_ordinal,
        initial_window_id: meta
            .context_window
            .as_ref()
            .context("missing context window")?
            .window_id
            .clone(),
        runtime_workspace_roots: roots,
        metadata: ThreadPersistenceMetadata {
            cwd: Some(meta.cwd.clone()),
            model_provider: meta
                .model_provider
                .clone()
                .context("missing model provider")?,
            memory_mode: if meta.memory_mode.as_deref() == Some("disabled") {
                ThreadMemoryMode::Disabled
            } else {
                ThreadMemoryMode::Enabled
            },
        },
    })
}
