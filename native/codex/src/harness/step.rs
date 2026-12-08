//! Run one model step, parking before any host function executes.
use super::*;
use codex_core_api::RecoverTurnRequest;
use codex_extension_api::{
    ExtensionData, ExtensionFuture, ModelRequestContributor, ModelRequestInput, ModelRequestKind,
    ModelResponseInterceptor, ResponsesApiTool, ToolCall, ToolContributor, ToolExecutor,
    ToolExecutorFuture, ToolName, ToolSpec, parse_tool_input_schema_without_compaction,
};
use codex_history::RolloutItem;
use codex_protocol::DEFAULT_FUNCTION_NAMESPACE;
use codex_protocol::models::{FunctionCallOutputPayload, ResponseInputItem, ResponseItem};
use codex_protocol::protocol::{
    CodexErrorInfo, ErrorEvent, SessionContextWindow, TruncationPolicy,
};
use codex_protocol::turn_input::SuspendTurnOutcome;
use codex_thread_store::StoredThreadHistory;
use std::collections::{HashMap, VecDeque};
use std::sync::atomic::{AtomicBool, Ordering};
use tokio::sync::Notify;

// Core's dynamic functions always advertise strict=false. A step can declare
// a strict function through the extension API without running host code here.
struct StrictFunction {
    spec: ResponsesApiTool,
    parked: Arc<Notify>,
}

impl<'call> ToolExecutor<ToolCall<'call>> for StrictFunction {
    fn tool_name(&self) -> ToolName {
        ToolName::plain(&self.spec.name)
    }

    fn spec(&self) -> ToolSpec {
        ToolSpec::Function(self.spec.clone())
    }

    fn supports_parallel_tool_calls(&self) -> bool {
        true
    }

    fn handle<'a>(&'a self, _call: ToolCall<'call>) -> ToolExecutorFuture<'a>
    where
        'call: 'a,
    {
        // Suspension cancels this future. The workflow owns the actual call.
        self.parked.notify_one();
        Box::pin(std::future::pending())
    }
}

#[derive(Default)]
pub(super) struct StrictFunctions(Vec<Arc<dyn for<'a> ToolExecutor<ToolCall<'a>>>>);

impl ToolContributor for StrictFunctions {
    fn tools(
        &self,
        _session: &ExtensionData,
        _thread: &ExtensionData,
    ) -> Vec<Arc<dyn for<'a> ToolExecutor<ToolCall<'a>>>> {
        self.0.clone()
    }
}

// A step owns its engine. Core can otherwise repair unknown tool calls by sampling
// again before the host consumes the first response. Warmup is not generation.
#[derive(Debug, Default)]
pub(super) struct OneGeneration(AtomicBool);

impl ModelRequestContributor for OneGeneration {
    fn budget_exhausted<'a>(&'a self, _thread_id: &'a str) -> ExtensionFuture<'a, bool> {
        Box::pin(async { self.0.load(Ordering::Relaxed) })
    }

    fn request(&self, input: ModelRequestInput<'_>) -> Option<Box<dyn ModelResponseInterceptor>> {
        if input.kind == ModelRequestKind::Generation {
            self.0.store(true, Ordering::Relaxed);
        }
        None
    }
}

#[derive(Deserialize)]
struct Request {
    agent: OpenParams,
    #[serde(default)]
    strict_tools: Vec<String>,
    input: Step,
    history: Option<Transcript>,
}

// First result contains the turn start and prompt. Later results append only
// that step's tool outputs, model items and usage. A request contains the prefix.
#[derive(Deserialize, serde::Serialize)]
pub(super) struct Transcript {
    thread_id: ThreadId,
    context_window: SessionContextWindow,
    items: Vec<RolloutItem>,
}

pub(super) struct Options<'a> {
    pub tools: &'a [String],
    pub strict: Arc<StrictFunctions>,
    pub legacy_context: bool,
    pub history: Option<Transcript>,
}

