//! A single reader owns each live turn, including its public descendants.
mod callbacks;
mod events;

use std::collections::{HashMap, VecDeque};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, Weak};
use std::time::Duration;

use codex_core_api::{CodexThread, EventMsg, Op, ThreadManager};
use codex_protocol::ThreadId;
use codex_protocol::protocol::TurnAbortReason;
use futures::{FutureExt, StreamExt, stream::FuturesUnordered};
use serde_json::{Value, json};
use tokio::sync::{broadcast, mpsc, oneshot};

use super::{Cleanup, NativeResult, ThreadLease};
use callbacks::Callbacks;
use events::Events;

const CLOSED: &str = "The live Codex session is closed.";
const BUSY: &str = "The live Codex session already has a turn.";
const IDLE: &str = "The live Codex session has no active turn.";

type Ack = oneshot::Sender<NativeResult<()>>;
enum Command {
    Respond(String, String, Ack),
    Interrupt(Ack),
}

struct Frame {
    json: String,
    valid: Option<Weak<callbacks::Lifetime>>,
}

// A turn is reusable only after its reader has returned. The shared join also lets a
// cancelled next() retry the terminal read without losing the checkpoint.
type Completion = futures::future::Shared<
    futures::future::BoxFuture<'static, NativeResult<Option<(Arc<str>, bool)>>>,
>;

struct Reader {
    commands: mpsc::Sender<Command>,
    events: tokio::sync::Mutex<mpsc::Receiver<Frame>>,
    abort: tokio::task::AbortHandle,
    completed: Completion,
    settled: Arc<AtomicBool>,
}

impl Reader {
    fn new(
        commands: mpsc::Sender<Command>,
        events: mpsc::Receiver<Frame>,
        task: tokio::task::JoinHandle<Value>,
        settled: Arc<AtomicBool>,
    ) -> Self {
        let abort = task.abort_handle();
        let completed = async move {
            match task.await {
                Ok(result) => Ok(Some((
                    Arc::from(result.to_string()),
                    result.get("error").is_some(),
                ))),
                Err(e) if e.is_cancelled() => Ok(None),
                Err(_) => Err("The live Codex reader failed.".into()),
            }
        }
        .boxed()
        .shared();
        Self {
            commands,
            events: tokio::sync::Mutex::new(events),
            abort,
            completed,
            settled,
        }
    }

    fn joined(&self) -> Cleanup {
        let completed = self.completed.clone();
        async move { completed.await.map(|_| ()) }.boxed().shared()
    }
}

enum Phase {
    Idle,
    Reserved(broadcast::Receiver<ThreadId>, Arc<()>),
    Running(Arc<Reader>),
    Closed(Cleanup),
}

pub(super) struct Live {
    phase: Mutex<Phase>,
}

// Reserve before submitting input. A failed submission releases its subscription.
pub(super) struct Reservation<'a>(&'a Live, Arc<()>);
impl Drop for Reservation<'_> {
    fn drop(&mut self) {
        let mut phase = self.0.phase.lock().unwrap();
        if matches!(&*phase, Phase::Reserved(_, token) if Arc::ptr_eq(token,&self.1)) {
            *phase = Phase::Idle;
        }
    }
}

impl Live {
    pub(super) fn new() -> Self {
        Self {
            phase: Mutex::new(Phase::Idle),
        }
    }

