//! One metadata-only query in a fresh, bounded isolate of the bundled Code Mode host.
use std::collections::HashSet;
use std::time::Duration;

use anyhow::{Result, bail, ensure};
use codex_code_mode_protocol::normalize_code_mode_identifier;
use codex_core_api::Arg0DispatchPaths;
use codex_plugin_host::PluginProcess;
use codex_plugin_host::protocol::{HostMessage, MAX_SOURCE, Packet, ReturnMode, RuntimeMessage};
use futures::{SinkExt, StreamExt};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use tokio::sync::oneshot;
use tokio::time::timeout;
use tokio_util::sync::CancellationToken;

const MAX_SOURCE_BYTES: usize = 64 * 1024;
const MAX_TOOLS: usize = 4096;
const MAX_NAMES: usize = 100;
const MAX_OUTPUT_BYTES: usize = 16 * 1024;
const CLEANUP_TIME: Duration = Duration::from_secs(2);

// The ordinary gRPC host in 0.173 ignores max_heap_size_bytes. Its plugin mode
// enforces a 64 MiB V8 heap and a watchdog, with no callbacks or host APIs.
// Keep the output and rejection flag outside the query's lexical scope. Only
// Rust decides whether any selected name is valid.
const PRELUDE: &str = r#"
export const browse = (() => {
    let rejected = false;
    let emitted = false;
    let output;
    const stringify = JSON.stringify;
    const isArray = Array.isArray;
    const deny = () => { rejected = true; throw new Error(); };
    const text = names => {
        if (emitted || !isArray(names)) deny();
        emitted = true;
        output = stringify(names);
    };
    Object.defineProperties(globalThis, {
        ALL_TOOLS: {value: Object.freeze(metadata.map(Object.freeze))},
        text: {value: text},
        tools: {value: new Proxy(Object.create(null), {get: deny})},
        notify: {value: deny},
    });
    return async () => {
        await query();
        if (rejected || !emitted) throw new Error();
        return output;
    };
})();
"#;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Query {
    source: String,
    tools: Vec<Metadata>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Metadata {
    name: String,
    description: String,
}

async fn exchange(process: &mut PluginProcess, message: HostMessage) -> Result<RuntimeMessage> {
    let (input, output) = process.pipes();
    let request = Packet {
        instance: 1,
        message,
    };
    input.send(serde_json::to_vec(&request)?.into()).await?;
    let Some(frame) = output.next().await else {
        bail!("Catalog host exited");
    };
    let packet: Packet<RuntimeMessage> = serde_json::from_slice(&frame?)?;
    ensure!(packet.instance == 1, "Unexpected catalog instance");
    Ok(packet.message)
}

async fn execute(process: &mut PluginProcess, source: String) -> Result<String> {
    let ready = exchange(process, HostMessage::Initialize { source }).await?;
    ensure!(
        matches!(ready, RuntimeMessage::Initialized),
        "Invalid catalog query"
    );
    let dispatch = HostMessage::Dispatch {
        id: 1,
        export: "browse".to_owned(),
        return_mode: ReturnMode::MaybeAsync,
    };
    // No pending promise can receive more input. Never resume a cell, surface script
    // errors, or forward diagnostics from the untrusted child.
    match exchange(process, dispatch).await? {
        RuntimeMessage::Reply { id: 1, value } => Ok(value),
        _ => bail!("Catalog query did not finish"),
    }
}

pub async fn run(
    params: Value,
    paths: &Arg0DispatchPaths,
    stopped: &mut oneshot::Receiver<()>,
) -> Result<Value> {
    let query: Query =
        serde_json::from_value(params).map_err(|_| anyhow::anyhow!("Invalid catalog request"))?;
    ensure!(
        !query.source.trim().is_empty() && query.source.len() <= MAX_SOURCE_BYTES,
        "Catalog source must be nonempty and within the byte limit"
    );
    ensure!(query.tools.len() <= MAX_TOOLS, "Catalog has too many tools");
    let mut names = HashSet::new();
    for tool in &query.tools {
        ensure!(
            !tool.name.is_empty()
                && normalize_code_mode_identifier(&tool.name) == tool.name
                && names.insert(tool.name.as_str()),
            "Catalog names must be unique normalized identifiers"
        );
    }
    let metadata = serde_json::to_string(&query.tools)?;
    let program = format!(
        "const metadata = {metadata};\n{PRELUDE}\nasync function query() {{\n{}\n}}",
        query.source
    );
    ensure!(
        program.len() <= MAX_SOURCE,
        "Catalog input exceeds the byte limit"
    );
    let executable = paths
        .codex_self_exe
        .as_ref()
        .ok_or_else(|| anyhow::anyhow!("Catalog host is unavailable"))?
        .with_file_name(format!(
            "codex-code-mode-host{}",
            std::env::consts::EXE_SUFFIX
        ));

    let cancel = CancellationToken::new();
    let startup = PluginProcess::spawn(&executable, &cancel);
    tokio::pin!(startup);
    let ready = tokio::select! {
        biased;
        _ = &mut *stopped => None,
        result = timeout(Duration::from_secs(5), &mut startup) => result.ok(),
    };
    let Some(ready) = ready else {
        cancel.cancel();
        let _ = timeout(CLEANUP_TIME, startup).await;
        bail!("Catalog startup cancelled or timed out");
    };
    let mut process = ready.map_err(|_| anyhow::anyhow!("Catalog host could not start"))?;
    let reply = tokio::select! {
        biased;
        _ = &mut *stopped => None,
        result = timeout(Duration::from_secs(2), execute(&mut process, program)) => {
            result.ok().and_then(Result::ok)
        }
    };
    let closed = timeout(CLEANUP_TIME, process.close()).await;
    let text = reply.ok_or_else(|| anyhow::anyhow!("Catalog query failed"))?;
    ensure!(
        matches!(closed, Ok(Ok(exit)) if exit.group_termination_error.is_none()),
        "Catalog host cleanup failed"
    );
    ensure!(
        text.len() <= MAX_OUTPUT_BYTES,
        "Catalog output exceeds the byte limit"
    );
    let selected: Vec<String> = serde_json::from_str(&text)
        .map_err(|_| anyhow::anyhow!("Catalog output must be a JSON array of names"))?;
    ensure!(
        selected.len() <= MAX_NAMES,
        "Catalog selected too many tools"
    );
    let mut unique = HashSet::new();
    ensure!(
        selected
            .iter()
            .all(|name| names.contains(name.as_str()) && unique.insert(name)),
        "Catalog output contains unknown or duplicate names"
    );
    Ok(serde_json::to_value(selected)?)
}
