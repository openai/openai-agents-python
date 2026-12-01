//! Private snapshots of the in-memory Core rollout at a matched turn boundary.
use std::sync::Arc;

use codex_core::config::Config;
use codex_core_api::{AbsolutePathBuf, CodexThread, ThreadManager};
use codex_features::Feature;
use codex_history::{InitialHistory, ResponseItemEnvelope, ResumedHistory, RolloutItem};
use codex_hooks::{
    HookListOutcome, HooksConfig, hook_states_from_stack, list_hooks, plugin_hook_declarations,
};
use codex_protocol::items::{TurnItem, parse_hook_prompt_message};
use codex_protocol::models::{
    ContentItem, ContentItemKind, ContentItemMetadata, ContentItemProvenance,
    InternalChatMessageMetadataPassthrough, ResponseItem, input_text,
};
use codex_protocol::openai_models::TruncationPolicyConfig;
use codex_protocol::protocol::{
    EventMsg, HookEventName, MultiAgentVersion, SessionMeta, ThreadMemoryMode, TokenUsage,
    TokenUsageInfo, TurnAbortReason,
};
use codex_thread_store::{
    AppendThreadItemsParams, CreateThreadParams, InMemoryThreadStore, StoredThreadHistory,
    ThreadPersistenceMetadata, ThreadStore,
};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use serde_json::value::{RawValue, to_raw_value};
use sha2::{Digest, Sha256};

use crate::NativeResult;

const VERSION: u32 = 1;
const LIVE_V1_REVISION: &str = "3d86e43b075adeba2193ec5c22ac92f55afd82e6";
fn invalid() -> String {
    "Invalid saved Codex thread state.".to_owned()
}

#[derive(Serialize, Deserialize)]
pub(crate) struct Snapshot {
    version: u32,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    codex_revision: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    truncation_policy: Option<TruncationPolicyConfig>,
    #[serde(flatten)]
    history: StoredThreadHistory,
    #[serde(skip)]
    original: String,
    #[serde(skip)]
    live: bool,
}

// Core reopens the history in its store, so the store must contain the live projection.
// Retain the original bytes only for export, including fields Core deliberately ignores on read.
pub(crate) struct SavedPrefix {
    original: String,
    len: usize,
    digest: [u8; 32],
}

fn digest(items: &[RolloutItem]) -> NativeResult<[u8; 32]> {
    let mut hash = Sha256::new();
    serde_json::to_writer(&mut hash, items).map_err(|_| invalid())?;
    Ok(hash.finalize().into())
}

impl SavedPrefix {
    fn export(
        &self,
        current: &StoredThreadHistory,
        policy: Option<TruncationPolicyConfig>,
    ) -> NativeResult<Option<String>> {
        let Some(prefix) = current.items.get(..self.len) else {
            return Ok(None);
        };
        if digest(prefix)? != self.digest {
            return Ok(None);
        }
        #[derive(Deserialize, Serialize)]
        struct Rollout {
            version: u32,
            #[serde(default, skip_serializing_if = "Option::is_none")]
            truncation_policy: Option<TruncationPolicyConfig>,
            thread_id: codex_protocol::ThreadId,
            items: Vec<Box<RawValue>>,
        }
        let mut saved: Rollout = serde_json::from_str(&self.original).map_err(|_| invalid())?;
        if saved.thread_id != current.thread_id {
            return Ok(None);
        }
        saved.truncation_policy = policy;
        for item in &current.items[self.len..] {
            saved.items.push(to_raw_value(item).map_err(|_| invalid())?);
        }
        serde_json::to_string(&saved)
            .map(Some)
            .map_err(|_| invalid())
    }
}

pub(crate) fn has_session_start(list: HookListOutcome) -> bool {
    list.hooks
        .iter()
        .any(|hook| hook.enabled && hook.event_name == HookEventName::SessionStart)
}

// Core derives the SessionStart source from the initial history. Use ordinary SDK replay
// when an enabled handler could observe a different source or retain its previous context.
pub(crate) async fn allows_snapshot(
    manager: &ThreadManager,
    config: &Config,
) -> NativeResult<bool> {
    if !config.features.enabled(Feature::CodexHooks) {
        return Ok(true);
    }
    let plugins = manager
        .plugins_manager()
        .plugins_for_config(&config.plugins_config_input())
        .await;
    let sources = plugins.effective_plugin_hook_sources();
    let stack = config.config_layer_stack.clone();
    let bypass_hook_trust = config.bypass_hook_trust;
    tokio::task::spawn_blocking(move || {
        // Listing plugin hooks can persist a trust decision before the hook runs.
        // Read only their declarations and explicit enablement for replay selection.
        if !sources.is_empty()
            && !stack
                .requirements()
                .allow_managed_hooks_only
                .as_ref()
                .is_some_and(|r| r.value)
        {
            let states = hook_states_from_stack(Some(&stack));
            if plugin_hook_declarations(&sources).iter().any(|hook| {
                hook.event_name == HookEventName::SessionStart
                    && states.get(&hook.key).and_then(|state| state.enabled) != Some(false)
            }) {
                return false;
            }
        }
        !has_session_start(list_hooks(HooksConfig {
            feature_enabled: true,
            bypass_hook_trust,
            config_layer_stack: Some(stack),
            ..Default::default()
        }))
    })
    .await
    .map_err(|_| "Unable to check Codex session hooks.".to_owned())
}

