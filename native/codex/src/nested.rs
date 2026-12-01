//! Hold the active code-mode cell while Runner services its nested function.

use codex_extension_api::{
    ExtensionData, ToolCallSource, ToolFinishInput, ToolLifecycleFuture, ToolStartInput,
};
use codex_protocol::ResponseItemId;
use std::collections::HashMap;
use std::sync::Mutex;
use tokio::sync::oneshot;

struct Call<T> {
    origin: Option<ResponseItemId>,
    completion: Option<T>,
}

#[derive(Default)]
struct Calls {
    cells_started: u64,
    cells: HashMap<String, Call<oneshot::Receiver<()>>>,
    nested: HashMap<String, Call<oneshot::Sender<()>>>,
}

pub(crate) fn start(input: &ToolStartInput<'_>) {
    let origin = input.originating_item_id.cloned();
    if matches!(input.source, ToolCallSource::CodeMode { .. }) {
        if let Some(calls) = input.thread_store.get::<Mutex<Calls>>() {
            calls.lock().unwrap().nested.insert(
                input.call_id.to_owned(),
                Call {
                    origin,
                    completion: None,
                },
            );
        }
    } else if input.tool_name.is_default_namespace()
        && matches!(input.tool_name.name.as_str(), "exec" | "wait")
    {
        let calls = input.thread_store.get_or_init(Mutex::<Calls>::default);
        let mut calls = calls.lock().unwrap();
        calls.cells_started += 1;
        calls.cells.insert(
            input.call_id.to_owned(),
            Call {
                origin,
                completion: None,
            },
        );
    }
}

pub(crate) fn hold(store: &ExtensionData, outer: &str, call_id: &str) -> bool {
    let Some(calls) = store.get::<Mutex<Calls>>() else {
        return false;
    };
    let mut calls = calls.lock().unwrap();
    let Calls {
        cells_started,
        cells,
        nested,
    } = &mut *calls;
    if cells.len() != 1 || nested.len() != 1 {
        return false;
    }
    let (Some(cell), Some(call)) = (cells.get_mut(outer), nested.get_mut(call_id)) else {
        return false;
    };
    // Without item IDs a previous cell may still own a background task.
    if call.completion.is_some()
        || cell.origin != call.origin
        || (call.origin.is_none() && *cells_started > 1)
    {
        return false;
    }
    let (done, wait) = oneshot::channel();
    cell.completion = Some(wait);
    call.completion = Some(done);
    true
}

pub(crate) fn finish(input: &ToolFinishInput<'_>) -> ToolLifecycleFuture<'static> {
    let wait = input.thread_store.get::<Mutex<Calls>>().and_then(|calls| {
        let mut calls = calls.lock().unwrap();
        if matches!(input.source, ToolCallSource::CodeMode { .. }) {
            calls.nested.remove(input.call_id);
            None
        } else {
            calls.cells.remove(input.call_id)?.completion
        }
    });
    Box::pin(async move {
        if let Some(wait) = wait {
            let _ = wait.await;
        }
    })
}
