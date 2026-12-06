//! A session-owned ceiling; script tools require opt-in, not a matching function name.

use super::OpenParams;
use std::collections::HashSet;
use std::sync::Arc;

use codex_core_api::DynamicToolSpec;
use codex_extension_api::{
    ModelRequestContributor, ModelRequestInput, ModelRequestKind, ModelResponseError,
    ModelResponseInterceptor, ModelResponseStream, ResponseEvent, ToolName, ToolPolicy,
};
use codex_protocol::dynamic_tools::DynamicToolNamespaceTool;
use codex_protocol::models::ResponseItem;
use futures::StreamExt;

#[derive(Debug)]
pub(super) struct ToolAccess {
    pub policy: ToolPolicy,
    pub deferred: bool,
    functions: Arc<HashSet<ToolName>>,
}

impl ToolAccess {
    pub fn new(params: &OpenParams, step_tools: Option<&[String]>) -> Self {
        let mut allowed = Vec::new();
        let mut deferred = false;
        let mut functions = HashSet::new();
        for spec in &params.dynamic_tools {
            let declarations = match spec {
                DynamicToolSpec::Function(function) => vec![(None, function)],
                DynamicToolSpec::Namespace(namespace) => namespace
                    .tools
                    .iter()
                    .map(|tool| match tool {
                        DynamicToolNamespaceTool::Function(function) => {
                            (Some(&namespace.name), function)
                        }
                    })
                    .collect(),
            };
            for (namespace, function) in declarations {
                let name = match namespace {
                    Some(namespace) => ToolName::namespaced(namespace, &function.name),
                    None => ToolName::plain(&function.name),
                };
                deferred |= function.defer_loading;
                functions.insert(name.clone().with_default_namespace());
                allowed.push(name);
            }
        }
        if let Some(names) = step_tools {
            allowed = names
                .iter()
                .map(|name| ToolName::plain(name.as_str()))
                .collect();
            functions.extend(
                allowed
                    .iter()
                    .cloned()
                    .map(|name| name.with_default_namespace()),
            );
        } else {
            if params.local_scripts {
                allowed.extend(["exec", "wait"].map(ToolName::plain));
            } else if deferred {
                allowed.push(ToolName::plain("tool_search"));
            }
            if params.web_search {
                allowed.push(ToolName::plain("web_search"));
            }
        }
        Self {
            policy: ToolPolicy {
                // The explicit compatibility grant reuses the complete pinned native
                // profile. Project plugins, apps and unregistered MCP remain disabled
                // by the SDK config; web search has its own explicit switch.
                allowed_tools: if params.codex_tools && step_tools.is_none() {
                    None
                } else {
                    Some(allowed)
                },
                ..Default::default()
            },
            deferred,
            functions: Arc::new(functions),
        }
    }
}

// Core's dynamic function handler treats a custom payload as fatal before the
// Python callback can reject it. Keep that payload out of Core's dispatch stream.
struct FunctionPayloads(Arc<HashSet<ToolName>>);

impl ModelRequestContributor for ToolAccess {
    fn request(&self, input: ModelRequestInput<'_>) -> Option<Box<dyn ModelResponseInterceptor>> {
        if input.kind != ModelRequestKind::Generation || self.functions.is_empty() {
            return None;
        }
        Some(Box::new(FunctionPayloads(self.functions.clone())))
    }
}

impl ModelResponseInterceptor for FunctionPayloads {
    fn intercept(self: Box<Self>, stream: ModelResponseStream) -> ModelResponseStream {
        Box::pin(futures::stream::unfold(
            (stream, self, false),
            |(mut stream, guard, ended)| async move {
                if ended {
                    return None;
                }
                let event = stream.next().await?;
                let incompatible = match &event {
                    Ok(ResponseEvent::OutputItemAdded(ResponseItem::CustomToolCall {
                        name,
                        namespace,
                        ..
                    }))
                    | Ok(ResponseEvent::OutputItemDone(ResponseItem::CustomToolCall {
                        name,
                        namespace,
                        ..
                    })) => guard.0.contains(
                        &ToolName::new(namespace.clone(), name.clone()).with_default_namespace(),
                    ),
                    _ => false,
                };
                if incompatible {
                    return Some((
                        Err(ModelResponseError::InvalidRequest {
                            message: "Python function tools require function_call payloads"
                                .to_owned(),
                        }),
                        (stream, guard, true),
                    ));
                }
                Some((event, (stream, guard, false)))
            },
        ))
    }
}
