use std::{collections::HashMap, fs, path::PathBuf, sync::Arc};

use anyhow::Result;
use codex_core::config::find_codex_home;
use codex_core_api::{
    AbsolutePathBuf, Config, ConfigLayerStack, ExtensionRegistryBuilder, Feature, SessionSource,
};
use codex_extension_api::{
    ContextContributor, ExtensionFuture, SkillInvocationContributor, SkillInvocationInput,
    StepPreparationInput, ToolContributor, WorldStateContributionInput,
    WorldStateSectionContribution,
};
use codex_skills_extension::{
    ExecutorSkillProvider, FrozenCloudSkillProvider, HostSkillProvider, HostSkillsLoadInput,
    HostSkillsService, HostSkillsSnapshot, SkillProviders, SkillsExtensionConfig,
};
use codex_utils_path_uri::PathUri;
use serde::Deserialize;
use serde_json::{Value, json};

use crate::events::RunFailure;

#[derive(Default, Deserialize)]
#[serde(default)]
pub(super) struct Options {
    sources: Option<Vec<Source>>,
    pub bundled: Option<bool>,
    pub include_instructions: Option<bool>,
    disabled: Vec<Value>,
}

#[derive(Deserialize)]
#[serde(untagged)]
enum Source {
    Path(PathBuf),
    Inline {
        name: String,
        description: String,
        content: String,
    },
}

impl Options {
    pub fn discover(&self) -> bool {
        self.sources.is_none()
    }

    pub fn configure(&self, config: &mut Config) -> Result<()> {
        // Core only skips scanning when no host provider requires a catalog.
        if !self.discover() {
            config
                .features
                .set_enabled(Feature::SkipHostSkillDiscovery, true)?;
        }
        // Keep existing name and path rules. Later session rules win.
        if !self.disabled.is_empty() {
            config.config_layer_stack =
                config
                    .config_layer_stack
                    .clone()
                    .with_session_config(serde_json::from_value(
                        json!({"skills": {"config": self.disabled}}),
                    )?)?;
        }
        Ok(())
    }

    pub async fn install(
        &self,
        extensions: &mut ExtensionRegistryBuilder<Config>,
        config: &Config,
        local: bool,
    ) -> Result<()> {
        let providers = SkillProviders::new();
        let Some(sources) = &self.sources else {
            if local {
                extensions.tool_contributor(Arc::new(LocalSkills(None)));
            }
            let providers = providers
                .with_executor_provider(Arc::new(
                    ExecutorSkillProvider::new_with_restriction_product(
                        SessionSource::Exec.restriction_product(),
                    ),
                ))
                .with_host_provider(Arc::new(HostSkillProvider::new()));
            codex_skills_extension::install_with_providers(extensions, providers, settings);
            return Ok(());
        };
        if sources.is_empty() {
            codex_skills_extension::install_with_providers(extensions, providers, settings);
            return Ok(());
        }
        extensions.prompt_contributor(Arc::new(ExplicitCatalog));
        let mut roots = Vec::new();
        let mut allowed = Vec::new();
        let mut inline = HashMap::new();
        for source in sources {
            let path = source.path(&config.codex_home)?;
            let root = if path.is_dir() {
                path.clone()
            } else if path.file_name().is_some_and(|s| s == "SKILL.md") && path.is_file() {
                path.parent().expect("file has a parent")
            } else {
                return Err(
                    RunFailure::new("invalid_input", "expected a directory or SKILL.md").into(),
                );
            };
            roots.push(root);
            let uri = PathUri::from_abs_path(&path);
            if let Source::Inline { content, .. } = source {
                inline.insert(uri.clone(), content);
            }
            allowed.push(uri);
        }
        // Core associates filesystem roots with configuration layers. Copy only
        // session rules into the private snapshot, with no home or repository.
        let layers = ConfigLayerStack::new(
            config
                .config_layer_stack
                .layers_low_to_high()
                .filter(|layer| layer.config_folder().is_none())
                .cloned()
                .collect(),
            Default::default(),
            Default::default(),
        )?;
        let loader = HostSkillsService::new_with_restriction_product(
            config.codex_home.clone(),
            false,
            SessionSource::Exec.restriction_product(),
        );
        loader.set_extra_roots(roots);
        let input = HostSkillsLoadInput::new(config.cwd.clone(), Vec::new(), layers);
        let snapshot = loader.snapshot_for_config(&input, None).await;
        let mut selected = snapshot.outcome().clone();
        let allows = |path: &PathUri| allowed.iter().any(|root| path.starts_with(root));
        selected.skills.retain(|skill| {
            allows(&skill.path_to_skills_md) && snapshot.outcome().is_skill_enabled(skill)
        });
        selected
            .errors
            .retain(|error| allows(&PathUri::from_abs_path(&error.path)));
        if local {
            for skill in &selected.skills {
                let path = &skill.path_to_skills_md;
                if let Some(text) = inline.get(path) {
                    fs::write(path.to_abs_path()?, text)?;
                }
            }
            install_selected(extensions, HostSkillsSnapshot::new(Arc::new(selected)));
            return Ok(());
        }
        let mut packages = Vec::new();
        for skill in &selected.skills {
            let path = &skill.path_to_skills_md;
            let body = if let Some(&text) = inline.get(path) {
                text.clone()
            } else {
                snapshot.read_skill_text(skill, &[]).await?
            };
            // A sandbox cannot open host paths. Expose just this document
            // through Core's read-only, in-memory skill provider.
            let package = format!("skill://agent/{}", packages.len());
            let resource = format!("{package}/SKILL.md");
            packages.push(json!({
                "alias_root": "skill://agent",
                "package": package,
                "name": skill.name,
                "description": skill.description,
                "prompt_visible": skill.allows_implicit_invocation(),
                "main_resource": resource,
                "resources": {resource: body},
            }));
        }
        let bytes = serde_json::to_vec(&json!({"skills": packages}))?;
        let providers =
            providers.with_cloud_provider(Arc::new(FrozenCloudSkillProvider::from_json(&bytes)?));
        codex_skills_extension::install_with_providers(extensions, providers, |config| {
            SkillsExtensionConfig {
                cloud_skill_enabled: true,
                ..settings(config)
            }
        });
        Ok(())
    }
}

