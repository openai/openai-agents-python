//! Application-selected staging and turn-scoped custom skill reads, never a host fallback.
use super::*;
use codex_exec_server::{
    CreateDirectoryOptions, GetMetadataOptions, ReadFileOptions, WriteFileOptions,
};
use std::collections::{BTreeMap, BTreeSet};

#[derive(Clone, Deserialize)]
#[serde(deny_unknown_fields)]
struct Bundle {
    name: String,
    description: String,
    owner: String,
    directory: String,
    files: BTreeMap<String, Vec<u8>>,
    previous: Option<PreviousBundle>,
}

#[derive(Clone, Deserialize)]
#[serde(deny_unknown_fields)]
struct PreviousBundle {
    directory: String,
    owner: String,
}

fn checked_skill_path(cwd: &PathUri, directory: &str) -> Result<String> {
    let path = cwd
        .join(directory)?
        .join("SKILL.md")?
        .inferred_native_path_string();
    ensure!(
        path.len() <= 1024,
        "executor skill path exceeds the stock 1024 UTF-8 byte limit"
    );
    Ok(path)
}

fn component(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 64
        && value != "."
        && value != ".."
        && !value.ends_with('.')
        && value
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b"._-".contains(&byte))
}

impl Bundle {
    fn validate(&self) -> Result<()> {
        ensure!(
            component(&self.name) && self.name.len() <= 63,
            "invalid skill name"
        );
        ensure!(
            !self.description.trim().is_empty() && self.description.len() <= 4096,
            "invalid skill description"
        );
        ensure!(
            self.owner.len() == 64 && self.owner.bytes().all(|b| b.is_ascii_hexdigit()),
            "invalid skill owner grant"
        );
        let suffix = self
            .directory
            .strip_prefix(".sdk_skill_")
            .unwrap_or_default();
        ensure!(
            suffix.len() == 32 && suffix.bytes().all(|b| b.is_ascii_hexdigit()),
            "invalid skill destination"
        );
        ensure!(
            !self.files.is_empty() && self.files.len() <= 64 && self.files.contains_key("SKILL.md"),
            "invalid skill manifest"
        );
        ensure!(
            self.files.values().map(Vec::len).sum::<usize>() <= 2 * 1024 * 1024,
            "skill byte limit exceeded"
        );
        let mut folded = BTreeSet::new();
        for path in self.files.keys() {
            let parts: Vec<_> = path.split('/').collect();
            ensure!(
                path.len() <= 1024 && parts.len() <= 16 && parts.iter().all(|part| component(part)),
                "invalid skill file path"
            );
            ensure!(
                path == "SKILL.md"
                    || (parts.len() >= 2
                        && matches!(parts[0], "scripts" | "references" | "assets")),
                "invalid skill file category"
            );
            ensure!(
                folded.insert(path.to_ascii_lowercase()),
                "duplicate skill file path"
            );
        }
        for path in &folded {
            ensure!(
                !folded
                    .iter()
                    .any(|other| other.starts_with(&format!("{path}/"))),
                "conflicting skill file paths"
            );
        }
        Ok(())
    }
}

impl Session {
    pub async fn materialize_skill(&self, params: Value) -> Result<Value> {
        let bundle: Bundle = serde_json::from_value(params).context("invalid skill request")?;
        bundle.validate()?;
        let (id, cwd) = self
            .skill_environment
            .as_ref()
            .context("select an executor for skills")?;
        checked_skill_path(cwd, &bundle.directory)?;
        let environment = self
            .skill_environments
            .get_environment(id)
            .context("selected skill executor is unavailable")?;
        // Only the selected executor supplies filesystem operations. Never use std::fs here.
        let fs = environment.get_filesystem();
        ensure!(
            fs.canonicalize(cwd, None).await? == *cwd,
            "skill workspace was redirected"
        );
        let root = cwd.join(&bundle.directory)?;
        fs.create_directory(
            &root,
            CreateDirectoryOptions {
                recursive: false,
                follow_symlinks: false,
            },
            None,
        )
        .await
        .context("claim exclusive skill directory")?;
        let mut directories = BTreeSet::new();
        for path in bundle.files.keys() {
            let mut parts: Vec<_> = path.split('/').collect();
            parts.pop();
            for count in 1..=parts.len() {
                directories.insert(parts[..count].join("/"));
            }
        }
        for path in directories {
            let target = root.join(&path)?;
            fs.create_directory(
                &target,
                CreateDirectoryOptions {
                    recursive: false,
                    follow_symlinks: false,
                },
                None,
            )
            .await?;
        }
        for (path, contents) in &bundle.files {
            let target = root.join(path)?;
            fs.write_file(
                &target,
                contents.clone(),
                WriteFileOptions {
                    follow_symlinks: false,
                },
                None,
            )
            .await
            .context("write reviewed skill file")?;
        }
        self.verify_skill_files(&bundle).await?;
        self.programmatic_skills.replace_staged(bundle)?;
        Ok(Value::Null)
    }