// Remove the payload before forwarding settings to any configuration or tracing code.
// The null placeholder still selects the private in-memory store for this attempt.
pub(crate) fn take(settings: &mut Value) -> NativeResult<Option<Snapshot>> {
    let live = settings.get("_live_session");
    if live.is_some_and(|value| !value.is_object()) {
        return Err(invalid());
    }
    let live = live.is_some();
    if live && settings.get("_thread_state").is_none() {
        settings["_thread_state"] = Value::Null;
    }
    let Some(value) = settings.get_mut("_thread_state") else {
        return Ok(None);
    };
    let value = value.take();
    if value.is_null() {
        return Ok(None);
    }
    let original = match value {
        Value::String(original) => original,
        Value::Object(_) if live => serde_json::to_string(&value).map_err(|_| invalid())?,
        _ => return Err(invalid()),
    };
    let mut snapshot: Snapshot = serde_json::from_str(&original).map_err(|_| invalid())?;
    if live {
        match snapshot.codex_revision.as_deref() {
            Some(crate::CODEX_REVISION | LIVE_V1_REVISION) => {}
            None if snapshot.truncation_policy.is_none() => {
                // The first v1 writer omitted the field. An explicit null was never a producer.
                let fields: std::collections::BTreeMap<String, serde::de::IgnoredAny> =
                    serde_json::from_str(&original).map_err(|_| invalid())?;
                if fields.contains_key("codex_revision") {
                    return Err(invalid());
                }
            }
            _ => return Err(invalid()),
        }
        snapshot.live_boundary()?;
        snapshot.rebind_live()?;
    } else {
        snapshot.boundary()?;
        // A live history can contain private context or a prior tool catalog.
        // The ordinary reader must rebuild from its paired SDK transcript instead.
        if snapshot.codex_revision.is_some() || snapshot.requires_sdk_replay() {
            return Ok(None);
        }
    }
    snapshot.original = original;
    snapshot.live = live;
    Ok(Some(snapshot))
}

pub(crate) async fn capture(
    thread: &CodexThread,
    turn_id: &str,
    prefix: Option<&SavedPrefix>,
    policy: TruncationPolicyConfig,
) -> NativeResult<Option<String>> {
    let mut snapshot = read(thread).await?;
    snapshot.truncation_policy = Some(policy);
    snapshot.for_sdk(turn_id, prefix)
}

async fn read(thread: &CodexThread) -> NativeResult<Snapshot> {
    thread.flush_rollout().await.map_err(|_| invalid())?;
    Ok(Snapshot {
        version: VERSION,
        codex_revision: None,
        truncation_policy: None,
        history: thread.load_history(false).await.map_err(|_| invalid())?,
        original: String::new(),
        live: false,
    })
}

pub(crate) async fn capture_live(
    thread: &CodexThread,
    turn_id: Option<&str>,
    prefix: Option<&SavedPrefix>,
) -> NativeResult<Value> {
    if turn_id.is_none() {
        thread
            .checkpoint_preparation()
            .await
            .map_err(|_| invalid())?;
    }
    read(thread).await?.for_live(turn_id, prefix)
}

// The SDK reports usage per attempt. Core keeps cumulative counts for the whole thread.
// Adjust only the copy sent to Python, leaving the live thread and its next snapshot intact.
pub(crate) fn rebase_usage(total: &mut TokenUsage, initial: &TokenUsage) {
    let delta = |end: i64, start: i64| end.saturating_sub(start).max(0);
    total.input_tokens = delta(total.input_tokens, initial.input_tokens);
    total.cached_input_tokens = delta(total.cached_input_tokens, initial.cached_input_tokens);
    total.cache_write_input_tokens = delta(
        total.cache_write_input_tokens,
        initial.cache_write_input_tokens,
    );
    total.output_tokens = delta(total.output_tokens, initial.output_tokens);
    total.reasoning_output_tokens = delta(
        total.reasoning_output_tokens,
        initial.reasoning_output_tokens,
    );
    total.total_tokens = delta(total.total_tokens, initial.total_tokens);
}

impl Snapshot {
    fn for_live(&self, turn_id: Option<&str>, prefix: Option<&SavedPrefix>) -> NativeResult<Value> {
        if self.live_boundary()? != turn_id {
            return Err(invalid());
        }
        let mut value = if let Some(prefix) = prefix {
            let saved = prefix.export(&self.history, None)?.ok_or_else(invalid)?;
            serde_json::from_str(&saved).map_err(|_| invalid())?
        } else {
            serde_json::to_value(self).map_err(|_| invalid())?
        };
        value["codex_revision"] = Value::String(crate::CODEX_REVISION.to_owned());
        Ok(value)
    }

    fn for_sdk(&self, turn_id: &str, prefix: Option<&SavedPrefix>) -> NativeResult<Option<String>> {
        if self.boundary()? != turn_id {
            return Err(invalid());
        }
        if self.requires_sdk_replay() {
            return Ok(None);
        }
        if let Some(prefix) = prefix {
            return prefix.export(&self.history, self.truncation_policy);
        }
        serde_json::to_string(self).map(Some).map_err(|_| invalid())
    }

    // Hook context and MCP metadata can survive in Core but be absent from the SDK
    // transcript. Apply the same rule to old snapshots and newly completed turns.
    fn requires_sdk_replay(&self) -> bool {
        self.history.items.iter().any(|item| match item {
            RolloutItem::EventMsg(EventMsg::McpToolCallEnd(_)) => true,
            RolloutItem::EventMsg(EventMsg::ItemCompleted(event)) => {
                matches!(event.item, TurnItem::McpToolCall(_))
            }
            RolloutItem::ResponseItem(message) => has_hook_context(message),
            RolloutItem::Compacted(compacted) => compacted
                .replacement_history
                .as_ref()
                .is_some_and(|history| history.iter().any(has_hook_context)),
            _ => false,
        })
    }

    // Core saves both the model default and tool-specific allowances in the same field.
    // Replay the SDK history when the default changed or an older snapshot cannot prove a match.
    pub(crate) fn matches_truncation_policy(&self, policy: TruncationPolicyConfig) -> bool {
        let is_output = |message: &ResponseItemEnvelope| {
            matches!(
                message.item,
                ResponseItem::FunctionCallOutput { .. } | ResponseItem::CustomToolCallOutput { .. }
            )
        };
        self.truncation_policy == Some(policy)
            || !self.history.items.iter().any(|item| match item {
                RolloutItem::ResponseItem(message) => is_output(message),
                RolloutItem::Compacted(compacted) => compacted
                    .replacement_history
                    .as_ref()
                    .is_some_and(|history| history.iter().any(is_output)),
                _ => false,
            })
    }

    // Match the last nonempty count Core uses to seed a resumed thread.
    pub(crate) fn initial_usage(&self) -> Option<TokenUsageInfo> {
        self.history.items.iter().rev().find_map(|item| match item {
            RolloutItem::EventMsg(EventMsg::TokenCount(event)) => event.info.clone(),
            _ => None,
        })
    }