// Remember that catalog references expire on session close without saving
// any file grants or rendering an extra message for the model.
struct ExplicitCatalog;

impl ContextContributor for ExplicitCatalog {
    fn contribute_world_state<'a>(
        &'a self,
        _: WorldStateContributionInput<'a>,
    ) -> ExtensionFuture<'a, Vec<WorldStateSectionContribution>> {
        Box::pin(async {
            vec![WorldStateSectionContribution::new(
                crate::state::EXPLICIT_SKILLS,
                |_| (Some(json!(true)), None),
            )]
        })
    }
}

fn settings(config: &Config) -> SkillsExtensionConfig {
    SkillsExtensionConfig {
        include_instructions: config.include_skill_instructions,
        catalog_deltas_enabled: config.features.enabled(Feature::SkillCatalogDeltas),
        omit_descriptions: config.features.enabled(Feature::OmitSkillDescriptions),
        max_context_tokens: config.skill_max_context_tokens,
        bundled_skills_enabled: config.bundled_skills_enabled(),
        cloud_skill_enabled: config.cloud_skill_enabled,
        shadow_selection_enabled: config.features.enabled(Feature::SkillSearch),
    }
}

impl Source {
    fn path(&self, home: &AbsolutePathBuf) -> Result<AbsolutePathBuf> {
        match self {
            Self::Path(path) => AbsolutePathBuf::from_absolute_path(path)?
                .canonicalize()
                .map_err(|_| {
                    RunFailure::new(
                        "invalid_input",
                        format!("cannot read skill source {}", path.display()),
                    )
                    .into()
                }),
            Self::Inline {
                name, description, ..
            } => {
                if name.is_empty()
                    || name.len() > 64
                    || !name
                        .bytes()
                        .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_'))
                    || description.trim().is_empty()
                {
                    return Err(RunFailure::new(
                        "invalid_input",
                        "invalid skill name or description",
                    )
                    .into());
                }
                let folder = home.join("inline");
                fs::create_dir_all(&folder)?;
                let package = folder.join(name);
                fs::create_dir(&package).map_err(|_| {
                    RunFailure::new(
                        "invalid_input",
                        format!("invalid or duplicate skill {name}"),
                    )
                })?;
                let path = package.join("SKILL.md");
                fs::write(
                    &path,
                    format!(
                        "---\nname: {}\ndescription: {}\n---\n",
                        json!(name),
                        json!(description)
                    ),
                )?;
                Ok(path.canonicalize()?)
            }
        }
    }
}

