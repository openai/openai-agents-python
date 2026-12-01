//! Runner's replay compatibility rules around the engine's conversation state.
//! The engine owns the rollout, validation, store restoration and checkpoint I/O.
use crate::config::CoreServices;
use crate::engine::harness::{Restore, Session};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};

use codex_core::config::Config;
use codex_core_api::ThreadManager;
use codex_features::Feature;
use codex_history::{InitialHistory, ResponseItemEnvelope, RolloutItem};
use codex_hooks::{
    HookListOutcome, HooksConfig, hook_states_from_stack, list_hooks, plugin_hook_declarations,
};
use codex_protocol::config_types::AutoCompactTokenLimitScope;
use codex_protocol::items::{TurnItem, parse_hook_prompt_message};
use codex_protocol::models::{
    ContentItem, ContentItemProvenance, FunctionCallOutputContentItem, ResponseItem, input_text,
};
use codex_protocol::openai_models::{ModelInfo, TruncationPolicyConfig};
use codex_protocol::protocol::{
    EventMsg, HookEventName, InterAgentCommunication, TokenUsage, TokenUsageInfo,
};
use codex_thread_store::{InMemoryThreadStore, StoredThreadHistory};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use serde_json::value::{RawValue, to_raw_value};
use sha2::{Digest, Sha256};

use crate::NativeResult;
use crate::engine::state::ConversationState;

const VERSION: u32 = 1;
pub(crate) fn invalid() -> String {
    "Invalid saved Codex thread state.".to_owned()
}

#[derive(Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
struct ImagePolicy {
    unified_budget: bool,
    safe_decoder: bool,
}

#[derive(Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum EnvironmentPolicy {
    Disabled,
    Enabled {
        include_time: bool,
        utc_date: bool,
        per_environment: bool,
        deferred_executor: bool,
    },
}

#[derive(Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
struct InstructionPolicy {
    permissions: bool,
    collaboration_mode: bool,
}

// Preserve the flat private wire format, including snapshots written before each policy was recorded.
#[derive(Clone, Copy, Default, Deserialize, Serialize)]
pub(crate) struct SnapshotPolicy {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    truncation_policy: Option<TruncationPolicyConfig>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    image_policy: Option<ImagePolicy>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    environment_policy: Option<EnvironmentPolicy>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    instruction_policy: Option<InstructionPolicy>,
}

