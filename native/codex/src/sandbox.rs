//! Bind a registered execution environment to a thread on its own filesystem.
use std::ffi::OsStr;
use std::path::Path;

use anyhow::{Context, Result, ensure};
use codex_core_api::EnvironmentManager;
use codex_exec_server::Environment;
use codex_protocol::protocol::{EnvironmentConfigState, TurnEnvironmentRequest};
use codex_utils_path_uri::{PathConvention, PathUri, Platform};

use crate::config::{INVALID_REMOTE_CWD, remote_cwd_component, remote_cwd_parts};

pub(crate) struct Sandbox<'a> {
    pub(crate) manager: &'a EnvironmentManager,
    pub(crate) id: &'a str,
}

impl Sandbox<'_> {
    pub(crate) async fn connect<'a>(
        self,
        requested: impl AsyncFnOnce(&Environment) -> Result<(PathUri, Vec<&'a OsStr>), String>,
        configured: Option<&TurnEnvironmentRequest>,
    ) -> Result<TurnEnvironmentRequest, String> {
        let environment = self
            .manager
            .get_environment(self.id)
            .filter(|env| env.is_remote())
            .ok_or("Missing remote Codex environment.")?;
        environment
            .wait_until_ready()
            .await
            .map_err(|_| "Unable to connect to the configured Codex environment.")?;
        let parts = requested(&environment).await?;
        let cwd = resolve_remote_cwd(environment.get_filesystem().as_ref(), parts).await?;
        if let Some(configured) = configured {
            let mut selection = configured.clone();
            set_remote_cwd(&mut selection, cwd);
            return Ok(selection);
        }
        Ok(TurnEnvironmentRequest {
            environment_id: self.id.to_owned(),
            workspace_roots: vec![cwd.clone()],
            cwd,
            config: EnvironmentConfigState::FromThread,
        })
    }
}

pub(crate) async fn requested_cwd<'a>(
    environment: &Environment,
    anchored: &'a Path,
    original: &'a Path,
) -> Result<(PathUri, Vec<&'a OsStr>), String> {
    let info = environment.info().await.map_err(|_| INVALID_REMOTE_CWD)?;
    let convention = Platform::from_platform_os(info.platform_os.as_deref())
        .path_convention()
        .unwrap_or_else(PathConvention::native);
    remote_cwd_parts(convention, anchored, original)
}

pub(crate) async fn resolve_remote_cwd(
    fs: &dyn codex_exec_server::ExecutorFileSystem,
    (mut path, parts): (PathUri, Vec<&OsStr>),
) -> Result<PathUri, String> {
    for part in parts {
        if part.is_empty() || part == "." {
            continue;
        }
        if part == ".." {
            path = remote_directory(fs, &path)
                .await
                .map_err(|_| INVALID_REMOTE_CWD)?;
        }
        path = remote_cwd_component(path, part)?;
    }
    remote_directory(fs, &path)
        .await
        .map_err(|_| INVALID_REMOTE_CWD.into())
}

async fn remote_directory(
    fs: &dyn codex_exec_server::ExecutorFileSystem,
    path: &PathUri,
) -> Result<PathUri> {
    let cwd = fs
        .canonicalize(path, None)
        .await
        .context("resolve sandbox cwd")?;
    ensure!(
        cwd.infer_path_convention() == path.infer_path_convention(),
        "sandbox cwd changed path convention"
    );
    ensure!(
        fs.get_metadata(&cwd, Default::default(), None)
            .await?
            .is_directory,
        "sandbox cwd must be a directory"
    );
    Ok(cwd)
}

pub(crate) fn set_remote_cwd(request: &mut TurnEnvironmentRequest, cwd: PathUri) {
    for root in &mut request.workspace_roots {
        if *root == request.cwd {
            *root = cwd.clone();
        }
    }
    request.cwd = cwd;
}
