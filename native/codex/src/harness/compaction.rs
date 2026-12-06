//! Native context controls, independent of step and spending budgets.
use super::*;
use codex_core::compact::AutoCompactionDisabled;
use codex_extension_api::{ThreadLifecycleContributor, ThreadStartInput};
use std::sync::Weak;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Options {
    pub auto_compact: bool,
    pub auto_compact_token_limit: Option<i64>,
    pub context_reminder_tokens: Option<i64>,
    pub context_window: Option<i64>,
    pub compact_prompt: Option<String>,
    pub post_turn_compact_threshold_percent: Option<u8>,
}

impl Options {
    pub(super) fn validate(&self) -> Result<()> {
        for value in [self.auto_compact_token_limit, self.context_reminder_tokens]
            .into_iter()
            .flatten()
        {
            ensure!(
                self.auto_compact && value > 0,
                "invalid compaction threshold"
            );
        }
        if let Some(window) = self.context_window {
            ensure!(
                window > 0 && window < i64::from(i32::MAX) + 1,
                "invalid context window"
            );
        }
        if let Some(prompt) = &self.compact_prompt {
            ensure!(!prompt.trim().is_empty(), "empty compaction prompt");
        }
        if let Some(percent) = self.post_turn_compact_threshold_percent {
            ensure!(
                percent <= 100 && (self.auto_compact || percent == 0),
                "invalid post-turn compaction"
            );
        }
        Ok(())
    }
}

#[derive(Debug)]
pub(super) struct Policy(pub(super) Weak<ThreadManager>);

impl ThreadLifecycleContributor<Config> for Policy {
    fn on_thread_start<'a>(
        &'a self,
        input: ThreadStartInput<'a, Config>,
    ) -> ExtensionFuture<'a, ()> {
        Box::pin(async move {
            input.thread_store.insert(AutoCompactionDisabled);
        })
    }
}

// Each thread has its own context and can be at a different stage of the turn.
enum Gate {
    Manual,
    Paused,
}

async fn full(thread: &CodexThread) -> bool {
    let Some(info) = thread.token_usage_info().await else {
        return false;
    };
    // Cumulative usage is spend, not context. Resolve the window again on
    // resume, where the caller may have changed the configured limit.
    thread
        .selected_model_info()
        .await
        .usable_context_window()
        .is_some_and(|window| info.last_token_usage.tokens_in_context_window() >= window)
}

pub(super) fn pause() -> Value {
    json!({"failure": {
        "code": "context_window_exceeded",
        "message": "Context window is full. Compact the session before continuing.",
    }})
}

pub(super) async fn can_submit(thread: &CodexThread, manual: bool) -> bool {
    let store = thread.thread_extension_data();
    if store.get::<AutoCompactionDisabled>().is_none() {
        return true;
    }
    store.remove::<Gate>();
    if manual {
        store.insert(Gate::Manual);
        return true;
    }
    !full(thread).await
}

impl ModelRequestContributor for Policy {
    fn budget_exhausted<'a>(&'a self, thread_id: &'a str) -> ExtensionFuture<'a, bool> {
        Box::pin(async move {
            let (Some(manager), Ok(id)) = (self.0.upgrade(), ThreadId::from_string(thread_id))
            else {
                return false;
            };
            let Ok(thread) = manager.get_thread(id).await else {
                return false;
            };
            let store = thread.thread_extension_data();
            if matches!(store.get::<Gate>().as_deref(), Some(Gate::Manual)) || !full(&thread).await
            {
                return false;
            }
            store.insert(Gate::Paused);
            true
        })
    }

    fn request(&self, _: ModelRequestInput<'_>) -> Option<Box<dyn ModelResponseInterceptor>> {
        None
    }
}

pub(super) fn paused(thread: &CodexThread, error: &codex_protocol::protocol::ErrorEvent) -> bool {
    matches!(
        error.codex_error_info,
        Some(CodexErrorInfo::SessionBudgetExceeded)
    ) && matches!(
        thread.thread_extension_data().get::<Gate>().as_deref(),
        Some(Gate::Paused)
    )
}
