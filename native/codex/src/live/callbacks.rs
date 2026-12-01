use std::collections::{HashMap, VecDeque};
use std::sync::Arc;

use codex_core_api::{CodexThread, EventMsg, Op};
use codex_protocol::ThreadId;
use codex_protocol::dynamic_tools::DynamicToolResponse;
use codex_protocol::protocol::ReviewDecision;
use codex_protocol::request_permissions::{
    PermissionGrantScope, RequestPermissionProfile, RequestPermissionsResponse,
};
use futures::{StreamExt, stream::FuturesUnordered};
use serde_json::{Value, json};
use tokio::sync::watch;

use super::{
    events::{Events, notify},
    submit,
};
use crate::NativeResult;

enum Action {
    Tool { root: bool },
    Command { allow_once: bool },
    Patch,
    Permissions(RequestPermissionProfile),
}

pub(super) struct Lifetime(Option<watch::Receiver<()>>);

impl Lifetime {
    pub(super) fn closed(&self) -> bool {
        self.0.as_ref().is_some_and(|rx| rx.has_changed().is_err())
    }
}

struct Pending {
    valid: Arc<Lifetime>,
    thread: Arc<CodexThread>,
    thread_id: ThreadId,
    turn: String,
    call: String,
    id: String,
    action: Action,
}

#[derive(Default)]
pub(super) struct Callbacks {
    pending: HashMap<String, Pending>,
}

impl Callbacks {
    pub(super) fn frame(&self, msg: Value) -> super::Frame {
        let valid = if msg["method"] == "callback/request" {
            let pending = msg["id"].as_str().and_then(|key| self.pending.get(key));
            Some(
                pending
                    .map(|p| Arc::downgrade(&p.valid))
                    .unwrap_or_default(),
            )
        } else {
            None
        };
        super::Frame {
            json: msg.to_string(),
            valid,
        }
    }

    // The receiver belongs to one native waiter. Carry the transport key through
    // the wait so a later prompt can reuse a call ID without inheriting its cancellation.
    pub(super) async fn next_closed(&self) -> String {
        Self::wait_for_closed(
            self.pending
                .iter()
                .map(|(key, p)| (key.as_str(), p.valid.as_ref())),
        )
        .await
    }

