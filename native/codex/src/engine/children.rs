use std::sync::Arc;
use std::time::Duration;

use anyhow::Result;
use codex_core_api::{CodexThread, EventMsg, Op, ThreadManager};
use codex_protocol::ThreadId;
use futures::stream::{FuturesUnordered, StreamExt};

// Only public threads are returned by the manager. Guardian owns its private
// reviewer's event reader.
pub struct Children<'a> {
    manager: &'a ThreadManager,
    root: ThreadId,
    threads: Vec<(ThreadId, Arc<CodexThread>)>,
}

impl<'a> Children<'a> {
    pub async fn new(manager: &'a ThreadManager, root: ThreadId) -> Result<Self> {
        let mut children = Self {
            manager,
            root,
            threads: Vec::new(),
        };
        children.refresh(false).await?;
        Ok(children)
    }

    pub async fn refresh(&mut self, interrupt: bool) -> Result<()> {
        let mut threads = Vec::new();
        for id in self
            .manager
            .list_agent_subtree_thread_ids(self.root)
            .await?
        {
            if id == self.root {
                continue;
            }
            if let Ok(thread) = self.manager.get_thread(id).await {
                if interrupt && thread.has_active_turn().await {
                    thread.submit(Op::Interrupt).await?;
                }
                threads.push((id, thread));
            }
        }
        self.threads = threads;
        Ok(())
    }

    pub async fn next(&mut self, settling: bool) -> Option<(ThreadId, Arc<CodexThread>, EventMsg)> {
        loop {
            let mut reads: FuturesUnordered<_> = self
                .threads
                .iter()
                .cloned()
                .map(|(id, thread)| async move {
                    let event = thread.next_event().await;
                    (id, thread, event)
                })
                .collect();
            tokio::select! {
                biased;
                Some((id, thread, event)) = reads.next() => match event {
                    Ok(event) => return Some((id, thread, event.msg)),
                    Err(_) => self.threads.retain(|(other, _)| *other != id),
                },
                // Drain queued events first. Core releases the active slot
                // shortly after emitting a child's terminal event.
                _ = wait_idle(&self.threads), if settling => return None,
                else => futures::future::pending().await,
            }
        }
    }
}

async fn wait_idle(threads: &[(ThreadId, Arc<CodexThread>)]) {
    for (_, thread) in threads {
        while thread.has_active_turn().await {
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
    }
}