    async fn verify_skill_files(&self, bundle: &Bundle) -> Result<BTreeMap<String, Vec<u8>>> {
        let (id, cwd) = self
            .skill_environment
            .as_ref()
            .context("select an executor for skills")?;
        checked_skill_path(cwd, &bundle.directory)?;
        let environment = self
            .skill_environments
            .get_environment(id)
            .context("selected skill executor is unavailable")?;
        let fs = environment.get_filesystem();
        ensure!(
            fs.canonicalize(cwd, None).await? == *cwd,
            "skill workspace was redirected"
        );
        let root = cwd.join(&bundle.directory)?;
        let mut verified = BTreeMap::new();
        for (path, expected) in &bundle.files {
            let target = root.join(path)?;
            ensure!(
                fs.canonicalize(&target, None).await? == target,
                "skill file was redirected"
            );
            let metadata = fs
                .get_metadata(
                    &target,
                    GetMetadataOptions {
                        follow_symlinks: false,
                    },
                    None,
                )
                .await?;
            ensure!(
                metadata.is_file && metadata.size == expected.len() as u64,
                "skill file metadata changed"
            );
            let actual = fs
                .read_file(
                    &target,
                    ReadFileOptions {
                        follow_symlinks: false,
                    },
                    None,
                )
                .await
                .context("read staged skill file")?;
            ensure!(actual == *expected, "staged skill bytes changed");
            verified.insert(path.clone(), actual);
        }
        Ok(verified)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rejects_escaping_and_colliding_files_before_executor_access() {
        for path in [
            "../escape",
            "/host/file",
            "scripts\\escape",
            "scripts/../escape",
            "assets//file",
        ] {
            let bundle = Bundle {
                name: "guide".into(),
                description: "Guide".into(),
                owner: "a".repeat(64),
                directory: format!(".sdk_skill_{}", "a".repeat(32)),
                previous: None,
                files: [("SKILL.md".into(), vec![]), (path.into(), vec![])].into(),
            };
            assert!(bundle.validate().is_err());
        }
        let bundle = Bundle {
            name: "guide".into(),
            description: "Guide".into(),
            owner: "a".repeat(64),
            directory: format!(".sdk_skill_{}", "a".repeat(32)),
            previous: None,
            files: [
                ("SKILL.md".into(), vec![]),
                ("scripts/A".into(), vec![]),
                ("scripts/a/child".into(), vec![]),
            ]
            .into(),
        };
        assert!(bundle.validate().is_err());
    }

    #[test]
    fn executor_paths_use_uri_joins_on_every_host() {
        let cwd: PathUri = serde_json::from_value(json!("file:///workspace")).unwrap();
        let target = cwd.join(".sdk_skill_test/references/rule.txt").unwrap();
        assert_eq!(
            serde_json::to_value(target).unwrap(),
            json!("file:///workspace/.sdk_skill_test/references/rule.txt")
        );
    }
}

use codex_extension_api::{
    ContextualUserFragment, ExtensionData, ExtensionMetrics, TurnInputContext, TurnInputContributor,
};
use codex_skills_extension::SkillProviderSource;
use codex_skills_extension::catalog::{
    SkillAuthority, SkillCatalog, SkillCatalogEntry, SkillPackageId, SkillProviderError,
    SkillReadResult, SkillResourceId, SkillSearchResult, SkillSourceKind,
};
use codex_skills_extension::provider::{
    SkillListQuery, SkillProvider, SkillProviderFuture, SkillReadRequest, SkillSearchRequest,
};

const SOURCE_KIND: &str = "sdk-programmatic-skills";

struct ApprovedPackage {
    name: String,
    description: String,
    main: String,
    display_path: String,
    resources: BTreeMap<String, Vec<u8>>,
}

#[derive(Default)]
struct ActiveGrant {
    root_thread_id: String,
    selections: Vec<(String, PathBuf)>,
    turn_id: Option<String>,
    packages: BTreeMap<String, ApprovedPackage>,
}

fn selected_skills(input: &[UserInput]) -> Vec<(String, PathBuf)> {
    input
        .iter()
        .filter_map(|part| match part {
            UserInput::Skill { name, path } => Some((name.clone(), path.clone())),
            _ => None,
        })
        .collect()
}

impl ActiveGrant {
    fn bind_root_turn(&mut self, thread_id: &str, input: &[UserInput], turn_id: &str) {
        if self.turn_id.is_none()
            && self.root_thread_id == thread_id
            && !self.selections.is_empty()
            && self.selections == selected_skills(input)
        {
            self.turn_id = Some(turn_id.to_owned());
        }
    }

