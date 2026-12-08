use std::collections::{HashMap, HashSet};
use std::sync::Arc;

use anyhow::{Context, Result, bail, ensure};
use codex_agent_graph_store::{AgentGraphStore, ThreadSpawnEdgeStatus};
use codex_core::config::Config;
use codex_core_api::{AbsolutePathBuf, CodexThread, DynamicToolSpec, EventMsg, ThreadManager};
use codex_history::{InitialHistory, ResponseItemEnvelope, ResumedHistory, RolloutItem};
use codex_protocol::AgentPath;
use codex_protocol::dynamic_tools::{DynamicToolCallRequest, DynamicToolResponse};
use codex_protocol::items::TurnItem;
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
pub(crate) const EXPLICIT_SKILLS: &str = "agents_explicit_skills";

#[derive(Serialize, Deserialize)]
pub struct ConversationState {
    version: u32,
    #[serde(
        default,
        skip_serializing_if = "Option::is_none",
        rename = "sdk_recovery"
    )]
    recovery: Option<ToolRecovery>,
    #[serde(default)]
    codex_revision: String,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    children: Vec<StoredThreadHistory>,
    #[serde(flatten)]
    history: StoredThreadHistory,
}

#[derive(Serialize, Deserialize)]
struct ToolRecovery {
    version: u32,
    turn_id: String,
    calls: HashMap<String, RecoveredTool>,
}

#[derive(Serialize, Deserialize)]
struct RecoveredTool {
    name: String,
    arguments: serde_json::Value,
    output: Option<DynamicToolResponse>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    approval: Option<PendingApproval>,
}

#[derive(Serialize, Deserialize)]
struct PendingApproval {
    request: DynamicToolCallRequest,
    original_arguments: serde_json::Value,
    declaration: serde_json::Value,
}

impl ConversationState {
    pub fn pending_tool_call(&self, turn_id: &str, call_id: &str) -> Result<serde_json::Value> {
        use codex_protocol::dynamic_tools::DynamicToolSpec;
        use serde_json::{Value, json};

        ensure!(
            self.version == 10 && self.children.is_empty(),
            "invalid approval snapshot"
        );
        let recovery = self.recovery.as_ref().context("missing recovery")?;
        ensure!(
            recovery.version == 1 && recovery.turn_id == turn_id,
            "wrong approval turn"
        );
        let call = recovery
            .calls
            .get(call_id)
            .context("missing pending call")?;
        let pending = call.approval.as_ref().context("call is not pending")?;
        let request = &pending.request;
        ensure!(
            call.output.is_none()
                && request.call_id == call_id
                && request.turn_id == turn_id
                && request.namespace.is_none()
                && request.tool == call.name
                && request.arguments == call.arguments,
            "invalid pending request"
        );
        ensure!(
            matches!(self.history.items.last(), Some(RolloutItem::EventMsg(EventMsg::TurnAborted(e)))
            if e.turn_id.as_deref() == Some(turn_id) && e.reason == TurnAbortReason::Interrupted
                && e.error.is_none()),
            "invalid pending interruption"
        );
        let mut in_turn = false;
        let mut found = false;
        for item in &self.history.items {
            if let RolloutItem::EventMsg(EventMsg::TurnStarted(event)) = item {
                in_turn = event.turn_id == turn_id;
            }
            if !in_turn {
                continue;
            }
            if let RolloutItem::ResponseItem(row) = item {
                match &row.item {
                    ResponseItem::FunctionCall {
                        call_id: id,
                        name,
                        namespace,
                        arguments,
                        ..
                    } if id == call_id => {
                        ensure!(
                            !found
                                && name == &request.tool
                                && namespace.is_none()
                                && serde_json::from_str::<Value>(arguments)?
                                    == pending.original_arguments,
                            "pending request does not match native history"
                        );
                        found = true;
                    }
                    ResponseItem::FunctionCallOutput {
                        call_id: Some(id), ..
                    } if id == call_id => {
                        bail!("pending call already has a result");
                    }
                    _ => {}
                }
            }
        }
        ensure!(found, "missing original call");
        let catalog = codex_history::latest_dynamic_tools(&self.history.items)
            .context("missing original tools")?;
        let declared = catalog
            .iter()
            .find_map(|tool| match tool {
                DynamicToolSpec::Function(tool) if tool.name == request.tool => Some(tool),
                _ => None,
            })
            .context("missing original tool")?;
        ensure!(
            pending.declaration["name"] == declared.name
                && pending.declaration["parameters"] == declared.input_schema
                && pending.declaration["description"] == declared.description
                && pending.declaration["defer_loading"] == declared.defer_loading,
            "pending declaration does not match native history"
        );
        Ok(
            json!({"kind": "function_tool", "thread_id": self.history.thread_id,
            "turn_id": turn_id, "call_id": call_id, "details": request}),
        )
    }