    pub(super) fn reserve(&self, lease: &Arc<ThreadLease>) -> NativeResult<Reservation<'_>> {
        let mut phase = self.phase.lock().unwrap();
        match &*phase {
            Phase::Idle => {
                let token = Arc::new(());
                *phase = Phase::Reserved(
                    lease.services.manager.subscribe_thread_created(),
                    token.clone(),
                );
                Ok(Reservation(self, token))
            }
            Phase::Closed(_) => Err(CLOSED.into()),
            _ => Err(BUSY.into()),
        }
    }

    pub(super) async fn begin(&self, lease: &Arc<ThreadLease>, turn_id: &str) -> NativeResult<()> {
        let mut phase = self.phase.lock().unwrap();
        let created = match std::mem::replace(&mut *phase, Phase::Idle) {
            Phase::Reserved(created, _) => created,
            other => {
                let why = if matches!(other, Phase::Closed(_)) {
                    CLOSED
                } else {
                    BUSY
                };
                *phase = other;
                return Err(why.into());
            }
        };
        let (commands, requests) = mpsc::channel(16);
        let (output, events) = mpsc::channel(16);
        let turn = Turn {
            lease: Arc::downgrade(lease),
            manager: lease.services.manager.clone(),
            root: lease.id,
            turn: turn_id.to_owned(),
            threads: HashMap::from([(lease.id, lease.thread.clone())]),
            created,
            stopping: false,
            completed: None,
            callbacks: Callbacks::default(),
            events: Events::default(),
            out: VecDeque::new(),
        };
        let settled = Arc::new(AtomicBool::new(false));
        let task = tokio::spawn(turn.drive(requests, output, settled.clone()));
        *phase = Phase::Running(Arc::new(Reader::new(commands, events, task, settled)));
        Ok(())
    }

    fn reader(&self) -> NativeResult<Arc<Reader>> {
        match &*self.phase.lock().unwrap() {
            Phase::Running(reader) => Ok(reader.clone()),
            Phase::Closed(_) => Err(CLOSED.into()),
            _ => Err(IDLE.into()),
        }
    }

    pub(super) async fn next(&self) -> NativeResult<String> {
        let reader = self.reader()?;
        let mut events = reader
            .events
            .try_lock()
            .map_err(|_| "Another live event read is pending.".to_owned())?;
        while let Some(frame) = events.recv().await {
            // A request can have expired while a slow consumer held the queue full.
            if frame
                .valid
                .as_ref()
                .is_some_and(|token| token.upgrade().is_none_or(|lifetime| lifetime.closed()))
            {
                continue;
            }
            drop(self.current(&reader)?);
            return Ok(frame.json);
        }
        let (json, failed) = reader.completed.clone().await?.ok_or(CLOSED)?;
        let mut phase = self.current(&reader)?;
        *phase = if failed {
            Phase::Closed(reader.joined())
        } else {
            Phase::Idle
        };
        Ok(json.to_string())
    }

    fn current(&self, reader: &Arc<Reader>) -> NativeResult<std::sync::MutexGuard<'_, Phase>> {
        let phase = self.phase.lock().unwrap();
        if matches!(&*phase, Phase::Running(active) if Arc::ptr_eq(active,reader)) {
            Ok(phase)
        } else {
            Err(CLOSED.into())
        }
    }

    async fn command(&self, make: impl FnOnce(Ack) -> Command) -> NativeResult<()> {
        let (tx, rx) = oneshot::channel();
        let command = make(tx);
        let interrupt = matches!(command, Command::Interrupt(_));
        let reader = match &*self.phase.lock().unwrap() {
            Phase::Running(reader) => reader.clone(),
            Phase::Idle if interrupt => return Ok(()),
            Phase::Closed(_) => return Err(CLOSED.into()),
            _ => return Err(IDLE.into()),
        };
        if reader.commands.send(command).await.is_ok()
            && let Ok(result) = rx.await
        {
            return result;
        }
        // A slow reader can still have frames queued after this turn has settled.
        // Its terminal owns the outcome. Never forward the interrupt to another turn.
        if interrupt && reader.settled.load(Ordering::Acquire) {
            Ok(())
        } else {
            Err(CLOSED.into())
        }
    }

    pub(super) async fn respond(&self, key: String, answer: String) -> NativeResult<()> {
        self.command(|ack| Command::Respond(key, answer, ack)).await
    }

    pub(super) async fn interrupt(&self) -> NativeResult<()> {
        self.command(Command::Interrupt).await
    }

    pub(super) fn stop(&self) {
        let mut phase = self.phase.lock().unwrap();
        let joined = match &*phase {
            Phase::Closed(_) => return,
            Phase::Running(reader) => {
                reader.abort.abort();
                reader.joined()
            }
            _ => futures::future::ready(Ok(())).boxed().shared(),
        };
        *phase = Phase::Closed(joined);
    }

    pub(super) fn joined(&self) -> Cleanup {
        self.stop();
        let Phase::Closed(joined) = &*self.phase.lock().unwrap() else {
            unreachable!()
        };
        joined.clone()
    }
}

impl Drop for Live {
    fn drop(&mut self) {
        self.stop();
    }
}

struct Turn {
    lease: Weak<ThreadLease>,
    manager: Arc<ThreadManager>,
    root: ThreadId,
    turn: String,
    threads: HashMap<ThreadId, Arc<CodexThread>>,
    created: broadcast::Receiver<ThreadId>,
    stopping: bool,
    completed: Option<Value>,
    callbacks: Callbacks,
    events: Events,
    out: VecDeque<Value>,
}