    fn permits(&self, turn_id: Option<&str>) -> bool {
        self.turn_id
            .as_deref()
            .is_some_and(|bound| Some(bound) == turn_id)
    }
}

#[derive(Default)]
pub(super) struct ProgrammaticSkills {
    staged: Mutex<BTreeMap<String, Bundle>>,
    // The native worker admits one root turn at a time. No active catalog survives
    // that turn; filesystem contents alone never recreate this application grant.
    active: Mutex<Option<ActiveGrant>>,
}

impl ProgrammaticSkills {
    fn replace_staged(&self, bundle: Bundle) -> Result<()> {
        let mut staged = self
            .staged
            .lock()
            .map_err(|_| anyhow::anyhow!("skill registry unavailable"))?;
        if let Some(previous) = &bundle.previous {
            ensure!(
                previous.directory != bundle.directory,
                "invalid skill replacement"
            );
            ensure!(
                staged
                    .get(&previous.directory)
                    .is_some_and(|old| old.owner == previous.owner),
                "previous skill binding is unavailable"
            );
            staged.remove(&previous.directory);
        }
        staged.insert(bundle.directory.clone(), bundle);
        Ok(())
    }
}

pub(super) fn provider_source(provider: Arc<ProgrammaticSkills>) -> SkillProviderSource {
    SkillProviderSource::new(SkillSourceKind::custom(SOURCE_KIND), SOURCE_KIND, provider)
}

pub(super) struct TurnGrant(Arc<ProgrammaticSkills>);

impl Drop for TurnGrant {
    fn drop(&mut self) {
        if let Ok(mut active) = self.0.active.lock() {
            *active = None;
        }
    }
}

impl TurnInputContributor for ProgrammaticSkills {
    fn contribute<'a>(
        &'a self,
        input: TurnInputContext<'a>,
        _extension_metrics: Option<Arc<dyn ExtensionMetrics>>,
        _session_store: &'a ExtensionData,
        thread_store: &'a ExtensionData,
        _turn_store: &'a ExtensionData,
    ) -> ExtensionFuture<'a, Vec<Box<dyn ContextualUserFragment + Send>>> {
        Box::pin(async move {
            if let Ok(mut slot) = self.active.lock() {
                if let Some(grant) = slot.as_mut() {
                    grant.bind_root_turn(
                        &thread_store.level_id().to_string(),
                        &input.user_input,
                        &input.turn_id,
                    );
                }
            }
            // Stock skills own selection and prompt reads. Never synthesize fragments.
            Vec::new()
        })
    }
}

impl SkillProvider for ProgrammaticSkills {
    fn list<'a>(&'a self, query: SkillListQuery<'a>) -> SkillProviderFuture<'a, SkillCatalog> {
        Box::pin(async move {
            let mut catalog = SkillCatalog::default();
            let slot = self
                .active
                .lock()
                .map_err(|_| SkillProviderError::new("skill grant unavailable"))?;
            let Some(grant) = slot.as_ref() else {
                return Ok(catalog);
            };
            // Initial prompt discovery uses a thread id. Only the contributor can
            // bind the verified selection to its actual root turn id.
            if !grant.permits(query.turn_id.as_deref()) {
                return Ok(catalog);
            }
            for (id, package) in &grant.packages {
                catalog.push_entry(
                    SkillCatalogEntry::new(
                        SkillPackageId(id.clone()),
                        SkillAuthority::new(SkillSourceKind::custom(SOURCE_KIND), SOURCE_KIND),
                        &package.name,
                        &package.description,
                        SkillResourceId::new(&package.main),
                    )
                    .with_display_path(&package.display_path),
                );
            }
            Ok(catalog)
        })
    }

