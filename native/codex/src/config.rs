//! Codex-owned configuration and provider-scoped serving authentication.
use std::ffi::OsStr;
use std::path::{Component, Path, PathBuf};
use std::sync::Arc;

use codex_config::{
    ApplicationRequirementsToml, CloudConfigBundleLoader, ConfigLoadOptions, LoaderOverrides,
    NetworkDomainPermissionToml,
};
use codex_core::config::{
    Config, ConfigBuilder, ConfigOverrides, bootstrap_auth_config, find_codex_home,
    load_config_toml_with_layer_stack,
};
use codex_core_api::{
    AuthManager, CodexAppsToolsCache, CodexHomeUserInstructionsProvider, EnvironmentManager,
    ExecServerRuntimeOptions, ExtensionRegistryBuilder, ModelCatalogFactory, ModelCatalogSettings,
    ModelsResponse, SessionSource, SharedModelProvider, SharedModelsManager, ThreadManager,
    ThreadStoreBuilder, build_startup_models, init_state_db, local_agent_graph_store_from_state_db,
    passthrough_image_store, resolve_installation_id,
};
use codex_features::Feature;
use codex_http_client::{DestinationPolicy, NetworkPolicyController};
use codex_login::{CodexAuth, ExternalAuth, ExternalAuthFuture, ExternalAuthRefreshContext};
use codex_protocol::config_types::{ShellEnvironmentPolicyInherit, WebSearchMode};
use codex_protocol::models::{PermissionProfile, SandboxEnforcement};
use codex_protocol::openai_models::{InputModality, ModelInfo, WebSearchToolType};
use codex_protocol::permissions::{
    FileSystemAccessMode, FileSystemSandboxEntry, FileSystemSandboxPolicy,
    FileSystemSandboxPolicyContext, compatibility_sandbox_policy_for_permission_profile,
};
use codex_protocol::protocol::{SandboxPolicy, TurnEnvironmentRequest};
use codex_utils_path_uri::{LegacyAppPathString, PathConvention, PathUri, Platform};
use serde_json::{Value, json};

type Result<T> = std::result::Result<T, String>;

pub struct CoreServices {
    provider: Arc<ProviderServices>,
    pub budget: Option<Arc<crate::children::Budget>>,
    pub manager: Arc<ThreadManager>,
    pub snapshot_store: Option<Arc<codex_thread_store::InMemoryThreadStore>>,
    pub operations: Arc<crate::operation_tracing::Observers>,
    pub mcp_results: Arc<crate::mcp_results::Transform>,
}

impl std::ops::Deref for CoreServices {
    type Target = ProviderServices;

    fn deref(&self) -> &Self::Target {
        &self.provider
    }
}

// Snapshot threads need separate registries but share the provider's identity and policy.
pub struct ProviderServices {
    pub children: Option<Arc<crate::children::Children>>,
    pub config: Config,
    auth: Arc<AuthManager>,
    catalog: Arc<dyn ModelCatalogFactory>,
    environments: Arc<EnvironmentManager>,
    installation_id: String,
    home: PathBuf,
    cwd: PathBuf,
    requested_cwd: PathBuf,
    config_scratch: Option<tempfile::TempDir>,
    overrides: Vec<(String, toml::Value)>,
    cloud: CloudConfigBundleLoader,
    network: NetworkPolicyController,
    local_network: NetworkPolicyController,
    policy_auth: Arc<AuthManager>,
    policy_source_generation: u64,
    helpers: HelperPaths,
}

// A child must not regain an unrestricted catalog when Core refreshes its provider.
struct ChildCatalog(SharedModelsManager);

impl ModelCatalogFactory for ChildCatalog {
    fn build(
        &self,
        _: SharedModelProvider,
        _: Option<ModelsResponse>,
        _: bool,
    ) -> SharedModelsManager {
        self.0.clone()
    }
}

const INVALID_LOCAL_CWD: &str = "Codex cwd must name an existing directory";

fn config_builder(use_scratch: bool) -> ConfigBuilder {
    let builder = ConfigBuilder::default();
    if use_scratch {
        builder.without_project_context()
    } else {
        builder
    }
}

struct HelperPaths {
    executable: PathBuf,
    linux_sandbox: Option<PathBuf>,
}

impl HelperPaths {
    fn prepare(executable: PathBuf) -> Result<Self> {
        let executable = executable
            .canonicalize()
            .map_err(|_| "The packaged Codex runtime helper is missing".to_owned())?;
        let linux_sandbox = if cfg!(target_os = "linux") {
            let packaged = executable
                .parent()
                .ok_or("Codex helper has no parent directory")?
                .join("codex-linux-sandbox");
            if !packaged.is_file() {
                return Err("The packaged Codex Linux sandbox helper is missing".into());
            }
            Some(packaged)
        } else {
            None
        };
        Ok(Self {
            executable,
            linux_sandbox,
        })
    }

    fn overrides(&self, cwd: &Path) -> ConfigOverrides {
        ConfigOverrides {
            cwd: Some(cwd.to_path_buf()),
            codex_self_exe: Some(self.executable.clone()),
            codex_linux_sandbox_exe: self.linux_sandbox.clone(),
            ephemeral: Some(true),
            ..Default::default()
        }
    }
    fn protect(&self, config: &mut Config) -> Result<()> {
        let profile = config.permissions.permission_profile().clone();
        if profile.enforcement() != SandboxEnforcement::Managed {
            return Ok(());
        }
        let directory = self
            .executable
            .parent()
            .ok_or("Codex helper has no parent directory")?;
        let effective = config.permissions.file_system_sandbox_policy();
        let roots = effective.get_writable_roots_with_cwd(config.cwd.as_path());
        if !effective.can_write_local_path_with_cwd(directory, config.cwd.as_path())
            && !roots
                .iter()
                .any(|root| root.root.as_path().starts_with(directory))
        {
            return Ok(());
        }
        let root = roots.iter().filter(|root| directory.starts_with(root.root.as_path()))
            .min_by_key(|root| root.root.as_path().components().count())
            .ok_or("Cannot protect Codex runtime helpers under the current permissions; install the optional wheel outside writable workspace paths")?;
        let relative = directory
            .strip_prefix(root.root.as_path())
            .map_err(|e| e.to_string())?;
        let first = relative.components().next().ok_or("Codex runtime helpers occupy a writable root; install the optional wheel outside that root")?;
        // Protect the first descendant of the writable mount, not just the binary's
        // directory: otherwise a tool could rename an ancestor and replace the original path.
        let boundary = root.root.as_path().join(first);
        if config.cwd.as_path().starts_with(&boundary) {
            return Err("Protecting Codex runtime helpers would make the workspace read-only; install the optional wheel in a separate virtualenv".into());
        }
        let (mut file_system, network) = profile.to_runtime_permissions();
        let cwd = config.cwd.clone().into();
        let workspace_roots: Vec<_> = config
            .permissions
            .workspace_roots()
            .iter()
            .cloned()
            .map(Into::into)
            .collect();
        let temporary_directories = vec![
            codex_core_api::AbsolutePathBuf::from_absolute_path(std::env::temp_dir())
                .map_err(|e| e.to_string())?
                .into(),
        ];
        let context = FileSystemSandboxPolicyContext {
            cwd: &cwd,
            workspace_roots: &workspace_roots,
            user_home_dir: None,
            temporary_directories: Some(&temporary_directories),
        };
        // Explicit nested write grants must not reopen the installed helper environment.
        for entry in &mut file_system.entries {
            if entry.access.can_write()
                && FileSystemSandboxPolicy::restricted(vec![entry.clone()])
                    .resolved_entries(&context)
                    .iter()
                    .any(|(path, _)| {
                        path.to_abs_path()
                            .is_ok_and(|path| path.as_path().starts_with(&boundary))
                    })
            {
                entry.access = FileSystemAccessMode::Read;
            }
        }
        let directory = codex_core_api::AbsolutePathBuf::from_absolute_path(boundary)
            .map_err(|e| e.to_string())?;
        file_system.entries.push(FileSystemSandboxEntry::new(
            directory.into(),
            FileSystemAccessMode::Read,
        ));
        // Tighten the existing profile through Core so managed denials and constraints remain intact.
        config
            .permissions
            .set_permission_profile(
                PermissionProfile::from_runtime_permissions_with_enforcement(
                    profile.enforcement(),
                    &file_system,
                    network,
                ),
            )
            .map_err(|e| e.to_string())
    }
}

// ExternalAuth replaces only this manager's serving identity, without writing saved credentials.
struct ProviderApiKey(String);
impl ExternalAuth for ProviderApiKey {
    fn resolve(&self) -> ExternalAuthFuture<'_, CodexAuth> {
        Box::pin(async { Ok(CodexAuth::from_api_key(&self.0)) })
    }
    fn refresh(&self, _: ExternalAuthRefreshContext) -> ExternalAuthFuture<'_, CodexAuth> {
        self.resolve()
    }
}

fn destination_policy(application: Option<&ApplicationRequirementsToml>) -> DestinationPolicy {
    match application.and_then(|a| a.network.as_ref()) {
        Some(network) if network.enabled => DestinationPolicy::Restricted {
            allowed_hosts: network
                .domains
                .iter()
                .filter(|(_, permission)| **permission == NetworkDomainPermissionToml::Allow)
                .map(|(host, _)| host.clone())
                .collect(),
        },
        _ => DestinationPolicy::Unrestricted,
    }
}

// Core still looks for an enclosing Git root when project layers are disabled.
// An empty .git file ends that search without naming a repository or overriding
// any user configuration. The private directory lives through every config refresh.
fn isolate_scratch_project(cwd: &Path) -> std::io::Result<()> {
    std::fs::File::create_new(cwd.join(".git")).map(drop)
}

fn parse_overrides(overrides: Vec<String>) -> Result<Vec<(String, toml::Value)>> {
    overrides
        .into_iter()
        .map(|entry| {
            let (key, value) = entry
                .split_once('=')
                .ok_or("Codex configuration overrides must use key=value")?;
            if key.trim().is_empty() {
                return Err("Codex configuration override keys cannot be empty".into());
            }
            Ok((
                key.trim().to_owned(),
                value
                    .trim()
                    .parse::<toml::Value>()
                    .unwrap_or_else(|_| toml::Value::String(value.trim().to_owned())),
            ))
        })
        .collect()
}

fn install_residency_requirement(config: &Config) {
    // Codex routes residency through process-wide defaults. Keep an observed requirement
    // installed when another provider has no requirement, rather than weakening routing.
    if let Some(requirement) = config.enforce_residency.value() {
        codex_login::default_client::set_default_client_residency_requirement(Some(requirement));
    }
}

