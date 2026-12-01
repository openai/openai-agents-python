use std::collections::HashSet;
use std::fmt;

use anyhow::Result;
use codex_app_server_protocol::item_event_to_server_notification;
use codex_protocol::dynamic_tools::{DynamicToolCallRequest, DynamicToolResponse};
use codex_protocol::items::TurnItem;
use codex_protocol::models::ResponseItem;
use codex_protocol::protocol::{ErrorEvent, EventMsg};
use serde_json::{Value, json};

use super::send;

fn notify(method: &str, params: Value) -> Result<()> {
    send(json!({"method": method, "params": params}))
}

#[derive(Default)]
pub struct TurnEvents {
    pub turn_id: Option<String>,
    model_calls: HashSet<String>,
}

impl TurnEvents {
    pub fn publish(&mut self, msg: EventMsg, thread_id: &str, root: bool) -> Result<()> {
        match msg {
            EventMsg::HookStarted(e) if !e.run.builtin => notify(
                "hook/started",
                json!({"thread_id": thread_id, "turn_id": e.turn_id, "run": e.run}),
            ),
            EventMsg::HookCompleted(e) if !e.run.builtin => notify(
                "hook/completed",
                json!({"thread_id": thread_id, "turn_id": e.turn_id, "run": e.run}),
            ),
            EventMsg::GuardianAssessment(e) => notify(
                "guardian/assessment",
                json!({"thread_id": thread_id, "assessment": e}),
            ),
            _ if !root => Ok(()),
            EventMsg::TurnStarted(started) => {
                self.turn_id = Some(started.turn_id.clone());
                notify("turn/started", json!({"turn_id": started.turn_id}))
            }
            EventMsg::Warning(event) | EventMsg::GuardianWarning(event) => {
                notify("turn/warning", json!(event))
            }
            EventMsg::StreamError(event) => notify("turn/retrying", json!(event)),
            _ if self.turn_id.is_none() => Ok(()),
            EventMsg::RawResponseCompleted(event) => notify(
                "response/completed",
                json!({"response_id": event.response_id, "token_usage": event.token_usage}),
            ),
            EventMsg::RawResponseItem(event) => self.publish_tool_item(event.item),
            // Application calls are surfaced at the model or callback boundary.
            EventMsg::ItemStarted(ref e) if is_tool_record(&e.item) => Ok(()),
            EventMsg::ItemCompleted(ref e) if is_tool_record(&e.item) => Ok(()),
            EventMsg::ItemStarted(_)
            | EventMsg::ItemCompleted(_)
            | EventMsg::AgentMessageContentDelta(_)
            | EventMsg::ReasoningContentDelta(_)
            | EventMsg::PlanDelta(_)
            | EventMsg::ExecCommandOutputDelta(_) => {
                let notification = item_event_to_server_notification(
                    msg,
                    thread_id,
                    self.turn_id.as_deref().unwrap(),
                );
                send(serde_json::to_value(notification)?)
            }
            _ => Ok(()),
        }
    }

    pub fn tool_started(&self, call: &DynamicToolCallRequest) -> Result<()> {
        if !self.model_calls.contains(&call.call_id) {
            // Inside a code-mode script the callback is its own tool exchange.
            let item = json!({
                "type": "function_call",
                "call_id": call.call_id,
                "name": call.tool,
                "namespace": call.namespace,
                "arguments": call.arguments,
            });
            notify("tool/item", json!({"item": item}))?;
        }
        Ok(())
    }

    pub fn tool_response(&self, call_id: &str, response: &DynamicToolResponse) -> Result<()> {
        if self.model_calls.contains(call_id) {
            return Ok(());
        }
        let item = json!({
            "type": "function_call_output",
            "call_id": call_id,
            "output": response.content_items,
        });
        notify(
            "tool/item",
            json!({"item": item, "success": response.success}),
        )
    }

    fn publish_tool_item(&mut self, item: ResponseItem) -> Result<()> {
        let success = match &item {
            ResponseItem::FunctionCall { call_id, .. }
            | ResponseItem::CustomToolCall { call_id, .. } => {
                self.model_calls.insert(call_id.clone());
                None
            }
            ResponseItem::LocalShellCall { .. }
            | ResponseItem::ToolSearchCall { .. }
            | ResponseItem::ToolSearchOutput { .. } => None,
            ResponseItem::FunctionCallOutput { output, .. }
            | ResponseItem::CustomToolCallOutput { output, .. } => output.success,
            _ => return Ok(()),
        };
        notify("tool/item", json!({"item": item, "success": success}))
    }
}

fn is_tool_record(item: &TurnItem) -> bool {
    matches!(
        item,
        TurnItem::DynamicToolCall(_) | TurnItem::FunctionCallOutput(_)
    )
}

#[derive(Debug)]
pub struct RunFailure {
    message: String,
    pub info: Value,
}

impl RunFailure {
    pub fn new(code: &str, message: impl Into<String>) -> Self {
        Self {
            message: message.into(),
            info: json!(code),
        }
    }
}

impl From<ErrorEvent> for RunFailure {
    fn from(event: ErrorEvent) -> Self {
        Self {
            message: event.message,
            info: json!(event.codex_error_info),
        }
    }
}

impl fmt::Display for RunFailure {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.message)
    }
}

impl std::error::Error for RunFailure {}