    fn read<'a>(
        &'a self,
        request: SkillReadRequest<'a>,
    ) -> SkillProviderFuture<'a, SkillReadResult> {
        Box::pin(async move {
            let slot = self
                .active
                .lock()
                .map_err(|_| SkillProviderError::new("skill grant unavailable"))?;
            let package = slot
                .as_ref()
                .filter(|grant| grant.turn_id.is_some())
                .and_then(|grant| grant.packages.get(&request.package.0))
                .filter(|_| {
                    request.authority
                        == SkillAuthority::new(SkillSourceKind::custom(SOURCE_KIND), SOURCE_KIND)
                })
                .ok_or_else(|| {
                    SkillProviderError::new("skill package is outside the active grant")
                })?;
            let bytes = package
                .resources
                .get(request.resource.as_str())
                .ok_or_else(|| {
                    SkillProviderError::new("skill resource is outside the reviewed manifest")
                })?;
            let contents = std::str::from_utf8(bytes)
                .map_err(|_| SkillProviderError::new("selected skill resource is not UTF-8 text"))?
                .to_owned();
            // No ambient filesystem access: only bytes revalidated in the selected
            // executor immediately before this turn was admitted are readable here.
            Ok(SkillReadResult {
                resource: request.resource,
                contents,
            })
        })
    }

    fn search(&self, _request: SkillSearchRequest) -> SkillProviderFuture<'_, SkillSearchResult> {
        Box::pin(async { Ok(SkillSearchResult::default()) })
    }
}

#[derive(Deserialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
enum SelectedInput {
    Text {
        text: String,
    },
    Skill {
        name: String,
        directory: String,
        owner: String,
    },
}

impl Session {
    pub(super) async fn skill_input(
        &self,
        params: Value,
        request_id: &RequestId,
        input: &mut Input,
        output: &Output,
    ) -> Result<(Vec<UserInput>, TurnGrant)> {
        let mut user_input = Vec::new();
        let mut packages = BTreeMap::new();
        if let Some(parts) = params.get("input") {
            let parts: Vec<SelectedInput> = serde_json::from_value(parts.clone())
                .map_err(|_| RunFailure::new("invalid_input", "invalid typed skill input"))?;
            ensure!(
                !parts.is_empty() && parts.len() <= 32,
                "supply one to 32 input parts"
            );
            for part in parts {
                match part {
                    SelectedInput::Text { text } => user_input.push(UserInput::Text {
                        text,
                        text_elements: Vec::new(),
                    }),
                    SelectedInput::Skill {
                        name,
                        directory,
                        owner,
                    } => {
                        let bundle = self
                            .programmatic_skills
                            .staged
                            .lock()
                            .map_err(|_| anyhow::anyhow!("skill registry unavailable"))?
                            .get(&directory)
                            .cloned()
                            .filter(|bundle| bundle.owner == owner && bundle.name == name)
                            .ok_or_else(|| {
                                RunFailure::new(
                                    "skill_unavailable",
                                    "skill selection is outside this session's grant",
                                )
                            })?;
                        let verified = {
                            let verification = self.verify_skill_files(&bundle);
                            tokio::pin!(verification);
                            loop {
                                tokio::select! {
                                    result = &mut verification => break result.map_err(|_| {
                                        RunFailure::new(
                                            "skill_unavailable",
                                            "selected executor skill files changed or are unreadable",
                                        )
                                    })?,
                                    line = input.recv() => {
                                        let line = line.ok_or_else(admission_denied)?;
                                        match serde_json::from_str::<JSONRPCMessage>(&line)
                                            .map_err(|_| admission_denied())? {
                                            JSONRPCMessage::Notification(n) if n.method == "interrupt" => {
                                                if n.params.unwrap_or_default()["request_id"] == json!(request_id) {
                                                    return Err(admission_denied());
                                                }
                                            }
                                            JSONRPCMessage::Response(_) => {}
                                            _ => return Err(admission_denied()),
                                        }
                                    }
                                }
                            }
                        };
                        let (_, cwd) = self
                            .skill_environment
                            .as_ref()
                            .context("select an executor for skills")?;
                        let main = checked_skill_path(cwd, &bundle.directory)?;
                        // Authority identifies the registered provider. The package
                        // carries the opaque owner and manifest identity; resource
                        // ids remain beneath that package, never ambient paths.
                        let id = format!("{owner}/{directory}");
                        let resources = verified
                            .into_iter()
                            .map(|(path, bytes)| (format!("{id}/{path}"), bytes))
                            .collect();
                        packages.insert(
                            id.clone(),
                            ApprovedPackage {
                                name: name.clone(),
                                description: bundle.description,
                                main: format!("{id}/SKILL.md"),
                                display_path: main.clone(),
                                resources,
                            },
                        );
                        user_input.push(UserInput::Skill {
                            name,
                            path: PathBuf::from(main),
                        });
                    }
                }
            }
        } else {
            let text = params["text"]
                .as_str()
                .filter(|text| !text.trim().is_empty())
                .ok_or_else(|| RunFailure::new("invalid_input", "turn input is required"))?
                .to_owned();
            user_input.push(UserInput::Text {
                text,
                text_elements: Vec::new(),
            });
        }
        if !packages.is_empty() {
            // Keep the exact verified snapshot local and unpublished across the app callback.
            authorize_selected_turn(request_id, input, output).await?;
        }
        // No await or further executor read separates authorization from committing this snapshot.
        let mut active = self
            .programmatic_skills
            .active
            .lock()
            .map_err(|_| anyhow::anyhow!("skill registry unavailable"))?;
        ensure!(active.is_none(), "skill grant already owns an active turn");
        *active = Some(ActiveGrant {
            root_thread_id: self.thread_id.to_string(),
            selections: selected_skills(&user_input),
            turn_id: None,
            packages,
        });
        drop(active);
        Ok((user_input, TurnGrant(self.programmatic_skills.clone())))
    }
}