fn bind_policy(config: &mut Config, controller: &NetworkPolicyController) {
    install_residency_requirement(config);
    let application = config
        .config_layer_stack
        .requirements()
        .application
        .as_ref()
        .map(|a| &a.value);
    controller.publish(
        controller.policy().revision(),
        destination_policy(application),
    );
    config.application_network_policy = controller.policy();
}

fn apply_sdk_defaults(config: &mut Config) -> Result<()> {
    let configured = |section: &str, key: &str| {
        config.config_layer_stack.layers_high_to_low().any(|layer| {
            layer
                .config
                .get(section)
                .and_then(|value| value.get(key))
                .is_some()
        })
    };
    if !configured("shell_environment_policy", "inherit") {
        config.permissions.shell_environment_policy.inherit = ShellEnvironmentPolicyInherit::Core;
    }
    // Preserve the SDK's image detail behavior unless the caller or managed policy opts in.
    let budget = Feature::UnifiedImageBudget;
    if !configured("features", budget.key()) {
        config.features.disable(budget).map_err(|e| e.to_string())?;
    }
    Ok(())
}

async fn read_config(builder: ConfigBuilder) -> Result<Config> {
    let mut config = builder.build().await.map_err(|error| error.to_string())?;
    config
        .config_layer_stack
        .ensure_config_server_applied()
        .map_err(|error| error.to_string())?;
    apply_sdk_defaults(&mut config)?;
    Ok(config)
}

async fn refresh_shared_config(
    builder: ConfigBuilder,
    controller: &NetworkPolicyController,
) -> Result<Config> {
    match read_config(builder).await {
        Ok(mut config) => {
            bind_policy(&mut config, controller);
            Ok(config)
        }
        Err(error) => {
            controller.unavailable(controller.policy().revision());
            Err(error)
        }
    }
}

fn shared_config_builder(services: &CoreServices) -> ConfigBuilder {
    config_builder(services.config_scratch.is_some())
        .codex_home(services.home.clone())
        .cli_overrides(services.overrides.clone())
        .harness_overrides(services.helpers.overrides(&services.cwd))
        .cloud_config_bundle(services.cloud.clone())
}

fn validate_manager_config(services: &CoreServices, config: &Config) -> Result<()> {
    if !same_policy_source(&services.policy_auth, services.policy_source_generation)
        || config.model_provider_id != services.config.model_provider_id
        || serde_json::to_value(&config.model_provider).ok()
            != serde_json::to_value(&services.config.model_provider).ok()
        || serde_json::to_value(&config.model_catalog).ok()
            != serde_json::to_value(&services.config.model_catalog).ok()
        || config.auth_config() != services.config.auth_config()
        || config.enforce_residency.get() != services.config.enforce_residency.get()
    {
        services
            .network
            .unavailable(services.network.policy().revision());
        return Err("Codex authentication, provider, or catalog configuration changed; create a new CodexProvider before continuing".into());
    }
    Ok(())
}

pub async fn build_services(
    cwd: PathBuf,
    helper_executable: PathBuf,
    overrides: Vec<String>,
    api_key: Option<String>,
    children: Option<Arc<crate::children::Children>>,
    attempt: &Value,
) -> Result<ProviderServices> {
    codex_utils_rustls_provider::ensure_rustls_crypto_provider();
    let requested_cwd = match attempt.get("requested_cwd") {
        None => cwd.clone(),
        Some(value) => remote_cwd_path(value)?,
    };
    let local_cwd = match cwd.canonicalize() {
        Ok(path) => path.is_dir().then_some(path),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => None,
        Err(_) => return Err(INVALID_LOCAL_CWD.into()),
    };
    if local_cwd.is_none() && (children.is_some() || flag(attempt, "sdk_sandbox")) {
        return Err(INVALID_LOCAL_CWD.into());
    }
    let home = find_codex_home().map_err(|e| e.to_string())?.to_path_buf();
    let (cwd, config_scratch, prepared) = if let Some(local) = local_cwd {
        (local, None, None)
    } else {
        // Discover once, without connecting until the effective network policy is known.
        let prepared = EnvironmentManager::prepare_from_codex_home(&home)
            .await
            .map_err(|_| INVALID_LOCAL_CWD)?;
        if !prepared.default_environment_is_remote() {
            return Err(INVALID_LOCAL_CWD.into());
        }
        let scratch = tempfile::tempdir().map_err(|e| e.to_string())?;
        let local = scratch.path().canonicalize().map_err(|e| e.to_string())?;
        isolate_scratch_project(&local).map_err(|e| e.to_string())?;
        (local, Some(scratch), Some(prepared))
    };
    let helpers = HelperPaths::prepare(helper_executable)?;
    let mut overrides = parse_overrides(overrides)?;
    if let Some(profile) = &children {
        overrides.splice(0..0, parse_overrides(profile.defaults())?);
        // This manager lives for one invocation. Resolve its catalog with the
        // same parent effort that prepare_config applies to the thread.
        if let Some(effort) = attempt.get("reasoning_effort").filter(|v| !v.is_null()) {
            override_value(&mut overrides, "model_reasoning_effort", effort.clone())?;
        }
    } else {
        // Core's V2 feature takes precedence over agents.enabled. Disable both
        // after caller overrides so no catalog can grant child dispatch.
        override_value(&mut overrides, "agents.enabled", json!(false))?;
        override_value(&mut overrides, "features.multi_agent_v2", json!(false))?;
    }
    // These are the provider's defaults, preceding caller overrides.
    overrides.splice(
        0..0,
        [
            ("features.apps".into(), toml::Value::Boolean(false)),
            // A snapshot would launch a login shell for every ephemeral thread.
            (
                "features.shell_snapshot".into(),
                toml::Value::Boolean(false),
            ),
            ("web_search".into(), toml::Value::String("disabled".into())),
        ],
    );
    let loader = LoaderOverrides::default();
    let local = codex_config::loader::load_local_application_requirements(
        codex_exec_server::LOCAL_FS.as_ref(),
        &loader,
    )
    .await
    .map_err(|e| e.to_string())?
    .compose(Default::default())
    .map_err(|e| e.to_string())?;
    let local_network = NetworkPolicyController::default();
    local_network.publish(
        local_network.policy().revision(),
        destination_policy(local.as_ref()),
    );
    let network = NetworkPolicyController::default();
    let absolute_cwd =
        codex_core_api::AbsolutePathBuf::from_absolute_path(&cwd).map_err(|e| e.to_string())?;
    let bootstrap = load_config_toml_with_layer_stack(
        &home,
        config_scratch.is_none().then_some(&absolute_cwd),
        overrides.clone(),
        ConfigLoadOptions {
            loader_overrides: loader,
            strict_config: false,
            cloud_config_bundle: CloudConfigBundleLoader::default(),
        },
    )
    .await
    .map_err(|e| e.to_string())?;
    let mut auth_config = bootstrap_auth_config(&home, &bootstrap).map_err(|e| e.to_string())?;
    let factory = auth_config
        .auth_route_config
        .http_client_factory()
        .clone()
        .with_network_policy(local_network.policy());
    let endpoint = codex_backend_client::Client::new(
        auth_config
            .chatgpt_base_url
            .as_deref()
            .unwrap_or("https://chatgpt.com/backend-api/"),
        factory.clone(),
    )
    .config_bundle_url();
    auth_config.auth_route_config = codex_login::AuthRouteConfig::from_http_client_factory(
        factory.clone().with_network_policy(
            local_network
                .policy()
                .restrict_to_endpoints(endpoint.parse().into_iter().collect()),
        ),
    )
    .with_local_bootstrap_factory(factory)
    .with_application_network_policy(network.policy());
    // Workspace policy always uses the saved identity, never the caller's serving key.
    let policy_auth = AuthManager::shared_from_auth_config(auth_config.clone(), false)
        .await
        .map_err(|e| e.to_string())?;
    codex_login::GatewayLoginControl::for_runtime(&policy_auth.runtime_config())
        .require_explicit_login();
    let cloud = codex_cloud_config::managed_config_bundle_loader(
        policy_auth.clone(),
        auth_config
            .chatgpt_base_url
            .clone()
            .unwrap_or_else(|| "https://chatgpt.com/backend-api/".into()),
        home.clone(),
        auth_config.auth_route_config.http_client_factory().clone(),
        bootstrap.config_layer_stack.requirements_toml(),
    )
    .await;
    let mut config = read_config(
        config_builder(config_scratch.is_some())
            .codex_home(home.clone())
            .cli_overrides(overrides.clone())
            .harness_overrides(helpers.overrides(&cwd))
            .cloud_config_bundle(cloud.clone()),
    )
    .await?;
    bind_policy(&mut config, &network);
    let auth = AuthManager::shared_from_config(&config, true)
        .await
        .map_err(|e| e.to_string())?;
    codex_login::GatewayLoginControl::for_runtime(&auth.runtime_config()).require_explicit_login();
    if let Some(key) = api_key {
        auth.set_external_auth(Arc::new(ProviderApiKey(key)))
            .await
            .map_err(|e| e.to_string())?;
    }
    let installation_id = resolve_installation_id(&config.codex_home)
        .await
        .map_err(|e| e.to_string())?;
    let mut catalog: Arc<dyn ModelCatalogFactory> =
        Arc::new(ModelCatalogSettings::disk(config.codex_home.to_path_buf()));
    if let Some(profile) = &children {
        profile.validate(&config)?;
        let name = attempt["model"]
            .as_str()
            .ok_or(crate::children::MODEL_REQUIRED)?;
        let startup = build_startup_models(&config, auth.clone(), installation_id.clone(), catalog);
        let raw = startup
            .models_manager()
            .raw_model_catalog(
                codex_models_manager::manager::RefreshStrategy::OnlineIfUncached,
                config.http_client_factory(),
            )
            .await;
        let models = Arc::new(codex_models_manager::manager::StaticModelsManager::new(
            Some(auth.clone()),
            crate::children::catalog(raw, name, &config)?,
            codex_models_manager::ModelOrigin::ExplicitConfig,
        ));
        catalog = Arc::new(ChildCatalog(models));
    }
    let paths = ExecServerRuntimeOptions::from_optional_paths(
        config.codex_self_exe.clone(),
        config.codex_linux_sandbox_exe.clone(),
    )
    .map_err(|e| e.to_string())?;
    #[cfg(target_os = "macos")]
    let paths = paths.with_allowed_symlinked_codex_home(
        codex_config::allowed_symlinked_codex_home(&config.config_layer_stack, &config.codex_home),
    );
    let environments = Arc::new(
        match prepared {
            Some(prepared) => {
                let manager = prepared
                    .build(Some(paths), config.http_client_factory())
                    .map_err(|e| e.to_string())?;
                if !only_remote_environments(&manager) {
                    return Err(INVALID_LOCAL_CWD.into());
                }
                Ok(manager)
            }
            None => {
                EnvironmentManager::from_codex_home(
                    config.codex_home.clone(),
                    Some(paths),
                    config.http_client_factory(),
                )
                .await
            }
        }
        .map_err(|e| e.to_string())?,
    );
    let policy_source_generation = policy_auth
        .auth_change_state_receiver()
        .borrow()
        .source_generation;
    Ok(ProviderServices {
        children,
        config,
        auth,
        catalog,
        environments,
        installation_id,
        home,
        cwd,
        requested_cwd,
        config_scratch,
        overrides,
        cloud,
        network,
        local_network,
        policy_auth,
        policy_source_generation,
        helpers,
    })
}