    fn header(&self) -> NativeResult<&SessionMeta> {
        match self.history.items.first() {
            Some(RolloutItem::SessionMeta(line))
                if self.version == VERSION && line.meta.id == self.history.thread_id =>
            {
                Ok(&line.meta)
            }
            _ => Err(invalid()),
        }
    }

    fn live_boundary(&self) -> NativeResult<Option<&str>> {
        self.header()?;
        if self.history.items.len() == 1 {
            return Ok(None);
        }
        self.boundary().map(Some)
    }

    // A live snapshot carries conversation history. The opener supplies today's tools,
    // execution environment and grants, even when its current tool catalog is empty.
    fn rebind_live(&mut self) -> NativeResult<()> {
        let [RolloutItem::SessionMeta(line), tail @ ..] = self.history.items.as_mut_slice() else {
            return Err(invalid());
        };
        if line.meta.session_id != line.meta.id.into()
            || line.meta.source.is_non_root_agent()
            || !matches!(
                line.meta.thread_source,
                None | Some(codex_protocol::protocol::ThreadSource::User)
            )
            || line.meta.parent_thread_id.is_some()
            || tail
                .iter()
                .any(|item| matches!(item, RolloutItem::SessionMeta(_)))
        {
            return Err(invalid());
        }
        line.meta.dynamic_tools = None;
        line.meta.selected_capability_roots.clear();
        line.meta.runtime_workspace_roots = None;
        line.meta.multi_agent_version = None;
        self.history.items.retain_mut(|item| match item {
            RolloutItem::DynamicToolsUpdated { .. } => false,
            RolloutItem::TurnContext(context) => {
                context.multi_agent_version = None;
                true
            }
            RolloutItem::Compacted(compacted) => {
                if let Some(metadata) = &mut compacted.resume_metadata {
                    metadata.dynamic_tools = None;
                    metadata.multi_agent_version = None;
                }
                true
            }
            _ => true,
        });
        Ok(())
    }

    // With no recorded version Core treats a resumed root as legacy V1. Use the
    // opener's model in the active history, keeping the original prefix for export.
    pub(crate) fn bind_live_model(
        &mut self,
        config: &Config,
        version: Option<MultiAgentVersion>,
    ) -> NativeResult<()> {
        // Core already gives these current settings precedence over history.
        if !config.agents_enabled || config.features.enabled(Feature::MultiAgentV2) {
            return Ok(());
        }
        let Some(RolloutItem::SessionMeta(line)) = self.history.items.first_mut() else {
            return Err(invalid());
        };
        line.meta.multi_agent_version = Some(version.unwrap_or_else(|| {
            if config.features.enabled(Feature::Collab) {
                MultiAgentVersion::V1
            } else {
                MultiAgentVersion::Disabled
            }
        }));
        Ok(())
    }

    fn boundary(&self) -> NativeResult<&str> {
        self.header()?;
        for item in self.history.items.iter().rev() {
            match item {
                RolloutItem::EventMsg(EventMsg::TurnComplete(event))
                    if event.error.is_none() && !event.turn_id.is_empty() =>
                {
                    return Ok(&event.turn_id);
                }
                RolloutItem::EventMsg(EventMsg::TurnAborted(event))
                    if event.reason == TurnAbortReason::Interrupted && event.error.is_none() =>
                {
                    return event
                        .turn_id
                        .as_deref()
                        .filter(|id| !id.is_empty())
                        .ok_or_else(invalid);
                }
                RolloutItem::EventMsg(
                    EventMsg::TurnStarted(_) | EventMsg::TurnAborted(_) | EventMsg::TurnComplete(_),
                ) => return Err(invalid()),
                _ => {}
            }
        }
        Err(invalid())
    }

    pub(crate) async fn restore(
        self,
        store: &InMemoryThreadStore,
        developer_instructions: Option<&str>,
        base_instructions: Option<&str>,
    ) -> NativeResult<(InitialHistory, SavedPrefix)> {
        let params = creation_params(self.header()?)?;
        let StoredThreadHistory {
            thread_id,
            mut items,
            ..
        } = self.history;
        // Keep a live thread's model-visible prefix, including its skill context and
        // comparison baseline. Core emits changes from the current world on the next turn.
        // A paired SDK restore instead rebuilds skills from the opener's configuration.
        let refresh_skills = !self.live;
        let live_base = self.live.then_some(base_instructions).flatten();
        // Each compaction replacement is its own replay prefix.
        let instructions = developer_instructions.filter(|value| !value.is_empty());
        // A prepared session has no first turn yet. Core will create its opening context.
        let mut pending = instructions.filter(|_| items.len() != 1);
        items.retain_mut(|item| match item {
            RolloutItem::ResponseItem(message) => {
                refresh_context(message, &mut pending, refresh_skills, live_base)
            }
            RolloutItem::Compacted(compacted) => {
                if let Some(history) = &mut compacted.replacement_history {
                    let mut replacement = instructions;
                    history.retain_mut(|message| {
                        refresh_context(message, &mut replacement, refresh_skills, live_base)
                    });
                    if let Some(text) = replacement {
                        history.insert(0, developer_message(text));
                    }
                }
                true
            }
            RolloutItem::WorldState(world) if refresh_skills => {
                for section in ["skills", "host_skills", "cloud_skills"] {
                    world.state.remove(section);
                }
                true
            }
            _ => true,
        });
        if let Some(text) = pending {
            items.insert(1, RolloutItem::ResponseItem(developer_message(text)));
        }
        let prefix = SavedPrefix {
            original: self.original,
            len: items.len(),
            digest: digest(&items)?,
        };
        // Core needs both the creation record for metadata updates and the rollout for replay.
        // create_thread already writes the header. Append only the remaining records.
        store.create_thread(params).await.map_err(|_| invalid())?;
        store
            .append_items(AppendThreadItemsParams {
                thread_id,
                items: items[1..].to_vec(),
            })
            .await
            .map_err(|_| invalid())?;
        // Keep the original creation record in the store. For this attempt, let Core
        // select the current configured instructions or the current model's default.
        for item in &mut items {
            if let RolloutItem::SessionMeta(line) = item {
                line.meta.base_instructions = None;
            }
        }
        Ok((
            InitialHistory::Resumed(ResumedHistory {
                conversation_id: thread_id,
                history: Arc::new(items),
                history_revision: None,
                rollout_path: None,
            }),
            prefix,
        ))
    }
}

