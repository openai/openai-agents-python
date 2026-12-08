//! Supply the exit status that the native Bash hook's text response omits.
//! Keep the hook under the original executor's timeout and decision handling.

mod sandbox;

use std::collections::VecDeque;
use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use anyhow::{Result, ensure};
use base64::{Engine, engine::general_purpose::STANDARD};
use codex_core::shell::{ShellType, default_user_shell};
use codex_core_api::{AbsolutePathBuf, Config, ExtensionRegistryBuilder};
use codex_extension_api::{
    CommandStartInput, ExtensionData, ExtensionFuture, ToolLifecycleContributor,
    ToolLifecycleFuture, TurnLifecycleContributor,
};
use codex_protocol::hooks::{HookEventsToml, HookHandlerConfig, MatcherGroup};
use codex_protocol::items::{CommandExecutionStatus, TurnItem};
use codex_protocol::models::PermissionProfile;
use codex_protocol::permissions::{FileSystemAccessMode, FileSystemSandboxEntry};
use tokio::sync::watch;
use tokio::time::timeout;
use tokio_util::task::AbortOnDropHandle;

const INPUT_FILTER: &str = include_str!("hook_input.py");

// The native item callback runs before the public event queue. A slow stream
// consumer must not prevent a hook from seeing an already completed command.
struct Completions {
    results: watch::Sender<Results>,
    local: Option<tempfile::TempDir>,
}

impl Completions {
    fn update(&self, change: impl FnOnce(&mut VecDeque<Entry>) -> bool) {
        self.results.send_if_modified(|state| {
            if !change(&mut state.entries) {
                return false;
            }
            // Atomic replacement gives sibling hooks a consistent view. A missing
            // snapshot leaves the original hook JSON intact.
            if let Some(dir) = &self.local {
                let next = publish(dir.path(), &state.entries).ok();
                // If replacement fails, invalidate the old snapshot via its open
                // handle even when the directory no longer permits deletion.
                if next.is_none()
                    && let Some(previous) = &state.snapshot
                {
                    let _ = previous.set_len(0);
                }
                state.snapshot = next;
            }
            true
        });
    }
}

fn publish(dir: &Path, entries: &VecDeque<Entry>) -> Result<fs::File> {
    let mut next = tempfile::NamedTempFile::new_in(dir)?;
    next.write_all(&serde_json::to_vec(entries)?)?;
    Ok(next.persist(dir.join("status.json"))?)
}

#[derive(Clone, Copy, serde::Serialize)]
enum Status {
    Pending,
    Finished(Option<i32>),
}

#[derive(serde::Serialize)]
struct Entry {
    thread: String,
    call: String,
    status: Status,
}

#[derive(Default)]
struct Results {
    entries: VecDeque<Entry>,
    snapshot: Option<fs::File>,
}

pub(super) struct HookStatus {
    completions: Arc<Completions>,
    forwarding: Option<AbortOnDropHandle<()>>,
}

// Match the native hook engine's exact-name lists, wildcards and regexes.
fn matches_bash(group: &MatcherGroup) -> bool {
    let pattern = group.matcher.as_deref().unwrap_or_default();
    if pattern.is_empty() || pattern == "*" {
        return true;
    }
    if pattern
        .chars()
        .all(|ch| ch.is_ascii_alphanumeric() || ch == '_' || ch == '|')
    {
        return pattern.split('|').any(|name| name == "Bash");
    }
    regex::Regex::new(pattern).is_ok_and(|re| re.is_match("Bash"))
}

// Protect a writable SDK cache before any local command can start, including
// commands that might still be running when the first hook session opens.
pub(super) fn local_status_root(
    scratch: &Path,
    workspace: &Path,
    profile: &mut PermissionProfile,
    has_post_hooks: bool,
) -> Result<Option<PathBuf>> {
    let Ok(cache) = super::sdk_cache_path() else {
        return Ok(None);
    };
    let mut policy = profile.file_system_sandbox_policy();
    // Check each component before resolving the path. Protecting the target
    // does not keep an earlier command from replacing the link.
    ensure!(
        !cache.ancestors().any(|component| {
            component.is_symlink()
                && component
                    .parent()
                    .is_some_and(|parent| policy.can_write_local_path_with_cwd(parent, workspace))
        }),
        "the SDK cache path includes a replaceable symlink. Repair the link or move the user cache outside command-writable paths"
    );
    let writable = policy.can_write_local_path_with_cwd(&cache, workspace);
    if cache.is_symlink() || (!writable && !has_post_hooks) {
        return Ok(None);
    }
    let valid = super::prepare_sdk_cache(&cache, scratch).is_ok();
    // Guard existing directories even when a later session must repair the mode.
    if writable {
        policy.entries.push(FileSystemSandboxEntry::new(
            AbsolutePathBuf::from_absolute_path(&cache)?.into(),
            FileSystemAccessMode::Read,
        ));
        *profile =
            PermissionProfile::from_runtime_permissions(&policy, profile.network_sandbox_policy());
    }
    Ok(valid.then_some(cache))
}