#[derive(Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
enum Step {
    Context {
        direct_functions: bool,
    },
    Start {
        text: String,
    },
    Resume {
        turn_id: String,
        outputs: Vec<ToolOutput>,
    },
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ToolOutput {
    call_id: String,
    output: String,
    success: Option<bool>,
}

#[derive(serde::Serialize)]
struct PendingCall<'a> {
    call_id: &'a str,
    name: &'a str,
    arguments: Value,
}

pub(crate) async fn run(
    params: Value,
    paths: &Arg0DispatchPaths,
    stopped: &mut tokio::sync::oneshot::Receiver<()>,
    output: &Output,
) -> Result<Value> {
    let Request {
        mut agent,
        strict_tools,
        input,
        history,
    } = serde_json::from_value(params)?;
    ensure!(
        agent.workspace.is_none()
            && agent.sandbox.is_none()
            && agent.state.is_none()
            && !agent.web_search
            && agent.hooks.is_empty()
            && !agent.guardian
            && agent.subagents == Some(false)
            && agent.approval_policy == AskForApproval::Never,
        "step requires a standalone conversation"
    );
    let mut names = Vec::new();
    let parked = Arc::new(Notify::new());
    let mut strict = StrictFunctions::default();
    for tool in std::mem::take(&mut agent.dynamic_tools) {
        let DynamicToolSpec::Function(function) = &tool else {
            bail!("step supports only plain functions");
        };
        ensure!(
            !function.name.is_empty() && !names.contains(&function.name),
            "empty or duplicate function name"
        );
        names.push(function.name.clone());
        if strict_tools.contains(&function.name) {
            strict.0.push(Arc::new(StrictFunction {
                spec: ResponsesApiTool {
                    name: function.name.clone(),
                    description: function.description.clone(),
                    strict: true,
                    parameters: parse_tool_input_schema_without_compaction(&function.input_schema)?,
                    defer_loading: None,
                    output_schema: None,
                },
                parked: parked.clone(),
            }));
        } else {
            agent.dynamic_tools.push(tool);
        }
    }
    ensure!(
        strict.0.len() == strict_tools.len(),
        "unknown strict function"
    );
    match (&input, &history) {
        (Step::Start { text }, None) if !text.trim().is_empty() => {}
        (Step::Context { .. }, Some(prefix)) if prefix.items.len() == 2 => {}
        (Step::Resume { turn_id, outputs }, Some(checkpoint)) => {
            let Some(RolloutItem::EventMsg(EventMsg::TurnStarted(start))) =
                checkpoint.items.first()
            else {
                bail!("missing transcript start");
            };
            // The last function output separates the outstanding calls from all
            // completed batches. Never parse arguments from earlier generations.
            let ids = checkpoint
                .items
                .iter()
                .rev()
                .filter_map(|item| match item {
                    RolloutItem::ResponseItem(e) => Some(&e.item),
                    _ => None,
                })
                .take_while(|item| !matches!(item, ResponseItem::FunctionCallOutput { .. }))
                .filter_map(|item| match item {
                    ResponseItem::FunctionCall { call_id, .. } => Some(call_id),
                    _ => None,
                });
            ensure!(
                &start.turn_id == turn_id
                    && !outputs.is_empty()
                    && ids.eq(outputs.iter().rev().map(|out| &out.call_id)),
                RunFailure::new(
                    "unsupported_step",
                    "tool outputs do not match the pending calls"
                )
            );
        }
        _ => bail!("expected a prompt or a tool result with its checkpoint"),
    }
    let options = Options {
        tools: &names,
        strict: Arc::new(strict),
        // Only the non-sampling context request can reconstruct an alpha.4 prefix.
        legacy_context: matches!(
            input,
            Step::Context {
                direct_functions: false
            }
        ),
        history,
    };
    let session = open_inner(agent, paths, stopped, Some(options), None).await?;
    let result = tokio::select! {
        _ = stopped => Err(anyhow::anyhow!("step cancelled")),
        result = sample(&session, input, &names, &parked, output) => result,
    };
    session.close().await?;
    result
}