pub async fn create_manager(
    provider: Arc<ProviderServices>,
    capture: bool,
) -> Result<CoreServices> {
    let catalog = provider.catalog.clone();
    create_manager_with_catalog(provider, capture, catalog).await
}

async fn create_manager_with_catalog(
    provider: Arc<ProviderServices>,
    capture: bool,
    catalog: Arc<dyn ModelCatalogFactory>,
) -> Result<CoreServices> {
    let config = &provider.config;
    let children = &provider.children;
    let helpers = &provider.helpers;
    let auth = provider.auth.clone();
    let environments = provider.environments.clone();
    let startup = build_startup_models(
        config,
        auth.clone(),
        provider.installation_id.clone(),
        catalog,
    );
    let snapshot_store =
        capture.then(|| Arc::new(codex_thread_store::InMemoryThreadStore::default()));
    let state_db = if children.is_some() || snapshot_store.is_some() {
        None
    } else {
        init_state_db(config).await
    };
    let host = helpers
        .executable
        .parent()
        .ok_or("Codex helper has no parent directory")?
        .join(if cfg!(windows) {
            "codex-code-mode-host.exe"
        } else {
            "codex-code-mode-host"
        });
    let mcp_results = Arc::new(crate::mcp_results::Transform::default());
    let operations = Arc::new(crate::operation_tracing::Observers::default());
    let budget = children
        .as_ref()
        .map(|profile| profile.budget())
        .transpose()?;
    let manager = Arc::new_cyclic(|weak| {
        let mut extensions = ExtensionRegistryBuilder::<Config>::new();
        extensions.tool_lifecycle_contributor(mcp_results.clone());
        extensions.model_request_contributor(mcp_results.clone());
        extensions.model_request_contributor(operations.clone());
        extensions.tool_lifecycle_contributor(operations.clone());
        codex_guardian_v2::install(&mut extensions, auth.clone(), weak.clone());
        codex_agent_message_board_host::install_agent_message_board(&mut extensions, weak.clone());
        codex_mcp_extension::install(&mut extensions);
        codex_mcp_extension::install_plugins(&mut extensions, environments.clone());
        codex_web_search_extension::install(&mut extensions, auth.clone());
        codex_image_generation_extension::install(
            &mut extensions,
            auth.clone(),
            |config: &Config| Some(config.codex_home.clone()),
        );
        install_skills(&mut extensions);
        // Register last so every emitted item passes the same tree-wide budget.
        if let Some(budget) = &budget {
            extensions.model_request_contributor(budget.clone());
        }
        let mut manager = ThreadManager::new(
            config,
            startup,
            CodexAppsToolsCache::default(),
            SessionSource::Exec,
            environments,
            Arc::new(extensions.build()),
            Arc::new(CodexHomeUserInstructionsProvider::new(
                config.codex_home.clone(),
            )),
            None,
            passthrough_image_store(),
            if let Some(store) = &snapshot_store {
                store.clone()
            } else if children.is_some() {
                Arc::new(codex_thread_store::InMemoryThreadStore::default())
            } else {
                let sqlite = config.sqlite_config().clone();
                ThreadStoreBuilder::from_config(config, state_db.clone())
                    .with_additional_cleanup(move |ids| {
                        let sqlite = sqlite.clone();
                        Box::pin(async move {
                            codex_agent_message_board_host::delete_agent_message_boards(
                                &sqlite, &ids,
                            )
                            .await
                        })
                    })
                    .build()
            },
            local_agent_graph_store_from_state_db(state_db.as_ref()),
            None,
            None,
        );
        if config.features.enabled(Feature::CodeModeHost)
            || config.code_mode.disable_in_process_fallback
        {
            manager = manager.with_code_mode_session_provider(Arc::new(
                codex_core::ProcessOwnedGrpcCodeModeSessionProvider::with_host_program(host),
            ));
        }
        manager
    });
    Ok(CoreServices {
        provider,
        budget,
        manager,
        snapshot_store,
        operations,
        mcp_results,
    })
}

pub(crate) fn install_skills(extensions: &mut ExtensionRegistryBuilder<Config>) {
    let providers = codex_skills_extension::SkillProviders::new()
        .with_executor_provider(Arc::new(
            codex_skills_extension::ExecutorSkillProvider::new_with_restriction_product(
                SessionSource::Exec.restriction_product(),
            ),
        ))
        .with_host_provider(Arc::new(codex_skills_extension::HostSkillProvider::new()));
    codex_skills_extension::install_with_providers(extensions, providers, |config: &Config| {
        codex_skills_extension::SkillsExtensionConfig {
            include_instructions: config.include_skill_instructions,
            catalog_deltas_enabled: config.features.enabled(Feature::SkillCatalogDeltas),
            omit_descriptions: config.features.enabled(Feature::OmitSkillDescriptions),
            max_context_tokens: config.skill_max_context_tokens,
            bundled_skills_enabled: config.bundled_skills_enabled(),
            cloud_skill_enabled: config.cloud_skill_enabled,
            shadow_selection_enabled: config.features.enabled(Feature::SkillSearch),
        }
    });
}

fn override_value(
    overrides: &mut Vec<(String, toml::Value)>,
    key: &str,
    value: Value,
) -> Result<()> {
    let value =
        toml::Value::try_from(value).map_err(|_| format!("Invalid Codex setting: {key}"))?;
    overrides.push((key.into(), value));
    Ok(())
}

fn flag(attempt: &Value, name: &str) -> bool {
    attempt.get(name).and_then(Value::as_bool).unwrap_or(false)
}
fn strings(attempt: &Value, name: &str) -> Vec<String> {
    attempt
        .get(name)
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .filter_map(Value::as_str)
        .map(str::to_owned)
        .collect()
}

fn configure_tools(
    config: &mut Config,
    sdk_sandbox: bool,
    deferred: &[String],
    require_sdk_call: bool,
) -> Result<()> {
    if (sdk_sandbox || require_sdk_call)
        && [Feature::ShellTool, Feature::ViewImage]
            .into_iter()
            .any(|feature| config.features.enabled(feature))
    {
        return Err("Codex host policy did not disable competing native workspace tools".into());
    }
    if sdk_sandbox
        && [
            Feature::Apps,
            Feature::Plugins,
            Feature::MultiAgentV2,
            Feature::CodexHooks,
            Feature::CodeMode,
        ]
        .into_iter()
        .any(|feature| config.features.enabled(feature))
    {
        return Err("Codex host policy did not apply SDK sandbox isolation".into());
    }
    if !deferred.is_empty() && config.features.enabled(Feature::CodeMode) {
        return Err("Codex code-mode settings conflict with deferred SDK tool discovery".into());
    }
    if sdk_sandbox
        && config
            .mcp_servers
            .get()
            .values()
            .any(|server| server.enabled)
    {
        return Err("CodexProvider with SDK-owned tools requires Codex MCP servers to be disabled. Register servers on Agent.mcp_servers instead.".into());
    }
    if sdk_sandbox || !deferred.is_empty() {
        let direct = &mut config.code_mode.direct_only_tool_namespaces;
        direct.retain(|name| !deferred.contains(name));
        for required in [
            (!deferred.is_empty()).then_some("functions"),
            (sdk_sandbox && !deferred.iter().any(|n| n == "agents_sdk")).then_some("agents_sdk"),
        ]
        .into_iter()
        .flatten()
        {
            if !direct.iter().any(|n| n == required) {
                direct.push(required.into());
            }
        }
    }
    Ok(())
}

fn legacy_sandbox_policy(config: &Config) -> codex_protocol::protocol::SandboxPolicy {
    compatibility_sandbox_policy_for_permission_profile(
        &config.permissions.effective_permission_profile(),
        config.cwd.as_path(),
    )
}

fn validate_web_config(config: &Config, web: &Value, model: &ModelInfo) -> Result<()> {
    if model.use_responses_lite {
        return Err(
            "The selected Codex model uses Responses Lite and does not support hosted web search"
                .into(),
        );
    }
    if !codex_model_provider::create_model_provider(config.model_provider.clone(), None)
        .capabilities()
        .web_search
    {
        return Err(
            "The configured Codex model provider does not support hosted web search".into(),
        );
    }
    if config.model_catalog.is_some() {
        return Err(
            "CodexProvider cannot verify hosted web search with a custom model catalog".into(),
        );
    }
    let cache_only = web.get("external_web_access") == Some(&Value::Bool(false));
    if config.web_search_mode.value() == WebSearchMode::Disabled
        || (cache_only && config.web_search_mode.value() != WebSearchMode::Cached)
    {
        return Err("Codex host policy does not allow the requested hosted web search mode".into());
    }
    if cache_only
        && matches!(
            legacy_sandbox_policy(config),
            SandboxPolicy::DangerFullAccess
        )
    {
        return Err("Codex upgrades cached web search in danger-full-access; use a restricted sandbox for external_web_access=False".into());
    }
    if let Some(types) = web.get("search_content_types").filter(|v| !v.is_null()) {
        let expected = match model.web_search_tool_type {
            WebSearchToolType::Text => json!(["text"]),
            WebSearchToolType::TextAndImage => json!(["text", "image"]),
        };
        let mut actual = types
            .as_array()
            .ok_or("Web search content types must be a list")?
            .clone();
        let mut expected = expected.as_array().unwrap().clone();
        actual.sort_by_key(Value::to_string);
        expected.sort_by_key(Value::to_string);
        if actual != expected {
            return Err("CodexProvider supports only the selected stock model's default web search content types".into());
        }
    }
    if config.features.enabled(Feature::StandaloneWebSearch) {
        return Err("Codex did not select hosted web search".into());
    }
    let effective = config
        .web_search_config
        .as_ref()
        .ok_or("Codex did not apply hosted web search settings")?;
    if let Some(size) = web.get("search_context_size").filter(|v| !v.is_null())
        && serde_json::to_value(effective.search_context_size).map_err(|e| e.to_string())? != *size
    {
        return Err("Codex did not apply the requested web search context size".into());
    }
    if let Some(domains) = web.get("allowed_domains").filter(|v| !v.is_null())
        && serde_json::to_value(
            effective
                .filters
                .as_ref()
                .and_then(|f| f.allowed_domains.as_ref()),
        )
        .map_err(|e| e.to_string())?
            != *domains
    {
        return Err("Codex did not apply the requested web search domain filter".into());
    }
    if let Some(location) = web.get("user_location").and_then(Value::as_object) {
        let effective_location =
            serde_json::to_value(&effective.user_location).map_err(|e| e.to_string())?;
        if location
            .iter()
            .any(|(key, value)| !value.is_null() && effective_location.get(key) != Some(value))
        {
            return Err("Codex did not apply the requested web search location".into());
        }
    }
    Ok(())
}