    pub fn thread_usage(&self) -> Option<&TokenUsage> {
        self.history.items.iter().rev().find_map(|item| match item {
            RolloutItem::TokenUsageRecord(record) => Some(&record.thread_token_usage),
            _ => None,
        })
    }

    fn from_history(
        mut history: StoredThreadHistory,
        mut children: Vec<StoredThreadHistory>,
    ) -> Self {
        // The login belongs to the local runtime. Snapshots travel between hosts.
        for thread in std::iter::once(&mut history).chain(&mut children) {
            clear_login_identity(&mut thread.items);
        }
        Self {
            children,
            version: STATE_VERSION,
            recovery: None,
            codex_revision: env!("CODEX_REVISION").to_owned(),
            history,
        }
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
            None => ensure!(
                prepared(&history.items) || imported_prepared(&history.items),
                "expected a prepared thread"
            ),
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
        Ok(Self::from_history(history, children))
    }

    /// Save actual accepted input and calls as interrupted work, omitting unchecked answers.
    pub async fn capture_progress(thread: &CodexThread, turn_id: &str) -> Result<Self> {
        thread.flush_rollout().await?;
        let history = thread.load_history(false).await?;
        let mut state = Self::from_history(history, Vec::new());
        state.discard_output(turn_id)?;
        state
            .history
            .items
            .push(RolloutItem::EventMsg(EventMsg::TurnAborted(
                codex_protocol::protocol::TurnAbortedEvent {
                    root_turn_id: None,
                    turn_id: Some(turn_id.to_owned()),
                    reason: TurnAbortReason::Interrupted,
                    error: None,
                    started_at: None,
                    completed_at: None,
                    duration_ms: None,
                },
            )));
        Ok(state)
    }

    /// Exclude the root turn's assistant messages from both model replay and event history.
    /// Keep the terminal record so completed tool calls and outputs resume as settled work.
    pub fn discard_output(&mut self, turn_id: &str) -> Result<()> {
        let mut in_turn = false;
        self.history.items.retain_mut(|item| {
            if let RolloutItem::EventMsg(EventMsg::TurnStarted(event)) = item {
                in_turn = event.turn_id == turn_id;
            }
            if !in_turn {
                return true;
            }
            match item {
                RolloutItem::ResponseItem(row) => {
                    !matches!(&row.item, ResponseItem::Message { role, .. } if role == "assistant")
                }
                RolloutItem::EventMsg(EventMsg::AgentMessage(_)) => false,
                RolloutItem::EventMsg(EventMsg::ItemCompleted(event)) => {
                    !matches!(event.item, TurnItem::AgentMessage(_) | TurnItem::Plan(_))
                }
                RolloutItem::EventMsg(EventMsg::TurnComplete(event)) => {
                    event.last_agent_message = None;
                    true
                }
                RolloutItem::Compacted(c) => {
                    if let Some(history) = &mut c.replacement_history {
                        history.retain(|row| {
                            row.item.turn_id() != Some(turn_id)
                                || !matches!(&row.item, ResponseItem::Message { role, .. } if role == "assistant")
                        });
                    }
                    true
                }
                _ => true,
            }
        });
        ensure!(in_turn, "missing start of guarded turn");
        Ok(())
    }

    fn restore_tool_results(&mut self, recovery: ToolRecovery) -> Result<()> {
        use codex_protocol::models::{
            FunctionCallOutputBody, FunctionCallOutputContentItem, FunctionCallOutputPayload,
        };

        ensure!(recovery.version == 1, "unsupported tool recovery version");
        ensure!(
            self.children.is_empty(),
            "tool recovery excludes native children"
        );
        let terminal = self
            .history
            .items
            .pop()
            .context("missing recovery interruption")?;
        ensure!(
            matches!(&terminal, RolloutItem::EventMsg(EventMsg::TurnAborted(event))
                if event.turn_id.as_deref() == Some(recovery.turn_id.as_str())
                    && event.reason == TurnAbortReason::Interrupted && event.error.is_none()),
            "invalid recovery interruption"
        );
        let mut in_turn = false;
        let mut calls = Vec::new();
        let mut call_ids = HashSet::new();
        let mut outputs = HashSet::new();
        for item in &self.history.items {
            if let RolloutItem::EventMsg(EventMsg::TurnStarted(event)) = item {
                in_turn = event.turn_id == recovery.turn_id;
            }
            if !in_turn {
                continue;
            }
            if let RolloutItem::ResponseItem(row) = item {
                match &row.item {
                    ResponseItem::FunctionCall { call_id, name, .. } => {
                        ensure!(
                            call_ids.insert(call_id.clone()),
                            "duplicate recovered call ID"
                        );
                        calls.push((call_id.clone(), name.clone()));
                    }
                    ResponseItem::FunctionCallOutput {
                        call_id: Some(id), ..
                    } => {
                        outputs.insert(id.clone());
                    }
                    _ => {}
                }
            }
        }
        let mut receipts = recovery.calls;
        for (call_id, name) in calls {
            let Some(call) = receipts.remove(&call_id) else {
                continue;
            };
            ensure!(name == call.name, "missing matching recovered tool call");
            let result = call
                .output
                .context("tool outcome requires application reconciliation")?;
            if outputs.contains(&call_id) {
                continue;
            }
            let output = FunctionCallOutputPayload {
                body: FunctionCallOutputBody::ContentItems(
                    result
                        .content_items
                        .into_iter()
                        .map(FunctionCallOutputContentItem::from)
                        .collect(),
                ),
                success: Some(result.success),
            };
            self.history.items.push(RolloutItem::ResponseItem(
                ResponseItem::FunctionCallOutput {
                    id: None,
                    call_id: Some(call_id),
                    name: None,
                    namespace: None,
                    output,
                    internal_chat_message_metadata_passthrough: None,
                }
                .into(),
            ));
        }
        ensure!(receipts.is_empty(), "missing matching recovered tool call");
        self.history.items.push(terminal);
        Ok(())
    }