impl Turn {
    async fn refresh(&mut self) -> NativeResult<()> {
        let ids = self
            .manager
            .list_agent_subtree_thread_ids(self.root)
            .await
            .map_err(|_| "Cannot list the live Codex tree.".to_owned())?;
        for id in ids {
            if id == self.root {
                continue;
            }
            // Private reviewer threads own their own event readers. A reopened child
            // can keep its ID but receive a new runtime and a new event stream.
            if let Ok(thread) = self.manager.get_thread(id).await {
                if self
                    .threads
                    .get(&id)
                    .is_some_and(|old| Arc::ptr_eq(old, &thread))
                {
                    continue;
                }
                self.callbacks.cancel_thread(id, &mut self.out);
                if self.stopping && thread.active_turn_environment_selections().await.is_some() {
                    submit(&thread, Op::Interrupt).await?;
                }
                self.threads.insert(id, thread);
            }
        }
        Ok(())
    }

    async fn interrupt(&mut self) -> NativeResult<()> {
        if self.stopping {
            return Ok(());
        }
        self.stopping = true;
        self.callbacks.cancel_all(&mut self.out);
        for thread in self.threads.values() {
            if thread.active_turn_environment_selections().await.is_some() {
                submit(thread, Op::Interrupt).await?;
            }
        }
        self.refresh().await
    }

    async fn settled(&mut self) -> NativeResult<bool> {
        self.refresh().await?;
        for (id, thread) in &self.threads {
            if thread.active_turn_environment_selections().await.is_some()
                || (*id != self.root && thread.queued_event_count() != 0)
            {
                return Ok(false);
            }
        }
        Ok(self.created.is_empty())
    }

    async fn finish(&self) -> NativeResult<Value> {
        let lease = self.lease.upgrade().ok_or(CLOSED)?;
        let state = lease.live_snapshot(Some(&self.turn)).await?;
        let info = lease.thread.token_usage_info().await;
        let mut result = self
            .completed
            .clone()
            .ok_or("Missing live terminal event.")?;
        result["turn_id"] = json!(self.turn);
        result["thread_usage"] = recorded_usage(&state);
        result["model_context_window"] = json!(info.and_then(|i| i.model_context_window));
        result["state"] = state;
        Ok(json!({"result":result}))
    }

    async fn drive(
        mut self,
        mut requests: mpsc::Receiver<Command>,
        output: mpsc::Sender<Frame>,
        settled: Arc<AtomicBool>,
    ) -> Value {
        let result = self.run(&mut requests, &output).await;
        if result.get("error").is_some() {
            let _ = self.interrupt().await;
        }
        // An error can invalidate outstanding callbacks. Deliver their cancellations first.
        settled.store(true, Ordering::Release);
        drop(requests);
        while let Some(msg) = self.out.pop_front() {
            if output.send(self.callbacks.frame(msg)).await.is_err() {
                break;
            }
        }
        result
    }

    async fn run(
        &mut self,
        requests: &mut mpsc::Receiver<Command>,
        output: &mpsc::Sender<Frame>,
    ) -> Value {
        match self.pump(requests, output).await {
            Ok(value) => value,
            Err(message) => json!({"error":{"message":message,"data":"engine_error"}}),
        }
    }

    async fn pump(
        &mut self,
        requests: &mut mpsc::Receiver<Command>,
        output: &mpsc::Sender<Frame>,
    ) -> NativeResult<Value> {
        self.refresh().await?;
        loop {
            if self.completed.is_some() && self.out.is_empty() && self.settled().await? {
                return self.finish().await;
            }
            let mut reads: FuturesUnordered<_> = self
                .threads
                .iter()
                .filter(|(id, _)| **id != self.root || self.completed.is_none())
                .map(|(id, thread)| {
                    let id = *id;
                    let thread = thread.clone();
                    async move { (id, thread.next_event().await) }
                })
                .collect();
            let reading = self.out.is_empty();
            tokio::select! {
                biased;
                key = self.callbacks.next_closed() => self.callbacks.cancel(&key, &mut self.out),
                cmd = requests.recv() => match cmd.ok_or(CLOSED)? {
                    Command::Interrupt(ack) => {
                        let result = self.interrupt().await;
                        let _ = ack.send(result.clone());
                        result?;
                    }
                    Command::Respond(key, answer, ack) => {
                        let result = self.callbacks.respond(&key, &answer, &self.events, &mut self.out).await;
                        let _ = ack.send(result.clone());
                        result?;
                    }
                },
                permit = output.reserve(), if !reading => {
                    let msg=self.out.pop_front().unwrap();
                    permit.map_err(|_| CLOSED.to_owned())?.send(self.callbacks.frame(msg));
                }
                created = self.created.recv(), if reading => {
                    if matches!(created, Err(broadcast::error::RecvError::Closed)) {return Err(CLOSED.into());}
                    self.refresh().await?;
                }
                Some((id,event)) = reads.next(), if reading => match event {
                    Ok(event) => if let Some(end)=self.handle(id,event.msg).await? {return Ok(end);},
                    Err(_) if id==self.root => return Err("The live Codex root closed unexpectedly.".into()),
                    Err(_) => { self.callbacks.cancel_thread(id,&mut self.out);self.threads.remove(&id); }
                },
                _ = tokio::time::sleep(Duration::from_millis(20)), if reading && self.completed.is_some() => {}
            }
        }
    }

