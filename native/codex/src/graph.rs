//! Codex uses spawn edges to restore child names without starting idle children.
use std::collections::{HashMap, HashSet};

use codex_agent_graph_store::{AgentGraphStore, AgentGraphStoreFuture, ThreadSpawnEdgeStatus};
use codex_protocol::ThreadId;
use tokio::sync::Mutex;

#[derive(Default)]
pub struct AgentGraph(Mutex<HashMap<ThreadId, (ThreadId, ThreadSpawnEdgeStatus)>>);

impl AgentGraph {
    async fn list(
        &self,
        root: ThreadId,
        status: Option<ThreadSpawnEdgeStatus>,
        recursive: bool,
    ) -> Vec<ThreadId> {
        let edges = self.0.lock().await;
        let mut parents = HashSet::from([root]);
        let mut found = Vec::new();
        while !parents.is_empty() {
            let start = found.len();
            for (&id, (parent, current)) in edges.iter() {
                if id != root && parents.contains(parent) && status.is_none_or(|s| s == *current) {
                    found.push(id);
                }
            }
            // Codex reserves restored names in breadth-first order, sorted by ID.
            found[start..].sort_by_cached_key(ThreadId::to_string);
            if !recursive {
                break;
            }
            parents = found[start..].iter().copied().collect();
        }
        found
    }
}

impl AgentGraphStore for AgentGraph {
    fn upsert_thread_spawn_edge(
        &self,
        parent: ThreadId,
        child: ThreadId,
        status: ThreadSpawnEdgeStatus,
    ) -> AgentGraphStoreFuture<'_, ()> {
        Box::pin(async move {
            self.0.lock().await.insert(child, (parent, status));
            Ok(())
        })
    }

    fn set_thread_spawn_edge_status(
        &self,
        child: ThreadId,
        status: ThreadSpawnEdgeStatus,
    ) -> AgentGraphStoreFuture<'_, ()> {
        Box::pin(async move {
            if let Some(edge) = self.0.lock().await.get_mut(&child) {
                edge.1 = status;
            }
            Ok(())
        })
    }

    fn list_thread_spawn_children(
        &self,
        root: ThreadId,
        status: Option<ThreadSpawnEdgeStatus>,
    ) -> AgentGraphStoreFuture<'_, Vec<ThreadId>> {
        Box::pin(async move { Ok(self.list(root, status, false).await) })
    }

    fn list_thread_spawn_descendants(
        &self,
        root: ThreadId,
        status: Option<ThreadSpawnEdgeStatus>,
    ) -> AgentGraphStoreFuture<'_, Vec<ThreadId>> {
        Box::pin(async move { Ok(self.list(root, status, true).await) })
    }
}