#[cfg(test)]
mod turn_authorization_tests {
    use super::*;

    fn selection(name: &str, path: &str) -> Vec<UserInput> {
        vec![UserInput::Skill {
            name: name.into(),
            path: PathBuf::from(path),
        }]
    }

    fn armed_grant() -> ActiveGrant {
        ActiveGrant {
            root_thread_id: "root-thread".into(),
            selections: selected_skills(&selection("guide", "/executor/bundle/SKILL.md")),
            packages: [(
                "owner/package".into(),
                ApprovedPackage {
                    name: "guide".into(),
                    description: "Reviewed guide".into(),
                    main: "owner/package/SKILL.md".into(),
                    display_path: "/executor/bundle/SKILL.md".into(),
                    resources: [("owner/package/SKILL.md".into(), b"Reviewed guide".to_vec())]
                        .into(),
                },
            )]
            .into(),
            ..Default::default()
        }
    }

    #[test]
    fn catalog_requires_the_root_thread_and_exact_selected_input() {
        let mut grant = armed_grant();
        let mut exact = selection("guide", "/executor/bundle/SKILL.md");
        exact.insert(
            0,
            UserInput::Text {
                text: "Apply the selected guide".into(),
                text_elements: Vec::new(),
            },
        );
        // Neither initial thread-id discovery nor an arbitrary query authorizes a turn.
        assert!(!grant.permits(Some("root-thread")));
        assert!(!grant.permits(Some("root-turn")));
        assert!(!grant.permits(None));
        // Even an identical turn id and selection cannot transfer the grant to a child.
        grant.bind_root_turn("other-thread", &exact, "root-turn");
        assert!(!grant.permits(Some("root-turn")));
        for input in [
            selection("other", "/executor/bundle/SKILL.md"),
            selection("guide", "/executor/other/SKILL.md"),
            selection("guide", "/executor/bundle/SKILL.md")
                .into_iter()
                .chain(selection("guide", "/executor/other/SKILL.md"))
                .collect(),
            Vec::new(),
        ] {
            grant.bind_root_turn("root-thread", &input, "root-turn");
            assert!(!grant.permits(Some("root-turn")));
        }
        grant.bind_root_turn("root-thread", &exact, "root-turn");
        assert!(grant.permits(Some("root-turn")));
        assert!(!grant.permits(Some("root-thread")));
        assert!(!grant.permits(Some("other-turn")));
        assert!(!grant.permits(None));
        // A later root/child contribution cannot rebind a surviving grant.
        grant.bind_root_turn("root-thread", &exact, "other-turn");
        grant.bind_root_turn("other-thread", &exact, "child-turn");
        assert!(grant.permits(Some("root-turn")));
        assert!(!grant.permits(Some("other-turn")));
        assert!(!grant.permits(Some("child-turn")));
    }