    async fn handle(&mut self, id: ThreadId, msg: EventMsg) -> NativeResult<Option<Value>> {
        let root = id == self.root;
        let thread = &self.threads[&id];
        if self
            .callbacks
            .observe(
                id,
                thread,
                &msg,
                root,
                self.stopping,
                &self.turn,
                &self.events,
                &mut self.out,
            )
            .await?
        {
            return Ok(None);
        }
        match msg {
            EventMsg::RequestUserInput(_) | EventMsg::ElicitationRequest(_) => {
                return Ok(Some(
                    json!({"error":{"message":"The turn requires interactive input.","data":"input_required"}}),
                ));
            }
            EventMsg::TurnStarted(_) if !root && self.stopping => {
                submit(thread, Op::Interrupt).await?
            }
            EventMsg::TurnComplete(e) if root => {
                if e.turn_id != self.turn || !self.events.started {
                    return Err("Unexpected completed Codex turn.".into());
                }
                if let Some(error) = e.error {
                    return Ok(Some(events::error(error)));
                }
                self.completed = Some(json!({"final_output":e.last_agent_message}));
            }
            EventMsg::Error(e) if root => return Ok(Some(events::error(e))),
            EventMsg::TurnAborted(e) if root => {
                if e.turn_id.as_deref() != Some(self.turn.as_str()) {
                    return Err("Unexpected interrupted Codex turn.".into());
                }
                if let Some(error) = e.error {
                    return Ok(Some(events::error(error)));
                }
                if !self.stopping || e.reason != TurnAbortReason::Interrupted {
                    return Ok(Some(
                        json!({"error":{"message":"Codex aborted the turn.","data":"turn_aborted"}}),
                    ));
                }
                self.completed = Some(json!({"interrupted":true}));
            }
            msg => self
                .events
                .publish(id, &self.turn, root, msg, &mut self.out)?,
        }
        Ok(None)
    }
}

// Use the last measured thread total from the same snapshot, including a reported zero.
fn recorded_usage(state: &Value) -> Value {
    state["items"]
        .as_array()
        .and_then(|items| {
            items
                .iter()
                .rev()
                .find(|item| item["type"] == "token_usage_record")
        })
        .map(|item| item["payload"]["thread_token_usage"].clone())
        .unwrap_or(Value::Null)
}

