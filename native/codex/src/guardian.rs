//! Review SDK-owned MCP calls without giving the reviewer a server connection.
use std::sync::Arc;

use anyhow::{Context, Result, ensure};
use codex_analytics::{GuardianReviewAnalyticsResult, GuardianReviewSessionKind};
use codex_core::guardian_review::{ReviewRetrieval, prepare_review_prewarm, reviewer_headers};
use codex_core_api::{CodexThread, ThreadManager, UserInput};
use codex_extension_api::{ConversationHistorySnapshot, SessionIsolation};
use codex_guardian_context::{
    ContextProfile, SectionHistory, SectionInput, TranscriptMode, default_registry,
};
use codex_guardian_reviewer as guardian;
use codex_protocol::ThreadId;
use codex_protocol::models::ResponseItem;
use codex_protocol::protocol::{
    GuardianAssessmentOutcome, InternalSessionSource, SessionSource, ThreadSource,
    TurnEnvironmentSelections,
};
use serde::Deserialize;
use serde_json::Value;
use tokio_util::{sync::CancellationToken, task::TaskTracker};

#[derive(Deserialize)]
struct Call {
    thread_id: String,
    turn_id: String,
    call_id: String,
    server: String,
    tool: String,
    description: String,
    arguments: Value,
}

pub async fn review(manager: &Arc<ThreadManager>, request: &str) -> Result<bool> {
    let call: Call = serde_json::from_str(request)?;
    let parent = manager
        .get_thread(ThreadId::from_string(&call.thread_id)?)
        .await?;
    ensure!(parent.current_turn_id().await.as_ref() == Some(&call.turn_id));
    let version = parent.guardian_authorization_version().await;
    let root = parent.guardian_root_snapshot().await;
    let config = parent.config().await;
    let deadline = guardian::ReviewDeadline::from_timeout(config.guardian_review_timeout);
    let stop = CancellationToken::new();
    // Dropping the Python awaitable must also stop a partially started reviewer.
    let _guard = stop.clone().drop_guard();
    let tasks = TaskTracker::new();
    let approved = tokio::select! {
        _ = deadline.wait() => Ok(false),
        result = assess(manager, &parent, &call, root.as_ref(), deadline, &stop, &tasks) => result,
    };
    stop.cancel();
    tasks.close();
    tasks.wait().await;
    Ok(approved?
        && parent.current_turn_id().await.as_ref() == Some(&call.turn_id)
        && version == parent.guardian_authorization_version().await
        && root == parent.guardian_root_snapshot().await)
}

async fn assess(
    manager: &Arc<ThreadManager>,
    parent: &CodexThread,
    call: &Call,
    root: Option<&guardian::GuardianRootSnapshot>,
    deadline: guardian::ReviewDeadline,
    stop: &CancellationToken,
    tasks: &TaskTracker,
) -> Result<bool> {
    let prepared =
        prepare_review_prewarm(parent, ReviewRetrieval::Extension(Arc::from(""))).await?;
    let (mut options, state) = prepared
        .thread_options(GuardianReviewSessionKind::TrunkNew, None)
        .await;
    options.config.ephemeral = true;
    options.session_source = Some(SessionSource::Internal(InternalSessionSource::Guardian));
    options.thread_source = Some(ThreadSource::GuardianReview);
    options
        .thread_extension_init
        .insert(reviewer_headers(&options.config));
    options
        .thread_extension_init
        .insert(SessionIsolation::Isolated);
    let mut policy = guardian::reviewer_tool_policy();
    policy.allowed_tools = Some(vec![]);
    options.thread_extension_init.insert(policy);

    let history = parent.conversation_history_snapshot().await;
    let config = &options.config;
    let mut profile = ContextProfile::synchronous();
    profile.transcript_format = config.guardian_transcript_mode;
    let request = guardian::ReviewerTurn {
        items: prompt(history.as_ref(), root, call, &profile)?,
        environments: TurnEnvironmentSelections::new(config.cwd.clone(), vec![]),
        permission_profile: config.permissions.permission_profile().clone(),
        reasoning_summary: config.model_reasoning_summary.unwrap_or_default(),
        personality: config.personality,
        model: config.model.clone().context("missing reviewer model")?,
        reasoning_effort: config.model_reasoning_effort.clone(),
        cyber_access_program: None,
        parent_response_id: None,
        schema: guardian::guardian_output_schema(),
        parent_turn_id: call.turn_id.clone(),
        root_turn_id: None,
    }
    .into_request();

    let child = manager
        .start_thread_until(options, stop.clone().cancelled_owned(), tasks)
        .await?;
    let runtime = prepared
        .bind_thread(&child.thread, prepared.reuse_key(None), state, stop.clone())
        .await;
    let reset = Some(&prepared.history_reset);
    let Ok(id) = guardian::start_review_turn(&runtime, request, deadline, reset).await else {
        return Ok(false);
    };
    let result = guardian::wait_for_guardian_review(
        &runtime,
        &id,
        deadline,
        reset,
        &mut GuardianReviewAnalyticsResult::without_session(),
    )
    .await;
    Ok(result
        .outcome
        .into_assessment()
        .is_ok_and(|a| a.outcome == GuardianAssessmentOutcome::Allow)
        && !prepared.history_reset.is_cancelled())
}