impl SnapshotPolicy {
    pub(crate) fn new(config: &Config, model: &ModelInfo) -> Self {
        // Match Core's effective budget after model resolution and managed feature constraints.
        Self {
            truncation_policy: Some(model.truncation_policy),
            image_policy: Some(ImagePolicy {
                unified_budget: config.features.enabled(Feature::UnifiedImageBudget)
                    && (model.use_responses_lite || model.supports_image_detail_original),
                safe_decoder: config.features.enabled(Feature::SafeImageDecoder),
            }),
            instruction_policy: Some(InstructionPolicy {
                permissions: config.include_permissions_instructions,
                collaboration_mode: config.include_collaboration_mode_instructions,
            }),
            environment_policy: Some(if config.include_environment_context {
                EnvironmentPolicy::Enabled {
                    include_time: config.include_environment_context_time,
                    utc_date: config.include_environment_context_time
                        && config.features.enabled(Feature::UtcEnvironmentDate),
                    per_environment: config.features.enabled(Feature::PerEnvironmentContext),
                    deferred_executor: config.features.enabled(Feature::DeferredExecutor),
                }
            } else {
                EnvironmentPolicy::Disabled
            }),
        }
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

// The SDK stores the original untagged, flat record. A tagged private-session
// record must use SDK replay because its context can include another tool set.
#[derive(Deserialize)]
pub(crate) struct Snapshot {
    #[serde(default)]
    codex_revision: Option<String>,
    #[serde(flatten)]
    policy: SnapshotPolicy,
    #[serde(flatten)]
    native: ConversationState,
    #[serde(skip)]
    original: String,
}

#[derive(Serialize, Deserialize)]
struct Rollout<I> {
    version: u32,
    #[serde(flatten)]
    policy: SnapshotPolicy,
    thread_id: codex_protocol::ThreadId,
    items: I,
}

// Only the SDK projection needs the original bytes. Core can discard fields
// it does not consume and the current instructions can change the live prefix.
pub(crate) struct SavedPrefix {
    source: String,
    count: usize,
    fingerprint: [u8; 32],
}

fn is_agent_instruction(item: &ResponseItem) -> bool {
    matches!(item, ResponseItem::AgentMessage { .. })
        || matches!(item, ResponseItem::Message { role, content, .. }
            if role == "assistant" && InterAgentCommunication::is_message_content(content))
}

fn is_instruction(message: &ResponseItemEnvelope) -> bool {
    if message
        .metadata
        .as_ref()
        .is_some_and(|m| m.realtime_session_end_input)
    {
        return false;
    }
    match &message.item {
        ResponseItem::Message { role, content, .. } if role == "user" => {
            // Use Core's parser to exclude contextual user-role fragments.
            codex_core::parse_turn_item(&message.item).is_some()
                && !content.iter().any(|part| {
                    matches!(part, ContentItem::InputText { text }
                    if text.strip_prefix(codex_core::compact::SUMMARY_PREFIX)
                        .is_some_and(|rest| rest.starts_with('\n')))
                })
        }
        item => is_agent_instruction(item),
    }
}

fn fingerprint(items: &[RolloutItem]) -> NativeResult<[u8; 32]> {
    let mut digest = Sha256::new();
    serde_json::to_writer(&mut digest, items).map_err(|_| invalid())?;
    Ok(digest.finalize().into())
}

impl SavedPrefix {
    fn export(
        &self,
        history: &StoredThreadHistory,
        policy: SnapshotPolicy,
    ) -> NativeResult<Option<String>> {
        let Some((prefix, suffix)) = history.items.split_at_checked(self.count) else {
            return Ok(None);
        };
        if fingerprint(prefix)? != self.fingerprint {
            return Ok(None);
        }
        let mut wire: Rollout<Vec<Box<RawValue>>> =
            serde_json::from_str(&self.source).map_err(|_| invalid())?;
        if wire.thread_id != history.thread_id {
            return Ok(None);
        }
        wire.policy = policy;
        for item in suffix {
            wire.items.push(to_raw_value(item).map_err(|_| invalid())?);
        }
        serde_json::to_string(&wire)
            .map(Some)
            .map_err(|_| invalid())
    }
}

pub(crate) fn take(settings: &mut Value) -> NativeResult<Option<Snapshot>> {
    // Keep the null slot to select an isolated in-memory store even on replay.
    let original = match settings.get_mut("_thread_state").map(Value::take) {
        None | Some(Value::Null) => return Ok(None),
        Some(Value::String(s)) => s,
        _ => return Err(invalid()),
    };
    let mut saved: Snapshot = serde_json::from_str(&original).map_err(|_| invalid())?;
    saved.boundary()?;
    if saved.codex_revision.is_some() || saved.requires_sdk_replay() {
        return Ok(None);
    }
    saved.original = original;
    Ok(Some(saved))
}

pub(crate) struct Checkpoint {
    policy: SnapshotPolicy,
    prefix: Option<SavedPrefix>,
    initial_usage: Option<TokenUsageInfo>,
}

// Runner rejects native compaction after dispatch. Use SDK replay at the unbuffered
// pre-turn limits. Core can subtract a restored prefix or reserve more space.
fn reaches_compaction_limit(config: &Config, model: &ModelInfo, current: i64) -> bool {
    let limit = match config.model_auto_compact_token_limit_scope {
        AutoCompactTokenLimitScope::Total => model.auto_compact_token_limit(),
        AutoCompactTokenLimitScope::BodyAfterPrefix => config
            .model_auto_compact_token_limit
            .or_else(|| model.auto_compact_token_limit()),
    };
    limit.is_some_and(|limit| current >= limit)
        || model
            .usable_context_window()
            .is_some_and(|limit| current >= limit)
}

// The SDK alone decides whether a saved prefix still describes the current request.
pub(crate) async fn prepare(
    services: &CoreServices,
    mut config: Config,
    saved: Option<Snapshot>,
    settings: &Value,
) -> NativeResult<(Config, Option<Restore>, Option<Checkpoint>)> {
    let Some(store) = &services.snapshot_store else {
        return Ok((config, None, None));
    };
    if !Box::pin(allows_snapshot(&services.manager, &config)).await? {
        return Ok((config, None, None));
    }
    let name = config
        .model
        .as_deref()
        .ok_or("Missing configured Codex model.")?;
    let model = services
        .manager
        .models_manager_for_config(&config)
        .get_model_info(name, &config.to_models_manager_config())
        .await;
    let policy = SnapshotPolicy::new(&config, &model);
    let saved = saved.filter(|s| {
        s.matches_policy(policy, settings["_sdk_history_images"] == true)
            && s.matches_model_base(&config, &model)
            && model.comp_hash.as_deref().is_none_or(|current| {
                s.previous_comp_hash()
                    .is_none_or(|previous| previous == current)
            })
    });
    let saved =
        saved.and_then(|s| s.with_current_context(config.developer_instructions.as_deref()));
    let saved = saved.and_then(|snapshot| {
        let initial = snapshot.initial_usage();
        let pending = settings["_sdk_injected_tokens"].as_i64().unwrap_or(0);
        let current = snapshot.resume_token_bound(initial.as_ref(), pending);
        if reaches_compaction_limit(&config, &model, current) {
            return None;
        }
        Some((snapshot, initial))
    });
    // Core skips in-memory rollout persistence for ephemeral roots.
    config.ephemeral = false;
    let (restore, prefix, initial_usage) = match saved {
        None => (None, None, None),
        Some((saved, initial)) => {
            let (restore, prefix) = saved.into_restore(Arc::clone(store))?;
            (Some(restore), Some(prefix), initial)
        }
    };
    Ok((
        config,
        restore,
        Some(Checkpoint {
            policy,
            prefix,
            initial_usage,
        }),
    ))
}

// The store keeps the creation metadata. The live view takes its base from the current model.
pub(crate) fn use_current_base(initial: &mut InitialHistory) {
    if let InitialHistory::Resumed(history) = initial {
        for item in Arc::make_mut(&mut history.history) {
            if let RolloutItem::SessionMeta(meta) = item {
                meta.meta.base_instructions = None;
            }
        }
    }
}

impl Checkpoint {
    pub(crate) fn restored(&self) -> bool {
        self.prefix.is_some()
    }

    pub(crate) async fn capture(
        &self,
        session: &Session,
        turn_id: &str,
    ) -> NativeResult<Option<String>> {
        let native = session
            .capture(Some(turn_id))
            .await
            .map_err(|_| invalid())?;
        let snapshot = Snapshot {
            native,
            policy: self.policy,
            codex_revision: None,
            original: String::new(),
        };
        snapshot.for_sdk(turn_id, self.prefix.as_ref())
    }

    pub(crate) fn adjust_usage(&self, msg: &mut EventMsg, observed: &AtomicBool) {
        let Some(initial) = &self.initial_usage else {
            return;
        };
        match msg {
            EventMsg::RawResponseCompleted(response) if response.token_usage.is_some() => {
                observed.store(true, Ordering::Relaxed);
            }
            EventMsg::TokenCount(count) => {
                let Some(info) = &mut count.info else { return };
                if !observed.load(Ordering::Relaxed) && info == initial {
                    count.info = None;
                } else {
                    rebase_usage(&mut info.total_token_usage, &initial.total_token_usage);
                }
            }
            _ => {}
        }
    }
}

impl Snapshot {
    fn rollout(&self) -> Rollout<&[RolloutItem]> {
        Rollout {
            version: VERSION,
            policy: self.policy,
            thread_id: self.native.history.thread_id,
            items: &self.native.history.items,
        }
    }
    fn boundary(&self) -> NativeResult<&str> {
        self.native
            .validate()
            .map_err(|_| invalid())?
            .1
            .filter(|id| !id.is_empty())
            .ok_or_else(invalid)
    }
    fn for_sdk(&self, turn_id: &str, prefix: Option<&SavedPrefix>) -> NativeResult<Option<String>> {
        if self.boundary()? != turn_id {
            return Err(invalid());
        }
        if self.requires_sdk_replay() {
            return Ok(None);
        }
        match prefix {
            Some(prefix) => prefix.export(&self.native.history, self.policy),
            None => serde_json::to_string(&self.rollout())
                .map(Some)
                .map_err(|_| invalid()),
        }
    }

    // Only Core knows where to group a newly configured fragment among the model
    // prefix and other instructions. Replay the SDK transcript if any window lacks its slot.
    fn with_current_context(mut self, instructions: Option<&str>) -> Option<Self> {
        let instructions = instructions.filter(|s| !s.is_empty());
        let mut pending = instructions;
        let mut compatible = true;
        let items = &mut self.native.history.items;
        items.retain_mut(|item| match item {
            RolloutItem::ResponseItem(message) => refresh_instructions(message, &mut pending),
            RolloutItem::Compacted(compaction) => {
                if let Some(history) = compaction.replacement_history.as_mut() {
                    let mut pending = instructions;
                    history.retain_mut(|message| refresh_instructions(message, &mut pending));
                    compatible &= pending.is_none();
                }
                true
            }
            _ => true,
        });
        (compatible && pending.is_none()).then_some(self)
    }

    fn into_restore(self, store: Arc<InMemoryThreadStore>) -> NativeResult<(Restore, SavedPrefix)> {
        let items = &self.native.history.items;
        let prefix = SavedPrefix {
            source: self.original,
            count: items.len(),
            fingerprint: fingerprint(items)?,
        };
        Ok((
            Restore {
                state: self.native,
                store,
                clear_tools: false,
            },
            prefix,
        ))
    }

    // Hook context and MCP metadata can survive in Core but be absent from the SDK
    // transcript. Apply the same rule to old snapshots and newly completed turns.
    fn requires_sdk_replay(&self) -> bool {
        self.native.history.items.iter().any(|item| match item {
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

    // A hash change forces native compaction before sampling. Core takes the prior
    // settings from the last turn with an instruction or a full context baseline,
    // skipping tool-output-only turns even though they also persist a TurnContext.
    fn previous_comp_hash(&self) -> Option<&str> {
        let turns = self
            .native
            .history
            .items
            .rsplit(|item| matches!(item, RolloutItem::EventMsg(EventMsg::TurnStarted(_))));
        let mut saw_compaction = false;
        for turn in turns {
            let mut context = None;
            let mut baseline = false;
            let mut checkpoint = None;
            for item in turn.iter().rev() {
                match item {
                    RolloutItem::TurnContext(ctx) => context = Some(ctx),
                    RolloutItem::EventMsg(EventMsg::UserMessage(_))
                    | RolloutItem::InterAgentCommunication(_) => baseline = true,
                    RolloutItem::WorldState(state) => baseline |= state.full,
                    RolloutItem::ResponseItem(message) if !baseline => {
                        baseline = is_instruction(message);
                    }
                    // Only the newest complete replacement can bound Core's history.
                    RolloutItem::Compacted(c) if !saw_compaction => {
                        saw_compaction = true;
                        if c.replacement_history.is_some()
                            && c.window_number.is_some()
                            && let Some(metadata) = &c.resume_metadata
                        {
                            checkpoint = Some(metadata);
                            break;
                        }
                    }
                    _ => {}
                }
            }
            // A compaction's companion context supersedes its metadata only on completion.
            if baseline
                && let Some(ctx) = context
                && (checkpoint.is_none()
                    || turn.iter().any(|item| {
                        matches!(item, RolloutItem::EventMsg(EventMsg::TurnComplete(_)))
                    }))
            {
                return ctx.comp_hash.as_deref();
            }
            if let Some(metadata) = checkpoint {
                return metadata
                    .previous_turn_settings
                    .as_ref()?
                    .comp_hash
                    .as_deref();
            }
        }
        None
    }

    // Incremental windows carry their base in history. Core appends changes, so replay
    // the SDK transcript when the retained base is stale or cannot be identified.
    pub(crate) fn matches_model_base(&self, config: &Config, model: &ModelInfo) -> bool {
        let expected = config.base_instructions.clone().unwrap_or_else(|| {
            let text = codex_prompts::render_model_instructions(model);
            if !config.update_plan_enabled && config.model_catalog.is_none() {
                codex_prompts::without_update_plan_instructions(&text)
            } else {
                text
            }
        });
        let mut has_tools = false;
        let mut has_base = false;
        for item in &self.native.history.items {
            let messages = match item {
                RolloutItem::ResponseItem(message) => std::slice::from_ref(message),
                RolloutItem::Compacted(compacted) => {
                    let Some(history) = &compacted.replacement_history else {
                        continue;
                    };
                    has_tools = false;
                    has_base = false;
                    history.as_slice()
                }
                _ => continue,
            };
            for message in messages {
                if message.metadata.as_ref().is_some_and(|m| m.client_authored) {
                    continue;
                }
                let ResponseItem::Message {
                    role,
                    content,
                    internal_chat_message_metadata_passthrough: Some(meta),
                    ..
                } = &message.item
                else {
                    has_tools |= matches!(message.item, ResponseItem::AdditionalTools { .. });
                    continue;
                };
                if role != "developer" {
                    continue;
                }
                let kinds = meta.content_item_kinds.as_deref().unwrap_or_default();
                for (i, kind) in kinds.iter().enumerate() {
                    match kind.as_str() {
                        "model.base_instructions" => {
                            let Some(ContentItem::InputText { text }) = content.get(i) else {
                                return false;
                            };
                            if text != &expected {
                                return false;
                            }
                            has_base = true;
                        }
                        // An older worker may already have appended a replacement.
                        "model.instructions" => return false,
                        _ => {}
                    }
                }
            }
        }
        !has_tools || has_base
    }

    pub(crate) fn matches_policy(&self, policy: SnapshotPolicy, sdk_images: bool) -> bool {
        // Core appends context updates and retains earlier sections. Replay the SDK transcript
        // when the current policy differs or an older snapshot cannot establish it.
        if self.policy.environment_policy != policy.environment_policy
            || self.policy.instruction_policy != policy.instruction_policy
        {
            return false;
        }
        let same_limit = self.policy.truncation_policy == policy.truncation_policy;
        let same_images = self.policy.image_policy == policy.image_policy;
        if same_limit && same_images {
            return true;
        }
        // Core can replace an image with plain text. Only the original SDK input can still
        // distinguish an omitted tool image from an ordinary text result.
        if !same_images && sdk_images {
            return false;
        }
        let incompatible = |message: &ResponseItemEnvelope| match &message.item {
            ResponseItem::Message { content, .. } => {
                !same_images
                    && content
                        .iter()
                        .any(|item| matches!(item, ContentItem::InputImage { .. }))
            }
            ResponseItem::FunctionCallOutput { output, .. }
            | ResponseItem::CustomToolCallOutput { output, .. } => {
                !same_limit
                    || (!same_images
                        && output.content_items().is_some_and(|content| {
                            content.iter().any(|item| {
                                matches!(item, FunctionCallOutputContentItem::InputImage { .. })
                            })
                        }))
            }
            _ => false,
        };
        !self.native.history.items.iter().any(|item| match item {
            RolloutItem::ResponseItem(message) => incompatible(message),
            RolloutItem::Compacted(compacted) => compacted
                .replacement_history
                .as_ref()
                .is_some_and(|history| history.iter().any(incompatible)),
            _ => false,
        })
    }

    // Core can add retained reasoning from before the last user message. Bound its
    // decoded size by the ciphertext length without duplicating Core's decoder estimate.
    fn resume_token_bound(&self, usage: Option<&TokenUsageInfo>, pending: i64) -> i64 {
        let mut tokens =
            pending.saturating_add(usage.map_or(0, |u| u.last_token_usage.total_tokens));
        if usage.is_some_and(|u| u.last_usage_includes_reasoning == Some(true)) {
            return tokens;
        }
        // Pending history can itself contain a new user boundary.
        let mut earlier = pending > 0;
        let mut count = |message: &ResponseItemEnvelope| {
            if !earlier && (message.item.is_user_message() || is_agent_instruction(&message.item)) {
                earlier = true;
            } else if earlier
                && let ResponseItem::Reasoning {
                    encrypted_content: Some(text),
                    ..
                } = &message.item
            {
                tokens = tokens
                    .saturating_add(i64::try_from(text.len().div_ceil(4)).unwrap_or(i64::MAX));
            }
        };
        for item in self.native.history.items.iter().rev() {
            match item {
                RolloutItem::ResponseItem(message) => count(message),
                RolloutItem::Compacted(compacted) => {
                    if let Some(history) = &compacted.replacement_history {
                        history.iter().rev().for_each(&mut count);
                    }
                    break;
                }
                _ => {}
            }
        }
        tokens
    }

    // Match the last nonempty count Core uses to seed a resumed thread.
    pub(crate) fn initial_usage(&self) -> Option<TokenUsageInfo> {
        self.native
            .history
            .items
            .iter()
            .rev()
            .find_map(|item| match item {
                RolloutItem::EventMsg(EventMsg::TokenCount(event)) => event.info.clone(),
                _ => None,
            })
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

fn refresh_instructions(message: &mut ResponseItemEnvelope, pending: &mut Option<&str>) -> bool {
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
    if role != "developer" || content.is_empty() {
        return true;
    }
    let Some(sources) = &mut meta.content_item_metadata else {
        return true;
    };
    // Core groups multiple context fragments in one message. Its two metadata
    // arrays describe positions in content, including any permissions alongside skills.
    for i in (0..sources.len().min(content.len())).rev() {
        if !matches!(
            sources[i].provenance,
            ContentItemProvenance::DeveloperInstructions {
                from_additional_requirements: false
            }
        ) {
            continue;
        }
        if let Some(text) = pending.take() {
            content[i] = input_text(text);
            continue;
        }
        content.remove(i);
        sources.remove(i);
        if let Some(kinds) = &mut meta.content_item_kinds
            && i < kinds.len()
        {
            kinds.remove(i);
        }
    }
    !content.is_empty()
}

#[cfg(test)]
mod tests {
    use super::*;
    use codex_protocol::models::{BaseInstructions, ContentItemMetadata};
    use codex_protocol::protocol::{SessionContextWindow, SessionMeta, SessionMetaLine};
    use codex_protocol::{ContextWindowId, ItemIdGenerator, ResponseItemId, ThreadId};
    use codex_thread_store::{LoadThreadHistoryParams, ThreadStore};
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
            context_window: Some(SessionContextWindow::new(ContextWindowId::new_uuid_v7())),
            ..Default::default()
        };
        let rollout = Rollout {
            version: VERSION,
            policy: SnapshotPolicy::default(),
            thread_id: id,
            items: vec![
                RolloutItem::SessionMeta(Box::new(SessionMetaLine { meta, git: None })),
                event(json!({"type":"task_complete","turn_id":"finished"})),
            ],
        };
        serde_json::from_value(serde_json::to_value(rollout).unwrap()).unwrap()
    }

    fn decode(snapshot: &Snapshot) -> NativeResult<Option<Snapshot>> {
        let mut settings =
            json!({"_thread_state":serde_json::to_string(&snapshot.rollout()).unwrap()});
        let result = take(&mut settings);
        assert!(settings["_thread_state"].is_null());
        result
    }

    #[test]
    fn ordinary_reader_replays_a_tagged_history_and_rejects_a_prepared_root() {
        let mut value = serde_json::to_value(completed().rollout()).unwrap();
        value["codex_revision"] = json!(crate::CODEX_REVISION);
        let mut settings = json!({"_thread_state":value.to_string()});
        assert!(take(&mut settings).unwrap().is_none());
        value["items"].as_array_mut().unwrap().truncate(1);
        let mut settings = json!({"_thread_state":value.to_string()});
        assert!(take(&mut settings).is_err());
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
            state.native.history.items.push(event(input));
            assert_eq!(
                decode(&state)
                    .ok()
                    .flatten()
                    .map(|s| s.boundary().unwrap().to_string())
                    .as_deref(),
                expected
            );
            state.native.history.items.pop();
        }
        state.native.history.items.pop();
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
                "type": "item_completed", "thread_id": state.native.history.thread_id, "turn_id": "finished",
                "item": {
                    "type": "McpToolCall", "id": "call", "server": "local", "tool": "lookup",
                    "arguments": {}, "status": "completed",
                    "result": {"content": [], "_meta": {"private": true}}
                }
            }),
        ] {
            state.native.history.items.insert(1, event(msg));
            assert!(state.for_sdk("wrong", None).is_err());
            assert!(state.for_sdk("finished", None).unwrap().is_none());
            assert!(decode(&state).unwrap().is_none());
            state.native.history.items.remove(1);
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
                    .native
                    .history
                    .items
                    .insert(1, serde_json::from_value(record).unwrap());
                assert!(state.for_sdk("wrong", None).is_err());
                assert!(state.requires_sdk_replay());
                assert!(state.for_sdk("finished", None).unwrap().is_none());
                let mut settings =
                    json!({"_thread_state":serde_json::to_string(&state.rollout()).unwrap()});
                assert!(take(&mut settings).unwrap().is_none());
                assert!(settings["_thread_state"].is_null());
                let mut broken = serde_json::to_value(state.rollout()).unwrap();
                broken["version"] = json!(VERSION + 1);
                let mut settings = json!({"_thread_state":broken.to_string()});
                assert!(take(&mut settings).is_err());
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
        let ids: ItemIdGenerator = Arc::new(|kind| ResponseItemId::with_suffix(kind, "fixture"));
        let stop = build_hook_prompt_message(
            &[HookPromptFragment {
                text: "continue".into(),
                hook_run_id: "run".into(),
                metadata: ContentItemMetadata::tool(None),
            }],
            &ids,
        )
        .unwrap();
        for message in [additional, serde_json::to_value(stop).unwrap()] {
            for record in [
                json!({"type":"response_item","payload":message}),
                json!({"type":"compacted","payload":{"message":"summary","replacement_history":[message]}}),
            ] {
                let mut state = completed();
                state
                    .native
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
            .native
            .history
            .items
            .insert(1, serde_json::from_value(record.clone()).unwrap());
        record["metadata"] = json!({"client_authored":true});
        record["payload"]["internal_chat_message_metadata_passthrough"]["content_item_metadata"]
            [0]["provenance"]["hook"] = json!(true);
        state
            .native
            .history
            .items
            .insert(2, serde_json::from_value(record).unwrap());
        for (role, kind) in [
            ("developer", "generic.developer_instructions"),
            ("user", "unknown"),
        ] {
            state.native.history.items.insert(1, serde_json::from_value(json!({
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
            let items = &mut state.native.history.items;
            items.insert(items.len() - 1, count);
        }
        state
            .native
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

    #[tokio::test]
    async fn resume_compaction_uses_the_current_window_and_resolved_limits() {
        let home = tempfile::tempdir().unwrap();
        let mut config = codex_core::config::ConfigBuilder::default()
            .codex_home(home.path().to_path_buf())
            .build()
            .await
            .unwrap();
        let mut model = codex_models_manager::model_info::model_info_from_slug("fixture");
        model.context_window = Some(100_000);
        model.effective_context_window_percent = 95;
        model.auto_compact_token_limit = None;
        assert!(!reaches_compaction_limit(&config, &model, 89_999));
        assert!(reaches_compaction_limit(&config, &model, 90_000));
        model.auto_compact_token_limit = Some(50_000);
        assert!(reaches_compaction_limit(&config, &model, 50_000));
        config.model_auto_compact_token_limit_scope = AutoCompactTokenLimitScope::BodyAfterPrefix;
        assert!(reaches_compaction_limit(&config, &model, 50_000));
        config.model_auto_compact_token_limit = Some(120_000);
        assert!(!reaches_compaction_limit(&config, &model, 50_000));
        assert!(reaches_compaction_limit(&config, &model, 95_000));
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
        let policy = SnapshotPolicy {
            truncation_policy: Some(TruncationPolicyConfig::tokens(100)),
            ..Default::default()
        };
        let mut state = completed();
        assert!(state.matches_policy(policy, false));
        let output = json!({"type":"custom_tool_call_output","call_id":"call","output":"result"});
        state.native.history.items.insert(
            1,
            serde_json::from_value(json!({
                "type":"compacted","payload":{"message":"summary","replacement_history":[output]}
            }))
            .unwrap(),
        );
        assert!(!state.matches_policy(policy, false));
        state.policy.truncation_policy = Some(TruncationPolicyConfig::bytes(100));
        assert!(!state.matches_policy(policy, false));
        state.policy.truncation_policy = policy.truncation_policy;
        assert!(
            decode(&state)
                .unwrap()
                .unwrap()
                .matches_policy(policy, false)
        );
    }

    #[test]
    fn compacted_images_need_the_same_budget_even_when_absent_from_sdk_input() {
        let policy = SnapshotPolicy {
            image_policy: Some(ImagePolicy {
                unified_budget: false,
                safe_decoder: false,
            }),
            ..Default::default()
        };
        let image = json!({"type":"input_image","image_url":"data:image/png;base64,AA=="});
        for item in [
            json!({"type":"message","role":"user","content":[image]}),
            json!({"type":"function_call_output","call_id":"call","output":[image]}),
        ] {
            let mut state = completed();
            state.native.history.items.insert(
                1,
                serde_json::from_value(json!({
                    "type":"compacted","payload":{"message":"summary","replacement_history":[item]}
                }))
                .unwrap(),
            );
            assert!(!state.matches_policy(policy, false));
            state.policy.image_policy = Some(ImagePolicy {
                unified_budget: true,
                safe_decoder: false,
            });
            assert!(!state.matches_policy(policy, false));
            state.policy = policy;
            assert!(
                decode(&state)
                    .unwrap()
                    .unwrap()
                    .matches_policy(policy, false)
            );
        }
    }

    #[test]
    fn version_and_session_identity_must_match() {
        let mut state = completed();
        let mut broken = serde_json::to_value(state.rollout()).unwrap();
        broken["version"] = json!(VERSION + 1);
        let mut settings = json!({"_thread_state":broken.to_string()});
        assert!(take(&mut settings).is_err());
        state.native.history.thread_id = ThreadId::new();
        assert!(decode(&state).is_err());
        state.native.history.items.remove(0);
        assert!(decode(&state).is_err());
    }

    async fn restore(
        state: Snapshot,
        store: &Arc<InMemoryThreadStore>,
    ) -> (InitialHistory, SavedPrefix) {
        let (restore, prefix) = state.into_restore(Arc::clone(store)).unwrap();
        let opening = crate::engine::harness::open(Some(restore)).await.unwrap();
        let mut initial = opening.initial_history;
        use_current_base(&mut initial);
        (initial, prefix)
    }

    #[tokio::test]
    async fn restore_preserves_skill_history_and_world_state() {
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
            json!({"type":"world_state","payload":{"full":false,"state":{
                "host_skills":{"body":"updated catalog"}
            }}}),
            json!({"type":"compacted","payload":{"message":"summary","replacement_history":[mixed,selected,user]}}),
        ];
        state
            .native
            .history
            .items
            .splice(1..1, records.map(|v| serde_json::from_value(v).unwrap()));
        let expected = serde_json::to_value(&state.native.history.items[1..]).unwrap();
        // Core intentionally skips this host-only field when it reads history.
        // It must remain in the archived record without becoming live tool authority.
        let mut original = serde_json::to_value(state.rollout()).unwrap();
        original["items"][1]["payload"]["internal_chat_message_metadata_passthrough"]["cell_id"] =
            json!("archived-cell");
        let mut settings = json!({"_thread_state": original.to_string()});
        let state = take(&mut settings).unwrap().unwrap();
        let store = Arc::new(InMemoryThreadStore::default());
        let (InitialHistory::Resumed(resumed), prefix) =
            restore(state.with_current_context(None).unwrap(), &store).await
        else {
            panic!("expected resumed history")
        };
        assert_eq!(
            serde_json::to_value(&resumed.history[1..]).unwrap(),
            expected
        );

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
        let exported = prefix
            .export(&saved, SnapshotPolicy::default())
            .unwrap()
            .unwrap();
        assert_eq!(serde_json::from_str::<Value>(&exported).unwrap(), original);

        saved.items.swap(1, 2);
        assert!(
            prefix
                .export(&saved, SnapshotPolicy::default())
                .unwrap()
                .is_none()
        );
        saved.items.truncate(1);
        assert!(
            prefix
                .export(&saved, SnapshotPolicy::default())
                .unwrap()
                .is_none()
        );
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
        state.native.history.items.insert(
            1,
            serde_json::from_value(json!({
                "type":"compacted","payload":{"message":"summary","replacement_history":[message]}
            }))
            .unwrap(),
        );
        // A missing slot in either the rollout or its replacement requires fresh assembly.
        assert!(
            decode(&state)
                .unwrap()
                .unwrap()
                .with_current_context(Some("current"))
                .is_none()
        );
        state.native.history.items.insert(
            1,
            serde_json::from_value(json!({"type":"response_item","payload":message})).unwrap(),
        );
        let mut missing = decode(&state).unwrap().unwrap();
        let RolloutItem::Compacted(compacted) = &mut missing.native.history.items[2] else {
            unreachable!()
        };
        compacted.replacement_history.as_mut().unwrap().clear();
        assert!(missing.with_current_context(Some("current")).is_none());
        let state = decode(&state).unwrap().unwrap();
        let store = Arc::new(InMemoryThreadStore::default());
        let (InitialHistory::Resumed(resumed), _) =
            restore(state.with_current_context(Some("current")).unwrap(), &store).await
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
        let id = state.native.history.thread_id;
        let store = Arc::new(InMemoryThreadStore::default());
        let (InitialHistory::Resumed(resumed), _) =
            restore(state.with_current_context(None).unwrap(), &store).await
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
