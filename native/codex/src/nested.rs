//! Keep a foreground script from advancing past a callback owned by the Runner.

use std::collections::HashMap;
use std::sync::Mutex;

use codex_extension_api::{
    ExtensionData, ToolCallSource, ToolFinishInput, ToolLifecycleFuture, ToolStartInput,
};
use codex_protocol::ResponseItemId;
use tokio::sync::oneshot;

struct Invocation<T> {
    origin: Option<ResponseItemId>,
    pending: Option<T>,
}

#[derive(Default)]
struct Active {
    scripts_started: u64,
    scripts: HashMap<String, Invocation<oneshot::Receiver<()>>>,
    calls: HashMap<String, Invocation<oneshot::Sender<()>>>,
}

pub(crate) fn start(input: &ToolStartInput<'_>) {
    let id = || input.call_id.to_owned();
    let origin = || input.originating_item_id.cloned();
    if matches!(input.source, ToolCallSource::CodeMode { .. }) {
        if let Some(active) = input.thread_store.get::<Mutex<Active>>() {
            active.lock().unwrap().calls.insert(
                id(),
                Invocation {
                    origin: origin(),
                    pending: None,
                },
            );
        }
    } else if input.tool_name.is_default_namespace()
        && matches!(input.tool_name.name.as_str(), "exec" | "wait")
    {
        let active = input.thread_store.get_or_init(Mutex::<Active>::default);
        let mut active = active.lock().unwrap();
        active.scripts_started += 1;
        active.scripts.insert(
            id(),
            Invocation {
                origin: origin(),
                pending: None,
            },
        );
    }
}

// Check and claim under the same lock as completion. A cell that already yielded
// can no longer be held back from starting another sample.
pub(crate) fn hold(store: &ExtensionData, outer: &str, call: &str) -> bool {
    let Some(active) = store.get::<Mutex<Active>>() else {
        return false;
    };
    let mut active = active.lock().unwrap();
    let Active {
        scripts_started,
        scripts,
        calls,
    } = &mut *active;
    if scripts.len() != 1 || calls.len() != 1 {
        return false;
    }
    let (Some(script), Some(inner)) = (scripts.get_mut(outer), calls.get_mut(call)) else {
        return false;
    };
    // Some endpoints omit item IDs. The first cell is unambiguous even then;
    // later cells can share a thread with background work from an earlier one.
    if inner.pending.is_some()
        || inner.origin != script.origin
        || (inner.origin.is_none() && *scripts_started > 1)
    {
        return false;
    }
    let (tx, rx) = oneshot::channel();
    inner.pending = Some(tx);
    script.pending = Some(rx);
    true
}

pub(crate) fn finish(input: &ToolFinishInput<'_>) -> ToolLifecycleFuture<'static> {
    if let Some(active) = input.thread_store.get::<Mutex<Active>>() {
        let mut active = active.lock().unwrap();
        if matches!(input.source, ToolCallSource::CodeMode { .. }) {
            active.calls.remove(input.call_id);
        } else if let Some(done) = active.scripts.remove(input.call_id).and_then(|s| s.pending) {
            // The cell may yield while the SDK is still checking or invoking the
            // function. Its completion (including cancellation) drops the sender.
            return Box::pin(async move {
                let _ = done.await;
            });
        }
    }
    Box::pin(std::future::ready(()))
}