    pub async fn restore(
        mut self,
        store: &InMemoryThreadStore,
        graph: &AgentGraph,
        config: &Config,
        tools: &[DynamicToolSpec],
        role_instructions: &HashMap<String, Option<String>>,
    ) -> Result<InitialHistory> {
        ensure!(
            self.version == STATE_VERSION,
            "unsupported state version {}",
            self.version
        );
        if let Some(recovery) = self.recovery.take() {
            self.restore_tool_results(recovery)?;
        }
        ensure!(
            prepared(&self.history.items)
                || imported_prepared(&self.history.items)
                || resumable_turn(&self.history.items).is_some(),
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
            rebind_role_instructions(child, role_instructions);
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

// Role guidance comes from the current application, never a stored developer fragment.
fn rebind_role_instructions(
    history: &mut StoredThreadHistory,
    roles: &HashMap<String, Option<String>>,
) {
    let Some(RolloutItem::SessionMeta(header)) = history.items.first() else {
        return;
    };
    let Some(role) = header.meta.source.get_agent_role() else {
        return;
    };
    let Some(instructions) = roles.get(&role) else {
        return;
    };
    fn keep(message: &mut ResponseItemEnvelope) -> bool {
        let ResponseItem::Message {
            role,
            content,
            internal_chat_message_metadata_passthrough: Some(meta),
            ..
        } = &mut message.item
        else {
            return true;
        };
        let Some(kinds) = &mut meta.content_item_kinds else {
            return true;
        };
        if role != "developer" || kinds.len() != content.len() {
            return true;
        }
        for i in (0..content.len()).rev() {
            if kinds[i].as_str() == "generic.developer_instructions" {
                content.remove(i);
                kinds.remove(i);
                if let Some(metadata) = &mut meta.content_item_metadata
                    && i < metadata.len()
                {
                    metadata.remove(i);
                }
            }
        }
        !content.is_empty()
    }
    history.items.retain_mut(|item| {
        match item {
            RolloutItem::ResponseItem(message) => return keep(message),
            RolloutItem::Compacted(compacted) => {
                if let Some(history) = &mut compacted.replacement_history {
                    history.retain_mut(keep);
                }
            }
            _ => {}
        }
        true
    });
    if let Some(instructions) = instructions.as_ref().filter(|s| !s.is_empty()) {
        history.items.push(RolloutItem::ResponseItem(
            ResponseItem::Message {
                encrypted_content: None,
                status: None,
                id: None,
                role: "developer".into(),
                content: vec![ContentItem::InputText {
                    text: instructions.clone(),
                }],
                phase: None,
                internal_chat_message_metadata_passthrough: Some(
                    codex_protocol::models::InternalChatMessageMetadataPassthrough {
                        content_item_kinds: Some(vec![codex_protocol::models::ContentItemKind(
                            "generic.developer_instructions".into(),
                        )]),
                        content_item_metadata: Some(vec![
                            ContentItemMetadata::developer_instructions(false),
                        ]),
                        ..Default::default()
                    },
                ),
            }
            .into(),
        ));
    }
}

// A private single-root checkpoint from a model step or a live handoff.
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

fn clear_login_identity(items: &mut [RolloutItem]) {
    // Imported history can contain additional session metadata after the first header.
    for item in items {
        if let RolloutItem::SessionMeta(header) = item {
            header.meta.creator_account_id = None;
            header.meta.creator_user_id = None;
        }
    }
}

fn bind_history<'a>(
    history: &'a mut StoredThreadHistory,
    config: &Config,
    tools: &[DynamicToolSpec],
) -> Result<(&'a SessionMeta, &'a [RolloutItem])> {
    if needs_fresh_catalog(config, &history.items) {
        refresh_skill_catalog(&mut history.items);
    }
    // A suspended child reopens from its saved catalog. Use the current
    // declarations so its constraints match the handlers bound on resume.
    if codex_history::latest_dynamic_tools(&history.items).unwrap_or_default() != tools {
        history.items.push(RolloutItem::DynamicToolsUpdated {
            thread_id: history.thread_id,
            tools: tools.to_vec(),
        });
    }
    clear_login_identity(&mut history.items);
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

fn needs_fresh_catalog(config: &Config, items: &[RolloutItem]) -> bool {
    config
        .features
        .enabled(codex_core_api::Feature::SkipHostSkillDiscovery)
        || !config.include_skill_instructions
        || (config.cwd != config.codex_home && !config.bundled_skills_enabled())
        || config.config_layer_stack.layers_low_to_high().any(|layer| {
            layer
                .config
                .get("skills")
                .and_then(|s| s.get("config"))
                .is_some()
        })
        || items.iter().rev().any(|item| {
            matches!(
                item,
                RolloutItem::WorldState(snapshot) if snapshot.state.contains_key(EXPLICIT_SKILLS)
            )
        })
}

// Explicit skill files and virtual package IDs belong to one session. Remove
// stale catalog entries so Core renders the new selection, keeping prior user
// requests, expanded skill text and unrelated developer instructions intact.
fn refresh_skill_catalog(items: &mut Vec<RolloutItem>) {
    fn keep(message: &mut ResponseItemEnvelope) -> bool {
        let ResponseItem::Message {
            role,
            content,
            internal_chat_message_metadata_passthrough: Some(meta),
            ..
        } = &mut message.item
        else {
            return true;
        };
        let Some(kinds) = &mut meta.content_item_kinds else {
            return true;
        };
        if role != "developer" || kinds.len() != content.len() {
            return true;
        }
        for i in (0..content.len()).rev() {
            if matches!(
                kinds[i].as_str(),
                "host_skills.instructions" | "cloud_skills.instructions" | "skills.instructions"
            ) {
                content.remove(i);
                kinds.remove(i);
                if let Some(sources) = &mut meta.content_item_metadata
                    && i < sources.len()
                {
                    sources.remove(i);
                }
            }
        }
        !content.is_empty()
    }
    items.retain_mut(|item| {
        match item {
            RolloutItem::ResponseItem(message) => return keep(message),
            RolloutItem::Compacted(c) => {
                if let Some(history) = &mut c.replacement_history {
                    history.retain_mut(keep);
                }
            }
            RolloutItem::WorldState(snapshot) => {
                snapshot.state.remove(EXPLICIT_SKILLS);
                snapshot.state.remove("skills");
                snapshot.state.remove("host_skills");
                snapshot.state.remove("cloud_skills");
            }
            _ => {}
        }
        true
    });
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

// Core's injection API records initial context before the imported messages.
// This is a prepared conversation, never a partially executed historical turn.
fn imported_prepared(items: &[RolloutItem]) -> bool {
    let Some((RolloutItem::SessionMeta(_), tail)) = items.split_first() else {
        return false;
    };
    let Some(boundary) = tail
        .iter()
        .position(|r| matches!(r, RolloutItem::TurnContext(_)))
    else {
        return false;
    };
    if boundary == 0 || !matches!(tail[boundary - 1], RolloutItem::WorldState(_)) {
        return false;
    }
    if !tail[..boundary - 1].iter().all(|r| {
        matches!(r,
        RolloutItem::ResponseItem(row) if matches!(&row.item,
            ResponseItem::Message { role, .. } if role == "developer" || role == "user"))
    }) {
        return false;
    }
    let Some((RolloutItem::EventMsg(EventMsg::ThreadSettingsApplied(_)), messages)) =
        tail[boundary + 1..].split_first()
    else {
        return false;
    };
    !messages.is_empty()
        && messages.iter().all(|r| {
            matches!(r,
        RolloutItem::ResponseItem(row) if plain_import_message(&row.item))
        })
}

pub(crate) fn plain_import_message(item: &ResponseItem) -> bool {
    matches!(item, ResponseItem::Message {
        role, content, encrypted_content: None, ..
    } if (role == "user" || role == "assistant") && !content.is_empty()
        && content.iter().all(|c| matches!(c,
            ContentItem::InputText { .. } | ContentItem::OutputText { .. })))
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
        inherited_history_visibility: Default::default(),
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