    async fn wait_for_closed<'a>(
        requests: impl Iterator<Item = (&'a str, &'a Lifetime)>,
    ) -> String {
        let mut waits: FuturesUnordered<_> = requests
            .filter_map(|(key, lifetime)| {
                let mut closed = lifetime.0.clone()?;
                Some(async move {
                    let _ = closed.changed().await;
                    key.to_owned()
                })
            })
            .collect();
        match waits.next().await {
            Some(key) => key,
            None => std::future::pending().await,
        }
    }

    pub(super) fn cancel(&mut self, key: &str, out: &mut VecDeque<Value>) {
        if self.pending.remove(key).is_some() {
            out.push_back(notify("callback/cancel", json!({"id":key})));
        }
    }

    fn cancel_where(&mut self, matches: impl Fn(&Pending) -> bool, out: &mut VecDeque<Value>) {
        self.pending.retain(|key, p| {
            if !matches(p) {
                return true;
            }
            out.push_back(notify("callback/cancel", json!({"id":key})));
            false
        });
    }

    pub(super) fn cancel_thread(&mut self, thread: ThreadId, out: &mut VecDeque<Value>) {
        self.cancel_where(|p| p.thread_id == thread, out);
    }

    pub(super) fn cancel_all(&mut self, out: &mut VecDeque<Value>) {
        self.cancel_where(|_| true, out);
    }

    #[allow(clippy::too_many_arguments)]
    pub(super) async fn observe(
        &mut self,
        thread_id: ThreadId,
        thread: &Arc<CodexThread>,
        msg: &EventMsg,
        root: bool,
        stopping: bool,
        root_turn: &str,
        events: &Events,
        out: &mut VecDeque<Value>,
    ) -> NativeResult<bool> {
        let (kind, call, turn, id, action, details) = match msg {
            EventMsg::DynamicToolCallRequest(e) => (
                "function_tool",
                &e.call_id,
                &e.turn_id,
                e.call_id.clone(),
                Action::Tool { root },
                json!(e),
            ),
            EventMsg::ExecApprovalRequest(e) => (
                "command",
                &e.call_id,
                &e.turn_id,
                e.effective_approval_id(),
                Action::Command {
                    allow_once: e
                        .effective_available_decisions()
                        .contains(&ReviewDecision::Approved),
                },
                json!(e),
            ),
            EventMsg::ApplyPatchApprovalRequest(e) => (
                "patch",
                &e.call_id,
                &e.turn_id,
                e.call_id.clone(),
                Action::Patch,
                json!(e),
            ),
            EventMsg::RequestPermissions(e) => (
                "permissions",
                &e.call_id,
                &e.turn_id,
                e.call_id.clone(),
                Action::Permissions(e.permissions.clone()),
                json!(e),
            ),
            _ => {
                match msg {
                    EventMsg::DynamicToolCallResponse(e) => self.cancel_where(
                        |p| {
                            p.thread_id == thread_id
                                && p.turn == e.turn_id
                                && p.call == e.call_id
                                && matches!(p.action, Action::Tool { .. })
                        },
                        out,
                    ),
                    EventMsg::ExecCommandEnd(e) => self.cancel_where(
                        |p| {
                            p.thread_id == thread_id
                                && p.turn == e.turn_id
                                && p.call == e.call_id
                                && p.valid.0.is_none()
                                && matches!(p.action, Action::Command { .. })
                        },
                        out,
                    ),
                    EventMsg::PatchApplyEnd(e) => self.cancel_where(
                        |p| {
                            p.thread_id == thread_id
                                && p.turn == e.turn_id
                                && p.call == e.call_id
                                && matches!(p.action, Action::Patch)
                        },
                        out,
                    ),
                    EventMsg::TurnComplete(e) => {
                        self.cancel_where(|p| p.thread_id == thread_id && p.turn == e.turn_id, out)
                    }
                    EventMsg::TurnAborted(e) => self.cancel_where(
                        |p| {
                            p.thread_id == thread_id
                                && e.turn_id.as_ref().is_none_or(|turn| turn == &p.turn)
                        },
                        out,
                    ),
                    EventMsg::ShutdownComplete => self.cancel_thread(thread_id, out),
                    _ => {}
                }
                return Ok(false);
            }
        };
        if stopping
            || (root && turn != root_turn)
            || thread.current_turn_model(turn).await.is_none()
        {
            return Ok(true);
        }
        let lifetime = if matches!(msg, EventMsg::ExecApprovalRequest(e) if e.network_approval_context.is_some())
        {
            let Some(closed) = thread.network_approval_closed(turn, &id).await else {
                return Ok(true);
            };
            Lifetime(Some(closed))
        } else {
            Lifetime(None)
        };
        if lifetime.closed() {
            return Ok(true);
        }
        // A second pending request with the same native reply address is ambiguous.
        // Distinct network reviews may share a tool call but use different approval IDs.
        if self.pending.values().any(|p| {
            p.thread_id == thread_id
                && p.turn == *turn
                && p.id == id
                && p.action.shares_reply_slot(&action)
        }) {
            return Err("Ambiguous live Codex callback.".into());
        }
        if let EventMsg::DynamicToolCallRequest(e) = msg
            && root
        {
            events.tool_started(e, out);
        }
        let key = ThreadId::new().to_string();
        self.pending.insert(
            key.clone(),
            Pending {
                valid: Arc::new(lifetime),
                thread: thread.clone(),
                thread_id,
                turn: turn.clone(),
                call: call.clone(),
                id,
                action,
            },
        );
        out.push_back(json!({"method":"callback/request","id":key,"params":{
            "kind":kind,"thread_id":thread_id,"turn_id":turn,"call_id":call,"details":details
        }}));
        Ok(true)
    }

    pub(super) async fn respond(
        &mut self,
        key: &str,
        answer: &str,
        events: &Events,
        out: &mut VecDeque<Value>,
    ) -> NativeResult<()> {
        let Some(p) = self.pending.remove(key) else {
            return Ok(());
        };
        if p.thread.current_turn_model(&p.turn).await.is_none() || p.valid.closed() {
            return Ok(());
        }
        let (op, reply) = p.action.reply(&p.id, &p.turn, answer)?;
        submit(&p.thread, op).await?;
        if let Some(reply) = reply {
            events.tool_finished(&p.call, &reply, out);
        }
        Ok(())
    }
}

impl Action {
    // Core routes both command and patch decisions through the same pending approval map.
    fn shares_reply_slot(&self, other: &Self) -> bool {
        matches!(
            (self, other),
            (Self::Tool { .. }, Self::Tool { .. })
                | (
                    Self::Command { .. } | Self::Patch,
                    Self::Command { .. } | Self::Patch
                )
                | (Self::Permissions(_), Self::Permissions(_))
        )
    }