pub(super) fn legacy_roots(
    config: &Config,
    codex_home: Option<&AbsolutePathBuf>,
) -> Vec<AbsolutePathBuf> {
    // Core scans extra roots through the host. A restricted local executor
    // must not gain read access through automatic project discovery.
    if !config
        .permissions
        .permission_profile()
        .file_system_sandbox_policy()
        .has_full_disk_read_access()
    {
        return Vec::new();
    }
    let cwd = &config.cwd;
    let mut roots = Vec::new();
    if let Some(home) = codex_home.cloned().or_else(|| find_codex_home().ok()) {
        roots.push(home.join("skills"));
    }
    let root = cwd
        .ancestors()
        .find(|dir| dir.join(".git").try_exists().unwrap_or(true))
        .unwrap_or_else(|| cwd.clone());
    for dir in cwd.ancestors() {
        roots.push(dir.join(".codex/skills"));
        if dir == root {
            break;
        }
    }
    roots.retain(|root| root.is_dir());
    roots
}

// Keep Core's host catalog, mention handling and context updates. Its invocation
// contributor ordinarily requests a directory scan at startup and on every turn.
// Supply the selected snapshot instead, before the stock catalog is prepared.
fn install_selected(
    extensions: &mut ExtensionRegistryBuilder<Config>,
    snapshot: HostSkillsSnapshot,
) {
    let mut builder = ExtensionRegistryBuilder::with_event_sink(extensions.event_sink());
    codex_skills_extension::install(&mut builder, settings);
    let native = builder.build();
    extensions.tool_contributor(Arc::new(LocalSkills(Some(Arc::new(snapshot)))));
    for hook in native.thread_lifecycle_contributors() {
        extensions.thread_lifecycle_contributor(hook.clone());
    }
    for hook in native.turn_lifecycle_contributors() {
        extensions.turn_lifecycle_contributor(hook.clone());
    }
    for hook in native.config_contributors() {
        extensions.config_contributor(hook.clone());
    }
    for hook in native.context_contributors() {
        extensions.prompt_contributor(hook.clone());
    }
    for hook in native.turn_input_contributors() {
        extensions.turn_input_contributor(hook.clone());
    }
    for hook in native.skill_invocation_contributors() {
        extensions.skill_invocation_contributor(Arc::new(ExplicitInvocation(hook.clone())));
    }
    for hook in native.tool_contributors() {
        extensions.tool_contributor(hook.clone());
    }
}

struct ExplicitInvocation(Arc<dyn SkillInvocationContributor>);

impl SkillInvocationContributor for ExplicitInvocation {
    fn requires_host_skill_discovery(&self) -> bool {
        false
    }

    fn on_skill_invocation<'a>(
        &'a self,
        input: SkillInvocationInput<'a>,
    ) -> ExtensionFuture<'a, ()> {
        self.0.on_skill_invocation(input)
    }
}

struct LocalSkills(Option<Arc<HostSkillsSnapshot>>);

impl ToolContributor for LocalSkills {
    fn prepare_for_step<'a>(&'a self, input: StepPreparationInput<'a>) -> ExtensionFuture<'a, ()> {
        Box::pin(async move {
            let Some(snapshot) = self
                .0
                .clone()
                .or_else(|| HostSkillsSnapshot::for_step(input.step_store, input.turn_store))
            else {
                return;
            };
            if self.0.is_none() && snapshot.outcome().disabled_paths.is_empty() {
                return;
            }
            // A cached, canonical file can become a symlink between turns.
            // Do not allow its old name to load a different document.
            let mut selected = snapshot.outcome().clone();
            tokio::task::block_in_place(|| {
                selected.skills.retain(|skill| {
                    let path = &skill.path_to_skills_md;
                    path.to_abs_path()
                        .and_then(|path| path.canonicalize())
                        .is_ok_and(|current| &PathUri::from_abs_path(&current) == path)
                });
            });
            input
                .step_store
                .insert(HostSkillsSnapshot::new(Arc::new(selected)));
        })
    }
}
