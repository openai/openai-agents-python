use std::collections::{HashMap, HashSet};
use std::sync::Arc;

use anyhow::{Context, Result, bail, ensure};
use codex_agent_graph_store::{AgentGraphStore, ThreadSpawnEdgeStatus};
use codex_core::config::Config;
use codex_core_api::{AbsolutePathBuf, CodexThread, DynamicToolSpec, EventMsg, ThreadManager};
use codex_history::{InitialHistory, ResponseItemEnvelope, ResumedHistory, RolloutItem};
use codex_protocol::AgentPath;
use codex_protocol::models::{ContentItem, ContentItemMetadata, ResponseItem};
use codex_protocol::protocol::{
    MultiAgentVersion, SKILLS_INSTRUCTIONS_CLOSE_TAG, SKILLS_INSTRUCTIONS_OPEN_TAG, SessionMeta,
    ThreadMemoryMode, TokenUsage, TurnAbortReason,
};
use codex_skills::system_cache_root_dir;
use codex_thread_store::{
    AppendThreadItemsParams, CreateThreadParams, InMemoryThreadStore, LoadThreadHistoryParams,
    StoredThreadHistory, ThreadMetadataPatch, ThreadPersistenceMetadata, ThreadStore,
    UpdateThreadMetadataParams,
};
use serde::{Deserialize, Serialize};

use crate::graph::AgentGraph;

const STATE_VERSION: u32 = 1;

#[derive(Serialize, Deserialize)]
pub struct ConversationState {
    version: u32,
    #[serde(default)]
    codex_revision: String,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    children: Vec<StoredThreadHistory>,
    #[serde(flatten)]
    history: StoredThreadHistory,
}

impl ConversationState {
    pub fn import_history(mut self, turns: Vec<Vec<ResponseItem>>) -> Result<Self> {
        ensure!(
            prepared(&self.history.items) && self.children.is_empty(),
            "expected a fresh prepared thread"
        );
        // Python validates complete turns and call/result links at the SQLite boundary.
        // This bridge only converts those records to the pinned native history types.
        for (index, items) in turns.into_iter().enumerate() {
            let turn_id = format!("sqlite-import-{index}");
            self.history
                .items
                .push(serde_json::from_value(serde_json::json!({
                    "type": "event_msg", "payload": {
                        "type": "task_started", "turn_id": turn_id,
                        "model_context_window": null
                    }
                }))?);
            for mut item in items {
                item.set_turn_id_if_missing(&turn_id);
                self.history
                    .items
                    .push(RolloutItem::ResponseItem(item.into()));
            }
            // These synthetic markers describe imported history, not execution.
            self.history
                .items
                .push(serde_json::from_value(serde_json::json!({
                    "type": "event_msg", "payload": {
                        "type": "task_complete", "turn_id": turn_id,
                        "last_agent_message": null
                    }
                }))?);
        }
        Ok(self)
    }

    pub fn thread_usage(&self) -> Option<&TokenUsage> {
        self.history.items.iter().rev().find_map(|item| match item {
            RolloutItem::TokenUsageRecord(record) => Some(&record.thread_token_usage),
            _ => None,
        })
    }

    pub async fn capture(
        thread: &CodexThread,
        turn_id: Option<&str>,
        manager: &ThreadManager,
        graph: &AgentGraph,
    ) -> Result<Self> {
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
        // A suspended child still owns a stored history. Closed branches are
        // no longer addressable and must not reappear on resume.
        let mut children = Vec::new();
        for thread_id in graph
            .list_thread_spawn_descendants(history.thread_id, Some(ThreadSpawnEdgeStatus::Open))
            .await?
        {
            if let Ok(child) = manager.get_thread(thread_id).await {
                child.flush_rollout().await.context("flush child history")?;
            }
            children.push(
                manager
                    .thread_store()
                    .load_history(LoadThreadHistoryParams {
                        thread_id,
                        include_archived: false,
                    })
                    .await
                    .context("read child history")?,
            );
        }
        Ok(Self {
            children,
            version: STATE_VERSION,
            codex_revision: env!("CODEX_REVISION").to_owned(),
            history,
        })
    }