fn validate_audio_catalog(
    catalog: &codex_protocol::openai_models::ModelsResponse,
    model: &str,
) -> Result<()> {
    if !catalog
        .models
        .iter()
        .any(|entry| entry.slug == model && entry.input_modalities.contains(&InputModality::Audio))
    {
        return Err("The selected Codex catalog model does not support audio input".into());
    }
    Ok(())
}

#[cfg(any(windows, test))]
fn validate_windows_native_tools(
    environments: &EnvironmentManager,
    config: &Config,
    sdk_sandbox: bool,
) -> Result<()> {
    use codex_core::windows_sandbox::WindowsSandboxLevelExt;
    use codex_protocol::config_types::WindowsSandboxLevel;
    use codex_sandboxing::SandboxType;
    if !sdk_sandbox
        && config.permissions.permission_profile().enforcement() == SandboxEnforcement::Managed
        && environments.default_environment_ids().iter().any(|id| {
            environments
                .get_environment(id)
                .is_some_and(|environment| !environment.is_remote())
        })
        && config.effective_local_windows_sandbox_type() == SandboxType::WindowsRestrictedToken
        && WindowsSandboxLevel::from_config(config) == WindowsSandboxLevel::Elevated
    {
        return Err("CodexProvider cannot run local native tools with the legacy elevated Windows sandbox. Select the unelevated or MXC backend, a remote-only executor configuration, or SDK-managed tools.".into());
    }
    Ok(())
}

fn same_policy_source(auth: &AuthManager, generation: u64) -> bool {
    auth.auth_change_state_receiver().borrow().source_generation == generation
}

// A local attachment needs a real host workspace, even when the primary executor is remote.
fn only_remote_environments(manager: &EnvironmentManager) -> bool {
    let ids = manager.default_environment_ids();
    !ids.is_empty()
        && ids.iter().all(|id| {
            manager
                .get_environment(id)
                .is_some_and(|env| env.is_remote())
        })
}

/// Keep Core's configured attachment order and resolve the primary remote cwd on its owner.
pub async fn thread_environments(
    services: &CoreServices,
    config: &Config,
    attempt: &Value,
) -> Result<Option<Vec<TurnEnvironmentRequest>>> {
    if flag(attempt, "sdk_sandbox") || services.children.is_some() {
        return Ok(Some(Vec::new()));
    }
    let environments = services.manager.environment_manager();
    if !environments
        .default_environment()
        .is_some_and(|env| env.is_remote())
    {
        return if services.config_scratch.is_some() {
            Err(INVALID_LOCAL_CWD.into())
        } else {
            Ok(None)
        };
    }
    let mut requests = services
        .manager
        .default_environment_requests(&config.cwd, &config.workspace_roots);
    if requests.first().map(|r| r.environment_id.as_str()) != environments.default_environment_id()
    {
        return Err("Missing default Codex environment.".into());
    }
    let original = attempt
        .get("original_cwd")
        .and_then(Value::as_str)
        .map(Path::new)
        .unwrap_or(&services.requested_cwd);
    for request in &mut requests {
        let cwd = resolve_remote_environment(
            &environments,
            &request.environment_id,
            &services.requested_cwd,
            original,
        )
        .await?;
        set_remote_cwd(request, cwd);
        if services.config_scratch.is_none() {
            break;
        }
    }
    Ok(Some(requests))
}

pub(crate) fn remote_cwd_path(value: &Value) -> Result<PathBuf> {
    match value {
        Value::String(path) => Ok(PathBuf::from(path)),
        #[cfg(unix)]
        Value::Array(_) => {
            use std::os::unix::ffi::OsStringExt;
            let bytes = serde_json::from_value(value.clone()).map_err(|_| INVALID_REMOTE_CWD)?;
            Ok(PathBuf::from(std::ffi::OsString::from_vec(bytes)))
        }
        _ => Err(INVALID_REMOTE_CWD.into()),
    }
}

/// Resolve the selected directory on its owner, before normalizing any parents.
pub(crate) async fn resolve_remote_environment(
    environments: &EnvironmentManager,
    environment_id: &str,
    anchored: &Path,
    original: &Path,
) -> Result<PathUri> {
    let remote = environments
        .get_environment(environment_id)
        .filter(|env| env.is_remote())
        .ok_or("Missing remote Codex environment.")?;
    crate::engine::harness::ready_remote(environments, environment_id)
        .await
        .map_err(|_| "Unable to connect to the configured Codex environment.")?;
    let info = remote.info().await.map_err(|_| INVALID_REMOTE_CWD)?;
    let convention = Platform::from_platform_os(info.platform_os.as_deref())
        .path_convention()
        .unwrap_or_else(PathConvention::native);
    let parts = remote_cwd_parts(convention, anchored, original)?;
    resolve_remote_cwd(remote.get_filesystem().as_ref(), parts).await
}

const INVALID_REMOTE_CWD: &str =
    "Codex cwd must name an existing directory on the remote executor.";

async fn remote_directory(
    fs: &dyn codex_exec_server::ExecutorFileSystem,
    path: &PathUri,
) -> Result<PathUri> {
    crate::engine::harness::remote_directory(fs, path)
        .await
        .map_err(|_| INVALID_REMOTE_CWD.to_owned())
}

// Stop before the first parent so the executor can resolve any symlink first.
fn remote_cwd_parts<'a>(
    executor: PathConvention,
    anchored: &'a Path,
    original: &'a Path,
) -> Result<(PathUri, Vec<&'a OsStr>)> {
    if executor == PathConvention::native() {
        let mut parts = anchored.components().peekable();
        let mut prefix = PathBuf::new();
        while let Some(part) = parts.next_if(|part| *part != Component::ParentDir) {
            prefix.push(part.as_os_str());
        }
        let path = PathUri::from_host_native_path(prefix).map_err(|_| INVALID_REMOTE_CWD)?;
        return Ok((path, parts.map(|part| part.as_os_str()).collect()));
    }

    foreign_cwd_parts(executor, original.to_str().ok_or(INVALID_REMOTE_CWD)?)
}

fn foreign_cwd_parts(executor: PathConvention, requested: &str) -> Result<(PathUri, Vec<&OsStr>)> {
    let mut parts = executor.path_segments(requested).peekable();
    let mut end = 0;
    while let Some(part) = parts.next_if(|part| *part != "..") {
        end += part.len() + 1; // Both conventions use single-byte separators.
    }
    let prefix = &requested[..end.min(requested.len())];
    let path = foreign_cwd_uri(executor, prefix)?;
    Ok((path, parts.map(OsStr::new).collect()))
}

// Core keeps the original bytes when a native spelling needs an opaque URI. Its
// filesystem decoder only accepts the normalized spelling it would itself produce.
// The caller splits before each parent, so any parent here follows a resolved directory.
fn foreign_cwd_uri(convention: PathConvention, text: &str) -> Result<PathUri> {
    let encode = |s: &str| {
        LegacyAppPathString::from_string(s)
            .to_path_uri(convention)
            .ok()
            .filter(|uri| uri.infer_path_convention() == Some(convention))
            .ok_or_else(|| INVALID_REMOTE_CWD.to_owned())
    };
    let uri = encode(text)?;
    if !uri.is_opaque() {
        return Ok(uri);
    }
    if convention == PathConvention::Windows {
        let alias = codex_utils_absolute_path::normalize_windows_device_path(text);
        let path = typed_path::Utf8WindowsPath::new(alias.as_deref().unwrap_or(text));
        if !path.components().has_unc_prefix() {
            return Ok(uri);
        }
        let mut normalized = path.normalize();
        // Core materializes the implicit root separator of a bare UNC share.
        if !normalized.components().has_physical_root() {
            normalized.push(r"\");
        }
        return encode(normalized.as_str());
    }
    let mut components = Vec::new();
    for part in convention.path_segments(text) {
        match part {
            "" | "." => {}
            ".." => {
                components.pop();
            }
            name => components.push(name),
        }
    }
    encode(&format!("/{}", components.join("/")))
}

fn remote_cwd_component(path: PathUri, part: &OsStr) -> Result<PathUri> {
    let convention = path.infer_path_convention().ok_or(INVALID_REMOTE_CWD)?;
    if part.as_encoded_bytes().contains(&0)
        || (convention == PathConvention::Windows && part.as_encoded_bytes().contains(&b':'))
    {
        return Err(INVALID_REMOTE_CWD.into());
    }
    if convention == PathConvention::native() {
        let native = path.to_abs_path().map_err(|_| INVALID_REMOTE_CWD)?;
        return PathUri::from_host_native_path(native.as_path().join(part))
            .map_err(|_| INVALID_REMOTE_CWD.into());
    }
    foreign_cwd_component(convention, path, part.to_str().ok_or(INVALID_REMOTE_CWD)?)
}

fn foreign_cwd_component(convention: PathConvention, path: PathUri, part: &str) -> Result<PathUri> {
    // Ordinary URI operations preserve non-UTF-8 bytes. A legal child may itself
    // need an opaque URI, e.g. the POSIX directory "C:" directly under "/".
    if !path.is_opaque() {
        if part == ".." {
            return Ok(path.parent().unwrap_or(path));
        }
        match path.join_descendant(part) {
            Ok(child) if child.infer_path_convention() == Some(convention) => return Ok(child),
            _ if convention == PathConvention::Windows => return Err(INVALID_REMOTE_CWD.into()),
            _ => {}
        }
    } else if convention == PathConvention::Posix {
        return opaque_posix_component(&path, part);
    }
    let native =
        LegacyAppPathString::from_path_uri(&path, convention).map_err(|_| INVALID_REMOTE_CWD)?;
    if native.to_path_uri(convention).ok().as_ref() != Some(&path) {
        return Err(INVALID_REMOTE_CWD.into());
    }
    let separator = if convention == PathConvention::Windows {
        '\\'
    } else {
        '/'
    };
    foreign_cwd_uri(convention, &format!("{}{separator}{part}", native.as_str()))
}

// PathUri::from_abs_path stores the exact POSIX bytes in its opaque fallback.
// The display path cannot distinguish a real replacement character from an invalid byte.
fn opaque_posix_component(path: &PathUri, part: &str) -> Result<PathUri> {
    use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD as BASE64};

    const PREFIX: &str = "file:///%00/bad/path/";
    let url = path.to_url();
    let encoded = url
        .as_str()
        .strip_prefix(PREFIX)
        .ok_or(INVALID_REMOTE_CWD)?;
    let mut bytes = BASE64.decode(encoded).map_err(|_| INVALID_REMOTE_CWD)?;
    let root = PathUri::parse("file:///").map_err(|_| INVALID_REMOTE_CWD)?;
    let encode = |bytes: &[u8]| {
        root.join_native_bytes(bytes)
            .or_else(|_| PathUri::parse(&format!("{PREFIX}{}", BASE64.encode(bytes))))
            .map_err(|_| INVALID_REMOTE_CWD.to_owned())
    };
    let tail = bytes.strip_prefix(b"/").ok_or(INVALID_REMOTE_CWD)?;
    if bytes.contains(&0)
        || tail
            .split(|b| *b == b'/')
            .any(|s| matches!(s, b"" | b"." | b".."))
        || encode(&bytes)? != *path
    {
        return Err(INVALID_REMOTE_CWD.into());
    }
    if part == ".." {
        let slash = bytes
            .iter()
            .rposition(|b| *b == b'/')
            .ok_or(INVALID_REMOTE_CWD)?;
        bytes.truncate(slash.max(1));
    } else {
        bytes.push(b'/');
        bytes.extend_from_slice(part.as_bytes());
    }
    encode(&bytes)
}