    fn reply(
        self,
        id: &str,
        turn: &str,
        answer: &str,
    ) -> NativeResult<(Op, Option<DynamicToolResponse>)> {
        let invalid = || "Invalid live Codex callback response.".to_owned();
        if let Self::Tool { root } = self {
            let response: DynamicToolResponse =
                serde_json::from_str(answer).map_err(|_| invalid())?;
            let published = root.then(|| response.clone());
            return Ok((
                Op::DynamicToolResponse {
                    id: id.into(),
                    response,
                },
                published,
            ));
        }
        let approved = serde_json::from_str::<bool>(answer).map_err(|_| invalid())?;
        let decision = if approved {
            ReviewDecision::Approved
        } else {
            ReviewDecision::denied("Rejected by application")
        };
        let id = id.to_owned();
        let op = match self {
            Self::Command { allow_once: false } if approved => {
                return Err("This command cannot be approved once.".into());
            }
            Self::Command { .. } => Op::ExecApproval {
                id,
                turn_id: Some(turn.into()),
                decision,
            },
            Self::Patch => Op::PatchApproval { id, decision },
            Self::Permissions(permissions) => Op::RequestPermissionsResponse {
                id,
                response: RequestPermissionsResponse {
                    permissions: if approved {
                        permissions
                    } else {
                        Default::default()
                    },
                    scope: PermissionGrantScope::Turn,
                    strict_auto_review: false,
                },
            },
            Self::Tool { .. } => unreachable!(),
        };
        Ok((op, None))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn closing_one_network_review_only_wakes_its_transport_key() {
        let (first, rx) = watch::channel(());
        let a = Lifetime(Some(rx));
        let (second, rx) = watch::channel(());
        let b = Lifetime(Some(rx));
        let ordinary = Lifetime(None);
        let requests = [("first", &a), ("second", &b), ("ordinary", &ordinary)];
        let next = Callbacks::wait_for_closed(requests.into_iter());
        tokio::pin!(next);
        assert!(futures::poll!(&mut next).is_pending());
        drop(second);
        assert_eq!(
            futures::poll!(&mut next),
            std::task::Poll::Ready("second".to_owned())
        );
        assert!(b.closed());
        assert!(!a.closed());
        assert!(!ordinary.closed());

        let next = Callbacks::wait_for_closed([("first", &a), ("ordinary", &ordinary)].into_iter());
        tokio::pin!(next);
        assert!(futures::poll!(&mut next).is_pending());
        drop(first);
        assert_eq!(
            futures::poll!(&mut next),
            std::task::Poll::Ready("first".to_owned())
        );
    }

    #[test]
    fn command_and_patch_share_the_native_approval_address() {
        let command = Action::Command { allow_once: true };
        assert!(command.shares_reply_slot(&Action::Patch));
        assert!(Action::Patch.shares_reply_slot(&command));
        assert!(!command.shares_reply_slot(&Action::Tool { root: true }));
        assert!(!command.shares_reply_slot(&Action::Permissions(Default::default())));
    }

    #[test]
    fn only_a_boolean_can_approve_one_action() {
        for answer in ["null", "1", r#""true""#, r#"{"approve":true}"#] {
            assert!(Action::Patch.reply("call", "turn", answer).is_err());
        }
        assert!(
            Action::Command { allow_once: false }
                .reply("approval", "turn", "true")
                .is_err()
        );
        let (op, _) = Action::Command { allow_once: true }
            .reply("approval", "turn", "true")
            .unwrap();
        assert!(
            matches!(op,Op::ExecApproval{id,turn_id:Some(turn),decision:ReviewDecision::Approved} if id=="approval" && turn=="turn")
        );
        let (op, _) = Action::Patch.reply("patch", "turn", "false").unwrap();
        assert!(
            matches!(op,Op::PatchApproval{decision,..} if decision==ReviewDecision::denied("Rejected by application"))
        );
    }

    #[test]
    fn grant_is_exactly_the_original_request_for_this_turn() {
        let request: RequestPermissionProfile =
            serde_json::from_value(json!({"network":{"enabled":true}})).unwrap();
        for (answer, expected) in [
            ("true", request.clone()),
            ("false", RequestPermissionProfile::default()),
        ] {
            let (op, _) = Action::Permissions(request.clone())
                .reply("p", "t", answer)
                .unwrap();
            let Op::RequestPermissionsResponse { id, response } = op else {
                panic!("Expected a permission response")
            };
            assert_eq!(id, "p");
            assert_eq!(response.permissions, expected);
            assert_eq!(response.scope, PermissionGrantScope::Turn);
        }
    }

    #[test]
    fn tool_replies_are_typed_and_child_results_stay_private() {
        assert!(Action::Tool { root: true }.reply("c", "t", "true").is_err());
        let answer = r#"{"success":true,"contentItems":[{"type":"inputText","text":"ok"}]}"#;
        for root in [true, false] {
            let (op, published) = Action::Tool { root }.reply("c", "t", answer).unwrap();
            assert!(
                matches!(op,Op::DynamicToolResponse{id,response} if id=="c" && response.success)
            );
            assert_eq!(published.is_some(), root);
        }
    }
}
