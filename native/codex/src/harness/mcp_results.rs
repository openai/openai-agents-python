//! The dynamic-tool callback carries text. Decode only the MCP results that the
//! application opted into, after normal dispatch, approval and output policies.
use std::collections::HashSet;
use std::sync::Arc;

use codex_code_mode_protocol as cm;
use codex_core::ProcessOwnedGrpcCodeModeSessionProvider;
use tokio_util::sync::CancellationToken;

pub(super) fn provider(
    inner: ProcessOwnedGrpcCodeModeSessionProvider,
    tools: HashSet<String>,
    max_output_tokens: Option<usize>,
) -> Arc<dyn cm::CodeModeSessionProvider> {
    if tools.is_empty() && max_output_tokens.is_none() {
        return Arc::new(inner);
    }
    Arc::new(McpResults {
        inner,
        tools: Arc::new(tools),
        max_output_tokens,
    })
}

struct McpResults<T> {
    inner: T,
    tools: Arc<HashSet<String>>,
    max_output_tokens: Option<usize>,
}

impl<T> McpResults<T> {
    fn wrap<U>(&self, inner: U) -> Arc<McpResults<U>> {
        Arc::new(McpResults {
            inner,
            tools: self.tools.clone(),
            max_output_tokens: self.max_output_tokens,
        })
    }
}

impl cm::CodeModeSessionDelegate for McpResults<Arc<dyn cm::CodeModeSessionDelegate>> {
    fn invoke_tool(
        &self,
        call: cm::CodeModeNestedToolCall,
        cancel: CancellationToken,
    ) -> cm::ToolInvocationFuture<'_> {
        let decode =
            call.tool_name.is_default_namespace() && self.tools.contains(&call.tool_name.name);
        let result = self.inner.invoke_tool(call, cancel);
        if !decode {
            return result;
        }
        Box::pin(async move {
            let value = result.await?;
            // Rejections and runtime failures can still be ordinary text.
            if let Some(text) = value.as_str()
                && let Ok(serde_json::Value::Object(object)) = serde_json::from_str(text)
            {
                return Ok(serde_json::Value::Object(object));
            }
            Ok(value)
        })
    }

    fn notify(
        &self,
        id: String,
        cell: cm::CellId,
        text: String,
        cancel: CancellationToken,
    ) -> cm::NotificationFuture<'_> {
        self.inner.notify(id, cell, text, cancel)
    }

    fn cell_closed(&self, cell: &cm::CellId) {
        self.inner.cell_closed(cell)
    }
}

impl cm::CodeModeSession for McpResults<Arc<dyn cm::CodeModeSession>> {
    fn execute(
        &self,
        mut request: cm::ExecuteRequest,
        delegate: Arc<dyn cm::CodeModeSessionDelegate>,
        preempt: Option<CancellationToken>,
    ) -> cm::CodeModeSessionResultFuture<'_, cm::StartedCell> {
        request.max_output_tokens = request.max_output_tokens.or(self.max_output_tokens);
        self.inner.execute(request, self.wrap(delegate), preempt)
    }

    fn output_truncation(&self) -> cm::CodeModeOutputTruncation {
        self.inner.output_truncation()
    }

    fn wait(
        &self,
        mut request: cm::WaitRequest,
        preempt: Option<CancellationToken>,
    ) -> cm::CodeModeSessionResultFuture<'_, cm::WaitOutcome> {
        request.max_output_tokens = request.max_output_tokens.or(self.max_output_tokens);
        self.inner.wait(request, preempt)
    }

    fn terminate(
        &self,
        mut request: cm::TerminateRequest,
    ) -> cm::CodeModeSessionResultFuture<'_, cm::WaitOutcome> {
        request.max_output_tokens = request.max_output_tokens.or(self.max_output_tokens);
        self.inner.terminate(request)
    }

    fn shutdown(&self) -> cm::CodeModeSessionResultFuture<'_, ()> {
        self.inner.shutdown()
    }
}

impl cm::CodeModeSessionProvider for McpResults<ProcessOwnedGrpcCodeModeSessionProvider> {
    fn availability(&self) -> Result<(), String> {
        self.inner.availability()
    }

    fn sample_process_metrics(
        &self,
    ) -> cm::CodeModeSessionResultFuture<'_, cm::CodeModeProcessMetricsSample> {
        self.inner.sample_process_metrics()
    }

    fn default_session_options(&self) -> cm::CodeModeSessionOptions {
        let mut options = self.inner.default_session_options();
        if self.max_output_tokens.is_some() {
            options.output_truncation = cm::CodeModeOutputTruncation::Server;
        }
        options
    }

    fn create_session(&self) -> cm::CodeModeSessionProviderFuture<'_> {
        self.create_session_with_options(self.default_session_options())
    }

    fn create_session_with_limits(
        &self,
        limits: cm::CodeModeSessionCellExecutionLimits,
    ) -> cm::CodeModeSessionProviderFuture<'_> {
        self.create_session_with_options(cm::CodeModeSessionOptions {
            cell_execution_limits: limits,
            ..self.default_session_options()
        })
    }

    fn create_session_with_options(
        &self,
        mut options: cm::CodeModeSessionOptions,
    ) -> cm::CodeModeSessionProviderFuture<'_> {
        if self.max_output_tokens.is_some() {
            options.output_truncation = cm::CodeModeOutputTruncation::Server;
        }
        Box::pin(async move {
            let session = self.inner.create_session_with_options(options).await?;
            Ok(self.wrap(session) as Arc<dyn cm::CodeModeSession>)
        })
    }
}
