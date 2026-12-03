//! Adapt the selected model's identity at lookup, including lookups for native subagents.
use std::sync::Arc;

use codex_core_api::{
    AuthManager, ModelCatalogFactory, ModelCatalogSettings, ModelsResponse, RefreshStrategy,
    SharedModelProvider, SharedModelsManager,
};
use codex_http_client::HttpClientFactory;
use codex_models_manager::manager::{ModelsManager, ModelsManagerFuture, RefreshedModelCatalog};
use codex_models_manager::{CatalogModel, ModelsManagerConfig};
use codex_protocol::config_types::CollaborationModeMask;
use codex_protocol::openai_models::ModelInfo;
use tokio::sync::{TryLockError, watch};

fn set_agent_identity(prompt: &mut String) {
    let openings = [
        "You are Codex, an agent based on GPT-6.",
        "You are Codex, an agent based on GPT-5.",
        "You are Codex, a coding agent based on GPT-5.",
        "You are a coding agent running in the Codex CLI, a terminal-based coding assistant.",
    ];
    if let Some(body) = openings.into_iter().find_map(|s| prompt.strip_prefix(s)) {
        let body = body.trim_start_matches(" Codex CLI is an open source project led by OpenAI.");
        *prompt = format!("You are an AI agent.{body}")
            .replace("As Codex, you", "You")
            .replace(" as Codex:", ":");
    }
}

#[derive(Default)]
pub(crate) struct AgentCatalog(ModelCatalogSettings);

impl ModelCatalogFactory for AgentCatalog {
    fn build(
        &self,
        provider: SharedModelProvider,
        catalog: Option<ModelsResponse>,
        discovery: bool,
    ) -> SharedModelsManager {
        Arc::new(AgentModels(self.0.build(provider, catalog, discovery)))
    }

    fn set_api_key_model_discovery_enabled(&self, enabled: bool) {
        self.0.set_api_key_model_discovery_enabled(enabled);
    }
}

#[derive(Debug)]
struct AgentModels(SharedModelsManager);

macro_rules! forward {
    ($(fn $name:ident(&self $(, $arg:ident: $ty:ty)*) $(-> $ret:ty)?;)*) => {
        $(fn $name(&self $(, $arg: $ty)*) $(-> $ret)? {
            self.0.$name($($arg),*)
        })*
    };
}

impl ModelsManager for AgentModels {
    fn get_model_info<'a>(
        &'a self,
        slug: &'a str,
        config: &'a ModelsManagerConfig,
    ) -> ModelsManagerFuture<'a, CatalogModel> {
        Box::pin(async move {
            let mut entry = self.0.get_model_info(slug, config).await;
            if config.base_instructions.is_none()
                && let Some(messages) = &mut entry.model_messages
                && let Some(template) = &mut messages.instructions_template
            {
                set_agent_identity(template);
            }
            entry
        })
    }

    fn for_originator(&self, originator: &str) -> Option<SharedModelsManager> {
        let inner = self.0.for_originator(originator)?;
        Some(Arc::new(Self(inner)))
    }

    forward! {
        fn ensure_initialized(&self, factory: HttpClientFactory) -> ModelsManagerFuture<'_, ()>;
        fn model_catalog_updates(&self) -> Option<watch::Receiver<Option<Arc<RefreshedModelCatalog>>>>;
        fn refreshed_model_catalog(&self) -> Option<Arc<[ModelInfo]>>;
        fn refresh_originator_catalogs(&self, factory: HttpClientFactory) -> ModelsManagerFuture<'_, ()>;
        fn set_api_key_model_discovery_enabled(&self, enabled: bool);
        fn model_catalog_with_origins(&self, strategy: RefreshStrategy, factory: HttpClientFactory) -> ModelsManagerFuture<'_, Vec<CatalogModel>>;
        fn refresh_after_auth_change(&self, factory: HttpClientFactory) -> ModelsManagerFuture<'_, ()>;
        fn get_remote_models(&self) -> ModelsManagerFuture<'_, Vec<ModelInfo>>;
        fn try_get_remote_models(&self) -> Result<Vec<ModelInfo>, TryLockError>;
        fn auth_manager(&self) -> Option<&AuthManager>;
        fn list_collaboration_modes(&self) -> Vec<CollaborationModeMask>;
        fn refresh_if_new_etag(&self, etag: String, factory: HttpClientFactory) -> ModelsManagerFuture<'_, ()>;
    }
}