    #[test]
    fn dropping_the_turn_guard_expires_the_authorized_catalog() {
        let registry = Arc::new(ProgrammaticSkills::default());
        let mut grant = armed_grant();
        grant.bind_root_turn(
            "root-thread",
            &selection("guide", "/executor/bundle/SKILL.md"),
            "root-turn",
        );
        *registry.active.lock().unwrap() = Some(grant);
        let guard = TurnGrant(registry.clone());
        assert!(
            registry
                .active
                .lock()
                .unwrap()
                .as_ref()
                .unwrap()
                .permits(Some("root-turn"))
        );
        drop(guard);
        assert!(registry.active.lock().unwrap().is_none());
    }
}

fn admission_denied() -> anyhow::Error {
    RunFailure::new(
        "skill_authorization_denied",
        "Skill admission was not authorized",
    )
    .into()
}

async fn authorize_selected_turn(
    run: &RequestId,
    input: &mut Input,
    output: &Output,
) -> Result<()> {
    let key = RequestId::String(format!("{run}:skills"));
    crate::send(
        output,
        json!({
            "method": "callback/request", "id": key,
            "params": {"kind": "skill_authorization"},
        }),
    )
    .await?;
    // A missing authorization response must not park the session forever.
    tokio::time::timeout(std::time::Duration::from_secs(30), async {
        loop {
            let line = input.recv().await.ok_or_else(admission_denied)?;
            match serde_json::from_str::<JSONRPCMessage>(&line).map_err(|_| admission_denied())? {
                JSONRPCMessage::Response(reply) if reply.id == key => {
                    if reply.result != json!(true) {
                        return Err(admission_denied());
                    }
                    // Prefer cancellation already queued alongside the application response.
                    loop {
                        let line = match input.try_recv() {
                            Ok(line) => line,
                            Err(tokio::sync::mpsc::error::TryRecvError::Empty) => break,
                            Err(tokio::sync::mpsc::error::TryRecvError::Disconnected) => {
                                return Err(admission_denied());
                            }
                        };
                        match serde_json::from_str::<JSONRPCMessage>(&line)
                            .map_err(|_| admission_denied())?
                        {
                            JSONRPCMessage::Notification(n) if n.method == "interrupt" => {
                                if n.params.unwrap_or_default()["request_id"] == json!(run) {
                                    return Err(admission_denied());
                                }
                            }
                            JSONRPCMessage::Response(_) => {}
                            _ => return Err(admission_denied()),
                        }
                    }
                    return Ok(());
                }
                JSONRPCMessage::Response(_) => {}
                JSONRPCMessage::Notification(n) if n.method == "interrupt" => {
                    if n.params.unwrap_or_default()["request_id"] == json!(run) {
                        return Err(admission_denied());
                    }
                }
                // Errors, malformed replies and unexpected requests never authorize admission.
                _ => return Err(admission_denied()),
            }
        }
    })
    .await
    .map_err(|_| admission_denied())?
}

#[cfg(test)]
mod admission_tests {
    use super::*;

    #[tokio::test]
    async fn admission_requires_the_current_request_and_literal_true() {
        for value in [
            json!(true),
            json!(false),
            Value::Null,
            json!({"allowed": true}),
        ] {
            let run: RequestId = serde_json::from_value(json!(7)).unwrap();
            let (sender, mut input) = tokio::sync::mpsc::unbounded_channel();
            let (output, mut received) = tokio::sync::mpsc::channel::<String>(1);
            let app = async {
                let request: Value = serde_json::from_str(&received.recv().await.unwrap()).unwrap();
                assert_eq!(request["method"], "callback/request");
                assert_eq!(request["id"], "7:skills");
                assert_eq!(request["params"], json!({"kind": "skill_authorization"}));
                sender
                    .send(json!({"id": "6:skills", "result": true}).to_string())
                    .unwrap();
                sender
                    .send(json!({"id": "7:skills", "result": value}).to_string())
                    .unwrap();
            };
            let (result, ()) =
                tokio::join!(authorize_selected_turn(&run, &mut input, &output), app);
            assert_eq!(result.is_ok(), value == json!(true));
        }
    }