fn has_hook_context(message: &ResponseItemEnvelope) -> bool {
    if message
        .metadata
        .as_ref()
        .is_some_and(|meta| meta.client_authored)
    {
        return false;
    }
    let ResponseItem::Message {
        id,
        role,
        content,
        internal_chat_message_metadata_passthrough: Some(meta),
        ..
    } = &message.item
    else {
        return false;
    };
    let Some(parts) = &meta.content_item_metadata else {
        return false;
    };
    // MCP-backed hooks attribute their output to the tool. Additional context carries
    // a Core kind; Stop continuations instead use Core's structured hook prompt.
    parts
        .iter()
        .enumerate()
        .any(|(i, part)| match part.provenance {
            ContentItemProvenance::Harness { hook: true } => true,
            ContentItemProvenance::Tool { .. } if role == "developer" => meta
                .content_item_kinds
                .as_ref()
                .and_then(|kinds| kinds.get(i))
                .is_some_and(|kind| kind.as_str() == "hooks.additional_context"),
            ContentItemProvenance::Tool { .. } if role == "user" => {
                parse_hook_prompt_message(id.as_deref(), content).is_some()
            }
            _ => false,
        })
}

// No slot exists when the previous worker had no configured instructions.
fn developer_message(text: &str) -> ResponseItemEnvelope {
    ResponseItem::Message {
        role: "developer".into(),
        content: vec![input_text(text)],
        internal_chat_message_metadata_passthrough: Some(InternalChatMessageMetadataPassthrough {
            content_item_kinds: Some(vec![ContentItemKind(
                "generic.developer_instructions".into(),
            )]),
            content_item_metadata: Some(vec![ContentItemMetadata::developer_instructions(false)]),
            ..Default::default()
        }),
        encrypted_content: None,
        status: None,
        id: None,
        phase: None,
    }
    .into()
}

fn refresh_context(
    message: &mut ResponseItemEnvelope,
    pending: &mut Option<&str>,
    refresh_skills: bool,
    live_base: Option<&str>,
) -> bool {
    if message
        .metadata
        .as_ref()
        .is_some_and(|meta| meta.client_authored)
    {
        return true;
    }
    let ResponseItem::Message {
        role,
        content,
        internal_chat_message_metadata_passthrough: Some(meta),
        ..
    } = &mut message.item
    else {
        return true;
    };
    if !matches!(role.as_str(), "developer" | "user") || content.is_empty() {
        return true;
    }
    let Some(sources) = &mut meta.content_item_metadata else {
        return true;
    };
    // Core groups multiple context fragments in one message. Its two metadata
    // arrays describe positions in content, including any permissions alongside skills.
    for i in (0..sources.len().min(content.len())).rev() {
        let configured = role == "developer"
            && matches!(
                sources[i].provenance,
                ContentItemProvenance::DeveloperInstructions {
                    from_additional_requirements: false
                }
            );
        if configured && let Some(text) = pending.take() {
            content[i] = input_text(text);
            continue;
        }
        // A prior model switch can repeat a superseded agent prompt after the current
        // base. Only discard Core's own obsolete notice, never a caller's literal text.
        let stale_switch = live_base.is_some_and(|base| {
            role == "developer"
                && matches!(sources[i].provenance, ContentItemProvenance::Harness { hook: false })
                && meta.content_item_kinds.as_ref().and_then(|k| k.get(i))
                    .is_some_and(|k| k.as_str() == "model_switch.instructions")
                && !matches!(&content[i], ContentItem::InputText { text }
                    if text.split_once("\n\n").and_then(|(_, body)| body.strip_suffix("\n</model_switch>")) == Some(base))
        });
        if configured
            || stale_switch
            || (refresh_skills && matches!(sources[i].provenance, ContentItemProvenance::Skills))
        {
            content.remove(i);
            sources.remove(i);
            if let Some(kinds) = &mut meta.content_item_kinds
                && i < kinds.len()
            {
                kinds.remove(i);
            }
        }
    }
    !content.is_empty()
}