async fn submit(thread: &CodexThread, op: Op) -> NativeResult<()> {
    thread
        .submit(op)
        .await
        .map(|_| ())
        .map_err(|_| "Cannot deliver the live Codex decision.".to_owned())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn terminal_usage_comes_from_the_last_actual_record() {
        assert_eq!(recorded_usage(&json!({"items":[]})), Value::Null);
        let state = json!({"items":[
            {"type":"token_usage_record","payload":{"thread_token_usage":{"total_tokens":12}}},
            {"type":"token_usage_record","payload":{"thread_token_usage":{"total_tokens":0}}},
            {"type":"event_msg","payload":{"type":"turn_complete"}}]});
        assert_eq!(recorded_usage(&state), json!({"total_tokens":0}));
    }

    fn running(
        producer: impl FnOnce(mpsc::Sender<Frame>) -> futures::future::BoxFuture<'static, Value>,
    ) -> Live {
        let (tx, _rx) = mpsc::channel(1);
        let (output, events) = mpsc::channel(2);
        let reader = Reader::new(
            tx,
            events,
            tokio::spawn(producer(output)),
            Arc::new(AtomicBool::new(false)),
        );
        Live {
            phase: Mutex::new(Phase::Running(Arc::new(reader))),
        }
    }

    #[tokio::test]
    async fn close_wakes_a_blocked_read_and_joins_the_producer() {
        let (dropped, done) = oneshot::channel::<()>();
        let live = running(move |output| {
            Box::pin(async move {
                let _keep = (output, dropped);
                futures::future::pending::<Value>().await
            })
        });
        let read = live.next();
        tokio::pin!(read);
        assert!(futures::poll!(&mut read).is_pending());
        assert!(
            live.next()
                .await
                .unwrap_err()
                .contains("Another live event read")
        );
        live.joined().await.unwrap();
        assert!(done.await.is_err());
        assert_eq!(read.await.unwrap_err(), CLOSED);
        assert_eq!(live.next().await.unwrap_err(), CLOSED);
    }

    #[tokio::test]
    async fn skip_invalidated_requests_and_consume_the_terminal_once() {
        for (failed, after) in [(false, IDLE), (true, CLOSED)] {
            let live = running(move |output| {
                Box::pin(async move {
                    output
                        .send(Frame {
                            json: "expired".into(),
                            valid: Some(Weak::new()),
                        })
                        .await
                        .unwrap();
                    output
                        .send(Frame {
                            json: "visible".into(),
                            valid: None,
                        })
                        .await
                        .unwrap();
                    if failed {
                        json!({"error":"terminal"})
                    } else {
                        json!({"result":"terminal"})
                    }
                })
            });
            assert_eq!(live.next().await.unwrap(), "visible");
            assert!(live.next().await.unwrap().contains("terminal"));
            assert_eq!(live.next().await.unwrap_err(), after);
            live.joined().await.unwrap();
        }
    }

    #[tokio::test]
    async fn cancelling_a_wait_for_the_join_does_not_lose_the_terminal() {
        let (closed, wait) = oneshot::channel();
        let (release, gate) = oneshot::channel();
        let live = running(move |output| {
            Box::pin(async move {
                drop(output);
                closed.send(()).unwrap();
                gate.await.unwrap();
                json!({"result":"joined"})
            })
        });
        wait.await.unwrap();
        {
            let read = live.next();
            tokio::pin!(read);
            assert!(futures::poll!(&mut read).is_pending());
        }
        release.send(()).unwrap();
        assert_eq!(live.next().await.unwrap(), r#"{"result":"joined"}"#);
        assert_eq!(live.next().await.unwrap_err(), IDLE);
    }

    #[tokio::test]
    async fn late_interrupt_preserves_the_unread_terminal_and_stays_on_its_reader() {
        let (commands, mut requests) = mpsc::channel(1);
        let (output, events) = mpsc::channel(1);
        let settled = Arc::new(AtomicBool::new(false));
        let producer = tokio::spawn(async move {
            output
                .send(Frame {
                    json: "last".into(),
                    valid: None,
                })
                .await
                .unwrap();
            json!({"result":"settled"})
        });
        let reader = Reader::new(commands, events, producer, settled.clone());
        let live = Live {
            phase: Mutex::new(Phase::Running(Arc::new(reader))),
        };
        let interrupt = live.interrupt();
        tokio::pin!(interrupt);
        assert!(futures::poll!(&mut interrupt).is_pending());
        let pending = requests.recv().await.unwrap();
        settled.store(true, Ordering::Release);
        drop(requests);
        // The first interrupt is already queued. The second sees the closed command channel.
        assert!(live.interrupt().await.is_ok());
        assert_eq!(
            live.respond("missing".into(), "true".into())
                .await
                .unwrap_err(),
            CLOSED
        );
        assert_eq!(live.next().await.unwrap(), "last");
        assert_eq!(live.next().await.unwrap(), r#"{"result":"settled"}"#);
        assert!(live.interrupt().await.is_ok());
        let next = running(|_| Box::pin(async { json!({"result":"next"}) }));
        std::mem::swap(
            &mut *live.phase.lock().unwrap(),
            &mut *next.phase.lock().unwrap(),
        );
        drop(pending);
        interrupt.await.unwrap();
        assert_eq!(live.next().await.unwrap(), r#"{"result":"next"}"#);
    }

    #[tokio::test]
    async fn interrupt_does_not_hide_an_unexpectedly_lost_reader() {
        let live = running(|_| Box::pin(futures::future::pending()));
        assert_eq!(live.interrupt().await.unwrap_err(), CLOSED);
        live.joined().await.unwrap();
    }

    #[tokio::test]
    async fn stop_is_idempotent_and_no_read_can_reopen_the_session() {
        let live = Live::new();
        assert_eq!(live.next().await.unwrap_err(), IDLE);
        live.stop();
        live.joined().await.unwrap();
        live.stop();
        assert_eq!(live.next().await.unwrap_err(), CLOSED);
        assert_eq!(live.interrupt().await.unwrap_err(), CLOSED);
    }
}
