use std::collections::{HashSet, VecDeque};

use codex_core_api::item_event_to_server_notification;
use codex_protocol::ThreadId;
use codex_protocol::dynamic_tools::{DynamicToolCallRequest, DynamicToolResponse};
use codex_protocol::items::TurnItem;
use codex_protocol::models::ResponseItem;
use codex_protocol::protocol::{ErrorEvent, EventMsg};
use serde_json::{Value, json};

use crate::NativeResult;

pub(super) fn notify(method: &str, params: Value) -> Value {
    json!({"method":method,"params":params})
}
pub(super) fn error(e: ErrorEvent) -> Value {
    json!({"error":{"message":e.message,"data":e.codex_error_info}})
}

#[derive(Default)]
pub(super) struct Events {
    pub(super) started: bool,
    calls: HashSet<String>,
}

impl Events {
    pub(super) fn publish(
        &mut self,
        id: ThreadId,
        turn: &str,
        root: bool,
        msg: EventMsg,
        out: &mut VecDeque<Value>,
    ) -> NativeResult<()> {
        let item = match msg {
            EventMsg::HookStarted(e) if !e.run.builtin => notify(
                "hook/started",
                json!({"thread_id":id,"turn_id":e.turn_id,"run":e.run}),
            ),
            EventMsg::HookCompleted(e) if !e.run.builtin => notify(
                "hook/completed",
                json!({"thread_id":id,"turn_id":e.turn_id,"run":e.run}),
            ),
            EventMsg::GuardianAssessment(e) => notify(
                "guardian/assessment",
                json!({"thread_id":id,"assessment":e}),
            ),
            _ if !root => return Ok(()),
            EventMsg::TurnStarted(e) => {
                if e.turn_id != turn || self.started {
                    return Err("Unexpected live Codex turn start.".into());
                }
                self.started = true;
                notify("turn/started", json!({"turn_id":turn}))
            }
            EventMsg::Warning(e) | EventMsg::GuardianWarning(e) => notify("turn/warning", json!(e)),
            EventMsg::StreamError(e) => notify("turn/retrying", json!(e)),
            _ if !self.started => return Ok(()),
            EventMsg::RawResponseCompleted(e) => notify(
                "response/completed",
                json!({"response_id":e.response_id,"token_usage":e.token_usage}),
            ),
            EventMsg::RawResponseItem(e) => {
                let success = match &e.item {
                    ResponseItem::FunctionCall { call_id, .. }
                    | ResponseItem::CustomToolCall { call_id, .. } => {
                        self.calls.insert(call_id.clone());
                        None
                    }
                    ResponseItem::FunctionCallOutput { output, .. }
                    | ResponseItem::CustomToolCallOutput { output, .. } => output.success,
                    ResponseItem::LocalShellCall { .. }
                    | ResponseItem::ToolSearchCall { .. }
                    | ResponseItem::ToolSearchOutput { .. } => None,
                    _ => return Ok(()),
                };
                notify("tool/item", json!({"item":e.item,"success":success}))
            }
            EventMsg::ItemStarted(ref e) if tool_record(&e.item) => return Ok(()),
            EventMsg::ItemCompleted(ref e) if tool_record(&e.item) => return Ok(()),
            EventMsg::ItemStarted(_)
            | EventMsg::ItemCompleted(_)
            | EventMsg::AgentMessageContentDelta(_)
            | EventMsg::ReasoningContentDelta(_)
            | EventMsg::PlanDelta(_)
            | EventMsg::ExecCommandOutputDelta(_) => serde_json::to_value(
                item_event_to_server_notification(msg, &id.to_string(), turn),
            )
            .map_err(|_| "Cannot encode a live Codex item.".to_owned())?,
            _ => return Ok(()),
        };
        out.push_back(item);
        Ok(())
    }

    // A nested code-mode call has no separate raw model item.
    pub(super) fn tool_started(&self, call: &DynamicToolCallRequest, out: &mut VecDeque<Value>) {
        if !self.calls.contains(&call.call_id) {
            out.push_back(notify(
                "tool/item",
                json!({"item":{"type":"function_call","call_id":call.call_id,
                "name":call.tool,"namespace":call.namespace,"arguments":call.arguments}}),
            ));
        }
    }

    pub(super) fn tool_finished(
        &self,
        id: &str,
        reply: &DynamicToolResponse,
        out: &mut VecDeque<Value>,
    ) {
        if !self.calls.contains(id) {
            out.push_back(notify(
                "tool/item",
                json!({"item":{"type":"function_call_output","call_id":id,
                "output":reply.content_items},"success":reply.success}),
            ));
        }
    }
}

fn tool_record(item: &TurnItem) -> bool {
    matches!(
        item,
        TurnItem::DynamicToolCall(_) | TurnItem::FunctionCallOutput(_)
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_a_nested_call_needs_a_synthetic_pair() {
        let mut events = Events::default();
        let call: DynamicToolCallRequest = serde_json::from_value(
            json!({"callId":"same","turnId":"t","tool":"example","arguments":{"value":4}}),
        )
        .unwrap();
        let answer: DynamicToolResponse =
            serde_json::from_value(json!({"success":false,"contentItems":[]})).unwrap();
        let mut out = VecDeque::new();
        events.tool_started(&call, &mut out);
        events.tool_finished("same", &answer, &mut out);
        assert_eq!(out.len(), 2);
        assert_eq!(out[0]["params"]["item"]["arguments"]["value"], 4);
        assert_eq!(out[1]["params"]["success"], false);
        events.calls.insert("same".into());
        events.tool_started(&call, &mut out);
        events.tool_finished("same", &answer, &mut out);
        assert_eq!(out.len(), 2);
    }
}