    #[tokio::test]
    async fn missing_or_error_response_cannot_authorize_admission() {
        for error in [false, true] {
            let run: RequestId = serde_json::from_value(json!(7)).unwrap();
            let (sender, mut input) = tokio::sync::mpsc::unbounded_channel();
            let (output, _received) = tokio::sync::mpsc::channel(1);
            if error {
                sender
                    .send(
                        json!({"id": "7:skills", "error": {"code": -1, "message": "denied"}})
                            .to_string(),
                    )
                    .unwrap();
            }
            drop(sender);
            assert!(
                authorize_selected_turn(&run, &mut input, &output)
                    .await
                    .is_err()
            );
        }
    }

    #[tokio::test]
    async fn queued_cancellation_wins_over_an_authorization_response() {
        let run: RequestId = serde_json::from_value(json!(7)).unwrap();
        let (sender, mut input) = tokio::sync::mpsc::unbounded_channel();
        let (output, mut received) = tokio::sync::mpsc::channel(1);
        let app = async {
            received.recv().await.unwrap();
            sender
                .send(json!({"id": "7:skills", "result": true}).to_string())
                .unwrap();
            sender
                .send(json!({"method": "interrupt", "params": {"request_id": 7}}).to_string())
                .unwrap();
        };
        let (result, ()) = tokio::join!(authorize_selected_turn(&run, &mut input, &output), app);
        assert!(result.is_err());
    }
}

#[cfg(test)]
mod source_lifetime_tests {
    use super::*;

    #[test]
    fn renderer_path_limit_is_measured_in_utf8_bytes() {
        let directory = format!(".sdk_skill_{}", "a".repeat(32));
        let base = vec!["é".repeat(60); 8].join("/");
        let cwd: PathUri = serde_json::from_value(json!(format!("file:///{base}"))).unwrap();
        assert_eq!(checked_skill_path(&cwd, &directory).unwrap().len(), 1021);
        let too_long: PathUri = serde_json::from_value(json!(format!("file:///{base}éé"))).unwrap();
        assert!(checked_skill_path(&too_long, &directory).is_err());
    }

    #[test]
    fn replacement_retires_only_the_owned_previous_snapshot() {
        fn bundle(index: usize) -> Bundle {
            Bundle {
                name: "guide".into(),
                description: "Guide".into(),
                owner: format!("{index:064x}"),
                directory: format!(".sdk_skill_{index:032x}"),
                files: [("SKILL.md".into(), b"Reviewed guide".to_vec())].into(),
                previous: None,
            }
        }
        let registry = ProgrammaticSkills::default();
        let sibling = bundle(0);
        let sibling_path = sibling.directory.clone();
        registry.replace_staged(sibling).unwrap();
        let first = bundle(1);
        let mut previous = PreviousBundle {
            directory: first.directory.clone(),
            owner: first.owner.clone(),
        };
        registry.replace_staged(first).unwrap();
        for index in 2..12 {
            let mut next = bundle(index);
            let retired = previous.directory.clone();
            next.previous = Some(previous);
            previous = PreviousBundle {
                directory: next.directory.clone(),
                owner: next.owner.clone(),
            };
            registry.replace_staged(next).unwrap();
            let staged = registry.staged.lock().unwrap();
            assert_eq!(staged.len(), 2);
            assert!(staged.contains_key(&sibling_path));
            assert!(staged.contains_key(&previous.directory));
            assert!(!staged.contains_key(&retired));
        }
        let mut unauthorized = bundle(12);
        unauthorized.previous = Some(PreviousBundle {
            directory: sibling_path.clone(),
            owner: "wrong-owner".into(),
        });
        assert!(registry.replace_staged(unauthorized).is_err());
        let staged = registry.staged.lock().unwrap();
        assert_eq!(staged.len(), 2);
        assert!(staged.contains_key(&sibling_path));
    }
}