async fn resolve_remote_cwd(
    fs: &dyn codex_exec_server::ExecutorFileSystem,
    (mut path, parts): (PathUri, Vec<&OsStr>),
) -> Result<PathUri> {
    for part in parts {
        if part.is_empty() || part == "." {
            continue;
        }
        if part == ".." {
            path = remote_directory(fs, &path).await?;
        }
        path = remote_cwd_component(path, part)?;
    }
    remote_directory(fs, &path).await
}

fn set_remote_cwd(request: &mut TurnEnvironmentRequest, cwd: PathUri) {
    for root in &mut request.workspace_roots {
        if *root == request.cwd {
            *root = cwd.clone();
        }
    }
    request.cwd = cwd;
}

pub async fn services_for_tools(
    services: Arc<CoreServices>,
    config: &Config,
    tools: &[codex_protocol::dynamic_tools::DynamicToolSpec],
) -> Result<Arc<CoreServices>> {
    use codex_protocol::ToolName;
    use codex_protocol::dynamic_tools::{DynamicToolNamespaceTool, DynamicToolSpec};

    let feature = Feature::SendMessageToUserAsync;
    let name = feature.key();
    if services.children.is_some()
        || config.model_catalog.is_some()
        || config.model_provider.model_catalog_url.is_some()
        || config.features.enabled(feature)
        || !tools.iter().any(|tool| match tool {
            DynamicToolSpec::Function(f) => f.name == name,
            DynamicToolSpec::Namespace(ns) => {
                ToolName::namespaced(&ns.name, name).is_default_namespace()
                    && ns.tools.iter().any(|tool| {
                        let DynamicToolNamespaceTool::Function(f) = tool;
                        f.name == name
                    })
            }
        })
    {
        return Ok(services);
    }
    let Some(model) = config.model.as_deref() else {
        return Ok(services);
    };
    let catalog = crate::callback_catalog::for_model(
        services.catalog.clone(),
        services.manager.get_models_manager(),
        model,
    );
    Ok(Arc::new(
        create_manager_with_catalog(
            services.provider.clone(),
            services.snapshot_store.is_some(),
            catalog,
        )
        .await?,
    ))
}