fn prompt(
    history: &dyn ConversationHistorySnapshot,
    root: Option<&guardian::GuardianRootSnapshot>,
    call: &Call,
    profile: &ContextProfile,
) -> Result<Vec<UserInput>> {
    let action = guardian::build_guardian_planned_action(
        &guardian::GuardianApprovalRequest::McpToolCall {
            id: call.call_id.clone(),
            server: call.server.clone(),
            tool_name: call.tool.clone(),
            arguments: Some(call.arguments.clone()),
            tool_description: Some(call.description.clone()),
            connector_id: None,
            connector_name: None,
            connector_description: None,
            connected_account_email: None,
            tool_title: None,
            annotations: None,
            prompt_permissions: None,
        },
        None,
        None,
    )?;
    let answers = history
        .retained_context()
        .map(codex_guardian_context::collect_verified_answer_candidates)
        .unwrap_or_default();
    let sections = default_registry().prepare(&SectionInput {
        target: profile.target,
        history: &Evidence { history, call },
        transcript: &profile.transcript,
        is_selected_exec_output: None,
        root_conversation: &[],
        root_conversation_candidates: root.and_then(|r| r.request_candidates.as_ref()),
        trusted_user_answers: &answers,
        planned_action: Some(&action),
        permissions: None,
        previous_reviews: None,
        trusted_tool: None,
        trusted_skill_paths: &[],
        images: None,
        node_repl: None,
    })?;
    let prompt = guardian::compose_guardian_prompt(
        sections,
        profile,
        TranscriptMode::Full,
        history.review_history_version(),
        &call.thread_id,
        0,
    )?;
    Ok(prompt.context.into_user_inputs()?)
}

// The model's proposed call can differ from the arguments authorized by the app.
// Show the bound action once, preserving other calls and their original sources.
struct Evidence<'a> {
    history: &'a dyn ConversationHistorySnapshot,
    call: &'a Call,
}

impl SectionHistory for Evidence<'_> {
    fn retained_context(&self) -> Option<&codex_history::RetainedContext> {
        self.history.retained_context()
    }

    fn items(&self) -> Box<dyn Iterator<Item = &ResponseItem> + Send + '_> {
        Box::new(self.items_with_sources().map(|(item, _)| item))
    }

    fn items_with_sources(
        &self,
    ) -> Box<dyn Iterator<Item = (&ResponseItem, Option<&codex_history::RetainedSource>)> + Send + '_>
    {
        Box::new(self.history.review_items_with_sources().filter(|(item, _)| {
            !(item.turn_id() == Some(&self.call.turn_id)
                && matches!(item, ResponseItem::FunctionCall { call_id, .. } if call_id == &self.call.call_id))
        }))
    }
}