    pub async fn restore(
        mut self,
        store: &InMemoryThreadStore,
        graph: &AgentGraph,
        config: &Config,
        tools: &[DynamicToolSpec],
    ) -> Result<InitialHistory> {
        ensure!(
            self.version == STATE_VERSION,
            "unsupported state version {}",
            self.version
        );
        ensure!(
            prepared(&self.history.items) || resumable_turn(&self.history.items).is_some(),
            "state must end at a completed or interrupted turn"
        );
        let (root, items) = bind_history(&mut self.history, config, tools)?;
        ensure!(
            self.children.is_empty() || root.multi_agent_version == Some(MultiAgentVersion::V2),
            "child histories require a V2 root"
        );
        seed(store, root, items, config).await?;
        // The snapshot is in parent-before-child order. Check the identities
        // before Codex can reserve any names or open any of these threads.
        let mut paths = HashMap::from([(root.id, AgentPath::root())]);
        let mut names = HashSet::new();
        for child in &mut self.children {
            let (meta, items) = bind_history(child, config, tools)?;
            let parent = meta
                .source
                .parent_thread_id()
                .context("missing child parent")?;
            let path = meta.source.get_agent_path().context("missing child name")?;
            let parent_path = paths.get(&parent).context("unknown child parent")?;
            ensure!(
                meta.multi_agent_version == Some(MultiAgentVersion::V2)
                    && meta.session_id == root.session_id
                    && meta.parent_thread_id.is_none_or(|id| id == parent)
                    && meta
                        .agent_path
                        .as_deref()
                        .is_none_or(|p| p == path.as_str())
                    && path.as_str().rsplit_once('/').map(|(prefix, _)| prefix)
                        == Some(parent_path.as_str()),
                "invalid child ancestry"
            );
            ensure!(
                names.insert(path.clone()) && paths.insert(meta.id, path).is_none(),
                "duplicate child identity"
            );
            seed(store, meta, items, config).await?;
            // Codex reads the provider from the metadata index on lazy resume.
            // Bind it to the current worker, never to the saved header.
            store
                .update_thread_metadata(UpdateThreadMetadataParams {
                    thread_id: meta.id,
                    include_archived: false,
                    patch: ThreadMetadataPatch {
                        model_provider: Some(config.model_provider_id.clone()),
                        ..Default::default()
                    },
                })
                .await?;
            graph
                .upsert_thread_spawn_edge(parent, meta.id, ThreadSpawnEdgeStatus::Open)
                .await?;
        }
        Ok(InitialHistory::Resumed(ResumedHistory {
            conversation_id: self.history.thread_id,
            history: Arc::new(self.history.items),
            history_revision: None,
            rollout_path: None,
        }))
    }
}

// A private, single-root checkpoint for the step experiment only.
pub(crate) async fn restore_step(
    mut history: StoredThreadHistory,
    store: &InMemoryThreadStore,
    config: &Config,
    tools: &[DynamicToolSpec],
) -> Result<InitialHistory> {
    let (meta, items) = bind_history(&mut history, config, tools)?;
    seed(store, meta, items, config).await?;
    Ok(InitialHistory::Resumed(ResumedHistory {
        conversation_id: history.thread_id,
        history: Arc::new(history.items),
        history_revision: None,
        rollout_path: None,
    }))
}

fn bind_history<'a>(
    history: &'a mut StoredThreadHistory,
    config: &Config,
    tools: &[DynamicToolSpec],
) -> Result<(&'a SessionMeta, &'a [RolloutItem])> {
    // A suspended child reopens from its saved catalog. Use the current
    // declarations so its constraints match the handlers bound on resume.
    if codex_history::latest_dynamic_tools(&history.items).unwrap_or_default() != tools {
        history.items.push(RolloutItem::DynamicToolsUpdated {
            thread_id: history.thread_id,
            tools: tools.to_vec(),
        });
    }
    let Some((RolloutItem::SessionMeta(header), items)) = history.items.split_first_mut() else {
        bail!(
            "missing matching session metadata for thread {}",
            history.thread_id
        );
    };
    ensure!(
        header.meta.id == history.thread_id,
        "thread ID does not match session metadata"
    );
    // Replay and the store must agree on the current host context. For a
    // sandbox this is a scratch directory. Remote paths and permissions
    // come from the live environment selection inherited by the child.
    header.meta.cwd = config.cwd.to_path_buf();
    header.meta.runtime_workspace_roots = Some(
        config
            .workspace_roots
            .iter()
            .map(AbsolutePathBuf::to_path_buf)
            .collect(),
    );
    header.meta.model_provider = Some(config.model_provider_id.clone());
    if config.bundled_skills_enabled() {
        rebind_bundled_skills(items, config);
    }
    Ok((&header.meta, items))
}