pub async fn prepare_config(services: &CoreServices, attempt: &Value) -> Result<Config> {
    if services.config_scratch.is_some() && flag(attempt, "sdk_sandbox") {
        return Err(INVALID_LOCAL_CWD.into());
    }
    let mut overrides = services.overrides.clone();
    let sdk_sandbox = flag(attempt, "sdk_sandbox");
    let deferred = strings(attempt, "deferred_namespaces");
    if deferred.iter().any(|n| n == "functions") {
        return Err("Codex native tool discovery reserves the functions namespace; use another namespace for deferred SDK tools".into());
    }
    if sdk_sandbox || flag(attempt, "require_sdk_call") {
        override_value(&mut overrides, "features.shell_tool", json!(false))?;
        override_value(&mut overrides, "features.view_image", json!(false))?;
    }
    if sdk_sandbox {
        for feature in [
            "apps",
            "plugins",
            "multi_agent",
            "multi_agent_v2",
            "hooks",
            "code_mode",
        ] {
            override_value(&mut overrides, &format!("features.{feature}"), json!(false))?;
        }
        override_value(&mut overrides, "notify", json!([]))?;
        override_value(&mut overrides, "web_search", json!("disabled"))?;
    }
    if !deferred.is_empty() {
        override_value(&mut overrides, "features.code_mode", json!(false))?;
        override_value(
            &mut overrides,
            "features.code_mode_tool_search",
            json!(true),
        )?;
    }
    let web = attempt.get("web_search").filter(|w| !w.is_null());
    if let Some(web) = web {
        if sdk_sandbox {
            return Err("Expose web search through SDK sandbox tools with CodexProvider".into());
        }
        override_value(
            &mut overrides,
            "features.standalone_web_search",
            json!(false),
        )?;
        override_value(
            &mut overrides,
            "web_search",
            json!(
                if web.get("external_web_access") == Some(&Value::Bool(false)) {
                    "cached"
                } else {
                    "live"
                }
            ),
        )?;
        override_value(
            &mut overrides,
            "tools.web_search.context_size",
            web.get("search_context_size")
                .cloned()
                .unwrap_or(json!("medium")),
        )?;
        if let Some(domains) = web.get("allowed_domains").filter(|d| !d.is_null()) {
            override_value(
                &mut overrides,
                "tools.web_search.allowed_domains",
                domains.clone(),
            )?;
        }
        if let Some(location) = web.get("user_location").and_then(Value::as_object) {
            for (key, value) in location {
                if key != "type" && !value.is_null() {
                    override_value(
                        &mut overrides,
                        &format!("tools.web_search.location.{key}"),
                        value.clone(),
                    )?;
                }
            }
        }
    }
    for (input, config) in [
        ("reasoning_effort", "model_reasoning_effort"),
        ("reasoning_summary", "model_reasoning_summary"),
        ("verbosity", "model_verbosity"),
    ] {
        if let Some(value) = attempt.get(input).filter(|v| !v.is_null()) {
            override_value(&mut overrides, config, value.clone())?;
        }
    }
    let sdk_hooks = attempt.get("sdk_tool_hooks");
    if let Some(hooks) = sdk_hooks {
        crate::tool_hooks::add_overrides(&mut overrides, hooks, &services.helpers.executable)?;
    }
    let mut typed = services.helpers.overrides(&services.cwd);
    typed.model = attempt
        .get("model")
        .and_then(Value::as_str)
        .map(str::to_owned);
    // Resolve request-only settings before observing a shared policy refresh.
    let local = codex_config::loader::load_local_application_requirements(
        codex_exec_server::LOCAL_FS.as_ref(),
        &LoaderOverrides::default(),
    )
    .await
    .and_then(|sources| sources.compose(Default::default()))
    .map_err(|e| {
        services
            .network
            .unavailable(services.network.policy().revision());
        services
            .local_network
            .unavailable(services.local_network.policy().revision());
        e.to_string()
    })?;
    services.local_network.publish(
        services.local_network.policy().revision(),
        destination_policy(local.as_ref()),
    );
    services.policy_auth.reload().await;
    if !same_policy_source(&services.policy_auth, services.policy_source_generation) {
        services
            .network
            .unavailable(services.network.policy().revision());
        return Err(
            "The saved Codex login changed; create a new CodexProvider before continuing".into(),
        );
    }
    // Reload the same serving source without changing scoped external credentials.
    services.manager.auth_manager().reload().await;
    let request = config_builder(services.config_scratch.is_some())
        .codex_home(services.home.clone())
        .cli_overrides(overrides)
        .harness_overrides(typed)
        .cloud_config_bundle(services.cloud.clone());
    let mut config = match read_config(request).await {
        Ok(config) => config,
        Err(error) => {
            // A caller-only override must not cancel unrelated streams. Recheck the
            // shared inputs; publish their current policy, or revoke on shared failure.
            let current =
                refresh_shared_config(shared_config_builder(services), &services.network).await?;
            validate_manager_config(services, &current)?;
            return Err(error);
        }
    };
    bind_policy(&mut config, &services.network);
    validate_manager_config(services, &config)?;
    if let Some(hooks) = sdk_hooks {
        if !config.features.enabled(Feature::CodexHooks) {
            return Err("Codex native tool hooks are disabled in the active configuration.".into());
        }
        if !hooks["server"]
            .as_str()
            .and_then(|name| config.mcp_servers.get().get(name))
            .is_some_and(|server| server.enabled && server.is_local_environment())
        {
            return Err("Codex configuration did not allow the local SDK tool hook relay.".into());
        }
        crate::tool_hooks::validate_collaboration_names(
            hooks,
            config.multi_agent_v2.tool_namespace.as_deref(),
        )?;
    }
    if let Some(profile) = &services.children {
        profile.validate(&config)?;
        if config.model_reasoning_effort != services.config.model_reasoning_effort {
            return Err("Codex policy changed the native child reasoning effort.".into());
        }
        if config.model.as_deref() != attempt["model"].as_str() {
            return Err("Codex policy changed the native child model.".into());
        }
    } else if config.agents_enabled || config.features.enabled(Feature::MultiAgentV2) {
        return Err("Codex policy did not disable native children.".into());
    }
    configure_tools(
        &mut config,
        sdk_sandbox,
        &deferred,
        flag(attempt, "require_sdk_call"),
    )?;
    #[cfg(windows)]
    validate_windows_native_tools(
        &services.manager.environment_manager(),
        &config,
        sdk_sandbox,
    )?;
    if !sdk_sandbox {
        services.helpers.protect(&mut config)?;
    }
    let models = services.manager.models_manager_for_config(&config);
    let model = models
        .get_default_model(
            &config.model,
            false,
            codex_models_manager::manager::RefreshStrategy::OnlineIfUncached,
            config.http_client_factory(),
        )
        .await;
    config.model = Some(model.clone());
    if flag(attempt, "has_audio") {
        let catalog = models
            .raw_model_catalog(
                codex_models_manager::manager::RefreshStrategy::OnlineIfUncached,
                config.http_client_factory(),
            )
            .await;
        validate_audio_catalog(&catalog, &model)?;
    }
    if let Some(web) = web {
        let model_info = models
            .get_model_info(&model, &config.to_models_manager_config())
            .await;
        validate_web_config(&config, web, &model_info)?;
    }
    Ok(config)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn test_model_info(model: &str) -> ModelInfo {
        codex_models_manager::bundled_models_response()
            .unwrap()
            .models
            .into_iter()
            .find(|info| info.slug == model)
            .unwrap_or_else(|| codex_models_manager::model_info::model_info_from_slug(model))
    }

    fn fixture_builder(root: &Path, overrides: &[&str]) -> ConfigBuilder {
        ConfigBuilder::default()
            .codex_home(root.to_path_buf())
            .harness_overrides(ConfigOverrides {
                cwd: Some(root.to_path_buf()),
                ..Default::default()
            })
            .loader_overrides(LoaderOverrides::with_managed_config_path_for_tests(
                root.join("managed.toml"),
            ))
            .cli_overrides(
                parse_overrides(overrides.iter().map(|s| (*s).to_owned()).collect()).unwrap(),
            )
    }

    async fn fixture_config(requirements: &str, overrides: &[&str]) -> (tempfile::TempDir, Config) {
        let root = tempfile::tempdir().unwrap();
        std::fs::write(root.path().join("requirements.toml"), requirements).unwrap();
        let config = fixture_builder(root.path(), overrides)
            .build()
            .await
            .unwrap();
        (root, config)
    }

    #[test]
    fn remote_cwd_uses_the_executor_convention_before_resolving_parents() {
        use PathConvention::{Posix, Windows};
        for (executor, absolute, uri, tail) in [
            (Windows, r"C:\work\repo", "file:///C:/work/repo", vec![]),
            (Posix, "/work/repo", "file:///work/repo", vec![]),
            (
                Windows,
                r"\\server\share\my dir\link\..\repo",
                "file://server/share/my%20dir/link",
                vec!["..", "repo"],
            ),
            (
                Posix,
                r"/work/a\b/link/../repo",
                "file:///work/a%5Cb/link",
                vec!["..", "repo"],
            ),
        ] {
            let (anchored, original) = if executor == PathConvention::native() {
                (absolute, "relative")
            } else {
                ("client-native-path", absolute)
            };
            let (path, rest) =
                remote_cwd_parts(executor, Path::new(anchored), Path::new(original)).unwrap();
            let expected = if executor != PathConvention::native() && !tail.is_empty() {
                format!("{uri}/")
            } else {
                uri.to_string()
            };
            assert_eq!(path, PathUri::parse(&expected).unwrap());
            assert_eq!(rest, tail);
        }
    }

    #[tokio::test]
    async fn scratch_preserves_project_validation_on_load_and_refresh() {
        let home = tempfile::tempdir().unwrap();
        let scratch = tempfile::tempdir().unwrap();
        isolate_scratch_project(scratch.path()).unwrap();
        let builder = |overrides: &[&str]| {
            fixture_builder(home.path(), overrides)
                .without_project_context()
                .harness_overrides(ConfigOverrides {
                    cwd: Some(scratch.path().to_owned()),
                    ..Default::default()
                })
        };
        let file = home.path().join("config.toml");
        std::fs::write(&file, "projects = 1\n").unwrap();
        let expected = read_config(fixture_builder(home.path(), &[]))
            .await
            .err()
            .unwrap();
        assert!(expected.contains("expected a map"));
        assert_eq!(read_config(builder(&[])).await.err().unwrap(), expected);

        let controller = NetworkPolicyController::default();
        std::fs::write(
            &file,
            "sandbox_mode = \"workspace-write\"\napproval_policy = \"never\"\n",
        )
        .unwrap();
        let config = refresh_shared_config(builder(&[]), &controller)
            .await
            .unwrap();
        assert!(matches!(
            legacy_sandbox_policy(&config),
            SandboxPolicy::WorkspaceWrite { .. }
        ));
        assert_eq!(
            config.permissions.approval_policy.value(),
            codex_protocol::protocol::AskForApproval::Never
        );

        std::fs::write(&file, "projects = 1\n").unwrap();
        assert_eq!(
            refresh_shared_config(builder(&[]), &controller)
                .await
                .err()
                .unwrap(),
            expected
        );
        // A real caller override keeps Core's normal precedence.
        read_config(builder(&["projects={}"])).await.unwrap();
        std::fs::write(&file, "").unwrap();
        assert!(
            read_config(builder(&["projects=1"]))
                .await
                .err()
                .unwrap()
                .contains("expected a map")
        );
        refresh_shared_config(builder(&[]), &controller)
            .await
            .unwrap();
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn scratch_defaults_ignore_enclosing_project_trust() {
        use codex_protocol::protocol::AskForApproval;

        let root = tempfile::tempdir().unwrap();
        let home = root.path().join("home");
        let project = root.path().join("project.with.dots");
        let scratch = project.join("temp.dir");
        std::fs::create_dir(&home).unwrap();
        std::fs::create_dir_all(project.join(".git")).unwrap();
        std::fs::write(project.join(".git/HEAD"), "ref: refs/heads/main\n").unwrap();
        std::fs::create_dir(&scratch).unwrap();
        let scratch = scratch.canonicalize().unwrap();
        let project = project.canonicalize().unwrap();
        let mut overrides = parse_overrides(vec![
            r#"projects={ other = { trust_level = "trusted" } }"#.into(),
        ])
        .unwrap();
        isolate_scratch_project(&scratch).unwrap();
        let builder = |entries: Vec<(String, toml::Value)>| {
            fixture_builder(&home, &[])
                .without_project_context()
                .harness_overrides(ConfigOverrides {
                    cwd: Some(scratch.clone()),
                    ..Default::default()
                })
                .cli_overrides(entries)
        };

        for trust in ["trusted", "untrusted"] {
            std::fs::write(
                home.join("config.toml"),
                format!("[projects.{project:?}]\ntrust_level = \"{trust}\"\n"),
            )
            .unwrap();
            let config = read_config(builder(overrides.clone())).await.unwrap();
            assert_eq!(config.active_project.trust_level, None);
            assert!(matches!(
                legacy_sandbox_policy(&config),
                SandboxPolicy::ReadOnly { .. }
            ));
            assert_eq!(
                config.permissions.approval_policy.value(),
                AskForApproval::OnRequest
            );
        }

        overrides.extend(
            parse_overrides(vec![
                r#"sandbox_mode="workspace-write""#.into(),
                r#"approval_policy="never""#.into(),
            ])
            .unwrap(),
        );
        let config = read_config(builder(overrides)).await.unwrap();
        assert!(matches!(
            legacy_sandbox_policy(&config),
            SandboxPolicy::WorkspaceWrite { .. }
        ));
        assert_eq!(
            config.permissions.approval_policy.value(),
            AskForApproval::Never
        );
    }

    #[test]
    fn foreign_windows_opaque_unc_preserves_the_share_and_resolves_the_target_first() {
        use PathConvention::Windows;

        // Core's Windows encoder treats localhost UNC paths as opaque.
        let uri = |s: &str| {
            LegacyAppPathString::from_string(s)
                .to_path_uri(Windows)
                .unwrap()
        };
        let check = |actual: PathUri, expected: &str| {
            assert_eq!(actual, uri(expected));
            #[cfg(windows)]
            assert_eq!(
                actual.to_abs_path().unwrap().as_path(),
                std::path::Path::new(expected)
            );
            actual
        };
        let (prefix, rest) =
            foreign_cwd_parts(Windows, r"\\localhost\share\dir\..\sibling").unwrap();
        assert!(prefix.is_opaque());
        check(prefix, r"\\localhost\share\dir");
        assert_eq!(rest, ["..", "sibling"]);

        // The executor can resolve dir to a different directory before the parent step.
        let canonical = uri(r"\\localhost\share\real\dir");
        let parent = foreign_cwd_component(Windows, canonical, "..").unwrap();
        let parent = check(parent, r"\\localhost\share\real");
        check(
            foreign_cwd_component(Windows, parent.clone(), "sibling").unwrap(),
            r"\\localhost\share\real\sibling",
        );
        let root = foreign_cwd_component(Windows, parent, "..").unwrap();
        let root = check(root, r"\\localhost\share\");
        for spelling in [
            r"\\localhost\share",
            r"\\?\UNC\localhost\share",
            r"\\.\UNC\localhost\share",
        ] {
            check(
                foreign_cwd_uri(Windows, spelling).unwrap(),
                r"\\localhost\share\",
            );
        }
        check(
            foreign_cwd_component(Windows, root, "..").unwrap(),
            r"\\localhost\share\",
        );
    }

    #[cfg(unix)]
    #[test]
    fn foreign_posix_paths_round_trip_through_the_executor_decoder() {
        use PathConvention::Posix;
        let decoded = |path: &PathUri| path.to_abs_path().unwrap().to_path_buf();

        // Use the foreign adapter even on Linux, then use the real POSIX decoder.
        let (prefix, rest) = foreign_cwd_parts(Posix, "/C://project/./../sibling").unwrap();
        assert_eq!(decoded(&prefix), Path::new("/C:/project"));
        assert_eq!(rest, ["..", "sibling"]);
        let (trailing, _) = foreign_cwd_parts(Posix, "/C:/project/").unwrap();
        assert_eq!(trailing, prefix);

        // The filesystem produces this canonical URI when an ordinary link targets /C:/project.
        let canonical = PathUri::from_host_native_path("/C:/project").unwrap();
        let parent = foreign_cwd_component(Posix, canonical, "..").unwrap();
        assert_eq!(decoded(&parent), Path::new("/C:"));
        let sibling = foreign_cwd_component(Posix, parent.clone(), "sibling").unwrap();
        assert_eq!(decoded(&sibling), Path::new("/C:/sibling"));

        let root = foreign_cwd_component(Posix, parent.clone(), "..").unwrap();
        assert_eq!(decoded(&root), Path::new("/"));
        assert_eq!(foreign_cwd_component(Posix, root, "C:").unwrap(), parent);
    }

    #[cfg(unix)]
    #[test]
    fn foreign_posix_components_preserve_canonical_bytes() {
        use std::os::unix::ffi::OsStrExt;

        let uri = |bytes: &[u8]| PathUri::from_host_native_path(OsStr::from_bytes(bytes)).unwrap();
        let step = |path, part| foreign_cwd_component(PathConvention::Posix, path, part).unwrap();
        for base in [b"/raw-\xff".as_slice(), b"/C:/raw-\xff"] {
            let child = step(uri(base), "child");
            assert_eq!(child, uri(&[base, b"/child"].concat()));
            assert_eq!(step(child, ".."), uri(base));
        }

        // A symlink can put a byte-named directory between an ASCII request and its destination.
        let mut path = uri(b"/C:/raw-\xff/child");
        for part in ["..", "..", "..", "project"] {
            path = step(path, part);
        }
        assert_eq!(path, uri(b"/project"));

        // A literal replacement character is data, even next to an invalid byte.
        let parent = "/C:/literal-\u{fffd}";
        let child = uri(&[parent.as_bytes(), b"/leaf-\xff"].concat());
        assert_eq!(step(child, ".."), uri(parent.as_bytes()));
    }

    #[cfg(unix)]
    #[test]
    fn remote_cwd_keeps_native_parents_and_children_of_opaque_paths() {
        use std::os::unix::ffi::OsStrExt;

        // A drive-shaped first segment makes a POSIX canonical path opaque.
        let uri = |path: &[u8]| {
            PathUri::from_host_native_path(std::ffi::OsStr::from_bytes(path)).unwrap()
        };
        let dir = uri(b"/C:/project");
        assert!(dir.is_opaque());
        let parent = remote_cwd_component(dir, OsStr::new("..")).unwrap();
        assert_eq!(parent, uri(b"/C:"));
        assert_eq!(
            remote_cwd_component(parent, OsStr::new("sibling")).unwrap(),
            uri(b"/C:/sibling")
        );
        assert_eq!(
            remote_cwd_component(uri(b"/C:/nonutf8-\xff/project"), OsStr::new("..")).unwrap(),
            uri(b"/C:/nonutf8-\xff")
        );
    }

    #[test]
    fn remote_cwd_keeps_posix_drive_and_unc_roots() {
        for root in ["file:///", "file:///C:/", "file://server/share"] {
            let root = PathUri::parse(root).unwrap();
            assert_eq!(
                remote_cwd_component(root.clone(), OsStr::new("..")).unwrap(),
                root
            );
        }
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn remote_cwd_and_matching_root_use_the_executor_directory() {
        use codex_protocol::protocol::EnvironmentConfigState;

        let root = tempfile::tempdir().unwrap();
        let target = root.path().canonicalize().unwrap();
        let alias = target.join("alias");
        std::os::unix::fs::symlink(&target, &alias).unwrap();
        let uri = |path: &Path| {
            PathUri::from_abs_path(
                &codex_core_api::AbsolutePathBuf::from_absolute_path(path).unwrap(),
            )
        };
        let extra = uri(&target.join("extra"));
        let mut request = TurnEnvironmentRequest {
            environment_id: "remote".into(),
            cwd: uri(&target.join("local")),
            workspace_roots: vec![uri(&target.join("local")), extra.clone()],
            config: EnvironmentConfigState::FromThread,
        };
        fn parts(path: &Path) -> (PathUri, Vec<&OsStr>) {
            remote_cwd_parts(PathConvention::Posix, path, path).unwrap()
        }
        let fs = codex_exec_server::LOCAL_FS.as_ref();
        let cwd = resolve_remote_cwd(fs, parts(&alias)).await.unwrap();
        set_remote_cwd(&mut request, cwd);
        assert_eq!(request.cwd, uri(&target));
        assert_eq!(request.workspace_roots, vec![uri(&target), extra]);

        use std::os::unix::ffi::OsStrExt;
        let byte_alias = target.join(OsStr::from_bytes(b"alias-\xff"));
        std::os::unix::fs::symlink(&target, &byte_alias).unwrap();
        let cwd = resolve_remote_cwd(fs, parts(&byte_alias)).await.unwrap();
        assert_eq!(cwd, uri(&target));

        let file = target.join("file");
        std::fs::write(&file, b"").unwrap();
        let nested = target.join("other/child");
        std::fs::create_dir_all(&nested).unwrap();
        let link = target.join("link");
        std::os::unix::fs::symlink(&nested, &link).unwrap();
        let cwd = resolve_remote_cwd(fs, parts(&link.join("..")))
            .await
            .unwrap();
        assert_eq!(cwd, uri(&target.join("other")));
        assert!(
            resolve_remote_cwd(fs, parts(&file.join("..")))
                .await
                .is_err()
        );
        for invalid in [file, target.join("missing")] {
            assert!(resolve_remote_cwd(fs, parts(&invalid)).await.is_err());
        }
    }

    #[tokio::test]
    async fn managed_image_budget_takes_precedence_over_sdk_default() {
        for required in [false, true] {
            let requirements = format!("[features]\nunified_image_budget = {required}\n");
            let (root, _) = fixture_config(&requirements, &[]).await;
            let config = read_config(fixture_builder(root.path(), &[]))
                .await
                .unwrap();
            assert_eq!(
                config.features.enabled(Feature::UnifiedImageBudget),
                required
            );
        }
    }

    #[tokio::test]
    async fn shell_environment_defaults_limit_inheritance_without_replacing_explicit_policy() {
        let (root, _) = fixture_config("", &[]).await;
        let environment = |config: &Config| {
            let values = codex_protocol::shell_environment::create_env_from_vars(
                [
                    ("PATH".to_owned(), "/usr/bin".to_owned()),
                    ("SDK_PARENT_SENTINEL".to_owned(), "parent".to_owned()),
                ],
                &config.permissions.shell_environment_policy,
                None,
            );
            ["PATH", "SDK_PARENT_SENTINEL", "SDK_COMMAND_ALLOWED"]
                .map(|name| values.get(name).cloned())
        };
        let config = read_config(fixture_builder(root.path(), &[]))
            .await
            .unwrap();
        assert_eq!(environment(&config), [Some("/usr/bin".into()), None, None]);

        std::fs::write(root.path().join("config.toml"), "[shell_environment_policy]\ninherit = \"none\"\n[shell_environment_policy.set]\nSDK_COMMAND_ALLOWED = \"scoped\"\n").unwrap();
        let config = read_config(fixture_builder(root.path(), &[]))
            .await
            .unwrap();
        assert_eq!(environment(&config), [None, None, Some("scoped".into())]);

        let config = read_config(fixture_builder(
            root.path(),
            &["shell_environment_policy.inherit=\"all\""],
        ))
        .await
        .unwrap();
        assert_eq!(
            environment(&config),
            [
                Some("/usr/bin".into()),
                Some("parent".into()),
                Some("scoped".into())
            ]
        );
    }

    #[tokio::test]
    async fn windows_admission_checks_local_executor_attached_with_remote_default() {
        let (root, config) = fixture_config(
            "",
            &["sandbox_mode=\"read-only\"", "windows.sandbox=\"elevated\""],
        )
        .await;
        for include_local in [true, false] {
            std::fs::write(
                root.path().join("environments.toml"),
                format!("default = \"remote\"\ninclude_local = {include_local}\n[[environments]]\nid = \"remote\"\nurl = \"ws://127.0.0.1:1\"\n"),
            )
            .unwrap();
            let environments = EnvironmentManager::from_codex_home(
                root.path(),
                Some(
                    ExecServerRuntimeOptions::new(std::env::current_exe().unwrap(), None).unwrap(),
                ),
                config.http_client_factory(),
            )
            .await
            .unwrap();
            assert!(environments.default_environment().unwrap().is_remote());
            assert_eq!(only_remote_environments(&environments), !include_local);
            assert_eq!(
                validate_windows_native_tools(&environments, &config, false).is_err(),
                include_local
            );
            assert!(validate_windows_native_tools(&environments, &config, true).is_ok());
            for overrides in [
                vec![
                    "sandbox_mode=\"read-only\"",
                    "windows.sandbox=\"unelevated\"",
                ],
                vec!["sandbox_mode=\"read-only\"", "windows.sandbox=\"mxc\""],
                vec![
                    "sandbox_mode=\"danger-full-access\"",
                    "windows.sandbox=\"elevated\"",
                ],
            ] {
                let (_, supported) = fixture_config("", &overrides).await;
                assert!(validate_windows_native_tools(&environments, &supported, false).is_ok());
            }
        }
    }

    #[tokio::test]
    async fn failed_shared_config_reload_revokes_retained_network_permit() {
        let (root, mut config) = fixture_config("", &[]).await;
        let controller = NetworkPolicyController::default();
        bind_policy(&mut config, &controller);
        let permit = controller
            .policy()
            .acquire(&"https://model.example/".parse().unwrap())
            .unwrap();
        std::fs::write(root.path().join("config.toml"), "invalid = [").unwrap();
        assert!(
            refresh_shared_config(fixture_builder(root.path(), &[]), &controller)
                .await
                .is_err()
        );
        assert!(permit.check().is_err());
    }

    #[tokio::test]
    async fn unapplied_config_server_revokes_retained_network_permit() {
        let (root, mut config) = fixture_config("", &[]).await;
        let controller = NetworkPolicyController::default();
        bind_policy(&mut config, &controller);
        let permit = controller
            .policy()
            .acquire(&"https://model.example/".parse().unwrap())
            .unwrap();
        std::fs::write(
            root.path().join("requirements.toml"),
            "[config_server]\nbase_url = \"https://policy.example/\"\n",
        )
        .unwrap();
        let builder = fixture_builder(root.path(), &[]);
        let loaded = builder.build().await.unwrap();
        assert!(
            loaded
                .config_layer_stack
                .ensure_config_server_applied()
                .is_err()
        );
        assert!(
            refresh_shared_config(fixture_builder(root.path(), &[]), &controller)
                .await
                .is_err()
        );
        assert!(permit.check().is_err());
    }

    #[tokio::test]
    async fn request_override_failure_preserves_valid_sibling_network_permit() {
        let (root, mut config) = fixture_config("", &[]).await;
        let controller = NetworkPolicyController::default();
        bind_policy(&mut config, &controller);
        let permit = controller
            .policy()
            .acquire(&"https://model.example/".parse().unwrap())
            .unwrap();
        assert!(
            read_config(fixture_builder(
                root.path(),
                &["model_verbosity=\"invalid\""]
            ))
            .await
            .is_err()
        );
        refresh_shared_config(fixture_builder(root.path(), &[]), &controller)
            .await
            .unwrap();
        assert!(permit.check().is_ok());
    }

    #[tokio::test]
    async fn request_failure_recovery_applies_current_policy_to_retained_permits() {
        let (root, mut config) = fixture_config("", &[]).await;
        let controller = NetworkPolicyController::default();
        bind_policy(&mut config, &controller);
        let denied = controller
            .policy()
            .acquire(&"https://model.example/".parse().unwrap())
            .unwrap();
        let allowed = controller
            .policy()
            .acquire(&"https://sibling.example/".parse().unwrap())
            .unwrap();
        std::fs::write(
            root.path().join("requirements.toml"),
            "[application.network.domains]\n\"sibling.example\" = \"allow\"\n",
        )
        .unwrap();
        assert!(
            read_config(fixture_builder(
                root.path(),
                &["model_verbosity=\"invalid\""]
            ))
            .await
            .is_err()
        );
        refresh_shared_config(fixture_builder(root.path(), &[]), &controller)
            .await
            .unwrap();
        assert!(denied.check().is_err());
        assert!(allowed.check().is_ok());
    }

    #[tokio::test]
    async fn host_can_narrow_live_search_to_cached() {
        let (_root, config) = fixture_config(
            "allowed_web_search_modes = [\"cached\"]",
            &[
                "sandbox_mode=\"read-only\"",
                "web_search=\"live\"",
                "features.standalone_web_search=false",
                "tools.web_search.context_size=\"medium\"",
            ],
        )
        .await;
        assert_eq!(config.web_search_mode.value(), WebSearchMode::Cached);
        assert!(
            validate_web_config(
                &config,
                &json!({"external_web_access":true,"search_context_size":"medium"}),
                &test_model_info("gpt-5.5")
            )
            .is_ok()
        );
    }

    #[tokio::test]
    async fn text_only_web_model_rejects_image_content_request() {
        let (_root, config) = fixture_config(
            "",
            &[
                "sandbox_mode=\"read-only\"",
                "web_search=\"cached\"",
                "features.standalone_web_search=false",
                "tools.web_search.context_size=\"medium\"",
            ],
        )
        .await;
        assert!(
            validate_web_config(
                &config,
                &json!({"search_content_types":["text"]}),
                &test_model_info("text-only-model")
            )
            .is_ok()
        );
        assert!(
            validate_web_config(
                &config,
                &json!({"search_content_types":["image"]}),
                &test_model_info("text-only-model")
            )
            .is_err()
        );
        assert!(
            validate_web_config(
                &config,
                &json!({"allowed_domains":["example.org"]}),
                &test_model_info("text-only-model")
            )
            .is_err()
        );
    }

    #[tokio::test]
    async fn deferred_namespaces_preserve_unrelated_direct_settings() {
        let (_root, mut config) = fixture_config(
            "",
            &[
                "features.code_mode=false",
                "features.code_mode.direct_only_tool_namespaces=[\"unrelated\",\"deferred\"]",
            ],
        )
        .await;
        configure_tools(&mut config, false, &["deferred".into()], false).unwrap();
        assert_eq!(
            config.code_mode.direct_only_tool_namespaces,
            ["unrelated", "functions"]
        );
    }

    #[test]
    fn audio_requires_metadata_for_the_selected_model() {
        let mut catalog = codex_models_manager::bundled_models_response().unwrap();
        catalog.models.truncate(1);
        let model = &mut catalog.models[0];
        model.slug = "fixture-audio-model".into();
        model.input_modalities = vec![InputModality::Text, InputModality::Audio];
        assert!(validate_audio_catalog(&catalog, "fixture-audio-model").is_ok());
        assert!(validate_audio_catalog(&catalog, "unknown-model").is_err());
        catalog.models[0].input_modalities = vec![InputModality::Text];
        assert!(validate_audio_catalog(&catalog, "fixture-audio-model").is_err());
    }

    #[tokio::test]
    async fn sdk_sandbox_rejects_inherited_native_mcp_servers() {
        let (_root, mut config) = fixture_config(
            "",
            &[
                "features.shell_tool=false",
                "features.view_image=false",
                "features.apps=false",
                "features.plugins=false",
                "features.multi_agent_v2=false",
                "features.hooks=false",
                "features.code_mode=false",
                "mcp_servers.inherited.command=\"fixture-server\"",
            ],
        )
        .await;
        assert!(
            configure_tools(&mut config, true, &[], false)
                .unwrap_err()
                .contains("MCP")
        );
    }
    #[tokio::test]
    async fn managed_residency_installs_the_upstream_http_header() {
        let (_root, config) = fixture_config("enforce_residency = \"us\"", &[]).await;
        install_residency_requirement(&config);
        assert_eq!(
            codex_login::default_client::default_headers()
                .get(codex_login::default_client::RESIDENCY_HEADER_NAME)
                .unwrap(),
            "us"
        );
        let (_root, unrestricted) = fixture_config("", &[]).await;
        install_residency_requirement(&unrestricted);
        assert_eq!(
            codex_login::default_client::default_headers()
                .get(codex_login::default_client::RESIDENCY_HEADER_NAME)
                .unwrap(),
            "us"
        );
    }
    #[tokio::test]
    async fn project_venv_helpers_remain_readable_without_losing_managed_policy() {
        let (_root, mut config) = fixture_config(
            "allowed_sandbox_modes = [\"read-only\", \"workspace-write\"]\nallowed_approval_policies = [\"never\"]\n[permissions.filesystem]\ndeny_read = [\"secret.txt\"]",
            &[
                "sandbox_mode=\"workspace-write\"",
                "sandbox_workspace_write.exclude_slash_tmp=true",
                "sandbox_workspace_write.exclude_tmpdir_env_var=true",
                "approval_policy=\"never\"",
            ],
        ).await;
        let cwd = config.cwd.to_path_buf();
        let helper_dir = cwd.join(".venv/lib/site-packages/agents/models/_codex_bin");
        std::fs::create_dir_all(&helper_dir).unwrap();
        let executable = helper_dir.join("codex-sdk-runtime");
        std::fs::write(&executable, b"fixture").unwrap();
        let helpers = HelperPaths {
            executable: executable.clone(),
            linux_sandbox: None,
        };
        let before = config.permissions.file_system_sandbox_policy();
        assert!(before.can_write_local_path_with_cwd(&executable, &cwd));
        assert!(!before.can_read_local_path_with_cwd(&cwd.join("secret.txt"), &cwd));
        let network = config.permissions.network_sandbox_policy();
        let profile = config.permissions.permission_profile().clone();
        let (mut fs, net) = profile.to_runtime_permissions();
        fs.entries.push(FileSystemSandboxEntry::new(
            codex_core_api::AbsolutePathBuf::from_absolute_path(&helper_dir)
                .unwrap()
                .into(),
            FileSystemAccessMode::Write,
        ));
        fs.entries.push(FileSystemSandboxEntry::new(
            codex_core_api::AbsolutePathBuf::from_absolute_path(&executable)
                .unwrap()
                .into(),
            FileSystemAccessMode::Write,
        ));
        config
            .permissions
            .set_permission_profile(
                PermissionProfile::from_runtime_permissions_with_enforcement(
                    profile.enforcement(),
                    &fs,
                    net,
                ),
            )
            .unwrap();
        helpers.protect(&mut config).unwrap();
        let after = config.permissions.file_system_sandbox_policy();
        assert!(after.can_read_local_path_with_cwd(&executable, &cwd));
        assert!(!after.can_write_local_path_with_cwd(&executable, &cwd));
        assert!(!after.can_write_local_path_with_cwd(&cwd.join(".venv"), &cwd));
        assert!(!after.can_write_local_path_with_cwd(
            &cwd.join(".venv/lib/site-packages/agents/models/codex.py"),
            &cwd
        ));
        assert!(after.can_write_local_path_with_cwd(&cwd.join("source.py"), &cwd));
        assert!(!after.can_read_local_path_with_cwd(&cwd.join("secret.txt"), &cwd));
        assert_eq!(config.permissions.network_sandbox_policy(), network);
        assert!(
            config
                .permissions
                .approval_policy
                .can_set(&codex_protocol::protocol::AskForApproval::OnRequest)
                .is_err()
        );
    }

    #[tokio::test]
    async fn explicit_unrestricted_execution_keeps_its_permissions() {
        let (_root, mut config) =
            fixture_config("", &["sandbox_mode=\"danger-full-access\""]).await;
        let helpers = HelperPaths {
            executable: config.cwd.join("codex-sdk-runtime").to_path_buf(),
            linux_sandbox: None,
        };
        let before = config.permissions.permission_profile().clone();
        helpers.protect(&mut config).unwrap();
        assert_eq!(config.permissions.permission_profile(), &before);
    }
    #[tokio::test]
    async fn changed_saved_login_remains_rejected_on_later_attempts() {
        let (root, config) = fixture_config("", &["cli_auth_credentials_store=\"file\""]).await;
        let path = root.path().join("auth.json");
        std::fs::write(&path, br#"{"OPENAI_API_KEY":"fixture-original"}"#).unwrap();
        let auth = AuthManager::shared_from_config(&config, false)
            .await
            .unwrap();
        let original = auth.auth_change_state_receiver().borrow().source_generation;
        assert!(same_policy_source(&auth, original));
        std::fs::write(&path, br#"{"OPENAI_API_KEY":"fixture-replacement"}"#).unwrap();
        auth.reload().await;
        assert!(!same_policy_source(&auth, original));
        auth.reload().await;
        assert!(!same_policy_source(&auth, original));
    }
    #[tokio::test]
    async fn unsafe_helper_placement_does_not_make_the_workspace_read_only() {
        let (_root, mut config) = fixture_config("", &["sandbox_mode=\"workspace-write\""]).await;
        let helpers = HelperPaths {
            executable: config.cwd.join("codex-sdk-runtime").to_path_buf(),
            linux_sandbox: None,
        };
        let before = config.permissions.permission_profile().clone();
        assert!(helpers.protect(&mut config).is_err());
        assert_eq!(config.permissions.permission_profile(), &before);
    }
    #[tokio::test]
    async fn hosted_search_uses_core_model_metadata() {
        let (_root, config) = fixture_config(
            "",
            &[
                "sandbox_mode=\"read-only\"",
                "web_search=\"cached\"",
                "features.standalone_web_search=false",
                "tools.web_search.context_size=\"medium\"",
            ],
        )
        .await;
        for (model, types) in [
            ("gpt-5.4", json!(["text"])),
            ("gpt-5.4-mini", json!(["text"])),
            ("gpt-5.5", json!(["text", "image"])),
        ] {
            assert!(
                validate_web_config(
                    &config,
                    &json!({"search_content_types":types}),
                    &test_model_info(model)
                )
                .is_ok(),
                "{model}"
            );
        }
        let lite = test_model_info("gpt-6-astra");
        assert!(lite.use_responses_lite);
        assert!(
            validate_web_config(
                &config,
                &json!({"search_content_types":["text", "image"]}),
                &lite
            )
            .unwrap_err()
            .contains("Responses Lite")
        );
    }
}