// Build the worker's initial context without sending a model request. The
// old responses go directly into ResumedHistory, never through the event loop.
pub(super) async fn restore(
    mut history: Transcript,
    manager: &ThreadManager,
    config: &Config,
    tools: &[DynamicToolSpec],
    policy: Option<codex_extension_api::ToolPolicy>,
) -> Result<StoredThreadHistory> {
    let [
        RolloutItem::EventMsg(EventMsg::TurnStarted(start)),
        RolloutItem::ResponseItem(user),
        ..,
    ] = history.items.as_slice()
    else {
        bail!("missing transcript start");
    };
    ensure!(
        matches!(&user.item, ResponseItem::Message { role, .. } if role == "user"),
        "expected user message"
    );
    // A fresh thread prepares the skills, permissions and environment for
    // this worker. Its injected user item is discarded with the temporary
    // thread. Only the recorded user item belongs to the resumed turn.
    let mut seed = StartThreadOptions::new(config.clone());
    // Use the live thread's tool list. Otherwise namespace changes can
    // add a synthetic removal notice to the transcript on every resume.
    if let Some(policy) = policy {
        seed.thread_extension_init.insert(policy);
    }
    seed.environments = Some(vec![]);
    seed.dynamic_tools = tools.to_vec();
    seed.thread_source = Some(ThreadSource::User);
    let seed = manager.start_thread(seed).await?;
    let captured = async {
        seed.thread
            .inject_response_items(vec![user.item.clone()])
            .await?;
        seed.thread.flush_rollout().await?;
        Ok::<_, anyhow::Error>(seed.thread.load_history(false).await?)
    }
    .await;
    seed.thread.shutdown_and_wait().await?;
    let mut prefix = captured?.items;
    let Some(RolloutItem::SessionMeta(header)) = prefix.first_mut() else {
        bail!("missing session header");
    };
    header.meta.id = history.thread_id;
    header.meta.session_id = history.thread_id.into();
    header.meta.context_window = Some(history.context_window);
    let boundary = prefix
        .iter()
        .position(|i| matches!(i, RolloutItem::TurnContext(_)))
        .context("missing initial context")?;
    prefix.truncate(boundary + 1);
    if let RolloutItem::TurnContext(context) = &mut prefix[boundary] {
        context.turn_id = Some(start.turn_id.clone());
        context.root_turn_id = start.root_turn_id.clone();
    }
    prefix.insert(1, history.items.remove(0));
    prefix.append(&mut history.items);
    Ok(StoredThreadHistory {
        thread_id: history.thread_id,
        items: prefix,
        revision: None,
    })
}

// The engine may dispatch callbacks serially or concurrently. Read the
// complete new batch in model order from the flushed history.
fn pending_calls<'a>(items: &'a [RolloutItem], tools: &[String]) -> Result<Vec<PendingCall<'a>>> {
    let mut pending = Vec::new();
    for item in items {
        let RolloutItem::ResponseItem(envelope) = item else {
            continue;
        };
        if let ResponseItem::FunctionCall {
            call_id,
            name,
            namespace,
            arguments,
            ..
        } = &envelope.item
        {
            ensure!(
                matches!(
                    namespace.as_deref(),
                    None | Some(DEFAULT_FUNCTION_NAMESPACE)
                ) && tools.contains(name)
                    && !call_id.is_empty(),
                RunFailure::new("unsupported_step", "unknown function or empty call ID")
            );
            let arguments: Value = serde_json::from_str(arguments)
                .map_err(|_| RunFailure::new("unsupported_step", "invalid function arguments"))?;
            ensure!(
                arguments.is_object(),
                RunFailure::new("unsupported_step", "expected JSON object arguments")
            );
            pending.push(PendingCall {
                call_id,
                name,
                arguments,
            });
        }
    }
    ensure!(
        !pending.is_empty(),
        RunFailure::new("unsupported_step", "missing pending calls")
    );
    Ok(pending)
}