impl HookStatus {
    pub(super) fn install(
        hooks: &mut HookEventsToml,
        python: Option<&str>,
        root: Option<&Path>,
    ) -> Result<Option<Self>> {
        if !hooks.post_tool_use.iter().any(matches_bash) {
            return Ok(None);
        }
        let local = if let Some(python) = python {
            ensure!(
                Path::new(python).is_absolute(),
                "missing local hook interpreter"
            );
            // An unavailable or unsafe cache must not skip a user's hook.
            let Some(dir) = root.and_then(|path| {
                tempfile::Builder::new()
                    .prefix("hook-")
                    .tempdir_in(path)
                    .ok()
            }) else {
                return Ok(None);
            };
            let location =
                STANDARD.encode(dir.path().join("status.json").to_string_lossy().as_bytes());
            let powershell = default_user_shell().name() == ShellType::PowerShell.name();
            for group in hooks.post_tool_use.iter_mut().filter(|g| matches_bash(g)) {
                for handler in &mut group.hooks {
                    if let HookHandlerConfig::Command { command, .. } = handler {
                        *command = filter_command(python, &location, command, powershell);
                    }
                }
            }
            Some(dir)
        } else {
            None
        };
        Ok(Some(Self {
            completions: Arc::new(Completions {
                results: watch::Sender::new(Results::default()),
                local,
            }),
            forwarding: None,
        }))
    }

    pub(super) fn register(&self, extensions: &mut ExtensionRegistryBuilder<Config>) {
        extensions.tool_lifecycle_contributor(self.completions.clone());
        extensions.turn_lifecycle_contributor(self.completions.clone());
    }
}

impl ToolLifecycleContributor for Completions {
    fn on_command_start<'a>(&'a self, input: CommandStartInput<'a>) -> ToolLifecycleFuture<'a> {
        let thread = input.thread_store.level_id();
        let call = input.call_id;
        self.update(|entries| {
            // Reuse within the window is ambiguous: an earlier command's hook
            // might still be running. Never give either command the other's code.
            if let Some(old) = entries
                .iter_mut()
                .find(|e| e.thread == thread && e.call == call)
            {
                old.status = Status::Finished(None);
                return true;
            }
            entries.push_back(Entry {
                thread: thread.to_owned(),
                call: call.to_owned(),
                status: Status::Pending,
            });
            if entries.len() > 128 {
                entries.pop_front();
            }
            true
        });
        Box::pin(std::future::ready(()))
    }
}

impl TurnLifecycleContributor for Completions {
    fn on_item_completed<'a>(
        &'a self,
        thread: &'a ExtensionData,
        _turn: &'a ExtensionData,
        item: &'a TurnItem,
    ) -> ExtensionFuture<'a, ()> {
        if let TurnItem::CommandExecution(command) = item {
            self.update(|entries| {
                let Some(entry) = entries
                    .iter_mut()
                    .find(|e| e.thread == thread.level_id() && e.call == command.id)
                else {
                    return false;
                };
                if matches!(entry.status, Status::Pending) {
                    // The executor uses -1 when it cannot provide a process status.
                    entry.status = Status::Finished(command.exit_code.filter(|code| {
                        *code != -1
                            && matches!(
                                command.status,
                                CommandExecutionStatus::Completed | CommandExecutionStatus::Failed
                            )
                    }));
                    return true;
                }
                false
            });
        }
        Box::pin(std::future::ready(()))
    }
}

async fn exit_code(
    results: &mut watch::Receiver<Results>,
    thread: &str,
    call: &str,
) -> Option<i32> {
    // write_stdin can collect the result before the background watcher has
    // published completion. Only wait for a matching command still in flight.
    let find = |state: &Results| {
        state
            .entries
            .iter()
            .find(|e| e.thread == thread && e.call == call)
            .map(|e| e.status)
    };
    let ready = results.wait_for(|entries| !matches!(find(entries), Some(Status::Pending)));
    let entries = timeout(Duration::from_millis(300), ready)
        .await
        .ok()?
        .ok()?;
    match find(&entries) {
        Some(Status::Finished(code)) => code,
        _ => None,
    }
}

fn filter_command(python: &str, location: &str, command: &str, powershell: bool) -> String {
    if powershell {
        // Preserve the input as a single string, including on Windows PowerShell
        // where a native pipeline can otherwise replace non-ASCII characters.
        let python = python.replace('\'', "''");
        let script = STANDARD.encode(INPUT_FILTER);
        return format!(
            r#"ForEach-Object {{
    $sdkData = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($_))
    $sdkResult = $sdkData | & '{python}' -I -S -c 'import sys,base64;exec(base64.b64decode(sys.argv.pop()))' '{location}' encoded {script}
    if ($? -and $sdkResult) {{ [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($sdkResult)) }} else {{ $_ }}
    $global:LASTEXITCODE = 0
}} | {command}"#
        );
    }
    // The pinned executor reads one JSON line into codex_hook_input, then pipes
    // it without a newline to the command. Preserve that EOF and the exit status
    // of the entire original script, even if the interpreter cannot start.
    let quote = |s: &str| format!("'{}'", s.replace('\'', "'\\''"));
    format!(
        "sdk_input=$({} -I -S -c {} '{location}') || sdk_input=$codex_hook_input\nprintf '%s' \"$sdk_input\" | (\n{command}\n)",
        quote(python),
        quote(INPUT_FILTER)
    )
}
