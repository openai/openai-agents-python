//! Keep the SDK's callback reachable when only the bundled model opts into the built-in.
use std::sync::{Arc, Mutex};

use codex_core_api::{AuthManager, ModelCatalogFactory, SharedModelProvider, SharedModelsManager};
use codex_features::Feature;
use codex_http_client::HttpClientFactory;
use codex_models_manager::manager::{
    ModelsManager, ModelsManagerFuture, RefreshStrategy, RefreshedModelCatalog,
};
use codex_models_manager::{CatalogModel, ModelOrigin, ModelsManagerConfig};
use codex_protocol::config_types::CollaborationModeMask;
use codex_protocol::openai_models::{ModelInfo, ModelPreset, ModelsResponse};
use tokio::sync::{TryLockError, watch};

pub(super) fn for_model(
    inner: Arc<dyn ModelCatalogFactory>,
    startup: SharedModelsManager,
    model: &str,
) -> Arc<dyn ModelCatalogFactory> {
    Arc::new(CallbackCatalog {
        inner,
        startup: Mutex::new(Some(startup)),
        model: Arc::from(model),
    })
}

struct CallbackCatalog {
    startup: Mutex<Option<SharedModelsManager>>,
    inner: Arc<dyn ModelCatalogFactory>,
    model: Arc<str>,
}

impl ModelCatalogFactory for CallbackCatalog {
    fn build(
        &self,
        provider: SharedModelProvider,
        catalog: Option<ModelsResponse>,
        discovery: bool,
    ) -> SharedModelsManager {
        // build_startup_models first asks for the same provider, config, and credentials
        // as the original manager. Reuse its live (possibly unsaved) catalog unless
        // the new manager owns distinct runtime credentials. Later builds always use
        // the provider Core selects, including after a credential change.
        let startup = self.startup.lock().unwrap().take();
        let inner = match startup {
            Some(models) if provider.runtime_auth().is_none() => models,
            _ => self.inner.build(provider, catalog, discovery),
        };
        Arc::new(CallbackModels {
            inner,
            model: self.model.clone(),
        })
    }
    fn set_api_key_model_discovery_enabled(&self, enabled: bool) {
        self.inner.set_api_key_model_discovery_enabled(enabled)
    }
}

#[derive(Debug)]
struct CallbackModels {
    inner: SharedModelsManager,
    model: Arc<str>,
}

impl ModelsManager for CallbackModels {
    fn ensure_initialized(
        &self,
        http_client_factory: HttpClientFactory,
    ) -> ModelsManagerFuture<'_, ()> {
        self.inner.ensure_initialized(http_client_factory)
    }
    fn model_catalog_updates(&self) -> Option<watch::Receiver<Option<Arc<RefreshedModelCatalog>>>> {
        self.inner.model_catalog_updates()
    }
    fn refreshed_model_catalog(&self) -> Option<Arc<[ModelInfo]>> {
        self.inner.refreshed_model_catalog()
    }
    fn refresh_originator_catalogs(
        &self,
        http_client_factory: HttpClientFactory,
    ) -> ModelsManagerFuture<'_, ()> {
        self.inner.refresh_originator_catalogs(http_client_factory)
    }
    fn for_originator(&self, originator: &str) -> Option<SharedModelsManager> {
        let inner = self.inner.for_originator(originator)?;
        Some(Arc::new(Self {
            inner,
            model: self.model.clone(),
        }))
    }
    fn set_api_key_model_discovery_enabled(&self, enabled: bool) {
        self.inner.set_api_key_model_discovery_enabled(enabled)
    }
    fn list_models(
        &self,
        refresh_strategy: RefreshStrategy,
        http_client_factory: HttpClientFactory,
    ) -> ModelsManagerFuture<'_, Vec<ModelPreset>> {
        self.inner
            .list_models(refresh_strategy, http_client_factory)
    }
    fn raw_model_catalog(
        &self,
        refresh_strategy: RefreshStrategy,
        http_client_factory: HttpClientFactory,
    ) -> ModelsManagerFuture<'_, ModelsResponse> {
        self.inner
            .raw_model_catalog(refresh_strategy, http_client_factory)
    }
    fn model_catalog_with_origins(
        &self,
        refresh_strategy: RefreshStrategy,
        http_client_factory: HttpClientFactory,
    ) -> ModelsManagerFuture<'_, Vec<CatalogModel>> {
        self.inner
            .model_catalog_with_origins(refresh_strategy, http_client_factory)
    }
    fn refresh_after_auth_change(
        &self,
        http_client_factory: HttpClientFactory,
    ) -> ModelsManagerFuture<'_, ()> {
        self.inner.refresh_after_auth_change(http_client_factory)
    }
    fn get_remote_models(&self) -> ModelsManagerFuture<'_, Vec<ModelInfo>> {
        self.inner.get_remote_models()
    }
    fn try_get_remote_models(&self) -> Result<Vec<ModelInfo>, TryLockError> {
        self.inner.try_get_remote_models()
    }
    fn auth_manager(&self) -> Option<&AuthManager> {
        self.inner.auth_manager()
    }
    fn build_available_models(&self, remote_models: Vec<ModelInfo>) -> Vec<ModelPreset> {
        self.inner.build_available_models(remote_models)
    }
    fn list_collaboration_modes(&self) -> Vec<CollaborationModeMask> {
        self.inner.list_collaboration_modes()
    }
    fn try_list_models(&self) -> Result<Vec<ModelPreset>, TryLockError> {
        self.inner.try_list_models()
    }
    fn get_default_model<'a>(
        &'a self,
        model: &'a Option<String>,
        allow_provider_model_fallback: bool,
        refresh_strategy: RefreshStrategy,
        http_client_factory: HttpClientFactory,
    ) -> ModelsManagerFuture<'a, String> {
        self.inner.get_default_model(
            model,
            allow_provider_model_fallback,
            refresh_strategy,
            http_client_factory,
        )
    }
    fn get_model_info<'a>(
        &'a self,
        model: &'a str,
        config: &'a ModelsManagerConfig,
    ) -> ModelsManagerFuture<'a, CatalogModel> {
        Box::pin(async move {
            let mut selected = self.inner.get_model_info(model, config).await;
            if selected.origin == ModelOrigin::Bundled && model == self.model.as_ref() {
                selected
                    .experimental_supported_tools
                    .retain(|tool| tool != Feature::SendMessageToUserAsync.key());
            }
            selected
        })
    }
    fn refresh_if_new_etag(
        &self,
        etag: String,
        http_client_factory: HttpClientFactory,
    ) -> ModelsManagerFuture<'_, ()> {
        self.inner.refresh_if_new_etag(etag, http_client_factory)
    }
}