async fn sample(
    session: &Session,
    input: Step,
    tools: &[String],
    strict_call: &Notify,
    output: &Output,
) -> Result<Value> {
    let thread = &session.thread;
    // Only the outputs we inject below may complete a pending function.
    // The raw stream also includes those outputs before the model's own items.
    let mut injected = VecDeque::new();
    let first = matches!(input, Step::Start { .. });
    let submission = match input {
        Step::Context { .. } => {
            // Restore prepared the prefix from the turn start and user item.
            // Return before starting a turn or requesting a generation.
            let history = thread.load_history(false).await?;
            let end = history
                .items
                .iter()
                .position(|row| matches!(row, RolloutItem::TurnContext(_)))
                .context("missing initial context")?;
            return Ok(json!({
                "revision": env!("CODEX_REVISION"),
                "items": &history.items[..=end],
            }));
        }
        Step::Start { text } => {
            let mut turn = TurnInputRequest::user_input(vec![UserInput::Text {
                text,
                text_elements: vec![],
            }]);
            turn.start.prompt_cache_ttl = session.prompt_cache_ttl;
            thread.start_turn_if_idle(turn).await?
        }
        Step::Resume { turn_id, outputs } => {
            let items = outputs
                .into_iter()
                .map(|result| {
                    injected.push_back(result.call_id.clone());
                    ResponseInputItem::FunctionCallOutput {
                        call_id: result.call_id,
                        output: FunctionCallOutputPayload {
                            success: Some(result.success.unwrap_or(true)),
                            ..FunctionCallOutputPayload::from_text(result.output)
                        },
                    }
                    .into()
                })
                .collect();
            thread.inject_response_items(items).await?;
            thread
                .recover_turn_if_idle(RecoverTurnRequest {
                    turn_id,
                    thread_settings: Default::default(),
                    trace: None,
                    prompt_cache_ttl: session.prompt_cache_ttl,
                    cyber_access_program: None,
                })
                .await?
        }
    };
    let StartIfIdleSubmission::Started { turn_id, .. } = submission else {
        bail!("turn declined")
    };
    let mut events = TurnEvents::new(output.clone());
    events.turn_id = Some(turn_id.clone());
    let thread_id = session.thread_id.to_string();
    let mut policy_error = None;
    let mut parked = false;
    let mut completed = false;
    while !completed || !parked {
        let event = tokio::select! {
            event = thread.next_event() => event?.msg,
            _ = strict_call.notified(), if !parked => {
                parked = true;
                continue;
            }
        };
        match event {
            EventMsg::DynamicToolCallRequest(call) => {
                ensure!(
                    tools.contains(&call.tool) && call.namespace.is_none(),
                    RunFailure::new("unsupported_step", "unexpected tool")
                );
                parked = true;
            }
            EventMsg::RawResponseCompleted(_) => {
                ensure!(!completed, "more than one model response");
                ensure!(injected.is_empty(), "missing injected output");
                events.publish(event, &thread_id, true).await?;
                completed = true;
            }
            EventMsg::RawResponseItem(ref raw) => {
                match &raw.item {
                    ResponseItem::FunctionCallOutput { call_id, .. } => {
                        ensure!(
                            injected
                                .pop_front()
                                .is_some_and(|id| Some(&id) == call_id.as_ref()),
                            RunFailure::new("unsupported_step", "unexpected function output")
                        );
                    }
                    ResponseItem::Message { .. }
                    | ResponseItem::AgentMessage { .. }
                    | ResponseItem::Reasoning { .. }
                    | ResponseItem::FunctionCall { .. } => {}
                    _ => {
                        return Err(RunFailure::new(
                            "unsupported_step",
                            "unsupported response item",
                        )
                        .into());
                    }
                }
                events.publish(event, &thread_id, true).await?;
            }
            EventMsg::ItemCompleted(_) => {
                events.publish(event, &thread_id, true).await?;
            }
            EventMsg::TurnComplete(end) => {
                ensure!(end.turn_id == turn_id, "unexpected completed turn");
                if let Some(error) = end.error {
                    let result = refusal(session, error)?;
                    return finish_turn(session, turn_id, result).await;
                }
                if let Some(error) = policy_error {
                    return Err(RunFailure::from(error).into());
                }
                ensure!(completed, "incomplete model step");
                let text = end
                    .last_agent_message
                    .ok_or_else(|| RunFailure::new("unsupported_step", "missing final message"))?;
                return finish_turn(session, turn_id, json!({"final_output": text})).await;
            }
            // Hand transport recovery to the activity host, preserving the provider error.
            EventMsg::StreamError(error) => {
                return Err(RunFailure::from(ErrorEvent {
                    message: error.additional_details.unwrap_or(error.message),
                    codex_error_info: error.codex_error_info,
                    rejected_audio_file_ids: Vec::new(),
                    misalignment: None,
                })
                .into());
            }
            EventMsg::Error(error)
                if completed
                    && matches!(
                        error.codex_error_info,
                        Some(CodexErrorInfo::SessionBudgetExceeded)
                    ) =>
            {
                return Err(RunFailure::new(
                    "unsupported_step",
                    "step would require another model request",
                )
                .into());
            }
            EventMsg::Error(error)
                if matches!(error.codex_error_info, Some(CodexErrorInfo::CyberPolicy)) =>
            {
                policy_error = Some(error);
            }
            EventMsg::Error(error) => return Err(RunFailure::from(error).into()),
            EventMsg::TurnAborted(_) | EventMsg::ShutdownComplete => bail!("step stopped"),
            _ => {}
        }
    }
    // The callback is parked. Suspension itself records a canceled function
    // output, so checkpoint first and only return after the writer has stopped.
    thread.flush_rollout().await?;
    let mut history = thread.load_history(false).await?;
    let Some(RolloutItem::SessionMeta(header)) = history.items.first() else {
        bail!("missing session header");
    };
    let context_window = header
        .meta
        .context_window
        .clone()
        .context("missing context window")?;
    // Only new conversation records cross the boundary. The workflow
    // assembles the input for the next worker from completed activities.
    let mut transcript = Vec::new();
    let mut ready = !first;
    for item in history.items.drain(session.restored_items..) {
        match item {
            RolloutItem::EventMsg(EventMsg::TurnStarted(_)) if first => transcript.push(item),
            RolloutItem::TurnContext(_) => ready = true,
            RolloutItem::ResponseItem(_) if ready => transcript.push(item),
            RolloutItem::TokenUsageRecord(_) | RolloutItem::EventMsg(EventMsg::UserMessage(_)) => {
                transcript.push(item)
            }
            RolloutItem::Compacted(_) => {
                return Err(RunFailure::new(
                    "unsupported_step",
                    "step cannot restore compacted history",
                )
                .into());
            }
            _ => {}
        }
    }
    let history = Transcript {
        thread_id: history.thread_id,
        context_window,
        items: transcript,
    };
    let calls = pending_calls(&history.items, tools)?;
    let mut reply = json!({"turn_id": turn_id, "history": history, "calls": calls});
    if !first {
        // Rollouts keep the original output. Only the live model window knows
        // the exact text Core retained, including its truncation marker.
        let original: HashMap<_, _> = history
            .items
            .iter()
            .filter_map(|item| {
                let RolloutItem::ResponseItem(row) = item else {
                    return None;
                };
                let ResponseItem::FunctionCallOutput {
                    call_id: Some(id),
                    output,
                    ..
                } = &row.item
                else {
                    return None;
                };
                Some((id, output.text_content()?))
            })
            .collect();
        let window = thread.conversation_history_snapshot().await;
        for item in window.items() {
            if let ResponseItem::FunctionCallOutput {
                call_id: Some(id),
                output,
                ..
            } = item
                && let Some(text) = output.text_content()
                && original.get(id).is_some_and(|&raw| raw != text)
            {
                // The marker sits outside the original budget. Include it when
                // replaying the projection so it isn't truncated a second time.
                let budget = TruncationPolicy::Bytes(text.len()).token_budget();
                reply["prompt_outputs"][id] = json!([text, budget]);
            }
        }
    }
    let outcome = thread.suspend_turn_and_shutdown().await?;
    ensure!(
        outcome
            == SuspendTurnOutcome::Suspended {
                turn_id: turn_id.clone()
            },
        "suspend failed"
    );
    Ok(reply)
}