// alpha.4 rendered the temporary Codex home in the host skill roots table.
// Core requires both the retained developer fragment and its comparison snapshot
// to match. Change only that alias and let discovery report any real catalog edits.
fn rebind_bundled_skills(items: &mut [RolloutItem], config: &Config) {
    let mut history = items.iter_mut().rev();
    let Some(RolloutItem::WorldState(snapshot)) = history.find(|item| match item {
        RolloutItem::WorldState(s) => s.full || s.state.contains_key("host_skills"),
        RolloutItem::Compacted(_) => true,
        _ => false,
    }) else {
        return;
    };
    let Some(serde_json::Value::String(body)) = snapshot
        .state
        .get_mut("host_skills")
        .and_then(|section| section.get_mut("body"))
    else {
        return;
    };
    let Some(old) = legacy_bundle_root(body) else {
        return;
    };
    let mut retained = None;
    for item in history {
        match item {
            RolloutItem::ResponseItem(message) => retained = host_skill_text(message),
            RolloutItem::Compacted(compacted) => {
                retained = compacted
                    .replacement_history
                    .as_mut()
                    .and_then(|items| items.iter_mut().rev().find_map(host_skill_text));
                break;
            }
            _ => continue,
        }
        if retained.is_some() {
            break;
        }
    }
    let Some(text) = retained else { return };
    if text
        .strip_prefix(SKILLS_INSTRUCTIONS_OPEN_TAG)
        .and_then(|s| s.strip_suffix(SKILLS_INSTRUCTIONS_CLOSE_TAG))
        != Some(body.as_str())
    {
        return;
    }
    // Never resolve a path supplied by saved history.
    let Ok(current) = system_cache_root_dir(&config.codex_home)
        .canonicalize()
        .and_then(AbsolutePathBuf::from_absolute_path)
    else {
        return;
    };
    let current = current.to_string_lossy().replace('\\', "/");
    *body = body.replacen(&format!("= `{old}`"), &format!("= `{current}`"), 1);
    *text = format!("{SKILLS_INSTRUCTIONS_OPEN_TAG}{body}{SKILLS_INSTRUCTIONS_CLOSE_TAG}");
}

fn legacy_bundle_root(body: &str) -> Option<&str> {
    let (_, roots) = body.split_once("\n### Skill roots\n")?;
    roots
        .lines()
        .take_while(|line| line.starts_with("- `r"))
        .find_map(|line| {
            let (_, value) = line.split_once("` = `")?;
            let path = value.strip_suffix('`')?;
            let (_, suffix) = path.strip_suffix("/skills/.system")?.rsplit_once("/.tmp")?;
            (suffix.len() == 6 && suffix.bytes().all(|b| b.is_ascii_alphanumeric())).then_some(path)
        })
}

fn host_skill_text(message: &mut ResponseItemEnvelope) -> Option<&mut String> {
    let ResponseItem::Message {
        role,
        content,
        internal_chat_message_metadata_passthrough: Some(metadata),
        ..
    } = &mut message.item
    else {
        return None;
    };
    let index = metadata
        .content_item_kinds
        .as_ref()?
        .iter()
        .position(|kind| kind.as_str() == "host_skills.instructions")?;
    if role != "developer"
        || metadata.content_item_metadata.as_ref()?.get(index)? != &ContentItemMetadata::skills()
    {
        return None;
    }
    match content.get_mut(index)? {
        ContentItem::InputText { text } => Some(text),
        _ => None,
    }
}

async fn seed(
    store: &InMemoryThreadStore,
    meta: &SessionMeta,
    items: &[RolloutItem],
    config: &Config,
) -> Result<()> {
    // create_thread also seeds the rollout with its session header.
    store.create_thread(creation_params(meta, config)?).await?;
    store
        .append_items(AppendThreadItemsParams {
            thread_id: meta.id,
            items: items.to_vec(),
        })
        .await?;
    Ok(())
}

fn prepared(items: &[RolloutItem]) -> bool {
    matches!(items, [RolloutItem::SessionMeta(_)])
}

fn resumable_turn(items: &[RolloutItem]) -> Option<&str> {
    for item in items.iter().rev() {
        match item {
            RolloutItem::EventMsg(EventMsg::TurnComplete(event))
                if event.error.as_ref().is_none_or(|err| {
                    matches!(
                        err.codex_error_info,
                        Some(codex_protocol::protocol::CodexErrorInfo::CyberPolicy)
                    )
                }) =>
            {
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

fn creation_params(meta: &SessionMeta, config: &Config) -> Result<CreateThreadParams> {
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
        runtime_workspace_roots: Some(config.workspace_roots.clone()),
        metadata: ThreadPersistenceMetadata {
            cwd: Some(config.cwd.to_path_buf()),
            model_provider: config.model_provider_id.clone(),
            memory_mode: if meta.memory_mode.as_deref() == Some("disabled") {
                ThreadMemoryMode::Disabled
            } else {
                ThreadMemoryMode::Enabled
            },
        },
    })
}