fn creation_params(meta: &SessionMeta) -> NativeResult<CreateThreadParams> {
    let roots = meta
        .runtime_workspace_roots
        .as_ref()
        .map(|roots| {
            roots
                .iter()
                .map(AbsolutePathBuf::from_absolute_path)
                .collect::<Result<Vec<_>, _>>()
        })
        .transpose()
        .map_err(|_| invalid())?;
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
        base_instructions: meta.base_instructions.clone().ok_or_else(invalid)?,
        dynamic_tools: meta.dynamic_tools.clone().unwrap_or_default(),
        selected_capability_roots: meta.selected_capability_roots.clone(),
        multi_agent_version: meta.multi_agent_version,
        history_mode: meta.history_mode,
        history_base: meta.history_base,
        subagent_history_start_ordinal: meta.subagent_history_start_ordinal,
        initial_window_id: meta
            .context_window
            .as_ref()
            .ok_or_else(invalid)?
            .window_id
            .clone(),
        runtime_workspace_roots: roots,
        metadata: ThreadPersistenceMetadata {
            cwd: Some(meta.cwd.clone()),
            model_provider: meta.model_provider.clone().ok_or_else(invalid)?,
            memory_mode: if meta.memory_mode.as_deref() == Some("disabled") {
                ThreadMemoryMode::Disabled
            } else {
                ThreadMemoryMode::Enabled
            },
        },
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use codex_protocol::ThreadId;
    use codex_protocol::models::BaseInstructions;
    use codex_protocol::protocol::{SessionContextWindow, SessionMetaLine};
    use codex_thread_store::LoadThreadHistoryParams;
    use serde_json::json;

    fn event(value: Value) -> RolloutItem {
        RolloutItem::EventMsg(serde_json::from_value(value).unwrap())
    }

    fn completed() -> Snapshot {
        let id = ThreadId::new();
        let meta = SessionMeta {
            id,
            session_id: id.into(),
            model_provider: Some("local".into()),
            base_instructions: Some(BaseInstructions {
                text: "fixture".into(),
                provenance: None,
            }),
            context_window: Some(SessionContextWindow::new("window".into())),
            ..Default::default()
        };
        Snapshot {
            original: String::new(),
            live: false,
            codex_revision: None,
            version: VERSION,
            truncation_policy: None,
            history: StoredThreadHistory {
                thread_id: id,
                items: vec![
                    RolloutItem::SessionMeta(Box::new(SessionMetaLine { meta, git: None })),
                    event(json!({"type":"task_complete","turn_id":"finished"})),
                ],
                revision: None,
            },
        }
    }

    fn decode(snapshot: &Snapshot) -> NativeResult<Option<Snapshot>> {
        let mut settings = json!({"_thread_state":serde_json::to_string(snapshot).unwrap()});
        let result = take(&mut settings);
        assert!(settings["_thread_state"].is_null());
        result
    }

    fn live_value(snapshot: &Snapshot) -> Value {
        let mut value = serde_json::to_value(snapshot).unwrap();
        value["codex_revision"] = json!(crate::CODEX_REVISION);
        value
    }

    fn decode_live(value: Value) -> NativeResult<Snapshot> {
        let mut settings = json!({"_live_session": {}, "_thread_state": value});
        let state = take(&mut settings);
        assert!(settings["_thread_state"].is_null());
        state?.ok_or_else(invalid)
    }

    #[tokio::test]
    async fn prepared_live_root_restores_without_manufacturing_a_turn() {
        let mut state = completed();
        state.history.items.truncate(1);
        assert!(decode(&state).is_err());
        for revision in [crate::CODEX_REVISION, LIVE_V1_REVISION] {
            let mut value = live_value(&state);
            value["codex_revision"] = json!(revision);
            let restored = decode_live(value).unwrap();
            let store = InMemoryThreadStore::default();
            let (history, _) = restored
                .restore(&store, Some("current instructions"), None)
                .await
                .unwrap();
            assert_eq!(history.get_rollout_items().len(), 1);
            assert!(matches!(
                history.get_rollout_items()[0],
                RolloutItem::SessionMeta(_)
            ));
        }
    }

    #[test]
    fn ordinary_reader_uses_paired_replay_for_live_state() {
        let value = live_value(&completed());
        let mut settings = json!({"_thread_state":value.to_string()});
        assert!(take(&mut settings).unwrap().is_none());
        assert!(settings["_thread_state"].is_null());
        assert!(decode_live(value).is_ok());
        assert!(decode(&completed()).unwrap().is_some());
    }

    #[test]
    fn live_restore_validates_the_producer_and_settled_root() {
        let value = live_value(&completed());
        assert_eq!(
            decode_live(Value::String(value.to_string()))
                .unwrap()
                .live_boundary()
                .unwrap(),
            Some("finished")
        );
        for (pointer, replacement) in [
            ("/codex_revision", json!("unknown")),
            ("/codex_revision", Value::Null),
            ("/codex_revision", json!("")),
            ("/version", json!(2)),
            ("/thread_id", json!(ThreadId::new())),
            ("/items/0/payload/session_id", json!(ThreadId::new())),
            ("/items/1", value["items"][0].clone()),
        ] {
            let mut bad = value.clone();
            *bad.pointer_mut(pointer).unwrap() = replacement;
            assert!(decode_live(bad).is_err(), "accepted {pointer}");
        }
        let mut state = completed();
        state
            .history
            .items
            .push(event(json!({"type":"task_started","turn_id":"unfinished"})));
        assert!(decode_live(live_value(&state)).is_err());
        let mut bad = value.clone();
        bad["items"][0]["payload"]["thread_source"] = json!("subagent");
        assert!(decode_live(bad).is_err());
    }

    #[tokio::test]
    async fn live_restore_leaves_tools_and_workspace_grants_to_the_opener() {
        use codex_protocol::protocol::MultiAgentVersion;
        let mut state = completed();
        let RolloutItem::SessionMeta(line) = &mut state.history.items[0] else {
            unreachable!()
        };
        let tools = serde_json::from_value(json!([{
            "type":"function", "name":"previous", "description":"old", "inputSchema":{"type":"object"}
        }])).unwrap();
        line.meta.dynamic_tools = Some(tools);
        line.meta.multi_agent_version = Some(MultiAgentVersion::V1);
        line.meta.runtime_workspace_roots = Some(vec!["/previous".into()]);
        line.meta.selected_capability_roots = serde_json::from_value(json!([{
            "id":"previous", "location":{"type":"environment", "environmentId":"local", "path":"/previous"}
        }])).unwrap();
        let update = RolloutItem::DynamicToolsUpdated {
            thread_id: state.history.thread_id,
            tools: line.meta.dynamic_tools.clone().unwrap(),
        };
        state.history.items.insert(1, update);
        // The original v1 writer had no producer field. Its recorded tool declarations
        // belong in the archive even when the current session supplies no tools.
        let mut original = serde_json::to_value(&state).unwrap();
        original["items"][0]["payload"]["archived_field"] = json!("original value");
        let restored = decode_live(original.clone()).unwrap();
        let store = InMemoryThreadStore::default();
        let (history, prefix) = restored.restore(&store, None, None).await.unwrap();
        assert!(history.get_dynamic_tools().is_none());
        assert!(history.get_selected_capability_roots().is_empty());
        assert!(history.get_multi_agent_version().is_none());
        assert!(
            matches!(&history.get_rollout_items()[0], RolloutItem::SessionMeta(line) if line.meta.runtime_workspace_roots.is_none())
        );
        assert!(matches!(
            &history.get_rollout_items()[1],
            RolloutItem::EventMsg(EventMsg::TurnComplete(_))
        ));

        let mut current = completed();
        current.history = store
            .load_history(LoadThreadHistoryParams {
                thread_id: state.history.thread_id,
                include_archived: false,
            })
            .await
            .unwrap();
        current
            .history
            .items
            .push(event(json!({"type":"task_complete","turn_id":"next"})));
        let exported = current.for_live(Some("next"), Some(&prefix)).unwrap();
        assert_eq!(exported["codex_revision"], crate::CODEX_REVISION);
        let items = original["items"].as_array().unwrap();
        assert_eq!(&exported["items"].as_array().unwrap()[..items.len()], items);
        let again = decode_live(exported).unwrap();
        let (active, _) = again
            .restore(&InMemoryThreadStore::default(), None, None)
            .await
            .unwrap();
        assert!(active.get_dynamic_tools().is_none());
        assert!(active.get_selected_capability_roots().is_empty());
        assert!(active.get_multi_agent_version().is_none());
        current.history.items.remove(1);
        assert!(current.for_live(Some("next"), Some(&prefix)).is_err());
    }

    #[test]
    fn legacy_live_state_still_requires_a_valid_settled_history() {
        let mut state = completed();
        state
            .history
            .items
            .push(event(json!({"type":"task_started","turn_id":"unfinished"})));
        assert!(decode_live(serde_json::to_value(&state).unwrap()).is_err());
        state.history.items.pop();
        state.version += 1;
        assert!(decode_live(serde_json::to_value(&state).unwrap()).is_err());
        state.version = VERSION;
        state.history.thread_id = ThreadId::new();
        assert!(decode_live(serde_json::to_value(&state).unwrap()).is_err());
    }

    #[test]
    fn missing_null_and_invalid_state_are_distinct() {
        let mut missing = json!({});
        assert!(take(&mut missing).unwrap().is_none());
        assert!(missing.get("_thread_state").is_none());
        let mut fresh = json!({"_thread_state":null});
        assert!(take(&mut fresh).unwrap().is_none());
        assert!(fresh.get("_thread_state").is_some());
        for bad in [json!("private-invalid-text"), json!({}), json!(false)] {
            let mut settings = json!({"_thread_state":bad});
            assert_eq!(take(&mut settings).err(), Some(invalid()));
            assert!(settings["_thread_state"].is_null());
        }
    }

    #[test]
    fn only_the_latest_successful_or_interrupted_boundary_can_resume() {
        let mut state = completed();
        assert_eq!(
            decode(&state).unwrap().unwrap().boundary().unwrap(),
            "finished"
        );
        for (input, expected) in [
            (
                json!({"type":"turn_aborted","turn_id":"sdk","reason":"interrupted"}),
                Some("sdk"),
            ),
            (
                json!({"type":"turn_aborted","turn_id":"old","reason":"replaced"}),
                None,
            ),
            (
                json!({"type":"turn_aborted","turn_id":"old","reason":"interrupted","error":{"message":"private"}}),
                None,
            ),
            (
                json!({"type":"task_complete","turn_id":"failed","error":{"message":"private"}}),
                None,
            ),
            (json!({"type":"task_started","turn_id":"in-progress"}), None),
        ] {
            state.history.items.push(event(input));
            assert_eq!(
                decode(&state)
                    .ok()
                    .flatten()
                    .map(|s| s.boundary().unwrap().to_string())
                    .as_deref(),
                expected
            );
            state.history.items.pop();
        }
        state.history.items.pop();
        assert!(decode(&state).is_err());
    }

    #[test]
    fn mcp_completions_use_sdk_history_only_after_checking_the_turn() {
        let mut state = completed();
        assert!(state.for_sdk("finished", None).unwrap().is_some());
        for msg in [
            json!({
                "type": "mcp_tool_call_end", "call_id": "call",
                "invocation": {"server": "local", "tool": "lookup", "arguments": null},
                "duration": {"secs": 0, "nanos": 1},
                "result": {"Ok": {"content": [], "_meta": {"private": true}}}
            }),
            json!({
                "type": "item_completed", "thread_id": state.history.thread_id, "turn_id": "finished",
                "item": {
                    "type": "McpToolCall", "id": "call", "server": "local", "tool": "lookup",
                    "arguments": {}, "status": "completed",
                    "result": {"content": [], "_meta": {"private": true}}
                }
            }),
        ] {
            state.history.items.insert(1, event(msg));
            assert!(state.for_sdk("wrong", None).is_err());
            assert!(state.for_sdk("finished", None).unwrap().is_none());
            assert!(decode(&state).unwrap().is_none());
            state.history.items.remove(1);
        }
    }

    #[test]
    fn command_hook_context_uses_sdk_replay_when_saving_or_loading() {
        for role in ["developer", "user"] {
            let message = json!({
                "type": "message", "role": role,
                "content": [{"type":"input_text","text":"ordinary"}, {"type":"input_text","text":"from hook"}],
                "internal_chat_message_metadata_passthrough": {
                    "content_item_metadata": [
                        {"provenance":{"type":"harness","hook":false}},
                        {"provenance":{"type":"harness","hook":true}}
                    ]
                }
            });
            for record in [
                json!({"type":"response_item","payload":message}),
                json!({"type":"compacted","payload":{"message":"summary","replacement_history":[message]}}),
            ] {
                let mut state = completed();
                state
                    .history
                    .items
                    .insert(1, serde_json::from_value(record).unwrap());
                assert!(state.for_sdk("wrong", None).is_err());
                assert!(
                    decode_live(live_value(&state))
                        .unwrap()
                        .requires_sdk_replay()
                );
                assert!(state.for_sdk("finished", None).unwrap().is_none());
                let mut settings = json!({"_thread_state":serde_json::to_string(&state).unwrap()});
                assert!(take(&mut settings).unwrap().is_none());
                assert!(settings["_thread_state"].is_null());
                state.version += 1;
                assert!(decode(&state).is_err());
            }
        }
    }

    #[test]
    fn mcp_hook_context_uses_typed_developer_parts_and_structured_stop_prompts() {
        use codex_protocol::items::{HookPromptFragment, build_hook_prompt_message};
        let additional = json!({
            "type":"message", "role":"developer", "content":[{"type":"input_text","text":"context"}],
            "internal_chat_message_metadata_passthrough":{
                "content_item_kinds":["hooks.additional_context"],
                "content_item_metadata":[{"provenance":{"type":"tool"}}]
            }
        });
        let stop = build_hook_prompt_message(&[HookPromptFragment {
            text: "continue".into(),
            hook_run_id: "run".into(),
            metadata: ContentItemMetadata::tool(None),
        }])
        .unwrap();
        for message in [additional, serde_json::to_value(stop).unwrap()] {
            for record in [
                json!({"type":"response_item","payload":message}),
                json!({"type":"compacted","payload":{"message":"summary","replacement_history":[message]}}),
            ] {
                let mut state = completed();
                state
                    .history
                    .items
                    .insert(1, serde_json::from_value(record).unwrap());
                assert!(state.for_sdk("finished", None).unwrap().is_none());
                assert!(decode(&state).unwrap().is_none());
            }
        }
    }

    #[test]
    fn literal_hook_text_and_client_messages_still_restore() {
        let mut state = completed();
        let mut record = json!({
            "type":"response_item", "payload":{
                "type":"message", "id":"msg_caller", "role":"user",
                "content":[{"type":"input_text","text":"<hook_prompt hook_run_id='id'>literal</hook_prompt>"}],
                "internal_chat_message_metadata_passthrough":{
                    "content_item_metadata":[{"provenance":{"type":"harness","hook":false}}]
                }
            }
        });
        state
            .history
            .items
            .insert(1, serde_json::from_value(record.clone()).unwrap());
        record["metadata"] = json!({"client_authored":true});
        record["payload"]["internal_chat_message_metadata_passthrough"]["content_item_metadata"]
            [0]["provenance"]["hook"] = json!(true);
        state
            .history
            .items
            .insert(2, serde_json::from_value(record).unwrap());
        for (role, kind) in [
            ("developer", "generic.developer_instructions"),
            ("user", "unknown"),
        ] {
            state.history.items.insert(1, serde_json::from_value(json!({
                "type":"response_item","payload":{
                    "type":"message","role":role,"content":[{"type":"input_text","text":"ordinary tool context"}],
                    "internal_chat_message_metadata_passthrough":{
                        "content_item_kinds":[kind],
                        "content_item_metadata":[{"provenance":{"type":"tool"}}]
                    }
                }
            })).unwrap());
        }
        let saved = state.for_sdk("finished", None).unwrap().unwrap();
        let restored = decode(&state).unwrap().unwrap();
        assert_eq!(restored.original, saved);
        assert!(saved.contains("msg_caller"));
    }

    #[test]
    fn initial_usage_matches_the_last_nonempty_count() {
        let mut state = completed();
        assert!(state.initial_usage().is_none());
        for n in [11, 23] {
            let total = TokenUsage {
                input_tokens: n,
                ..Default::default()
            };
            let count = event(json!({
                "type": "token_count",
                "info": {
                    "total_token_usage": total,
                    "last_token_usage": TokenUsage::default(),
                    "model_context_window": null
                }
            }));
            state
                .history
                .items
                .insert(state.history.items.len() - 1, count);
        }
        state
            .history
            .items
            .push(event(json!({"type":"token_count","info":null})));
        assert_eq!(
            state
                .initial_usage()
                .unwrap()
                .total_token_usage
                .input_tokens,
            23
        );
    }

    #[test]
    fn usage_is_relative_to_the_same_start_across_samples() {
        let initial = TokenUsage {
            input_tokens: 11,
            cached_input_tokens: 2,
            cache_write_input_tokens: 1,
            output_tokens: 3,
            reasoning_output_tokens: 2,
            total_tokens: 14,
            ..Default::default()
        };
        let mut zero = initial.clone();
        rebase_usage(&mut zero, &initial);
        assert_eq!(zero, TokenUsage::default());
        let mut cumulative = initial.clone();
        let mut expected = TokenUsage::default();
        for sample in [&initial, &initial] {
            cumulative.add_assign(sample);
            expected.add_assign(sample);
            let mut observed = cumulative.clone();
            rebase_usage(&mut observed, &initial);
            assert_eq!(observed, expected);
        }
        let mut reset = TokenUsage::default();
        rebase_usage(&mut reset, &initial);
        assert_eq!(reset, TokenUsage::default());
    }

    #[test]
    fn tool_outputs_need_a_matching_policy_even_in_compaction_replacements() {
        let policy = TruncationPolicyConfig::tokens(100);
        let mut state = completed();
        assert!(state.matches_truncation_policy(policy));
        let output = json!({"type":"custom_tool_call_output","call_id":"call","output":"result"});
        state.history.items.insert(
            1,
            serde_json::from_value(json!({
                "type":"compacted","payload":{"message":"summary","replacement_history":[output]}
            }))
            .unwrap(),
        );
        assert!(!state.matches_truncation_policy(policy));
        state.truncation_policy = Some(TruncationPolicyConfig::bytes(100));
        assert!(!state.matches_truncation_policy(policy));
        state.truncation_policy = Some(policy);
        assert!(
            decode(&state)
                .unwrap()
                .unwrap()
                .matches_truncation_policy(policy)
        );
    }

    #[test]
    fn version_and_session_identity_must_match() {
        let mut state = completed();
        state.version += 1;
        assert!(decode(&state).is_err());
        state.version = VERSION;
        state.history.thread_id = ThreadId::new();
        assert!(decode(&state).is_err());
        state.history.items.remove(0);
        assert!(decode(&state).is_err());
    }

    #[tokio::test]
    async fn restore_refreshes_only_core_skill_context() {
        let mut state = completed();
        let mixed = json!({
            "type": "message", "role": "developer",
            "content": [
                {"type":"input_text", "text":"old catalog"},
                {"type":"input_text", "text":"permissions"}
            ],
            "internal_chat_message_metadata_passthrough": {
                "content_item_kinds": ["host_skills.instructions", "permissions.instructions"],
                "content_item_metadata": [
                    {"provenance":{"type":"skills"}},
                    {"provenance":{"type":"harness","hook":false}}
                ]
            }
        });
        let selected = json!({
            "type":"message", "role":"user", "content":[{"type":"input_text","text":"old skill body"}],
            "internal_chat_message_metadata_passthrough":{
                "content_item_kinds":["skills.selected_skill_instructions"],
                "content_item_metadata":[{"provenance":{"type":"skills"}}]
            }
        });
        let user = json!({
            "type":"message", "role":"user",
            "content":[{"type":"input_text","text":"<skill>literal user text</skill>"}]
        });
        let records = [
            json!({"type":"response_item", "payload":mixed}),
            json!({"type":"response_item", "payload":selected}),
            json!({"type":"response_item", "payload":user}),
            json!({"type":"response_item", "payload":mixed, "metadata":{"client_authored":true}}),
            json!({"type":"world_state","payload":{"full":true,"state":{
                "host_skills":{}, "skills":{}, "cloud_skills":{}, "agents_md":{"text":"workspace"}
            }}}),
            json!({"type":"compacted","payload":{"message":"summary","replacement_history":[selected,user]}}),
        ];
        state
            .history
            .items
            .splice(1..1, records.map(|v| serde_json::from_value(v).unwrap()));
        // A live session resumes the recorded model prefix. Core compares its saved
        // world state with the opener's current skills when the next turn begins.
        let live = decode_live(live_value(&state)).unwrap();
        let (history, _) = live
            .restore(&InMemoryThreadStore::default(), None, None)
            .await
            .unwrap();
        assert_eq!(
            serde_json::to_value(&history.get_rollout_items()[1..]).unwrap(),
            serde_json::to_value(&state.history.items[1..]).unwrap()
        );

        // Core intentionally skips this host-only field when it reads history.
        // It must remain in the archived record without becoming live tool authority.
        let mut original = serde_json::to_value(&state).unwrap();
        original["items"][1]["payload"]["internal_chat_message_metadata_passthrough"]["cell_id"] =
            json!("archived-cell");
        let mut settings = json!({"_thread_state": original.to_string()});
        let state = take(&mut settings).unwrap().unwrap();
        let store = InMemoryThreadStore::default();
        let (InitialHistory::Resumed(resumed), prefix) =
            state.restore(&store, None, None).await.unwrap()
        else {
            panic!("expected resumed history")
        };
        let items = serde_json::to_value(&*resumed.history).unwrap();
        assert_eq!(items.as_array().unwrap().len(), 7);
        let message = &items[1]["payload"];
        assert_eq!(
            message["content"],
            json!([{"type":"input_text","text":"permissions"}])
        );
        let meta = &message["internal_chat_message_metadata_passthrough"];
        assert_eq!(
            meta["content_item_kinds"],
            json!(["permissions.instructions"])
        );
        assert_eq!(
            meta["content_item_metadata"],
            json!([{"provenance":{"type":"harness","hook":false}}])
        );
        assert_eq!(items[2]["payload"], user);
        assert_eq!(items[3]["payload"], mixed);
        assert_eq!(
            items[4]["payload"]["state"],
            json!({"agents_md":{"text":"workspace"}})
        );
        assert_eq!(items[5]["payload"]["replacement_history"], json!([user]));
        assert!(meta.get("cell_id").is_none());

        let mut saved = store
            .load_history(LoadThreadHistoryParams {
                thread_id: resumed.conversation_id,
                include_archived: false,
            })
            .await
            .unwrap();
        let next = event(json!({"type":"task_complete","turn_id":"next"}));
        original["items"]
            .as_array_mut()
            .unwrap()
            .push(serde_json::to_value(&next).unwrap());
        saved.items.push(next);
        let exported = prefix.export(&saved, None).unwrap().unwrap();
        assert_eq!(serde_json::from_str::<Value>(&exported).unwrap(), original);

        saved.items.swap(1, 2);
        assert!(prefix.export(&saved, None).unwrap().is_none());
        saved.items.truncate(1);
        assert!(prefix.export(&saved, None).unwrap().is_none());
    }

    #[tokio::test]
    async fn restore_refreshes_only_the_configured_slot_in_compacted_history() {
        let mut state = completed();
        let message = json!({
            "type":"message", "role":"developer",
            "content":[
                {"type":"input_text","text":"old"},
                {"type":"input_text","text":"managed"},
                {"type":"input_text","text":"tool"}
            ],
            "internal_chat_message_metadata_passthrough":{
                "content_item_kinds":["generic.developer_instructions","managed","generic.developer_instructions"],
                "content_item_metadata":[
                    {"provenance":{"type":"developer_instructions","from_additional_requirements":false}},
                    {"provenance":{"type":"developer_instructions","from_additional_requirements":true}},
                    {"provenance":{"type":"tool"}}
                ]
            }
        });
        state.history.items.insert(
            1,
            serde_json::from_value(json!({
                "type":"compacted","payload":{"message":"summary","replacement_history":[message]}
            }))
            .unwrap(),
        );
        let state = decode(&state).unwrap().unwrap();
        let store = InMemoryThreadStore::default();
        let (InitialHistory::Resumed(resumed), _) =
            state.restore(&store, Some("current"), None).await.unwrap()
        else {
            panic!("expected resumed history")
        };
        let items = serde_json::to_value(&*resumed.history).unwrap();
        let mut expected = message;
        expected["content"][0]["text"] = json!("current");
        let compacted = items
            .as_array()
            .unwrap()
            .iter()
            .find(|item| item["type"] == "compacted")
            .unwrap();
        assert_eq!(
            compacted["payload"]["replacement_history"],
            json!([expected])
        );
    }

    #[tokio::test]
    async fn restore_seeds_one_header_and_preserves_order_in_a_fresh_store() {
        let state = decode(&completed()).unwrap().unwrap();
        let id = state.history.thread_id;
        let store = InMemoryThreadStore::default();
        let (InitialHistory::Resumed(resumed), _) =
            state.restore(&store, None, None).await.unwrap()
        else {
            panic!("expected a resumed thread")
        };
        assert_eq!(resumed.conversation_id, id);
        assert!(matches!(&resumed.history[0], RolloutItem::SessionMeta(line)
            if line.meta.base_instructions.is_none()));
        assert!(resumed.rollout_path.is_none());
        assert!(resumed.history_revision.is_none());
        let saved = store
            .load_history(LoadThreadHistoryParams {
                thread_id: id,
                include_archived: false,
            })
            .await
            .unwrap();
        assert_eq!(saved.items.len(), 2);
        assert!(matches!(&saved.items[0],RolloutItem::SessionMeta(line) if line.meta.id==id));
        assert!(
            matches!(&saved.items[1],RolloutItem::EventMsg(EventMsg::TurnComplete(done)) if done.turn_id=="finished")
        );
    }
}
