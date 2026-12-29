pub mod auth;
pub mod cleanup;
pub mod config;
pub mod error;
pub mod executor;
pub mod pipeline;
pub mod providers;
pub mod runner;

use std::collections::{BTreeMap, HashMap};
use std::convert::Infallible;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::{Duration, Instant};

use axum::{
    Json, Router,
    extract::{Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::{
        IntoResponse, Response,
        sse::{Event, Sse},
    },
    routing::{get, post},
};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Deserializer, Serialize};
use serde_json::{Map, Value, json};
use sqlx::{PgPool, Row};
use tokio::sync::RwLock;
use tokio_stream::wrappers::ReceiverStream;
use tower::Layer;
use tower_http::cors::CorsLayer;
use tower_http::normalize_path::{NormalizePath, NormalizePathLayer};
use uuid::Uuid;

use crate::auth::{
    ACTION_AGENT_CHAT, CallerUser, require_plugin_manage, require_project_action, resolve_caller,
    resolve_internal_caller, resolve_pat_caller, verify_internal_token,
};
use crate::cleanup::{
    cleanup_old_events, cleanup_provider_specs, execute_cleanup, handle_task_deleted,
    handle_task_terminal, preview_cleanup, reap_orphan_runs,
};
use crate::config::{
    is_valid_agent_id, is_valid_version, load_global_ai_config, load_project_ai_config,
    normalize_global_config, normalize_project_config, resolve_agent_public, resolve_global_agent,
    resolve_project_agent, resolve_project_agent_list, resolve_project_default_agent_id,
    serialize_global_config, serialize_project_config, validate_credentials, validate_env_key,
};
use crate::error::PluginError;
use crate::executor::{
    MachineAccountRecord, RunNotifier, StartRunRequest, cancel_run_by_id, eligible_pool_agents,
    fetch_events_after, get_run_snapshot, is_terminal_run_status,
    load_machine_account_by_agent_provider, load_machine_account_by_id, load_serialized_run,
    parse_decrypted_secret_env, probe_machine_auth_status, resolve_account_env, run_account_check,
    run_account_list_models, start_run, wait_for_run,
};
use crate::pipeline::{
    authorize_pipeline_run_stream, cancel_for_pipeline, cancel_pipeline_session_run_action,
    cleanup_pipeline_platform_token, decide_pipeline_session_action, execute_ai_agent_run_component,
    get_node_interaction, get_session_interaction, get_task_interaction,
    send_pipeline_session_message,
};
use crate::providers::{
    ALLOWED_AUTH_MODES, discover_providers, extract_generic_auth_hints,
    invoke_provider_auth_login_command, invoke_provider_auth_logout_command,
    invoke_provider_parse_auth_output, resolve_provider_plugin_id, sanitize_auth_url, strip_ansi,
};
use crate::runner::{
    check_vpn_healthy, decrypt_secret_batch, decrypt_secret_text, encrypt_secret_text,
    fetch_vpn_status, invoke_auth_session_rpc, run_agent_check_command, trigger_agent_modules_sync,
};

pub use crate::config::execution_timeout_limits;

pub const PLUGIN_ID: &str = "ai";
pub const PLUGIN_VERSION: &str = env!("CARGO_PKG_VERSION");

const SECRET_MASK: &str = "***";
const SECRET_KEEP_SENTINEL: &str = "__TN_SECRET_KEEP__";
const AUTH_SESSION_TTL_SECONDS: i64 = 720;
const AUTH_SESSION_DEFAULT_TIMEOUT_SECONDS: u64 = 300;
const AUTH_SESSION_MAX_OUTPUT_CHARS: usize = 256 * 1024;
const AUTH_SESSION_MAX_INPUT_BYTES: usize = 4096;
const DEFAULT_WAIT_SECONDS: f64 = 60.0;
const MAX_WAIT_SECONDS: f64 = 100.0;
const MAX_STREAM_SECONDS: u64 = 3600;
const SSE_KEEPALIVE_SECONDS: u64 = 15;
const DEFAULT_NODE_VERSION: &str = "24.11.0";

#[derive(Debug, Clone, Copy, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum AgentSessionStatus {
    Pending,
    Running,
    WaitingHuman,
    Completed,
    Failed,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct ToolCallCheckpoint {
    pub sequence: u32,
    pub tool_name: String,
    pub arguments: Value,
    pub output: Value,
    pub succeeded: bool,
    pub recorded_at_ms: i64,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct AgentSession {
    pub session_id: String,
    pub provider: String,
    pub model: String,
    pub prompt: String,
    pub status: AgentSessionStatus,
    pub max_turns: u32,
    pub current_turn: u32,
    pub checkpoints: Vec<ToolCallCheckpoint>,
    pub clarification_question: Option<String>,
    pub human_answer: Option<String>,
    pub final_output: Option<String>,
    pub failure_reason: Option<String>,
}

impl AgentSession {
    pub fn start(
        session_id: String,
        provider: String,
        model: String,
        prompt: String,
        max_turns: u32,
    ) -> Result<Self, String> {
        if session_id.trim().is_empty() {
            return Err("会话标识不能为空".to_string());
        }
        if prompt.trim().is_empty() {
            return Err("提示词不能为空".to_string());
        }
        if max_turns == 0 {
            return Err("最大对话轮次必须大于零".to_string());
        }
        Ok(Self {
            session_id,
            provider,
            model,
            prompt,
            status: AgentSessionStatus::Running,
            max_turns,
            current_turn: 0,
            checkpoints: Vec::new(),
            clarification_question: None,
            human_answer: None,
            final_output: None,
            failure_reason: None,
        })
    }

    pub fn record_tool_checkpoint(
        &mut self,
        tool_name: String,
        arguments: Value,
        output: Value,
        succeeded: bool,
        recorded_at_ms: i64,
    ) -> Result<u32, String> {
        if self.status != AgentSessionStatus::Running {
            return Err("仅运行中的会话允许写入工具检查点".to_string());
        }
        if self.current_turn >= self.max_turns {
            self.status = AgentSessionStatus::Failed;
            self.failure_reason = Some("已达到最大对话轮次上限".to_string());
            return Err("已达到最大对话轮次上限".to_string());
        }
        self.current_turn += 1;
        let sequence = (self.checkpoints.len() as u32) + 1;
        self.checkpoints.push(ToolCallCheckpoint {
            sequence,
            tool_name,
            arguments,
            output,
            succeeded,
            recorded_at_ms,
        });
        Ok(sequence)
    }

    pub fn request_human_clarification(&mut self, question: String) -> Result<(), String> {
        if self.status != AgentSessionStatus::Running {
            return Err("当前会话状态不允许请求人工澄清".to_string());
        }
        if question.trim().is_empty() {
            return Err("澄清问题不能为空".to_string());
        }
        self.clarification_question = Some(question);
        self.human_answer = None;
        self.status = AgentSessionStatus::WaitingHuman;
        Ok(())
    }

    pub fn submit_human_clarification(&mut self, answer: String) -> Result<(), String> {
        if self.status != AgentSessionStatus::WaitingHuman {
            return Err("当前会话未处于等待人工澄清状态".to_string());
        }
        if answer.trim().is_empty() {
            return Err("人工回复内容不能为空".to_string());
        }
        self.human_answer = Some(answer);
        self.status = AgentSessionStatus::Running;
        Ok(())
    }

    pub fn complete(&mut self, final_output: String) -> Result<(), String> {
        if self.status != AgentSessionStatus::Running {
            return Err("仅运行中的会话允许标记完成".to_string());
        }
        self.final_output = Some(final_output);
        self.status = AgentSessionStatus::Completed;
        Ok(())
    }
}

#[derive(Debug, Clone)]
pub struct AuthLoginSessionRecord {
    pub session_id: String,
    pub user_id: i64,
    pub client_agent_id: i32,
    pub provider_key: String,
    pub plugin_id: String,
    pub executable: String,
    pub flow: String,
    pub output_text: String,
    pub agent_offset: usize,
    pub status: String,
    pub created_at: DateTime<Utc>,
}

pub struct AiPluginState {
    pub pool: PgPool,
    pub http_client: reqwest::Client,
    pub host_url: String,
    pub internal_token: String,
    pub data_directory: Option<PathBuf>,
    pub agent_logs_dir: PathBuf,
    pub run_notifier: Arc<RunNotifier>,
    pub auth_sessions: Arc<RwLock<HashMap<String, AuthLoginSessionRecord>>>,
}

impl AiPluginState {
    pub fn new(
        pool: PgPool,
        host_url: String,
        internal_token: String,
        data_directory: Option<PathBuf>,
    ) -> Self {
        let agent_logs_dir = std::env::var("AGENT_LOGS_DIR")
            .map(PathBuf::from)
            .unwrap_or_else(|_| PathBuf::from("/app/agent_logs"));
        Self {
            pool,
            http_client: reqwest::Client::new(),
            host_url,
            internal_token,
            data_directory,
            agent_logs_dir,
            run_notifier: Arc::new(RunNotifier::new()),
            auth_sessions: Arc::new(RwLock::new(HashMap::new())),
        }
    }

    pub fn with_agent_logs_dir(mut self, agent_logs_dir: PathBuf) -> Self {
        self.agent_logs_dir = agent_logs_dir;
        self
    }
}

pub fn normalize_agent_os(raw_os: &str) -> String {
    match raw_os.trim().to_lowercase().as_str() {
        "windows" | "win32" => "windows".to_string(),
        "linux" => "linux".to_string(),
        "darwin" | "macos" => "darwin".to_string(),
        other => other.to_string(),
    }
}

pub fn normalize_agent_arch(raw_arch: &str) -> String {
    match raw_arch.trim().to_lowercase().as_str() {
        "x64" | "x86_64" | "amd64" => "x64".to_string(),
        "arm64" | "aarch64" => "arm64".to_string(),
        other => other.to_string(),
    }
}

pub fn format_user_avatar_url(user_id: i64, avatar_file: &str) -> String {
    let trimmed = avatar_file.trim();
    if trimmed.is_empty() {
        return String::new();
    }
    let file_name = trimmed.rsplit(['/', '\\']).next().unwrap_or(trimmed);
    let stem = file_name
        .rsplit_once('.')
        .map(|(prefix, _)| prefix)
        .unwrap_or(file_name);
    let version = stem.rsplit('_').next().unwrap_or(stem);
    format!("/api/auth/users/{user_id}/avatar/?v={version}")
}

pub fn format_user_display_name(first_name: &str, username: &str) -> String {
    let trimmed_first = first_name.trim();
    if trimmed_first.is_empty() {
        username.to_string()
    } else {
        trimmed_first.to_string()
    }
}

pub fn title_from_prompt(prompt: &str) -> String {
    let collapsed: String = prompt.split_whitespace().collect::<Vec<_>>().join(" ");
    let char_count = collapsed.chars().count();
    if char_count == 0 {
        return "New Chat".to_string();
    }
    if char_count > 40 {
        let prefix: String = collapsed.chars().take(40).collect();
        format!("{prefix}…")
    } else {
        collapsed
    }
}

fn mask_secret_env(secret_map: &BTreeMap<String, String>) -> Value {
    let mut masked = Map::new();
    for key in secret_map.keys() {
        masked.insert(key.clone(), Value::String(SECRET_MASK.to_string()));
    }
    Value::Object(masked)
}

pub fn serialize_session_row(row: &sqlx::postgres::PgRow, active_run_id: Option<i64>) -> Value {
    let id: i64 = row.try_get("id").unwrap_or_default();
    let project_id: Option<i32> = row.try_get("project_id").ok().flatten();
    let agent_id: String = row.try_get("agent_id").unwrap_or_default();
    let provider: String = row.try_get("provider").unwrap_or_default();
    let client_agent_id: Option<i32> = row.try_get("client_agent_id").ok().flatten();
    let title: String = row.try_get("title").unwrap_or_default();
    let source: String = row.try_get("source").unwrap_or_default();
    let model: String = row
        .try_get::<Option<String>, _>("model")
        .ok()
        .flatten()
        .unwrap_or_default();
    let native_session_id: String = row.try_get("native_session_id").unwrap_or_default();
    let legacy_flag: bool = row.try_get("legacy").unwrap_or(false);
    let legacy = legacy_flag || agent_id.is_empty();
    let external_session_key: String = row.try_get("external_session_key").unwrap_or_default();
    let stored_kb_ids: Value = row
        .try_get("knowledge_dataset_ids")
        .unwrap_or_else(|_| json!([]));
    let stored_attachments: Value = row
        .try_get("context_attachments")
        .unwrap_or_else(|_| json!({}));

    let mut attachments = stored_attachments.as_object().cloned().unwrap_or_default();
    let stored_kb_array = stored_kb_ids.as_array().cloned().unwrap_or_default();
    if !attachments.contains_key("knowledge") && !stored_kb_array.is_empty() {
        attachments.insert(
            "knowledge".to_string(),
            json!({ "dataset_ids": stored_kb_array }),
        );
    }
    let knowledge_dataset_ids = attachments
        .get("knowledge")
        .and_then(|entry| entry.get("dataset_ids"))
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or(stored_kb_array);

    let created_at: Option<DateTime<Utc>> = row.try_get("created_at").ok();
    let updated_at: Option<DateTime<Utc>> = row.try_get("updated_at").ok();

    json!({
        "id": id,
        "project_id": project_id,
        "agent_id": agent_id,
        "provider": provider,
        "client_agent_id": client_agent_id,
        "title": title,
        "source": source,
        "model": model,
        "native_session_id": native_session_id,
        "legacy": legacy,
        "active_run_id": active_run_id,
        "external_session_key": external_session_key,
        "context_attachments": Value::Object(attachments),
        "knowledge_dataset_ids": Value::Array(knowledge_dataset_ids),
        "created_at": created_at.map(|value| value.to_rfc3339()),
        "updated_at": updated_at.map(|value| value.to_rfc3339())
    })
}

pub fn serialize_message_row(row: &sqlx::postgres::PgRow) -> Value {
    let created_at: Option<DateTime<Utc>> = row.try_get("created_at").ok();
    json!({
        "id": row.try_get::<i64, _>("id").unwrap_or_default(),
        "role": row.try_get::<String, _>("role").unwrap_or_default(),
        "content": row.try_get::<String, _>("content").unwrap_or_default(),
        "metadata": row.try_get::<Value, _>("metadata").unwrap_or_else(|_| json!({})),
        "created_at": created_at.map(|value| value.to_rfc3339())
    })
}

fn public_caller_meta(raw: &Value) -> Value {
    let mut cleaned = Map::new();
    if let Some(object) = raw.as_object() {
        for (key, value) in object {
            if !key.starts_with('_') {
                cleaned.insert(key.clone(), value.clone());
            }
        }
    }
    Value::Object(cleaned)
}

pub fn serialize_run_row(row: &sqlx::postgres::PgRow) -> Value {
    let caller_meta: Value = row.try_get("caller_meta").unwrap_or_else(|_| json!({}));
    let created_at: Option<DateTime<Utc>> = row.try_get("created_at").ok();
    let started_at: Option<DateTime<Utc>> = row.try_get("started_at").ok().flatten();
    let finished_at: Option<DateTime<Utc>> = row.try_get("finished_at").ok().flatten();
    json!({
        "id": row.try_get::<i64, _>("id").unwrap_or_default(),
        "session_id": row.try_get::<i64, _>("session_id").unwrap_or_default(),
        "project_id": row.try_get::<i32, _>("project_id").unwrap_or_default(),
        "agent_id": row.try_get::<String, _>("agent_id").unwrap_or_default(),
        "provider": row.try_get::<String, _>("provider").unwrap_or_default(),
        "model": row.try_get::<String, _>("model").unwrap_or_default(),
        "source": row.try_get::<String, _>("source").unwrap_or_default(),
        "quota_pool": row.try_get::<String, _>("quota_pool").unwrap_or_else(|_| "user".to_string()),
        "execution_target": row.try_get::<String, _>("execution_target").unwrap_or_default(),
        "options": row.try_get::<Value, _>("options").unwrap_or_else(|_| json!({})),
        "status": row.try_get::<String, _>("status").unwrap_or_default(),
        "cancel_requested": row.try_get::<bool, _>("cancel_requested").unwrap_or(false),
        "exit_code": row.try_get::<Option<i32>, _>("exit_code").ok().flatten(),
        "error": row.try_get::<String, _>("error").unwrap_or_default(),
        "usage": row.try_get::<Value, _>("usage").unwrap_or_else(|_| json!({})),
        "last_seq": row.try_get::<i32, _>("last_seq").unwrap_or(0),
        "assistant_message_id": row.try_get::<Option<i64>, _>("assistant_message_id").ok().flatten(),
        "caller_meta": public_caller_meta(&caller_meta),
        "created_at": created_at.map(|value| value.to_rfc3339()),
        "started_at": started_at.map(|value| value.to_rfc3339()),
        "finished_at": finished_at.map(|value| value.to_rfc3339())
    })
}

fn deserialize_optional_i64<'de, D>(deserializer: D) -> Result<Option<i64>, D::Error>
where
    D: Deserializer<'de>,
{
    let value: Option<Value> = Option::deserialize(deserializer)?;
    match value {
        None | Some(Value::Null) => Ok(None),
        Some(Value::Number(number)) => Ok(number.as_i64()),
        Some(Value::String(text)) => {
            let trimmed = text.trim();
            if trimmed.is_empty() {
                Ok(None)
            } else {
                trimmed
                    .parse::<i64>()
                    .map(Some)
                    .map_err(serde::de::Error::custom)
            }
        }
        _ => Err(serde::de::Error::custom("无效的整数字段")),
    }
}

pub fn build_router(state: Arc<AiPluginState>) -> Router {
    Router::new()
        .route("/_internal/health", get(internal_health))
        .route("/_internal/manifest", get(internal_manifest))
        .route(
            "/_internal/workflow_spec_docs",
            get(internal_workflow_spec_docs).post(internal_workflow_spec_docs),
        )
        .route(
            "/_internal/components/ai_agent_run/execute",
            post(internal_execute_agent_run),
        )
        .route(
            "/_internal/agent_loop/execute",
            post(internal_execute_agent_run),
        )
        .route(
            "/_internal/services/{service_name}/call",
            post(internal_service_call),
        )
        .route("/_internal/hooks/task_deleted", post(internal_hook_task_deleted))
        .route("/_internal/hooks/task_terminal", post(internal_hook_task_terminal))
        .route(
            "/_internal/periodic_tasks/reap_orphan_runs/run",
            post(internal_periodic_reap_orphan_runs),
        )
        .route(
            "/_internal/periodic_tasks/cleanup_old_events/run",
            post(internal_periodic_cleanup_old_events),
        )
        .route(
            "/_internal/cleanup/providers",
            get(internal_cleanup_providers).post(internal_cleanup_providers),
        )
        .route("/_internal/cleanup/preview", post(internal_cleanup_preview))
        .route("/_internal/cleanup/run", post(internal_cleanup_run))
        .route(
            "/_internal/config/global/serialize",
            post(internal_config_global_serialize),
        )
        .route(
            "/_internal/config/global/validate_and_split",
            post(internal_config_global_validate_and_split),
        )
        .route(
            "/_internal/config/global/after_save",
            post(internal_config_global_after_save),
        )
        .route(
            "/_internal/config/project/serialize",
            post(internal_config_project_serialize),
        )
        .route(
            "/_internal/config/project/validate_and_split",
            post(internal_config_project_validate_and_split),
        )
        .route(
            "/_internal/config/project/after_save",
            post(internal_config_project_after_save),
        )
        .route("/api/chat/projects", get(list_chat_projects))
        .route(
            "/api/chat/sessions",
            get(list_chat_sessions).post(create_chat_session),
        )
        .route(
            "/api/chat/sessions/{session_id}",
            get(get_chat_session)
                .patch(rename_session)
                .delete(delete_session),
        )
        .route(
            "/api/chat/sessions/{session_id}/messages",
            get(list_session_messages),
        )
        .route("/api/chat/{session_id}/messages", get(list_session_messages))
        .route(
            "/api/chat/{session_id}/session",
            get(get_chat_session)
                .patch(rename_session)
                .delete(delete_session),
        )
        .route("/api/chat/runs", post(create_chat_run))
        .route("/api/chat/runs/{run_id}", get(get_chat_run))
        .route("/api/chat/runs/{run_id}/cancel", post(cancel_chat_run))
        .route("/api/ai/providers", get(list_providers))
        .route("/api/ai/agents", get(list_agents))
        .route("/api/ai/agents/check", post(check_agent))
        .route("/api/ai/agents/models", post(list_agent_models))
        .route("/api/ai/agents/auth/status", post(auth_status))
        .route("/api/ai/agents/auth/logout", post(auth_logout))
        .route("/api/ai/agents/auth/login/start", post(auth_login_start))
        .route("/api/ai/agents/auth/login/{session_id}", get(auth_login_poll))
        .route(
            "/api/ai/agents/auth/login/{session_id}/input",
            post(auth_login_input),
        )
        .route(
            "/api/ai/agents/auth/login/{session_id}/cancel",
            post(auth_login_cancel),
        )
        .route(
            "/api/ai/machine-accounts/agents",
            get(list_machine_account_agents),
        )
        .route(
            "/api/ai/machine-accounts",
            get(list_machine_accounts).post(create_machine_account),
        )
        .route(
            "/api/ai/machine-accounts/{account_id}",
            get(get_machine_account)
                .patch(update_machine_account)
                .delete(delete_machine_account),
        )
        .route(
            "/api/ai/machine-accounts/{account_id}/check",
            post(check_machine_account),
        )
        .route(
            "/api/ai/machine-accounts/{account_id}/models",
            post(list_machine_account_models),
        )
        .route(
            "/api/ai/pipeline-sessions/{session_id}",
            get(get_pipeline_session),
        )
        .route(
            "/api/ai/pipeline-sessions/{session_id}/messages",
            post(post_pipeline_session_message),
        )
        .route(
            "/api/ai/pipeline-sessions/{session_id}/decide",
            post(decide_pipeline_session),
        )
        .route(
            "/api/ai/pipeline-sessions/runs/{run_id}/cancel",
            post(cancel_pipeline_session_run),
        )
        .route("/api/public/ai/agents", get(list_public_agents))
        .route("/api/public/ai/runs", post(create_public_run))
        .route("/api/public/ai/runs/{run_id}", get(get_public_run))
        .route("/api/public/ai/runs/{run_id}/cancel", post(cancel_public_run))
        .route("/api/public/ai/sessions", get(list_public_sessions))
        .route(
            "/api/public/ai/sessions/{session_id}",
            get(get_public_session).delete(delete_public_session),
        )
        .route("/api/stream/ai/runs/{run_id}/events", get(stream_run_events))
        .route(
            "/api/stream/ai/pipeline-sessions/runs/{run_id}/events",
            get(stream_pipeline_run_events),
        )
        .route(
            "/api/stream/public/ai/runs/{run_id}/events",
            get(stream_public_run_events),
        )
        .route("/api/stream/public/ai/invoke", post(public_invoke_sync))
        .layer(CorsLayer::permissive())
        .with_state(state)
}

pub fn build_service(state: Arc<AiPluginState>) -> NormalizePath<Router> {
    NormalizePathLayer::trim_trailing_slash().layer(build_router(state))
}

async fn internal_health() -> Json<Value> {
    Json(json!({ "ok": true, "plugin_id": PLUGIN_ID, "version": PLUGIN_VERSION }))
}

async fn internal_manifest(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
) -> Result<Json<Value>, PluginError> {
    verify_internal_token(&headers, &state.internal_token)?;
    let manifest: Value = serde_json::from_str(include_str!("../plugin.json"))
        .map_err(|error| PluginError::internal(format!("解析插件清单失败：{error}")))?;
    Ok(Json(manifest))
}

async fn internal_workflow_spec_docs(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
) -> Result<Json<Value>, PluginError> {
    verify_internal_token(&headers, &state.internal_token)?;
    let manifest: Value = serde_json::from_str(include_str!("../plugin.json"))
        .map_err(|error| PluginError::internal(format!("解析插件清单失败：{error}")))?;
    let docs = manifest
        .get("workflow_spec_docs")
        .cloned()
        .unwrap_or_else(|| json!([]));
    Ok(Json(docs))
}

async fn internal_hook_task_deleted(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Json(body): Json<Value>,
) -> Result<Json<Value>, PluginError> {
    verify_internal_token(&headers, &state.internal_token)?;
    let task_id = body
        .get("task_id")
        .or_else(|| body.pointer("/task/id"))
        .and_then(Value::as_i64);
    let pipeline_id = body
        .get("pipeline_id")
        .or_else(|| body.pointer("/task/pipeline_id"))
        .and_then(Value::as_str)
        .unwrap_or("");
    let deleted = handle_task_deleted(&state.pool, task_id, pipeline_id).await?;
    Ok(Json(json!({ "ok": true, "deleted": deleted })))
}

async fn internal_hook_task_terminal(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Json(body): Json<Value>,
) -> Result<Json<Value>, PluginError> {
    verify_internal_token(&headers, &state.internal_token)?;
    let task_id = body
        .get("task_id")
        .or_else(|| body.pointer("/task/id"))
        .and_then(Value::as_i64);
    let pipeline_id = body
        .get("pipeline_id")
        .or_else(|| body.pointer("/task/pipeline_id"))
        .and_then(Value::as_str)
        .unwrap_or("");
    let final_status = body
        .get("final_status")
        .or_else(|| body.get("status"))
        .and_then(Value::as_str)
        .unwrap_or("");
    let result = handle_task_terminal(&state, task_id, pipeline_id, final_status).await?;
    Ok(Json(result))
}

async fn internal_periodic_reap_orphan_runs(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
) -> Result<Json<Value>, PluginError> {
    verify_internal_token(&headers, &state.internal_token)?;
    let reaped = reap_orphan_runs(&state).await?;
    Ok(Json(json!({
        "ok": true,
        "reaped_count": reaped.len(),
        "reaped_run_ids": reaped
    })))
}

async fn internal_periodic_cleanup_old_events(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
) -> Result<Json<Value>, PluginError> {
    verify_internal_token(&headers, &state.internal_token)?;
    let deleted = cleanup_old_events(&state.pool).await?;
    Ok(Json(json!({ "ok": true, "deleted_count": deleted })))
}

async fn internal_cleanup_providers(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
) -> Result<Json<Value>, PluginError> {
    verify_internal_token(&headers, &state.internal_token)?;
    Ok(Json(json!({ "providers": cleanup_provider_specs() })))
}

async fn internal_cleanup_preview(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Json(body): Json<Value>,
) -> Result<Json<Value>, PluginError> {
    verify_internal_token(&headers, &state.internal_token)?;
    let provider_key = body
        .get("provider_key")
        .or_else(|| body.get("key"))
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let retention_days = body
        .get("retention_days")
        .and_then(Value::as_i64)
        .unwrap_or(if provider_key == "chat_sessions" { 180 } else { 60 });
    let max_items = body
        .get("max_items")
        .and_then(Value::as_i64)
        .unwrap_or(5000);
    let result = preview_cleanup(&state.pool, provider_key, retention_days, max_items).await?;
    Ok(Json(result))
}

async fn internal_cleanup_run(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Json(body): Json<Value>,
) -> Result<Json<Value>, PluginError> {
    verify_internal_token(&headers, &state.internal_token)?;
    let provider_key = body
        .get("provider_key")
        .or_else(|| body.get("key"))
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let retention_days = body
        .get("retention_days")
        .and_then(Value::as_i64)
        .unwrap_or(if provider_key == "chat_sessions" { 180 } else { 60 });
    let batch_size = body
        .get("batch_size")
        .and_then(Value::as_i64)
        .unwrap_or(200);
    let max_items = body
        .get("max_items")
        .and_then(Value::as_i64)
        .unwrap_or(5000);
    let result =
        execute_cleanup(&state.pool, provider_key, retention_days, batch_size, max_items).await?;
    Ok(Json(result))
}

async fn internal_config_global_serialize(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Json(body): Json<Value>,
) -> Result<Json<Value>, PluginError> {
    verify_internal_token(&headers, &state.internal_token)?;
    let raw_config = body.get("config").unwrap_or(&body);
    let serialized = serialize_global_config(raw_config);
    Ok(Json(json!({ "config": serialized })))
}

async fn internal_config_global_validate_and_split(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Json(body): Json<Value>,
) -> Result<Json<Value>, PluginError> {
    verify_internal_token(&headers, &state.internal_token)?;
    let raw_config = body
        .get("raw_config")
        .or_else(|| body.get("config"))
        .unwrap_or(&body);
    let providers = discover_providers(
        &state.pool,
        &state.http_client,
        &state.host_url,
        &state.internal_token,
    )
    .await;
    let normalized = normalize_global_config(raw_config, &providers)?;
    Ok(Json(json!({ "config": normalized, "secrets": {} })))
}

async fn sync_online_ai_agents(state: &AiPluginState) -> Vec<i64> {
    let rows = sqlx::query(
        "SELECT id::bigint AS id, features
         FROM public.client_agents_clientagent
         WHERE revoked_at IS NULL AND status = 'ONLINE'",
    )
    .fetch_all(&state.pool)
    .await
    .unwrap_or_default();
    let mut synced = Vec::new();
    for row in rows {
        let features: Value = row.try_get("features").unwrap_or_else(|_| json!([]));
        let has_ai = features
            .as_array()
            .is_some_and(|items| items.iter().any(|item| item.as_str() == Some("ai")));
        if !has_ai {
            continue;
        }
        let agent_id: i64 = row.try_get("id").unwrap_or_default();
        if trigger_agent_modules_sync(
            &state.http_client,
            &state.host_url,
            &state.internal_token,
            agent_id,
        )
        .await
        {
            synced.push(agent_id);
        }
    }
    synced
}

async fn internal_config_global_after_save(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
) -> Result<Json<Value>, PluginError> {
    verify_internal_token(&headers, &state.internal_token)?;
    let synced_agent_ids = sync_online_ai_agents(&state).await;
    Ok(Json(json!({ "ok": true, "synced_agent_ids": synced_agent_ids })))
}

async fn internal_config_project_serialize(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Json(body): Json<Value>,
) -> Result<Json<Value>, PluginError> {
    verify_internal_token(&headers, &state.internal_token)?;
    let raw_config = body.get("config").unwrap_or(&body);
    let global_config = load_global_ai_config(&state.pool).await?;
    let serialized = serialize_project_config(raw_config, &global_config);
    Ok(Json(json!({ "config": serialized })))
}

async fn internal_config_project_validate_and_split(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Json(body): Json<Value>,
) -> Result<Json<Value>, PluginError> {
    verify_internal_token(&headers, &state.internal_token)?;
    let raw_config = body
        .get("raw_config")
        .or_else(|| body.get("config"))
        .unwrap_or(&body);
    let global_config = load_global_ai_config(&state.pool).await?;
    let providers = discover_providers(
        &state.pool,
        &state.http_client,
        &state.host_url,
        &state.internal_token,
    )
    .await;
    let normalized = normalize_project_config(raw_config, &global_config, &providers)?;
    Ok(Json(json!({ "config": normalized, "secrets": {} })))
}

async fn internal_config_project_after_save(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
) -> Result<Json<Value>, PluginError> {
    verify_internal_token(&headers, &state.internal_token)?;
    Ok(Json(json!({ "ok": true })))
}

async fn list_providers(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
) -> Result<Json<Value>, PluginError> {
    let _caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    let providers = discover_providers(
        &state.pool,
        &state.http_client,
        &state.host_url,
        &state.internal_token,
    )
    .await;
    let items: Vec<Value> = providers.into_values().collect();
    Ok(Json(Value::Array(items)))
}

#[derive(Deserialize)]
struct OptionalProjectQuery {
    project_id: Option<String>,
}

async fn list_agents_for_caller(
    state: &AiPluginState,
    caller: &CallerUser,
    raw_project_id: Option<&str>,
) -> Result<Vec<Value>, PluginError> {
    let global_config = load_global_ai_config(&state.pool).await?;
    let providers = discover_providers(
        &state.pool,
        &state.http_client,
        &state.host_url,
        &state.internal_token,
    )
    .await;

    let items = match raw_project_id.map(str::trim).filter(|value| !value.is_empty()) {
        None => {
            let empty_project_config = json!({});
            global_config
                .get("agents")
                .and_then(Value::as_array)
                .map(|raw_agents| {
                    raw_agents
                        .iter()
                        .filter_map(|raw_agent| {
                            resolve_agent_public(raw_agent, &empty_project_config, &providers)
                        })
                        .collect::<Vec<Value>>()
                })
                .unwrap_or_default()
        }
        Some(project_text) => {
            let project_id = project_text
                .parse::<i64>()
                .map_err(|_| PluginError::bad_request("缺少或无效的 project_id。"))?;
            let _ =
                require_project_action(&state.pool, caller, project_id, ACTION_AGENT_CHAT).await?;
            let project_config = load_project_ai_config(&state.pool, project_id).await?;
            resolve_project_agent_list(&global_config, &project_config, &providers)
        }
    };
    Ok(items)
}

async fn list_agents(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Query(query): Query<OptionalProjectQuery>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    let items = list_agents_for_caller(&state, &caller, query.project_id.as_deref()).await?;
    Ok(Json(Value::Array(items)))
}

async fn list_public_agents(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Query(query): Query<OptionalProjectQuery>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_pat_caller(&state.pool, &state.internal_token, &headers).await?;
    if query
        .project_id
        .as_deref()
        .map(str::trim)
        .filter(|value| !value.is_empty())
        .is_none()
    {
        return Err(PluginError::bad_request("缺少必填参数 project_id。"));
    }
    let items = list_agents_for_caller(&state, &caller, query.project_id.as_deref()).await?;
    Ok(Json(Value::Array(items)))
}

async fn fetch_project_knowledge_resources(
    state: &AiPluginState,
    caller: &CallerUser,
    headers: &HeaderMap,
    project_id: i64,
) -> Option<Vec<Value>> {
    let trimmed_host = state.host_url.trim().trim_end_matches('/');
    if !trimmed_host.is_empty() {
        let url =
            format!("{trimmed_host}/_internal/host/services/ai.context_provider.knowledge/call");
        let mut request = state
            .http_client
            .post(&url)
            .timeout(Duration::from_secs(3))
            .json(&json!({
                "method": "list_project_resources",
                "payload": { "project_id": project_id }
            }));
        if !state.internal_token.trim().is_empty() {
            request = request.header("x-tasknexus-plugin-token", state.internal_token.trim());
        }
        if let Some(user_id) = headers
            .get("x-tasknexus-user-id")
            .and_then(|value| value.to_str().ok())
        {
            request = request.header("x-tasknexus-user-id", user_id);
        }
        if let Some(username) = headers
            .get("x-tasknexus-username")
            .and_then(|value| value.to_str().ok())
        {
            request = request.header("x-tasknexus-username", username);
        }
        if let Some(role) = headers
            .get("x-tasknexus-role")
            .and_then(|value| value.to_str().ok())
        {
            request = request.header("x-tasknexus-role", role);
        }
        if let Ok(response) = request.send().await {
            if response.status().is_success() {
                if let Ok(body) = response.json::<Value>().await {
                    if let Some(array) = body.as_array() {
                        return Some(array.clone());
                    }
                    if let Some(array) = body.get("resources").and_then(Value::as_array) {
                        return Some(array.clone());
                    }
                }
            }
        }
    }

    let knowledge_enabled: Option<bool> = sqlx::query_scalar(
        "SELECT enabled FROM public.plugin_system_installedplugin WHERE plugin_id = 'knowledge' LIMIT 1",
    )
    .fetch_optional(&state.pool)
    .await
    .ok()
    .flatten();
    if knowledge_enabled != Some(true) {
        return None;
    }

    let rows = if caller.is_owner() {
        sqlx::query(
            "SELECT d.id, d.project_id, d.name, d.description, d.provider,
                    d.indexing_technique, d.doc_form, d.is_shared,
                    (SELECT COUNT(*)::bigint FROM public.knowledge_document doc
                     WHERE doc.dataset_id = d.id AND doc.archived = false) AS document_count
             FROM public.knowledge_dataset d
             WHERE d.project_id = $1 OR d.is_shared = true
             ORDER BY d.updated_at DESC",
        )
        .bind(project_id as i32)
        .fetch_all(&state.pool)
        .await
    } else {
        sqlx::query(
            "SELECT DISTINCT d.id, d.project_id, d.name, d.description, d.provider,
                    d.indexing_technique, d.doc_form, d.is_shared, d.updated_at,
                    (SELECT COUNT(*)::bigint FROM public.knowledge_document doc
                     WHERE doc.dataset_id = d.id AND doc.archived = false) AS document_count
             FROM public.knowledge_dataset d
             LEFT JOIN public.knowledge_dataset_permission p
               ON p.dataset_id = d.id AND p.user_id = $2
             WHERE (d.project_id = $1 OR d.is_shared = true)
               AND (
                   d.created_by_id = $2
                   OR (d.permission = 'project_members' AND d.project_id = $1)
                   OR (d.permission = 'partial_members' AND p.id IS NOT NULL)
                   OR (d.is_shared = true AND d.permission IN ('project_members', 'partial_members'))
               )
             ORDER BY d.updated_at DESC",
        )
        .bind(project_id as i32)
        .bind(caller.id)
        .fetch_all(&state.pool)
        .await
    };

    let rows = rows.ok()?;
    let resources: Vec<Value> = rows
        .into_iter()
        .map(|row| {
            json!({
                "id": row.try_get::<Uuid, _>("id").map(|id| id.to_string()).unwrap_or_default(),
                "project_id": row.try_get::<i32, _>("project_id").unwrap_or_default(),
                "name": row.try_get::<String, _>("name").unwrap_or_default(),
                "description": row.try_get::<String, _>("description").unwrap_or_default(),
                "provider": row.try_get::<String, _>("provider").unwrap_or_default(),
                "indexing_technique": row.try_get::<String, _>("indexing_technique").unwrap_or_default(),
                "doc_form": row.try_get::<String, _>("doc_form").unwrap_or_default(),
                "is_shared": row.try_get::<bool, _>("is_shared").unwrap_or(false),
                "document_count": row.try_get::<i64, _>("document_count").unwrap_or(0)
            })
        })
        .collect();
    Some(resources)
}

async fn list_chat_projects(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    let project_rows = if caller.is_owner() {
        sqlx::query("SELECT id::bigint AS id, name FROM public.projects_project ORDER BY id ASC")
            .fetch_all(&state.pool)
            .await
    } else {
        sqlx::query(
            "SELECT DISTINCT p.id::bigint AS id, p.name
             FROM public.projects_project p
             JOIN public.projects_projectmember m ON m.project_id = p.id
             WHERE m.user_id = $1
             ORDER BY p.id ASC",
        )
        .bind(caller.id)
        .fetch_all(&state.pool)
        .await
    }
    .map_err(|error| PluginError::internal(format!("查询项目列表失败：{error}")))?;

    let global_config = load_global_ai_config(&state.pool).await?;
    let providers = discover_providers(
        &state.pool,
        &state.http_client,
        &state.host_url,
        &state.internal_token,
    )
    .await;

    let project_config_rows = sqlx::query(
        "SELECT project_id::bigint AS project_id, config
         FROM public.projects_projectpluginconfig
         WHERE plugin_id = $1",
    )
    .bind(PLUGIN_ID)
    .fetch_all(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询项目 AI 配置失败：{error}")))?;

    let mut project_config_map: HashMap<i64, Value> = HashMap::new();
    for row in project_config_rows {
        let project_id: i64 = row.try_get("project_id").unwrap_or_default();
        let config: Value = row.try_get("config").unwrap_or_else(|_| json!({}));
        project_config_map.insert(project_id, config);
    }

    let default_project_config = json!({
        "inherit_global_agents": true,
        "bound_agent_ids": [],
        "default_agent_id": "",
        "agent_overrides": {}
    });

    let mut items = Vec::with_capacity(project_rows.len());
    for row in project_rows {
        let project_id: i64 = row.try_get("id").unwrap_or_default();
        if require_project_action(&state.pool, &caller, project_id, ACTION_AGENT_CHAT)
            .await
            .is_err()
        {
            continue;
        }
        let project_name: String = row.try_get("name").unwrap_or_default();
        let project_config = project_config_map
            .get(&project_id)
            .unwrap_or(&default_project_config);
        let agents = resolve_project_agent_list(&global_config, project_config, &providers);
        let default_agent_id = resolve_project_default_agent_id(project_config, &agents);

        let knowledge_resources =
            fetch_project_knowledge_resources(&state, &caller, &headers, project_id).await;
        let mut context_providers = Map::new();
        let (knowledge_available, knowledge_datasets) = match knowledge_resources {
            Some(resources) => {
                context_providers.insert(
                    "knowledge".to_string(),
                    json!({
                        "available": true,
                        "resources": resources
                    }),
                );
                (true, resources)
            }
            None => (false, Vec::new()),
        };

        items.push(json!({
            "id": project_id,
            "name": project_name,
            "default_agent_id": default_agent_id,
            "agents": agents,
            "context_providers": Value::Object(context_providers),
            "knowledge_available": knowledge_available,
            "knowledge_datasets": knowledge_datasets
        }));
    }

    Ok(Json(Value::Array(items)))
}

#[derive(Deserialize)]
struct MachineAccountAgentsQuery {
    project_id: Option<String>,
    feature: Option<String>,
}

async fn list_machine_account_agents(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Query(query): Query<MachineAccountAgentsQuery>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    if let Some(raw_project_id) = query
        .project_id
        .as_deref()
        .map(str::trim)
        .filter(|value| !value.is_empty())
    {
        let project_id = raw_project_id
            .parse::<i64>()
            .map_err(|_| PluginError::not_found("项目不存在。"))?;
        let _ = require_project_action(&state.pool, &caller, project_id, ACTION_AGENT_CHAT).await?;
    } else {
        require_plugin_manage(&state.pool, &caller, "查看 AI 构建机列表").await?;
    }

    let feature = query
        .feature
        .as_deref()
        .unwrap_or("ai")
        .trim()
        .to_string();

    let agent_rows = sqlx::query(
        "SELECT id::bigint AS id, name, status, platform, arch, features, modules_state
         FROM public.client_agents_clientagent
         WHERE revoked_at IS NULL
         ORDER BY name ASC",
    )
    .fetch_all(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询客户端构建机失败：{error}")))?;

    let count_rows = sqlx::query(
        "SELECT client_agent_id::bigint AS client_agent_id, COUNT(*)::bigint AS account_count
         FROM public.chat_aimachineaccount
         GROUP BY client_agent_id",
    )
    .fetch_all(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("统计构建机 AI 账号数量失败：{error}")))?;

    let mut account_counts: HashMap<i64, i64> = HashMap::new();
    for row in count_rows {
        let agent_id: i64 = row.try_get("client_agent_id").unwrap_or_default();
        let count: i64 = row.try_get("account_count").unwrap_or(0);
        account_counts.insert(agent_id, count);
    }

    let mut result = Vec::new();
    for row in agent_rows {
        let features: Value = row.try_get("features").unwrap_or_else(|_| json!([]));
        if !feature.is_empty() {
            let has_feature = features
                .as_array()
                .is_some_and(|items| items.iter().any(|item| item.as_str() == Some(feature.as_str())));
            if !has_feature {
                continue;
            }
        }
        let id: i64 = row.try_get("id").unwrap_or_default();
        let platform: String = row.try_get("platform").unwrap_or_default();
        let arch: String = row.try_get("arch").unwrap_or_default();
        result.push(json!({
            "id": id,
            "name": row.try_get::<String, _>("name").unwrap_or_default(),
            "status": row.try_get::<String, _>("status").unwrap_or_default(),
            "os": normalize_agent_os(&platform),
            "arch": normalize_agent_arch(&arch),
            "features": features,
            "modules_state": row.try_get::<Value, _>("modules_state").unwrap_or_else(|_| json!([])),
            "account_count": account_counts.get(&id).copied().unwrap_or(0)
        }));
    }

    Ok(Json(Value::Array(result)))
}

#[derive(Debug, Clone)]
struct ClientAgentSnapshot {
    name: String,
    status: String,
    os: String,
    arch: String,
    modules_state: Vec<Value>,
}

async fn load_client_agent_map(
    pool: &PgPool,
) -> Result<HashMap<i32, ClientAgentSnapshot>, PluginError> {
    let rows = sqlx::query(
        "SELECT id::int4 AS id, name, status, platform, arch, modules_state
         FROM public.client_agents_clientagent
         WHERE revoked_at IS NULL",
    )
    .fetch_all(pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询客户端构建机映射失败：{error}")))?;

    let mut agent_map = HashMap::new();
    for row in rows {
        let id: i32 = row.try_get("id").unwrap_or_default();
        let platform: String = row.try_get("platform").unwrap_or_default();
        let arch: String = row.try_get("arch").unwrap_or_default();
        let modules_state = row
            .try_get::<Value, _>("modules_state")
            .ok()
            .and_then(|value| value.as_array().cloned())
            .unwrap_or_default();
        agent_map.insert(
            id,
            ClientAgentSnapshot {
                name: row.try_get("name").unwrap_or_default(),
                status: row.try_get("status").unwrap_or_default(),
                os: normalize_agent_os(&platform),
                arch: normalize_agent_arch(&arch),
                modules_state,
            },
        );
    }
    Ok(agent_map)
}

fn find_module_state(agent: Option<&ClientAgentSnapshot>, provider_key: &str) -> Value {
    let Some(snapshot) = agent else {
        return Value::Null;
    };
    let target_id = format!("ai.{provider_key}");
    snapshot
        .modules_state
        .iter()
        .find(|entry| entry.get("id").and_then(Value::as_str) == Some(target_id.as_str()))
        .cloned()
        .unwrap_or(Value::Null)
}

pub async fn serialize_machine_account_rows(
    state: &AiPluginState,
    rows: &[sqlx::postgres::PgRow],
) -> Result<Vec<Value>, PluginError> {
    if rows.is_empty() {
        return Ok(Vec::new());
    }
    let agent_map = load_client_agent_map(&state.pool).await?;
    let providers = discover_providers(
        &state.pool,
        &state.http_client,
        &state.host_url,
        &state.internal_token,
    )
    .await;

    let mut encrypted_indices = Vec::new();
    let mut encrypted_values = Vec::new();
    for (index, row) in rows.iter().enumerate() {
        let secret_encrypted: String = row.try_get("secret_env_encrypted").unwrap_or_default();
        if !secret_encrypted.trim().is_empty() {
            encrypted_indices.push(index);
            encrypted_values.push(secret_encrypted);
        }
    }
    let decrypted_batch = decrypt_secret_batch(
        &state.http_client,
        &state.host_url,
        &state.internal_token,
        &encrypted_values,
    )
    .await?;
    let mut decrypted_by_index: HashMap<usize, BTreeMap<String, String>> = HashMap::new();
    for (position, row_index) in encrypted_indices.into_iter().enumerate() {
        if let Some(plaintext) = decrypted_batch.get(position) {
            decrypted_by_index.insert(row_index, parse_decrypted_secret_env(plaintext)?);
        }
    }

    let mut results = Vec::with_capacity(rows.len());
    for (index, row) in rows.iter().enumerate() {
        let id: i64 = row.try_get("id").unwrap_or_default();
        let client_agent_id: i32 = row.try_get("client_agent_id").unwrap_or_default();
        let provider_key: String = row.try_get("provider_key").unwrap_or_default();
        let egress: String = row
            .try_get("egress")
            .unwrap_or_else(|_| "direct".to_string());
        let secret_map = decrypted_by_index.remove(&index).unwrap_or_default();
        let has_secret_env = !secret_map.is_empty();
        let secret_env = mask_secret_env(&secret_map);
        let agent = agent_map.get(&client_agent_id);
        let provider_metadata = providers.get(&provider_key);
        let provider_display_name = provider_metadata
            .and_then(|meta| meta.get("display_name"))
            .and_then(Value::as_str)
            .filter(|value| !value.is_empty())
            .unwrap_or(&provider_key)
            .to_string();
        let vpn_status = if egress == "vpn" {
            fetch_vpn_status(
                &state.http_client,
                &state.host_url,
                &state.internal_token,
                client_agent_id,
            )
            .await
            .unwrap_or(Value::Null)
        } else {
            Value::Null
        };
        let checked_at: Option<DateTime<Utc>> = row.try_get("checked_at").ok().flatten();
        let created_at: Option<DateTime<Utc>> = row.try_get("created_at").ok();
        let updated_at: Option<DateTime<Utc>> = row.try_get("updated_at").ok();

        results.push(json!({
            "id": id,
            "client_agent_id": client_agent_id,
            "agent_name": agent.map(|info| info.name.clone()).unwrap_or_else(|| format!("#{client_agent_id}")),
            "agent_status": agent.map(|info| info.status.clone()).unwrap_or_else(|| "MISSING".to_string()),
            "agent_os": agent.map(|info| info.os.clone()).unwrap_or_default(),
            "agent_arch": agent.map(|info| info.arch.clone()).unwrap_or_default(),
            "provider_key": provider_key,
            "provider_display_name": provider_display_name,
            "provider_enabled": provider_metadata.is_some(),
            "auth_mode": row.try_get::<String, _>("auth_mode").unwrap_or_else(|_| "api_key".to_string()),
            "credentials": row.try_get::<Value, _>("credentials").unwrap_or_else(|_| json!({})),
            "secret_env": secret_env,
            "has_secret_env": has_secret_env,
            "max_concurrency": row.try_get::<i32, _>("max_concurrency").unwrap_or(2),
            "egress": egress,
            "status": row.try_get::<String, _>("status").unwrap_or_else(|_| "unknown".to_string()),
            "cli_version": row.try_get::<String, _>("cli_version").unwrap_or_default(),
            "checked_at": checked_at.map(|value| value.to_rfc3339()),
            "error": row.try_get::<String, _>("error").unwrap_or_default(),
            "available_models": row.try_get::<Value, _>("available_models").unwrap_or_else(|_| json!([])),
            "module_state": find_module_state(agent, &provider_key),
            "vpn_status": vpn_status,
            "created_at": created_at.map(|value| value.to_rfc3339()),
            "updated_at": updated_at.map(|value| value.to_rfc3339())
        }));
    }
    Ok(results)
}

#[derive(Deserialize)]
struct MachineAccountFilterQuery {
    client_agent_id: Option<String>,
    provider_key: Option<String>,
}

async fn list_machine_accounts(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Query(query): Query<MachineAccountFilterQuery>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    require_plugin_manage(&state.pool, &caller, "查看构建机 AI 账号").await?;

    let client_agent_id = match query
        .client_agent_id
        .as_deref()
        .map(str::trim)
        .filter(|value| !value.is_empty())
    {
        Some(raw) => Some(
            raw.parse::<i32>()
                .map_err(|_| PluginError::bad_request("无效的 client_agent_id。"))?,
        ),
        None => None,
    };
    let provider_key = query
        .provider_key
        .as_deref()
        .map(str::trim)
        .filter(|value| !value.is_empty())
        .map(str::to_string);

    let rows = sqlx::query(
        "SELECT id::bigint AS id, client_agent_id, provider_key, auth_mode, credentials,
                secret_env_encrypted, max_concurrency, egress, status, cli_version,
                checked_at, error, available_models, created_at, updated_at
         FROM public.chat_aimachineaccount
         WHERE ($1::int4 IS NULL OR client_agent_id = $1)
           AND ($2::text IS NULL OR provider_key = $2)
         ORDER BY client_agent_id ASC, provider_key ASC",
    )
    .bind(client_agent_id)
    .bind(provider_key)
    .fetch_all(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询构建机 AI 账号失败：{error}")))?;

    let items = serialize_machine_account_rows(&state, &rows).await?;
    Ok(Json(Value::Array(items)))
}

#[derive(Deserialize)]
struct CreateMachineAccountPayload {
    #[serde(deserialize_with = "deserialize_optional_i64")]
    client_agent_id: Option<i64>,
    #[serde(default)]
    provider_key: String,
    #[serde(default)]
    auth_mode: String,
    #[serde(default)]
    credentials: Value,
    #[serde(default)]
    secret_env: Option<Value>,
    #[serde(default = "default_max_concurrency")]
    max_concurrency: i32,
    #[serde(default = "default_egress")]
    egress: String,
}

fn default_max_concurrency() -> i32 {
    2
}

fn default_egress() -> String {
    "direct".to_string()
}

pub fn merge_secret_env(
    raw: Option<&Value>,
    existing: &BTreeMap<String, String>,
    allowed_keys: Option<&[String]>,
) -> Result<BTreeMap<String, String>, PluginError> {
    let Some(value) = raw else {
        return Ok(existing.clone());
    };
    if value.is_null() {
        return Ok(existing.clone());
    }
    let object = value
        .as_object()
        .ok_or_else(|| PluginError::bad_request("secret_env 必须是对象。"))?;
    let mut merged = BTreeMap::new();
    for (raw_key, item_value) in object {
        let key = validate_env_key(raw_key, "secret_env")?;
        if let Some(allowed) = allowed_keys {
            if !allowed.iter().any(|candidate| candidate == &key) {
                let allowed_text = if allowed.is_empty() {
                    "无".to_string()
                } else {
                    allowed.join(", ")
                };
                return Err(PluginError::bad_request(format!(
                    "secret_env 不允许设置 {key}（厂商只声明了 {allowed_text}）。"
                )));
            }
        }
        let raw_text = item_value.as_str().unwrap_or("").trim();
        if raw_text == SECRET_MASK || raw_text == SECRET_KEEP_SENTINEL {
            if let Some(previous) = existing.get(&key) {
                merged.insert(key, previous.clone());
            }
            continue;
        }
        if !raw_text.is_empty() {
            merged.insert(key, raw_text.to_string());
        }
    }
    Ok(merged)
}

async fn create_machine_account(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Json(payload): Json<CreateMachineAccountPayload>,
) -> Result<(StatusCode, Json<Value>), PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    require_plugin_manage(&state.pool, &caller, "创建构建机 AI 账号").await?;

    let client_agent_id = payload
        .client_agent_id
        .filter(|id| *id > 0)
        .ok_or_else(|| PluginError::bad_request("缺少或无效的 client_agent_id。"))? as i32;
    let agent_exists: Option<i64> = sqlx::query_scalar(
        "SELECT id::bigint FROM public.client_agents_clientagent WHERE id = $1 AND revoked_at IS NULL LIMIT 1",
    )
    .bind(client_agent_id as i64)
    .fetch_optional(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("校验构建机是否存在失败：{error}")))?;
    if agent_exists.is_none() {
        return Err(PluginError::not_found("指定的客户端代理不存在或已吊销。"));
    }

    let provider_key = payload.provider_key.trim().to_string();
    if !is_valid_agent_id(&provider_key) {
        return Err(PluginError::bad_request("无效的 provider_key。"));
    }
    let providers = discover_providers(
        &state.pool,
        &state.http_client,
        &state.host_url,
        &state.internal_token,
    )
    .await;
    let metadata = providers.get(&provider_key).ok_or_else(|| {
        PluginError::with_code(
            StatusCode::BAD_REQUEST,
            "provider_unavailable",
            format!("厂商插件 {provider_key} 未安装或未启用。"),
        )
    })?;

    let allowed_modes: Vec<String> = metadata
        .pointer("/auth/modes")
        .and_then(Value::as_array)
        .map(|items| {
            items
                .iter()
                .filter_map(Value::as_str)
                .map(str::to_string)
                .collect()
        })
        .filter(|items: &Vec<String>| !items.is_empty())
        .unwrap_or_else(|| ALLOWED_AUTH_MODES.iter().map(|s| (*s).to_string()).collect());
    let default_mode = metadata
        .pointer("/auth/default_mode")
        .and_then(Value::as_str)
        .filter(|value| !value.trim().is_empty())
        .unwrap_or(&allowed_modes[0]);
    let auth_mode = if payload.auth_mode.trim().is_empty() {
        default_mode.to_string()
    } else {
        payload.auth_mode.trim().to_string()
    };
    if !allowed_modes.contains(&auth_mode) {
        return Err(PluginError::bad_request(format!(
            "auth_mode 必须是 {} 之一。",
            allowed_modes.join(", ")
        )));
    }

    let egress = payload.egress.trim().to_string();
    if !matches!(egress.as_str(), "direct" | "vpn") {
        return Err(PluginError::bad_request("egress 必须是 direct 或 vpn。"));
    }
    if !(1..=64).contains(&payload.max_concurrency) {
        return Err(PluginError::bad_request(
            "max_concurrency 必须在 1 到 64 之间。",
        ));
    }

    let credentials_map =
        validate_credentials(Some(&payload.credentials), Some(metadata), "credentials")?;
    let allowed_secret_keys: Vec<String> = metadata
        .get("secret_env_keys")
        .and_then(Value::as_array)
        .map(|items| {
            items
                .iter()
                .filter_map(Value::as_str)
                .map(str::to_string)
                .collect()
        })
        .unwrap_or_default();
    let secret_map = merge_secret_env(
        payload.secret_env.as_ref(),
        &BTreeMap::new(),
        Some(&allowed_secret_keys),
    )?;
    let secret_env_encrypted = if secret_map.is_empty() {
        String::new()
    } else {
        let serialized = serde_json::to_string(&secret_map)
            .map_err(|error| PluginError::internal(format!("序列化密钥环境变量失败：{error}")))?;
        encrypt_secret_text(
            &state.http_client,
            &state.host_url,
            &state.internal_token,
            &serialized,
        )
        .await?
    };

    let row = sqlx::query(
        "INSERT INTO public.chat_aimachineaccount
         (client_agent_id, provider_key, auth_mode, credentials, secret_env_encrypted,
          max_concurrency, egress, status, cli_version, checked_at, error, available_models,
          created_at, updated_at)
         VALUES ($1, $2, $3, $4, $5, $6, $7, 'unknown', '', NULL, '', '[]'::jsonb, NOW(), NOW())
         RETURNING id::bigint AS id, client_agent_id, provider_key, auth_mode, credentials,
                   secret_env_encrypted, max_concurrency, egress, status, cli_version,
                   checked_at, error, available_models, created_at, updated_at",
    )
    .bind(client_agent_id)
    .bind(&provider_key)
    .bind(&auth_mode)
    .bind(Value::Object(credentials_map))
    .bind(&secret_env_encrypted)
    .bind(payload.max_concurrency)
    .bind(&egress)
    .fetch_one(&state.pool)
    .await
    .map_err(|error| {
        if let sqlx::Error::Database(database_error) = &error {
            if database_error.code().as_deref() == Some("23505") {
                return PluginError::conflict("conflict", "该构建机已存在该厂商的 AI 账号。");
            }
        }
        PluginError::internal(format!("创建构建机 AI 账号失败：{error}"))
    })?;

    let mut serialized = serialize_machine_account_rows(&state, &[row]).await?;
    Ok((StatusCode::CREATED, Json(serialized.remove(0))))
}

async fn get_machine_account(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(account_id): Path<i64>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    require_plugin_manage(&state.pool, &caller, "查看构建机 AI 账号").await?;

    let row = sqlx::query(
        "SELECT id::bigint AS id, client_agent_id, provider_key, auth_mode, credentials,
                secret_env_encrypted, max_concurrency, egress, status, cli_version,
                checked_at, error, available_models, created_at, updated_at
         FROM public.chat_aimachineaccount
         WHERE id = $1
         LIMIT 1",
    )
    .bind(account_id)
    .fetch_optional(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询构建机 AI 账号失败：{error}")))?
    .ok_or_else(|| PluginError::not_found("构建机 AI 账号不存在。"))?;

    let mut serialized = serialize_machine_account_rows(&state, &[row]).await?;
    Ok(Json(serialized.remove(0)))
}

async fn update_machine_account(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(account_id): Path<i64>,
    Json(payload): Json<Value>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    require_plugin_manage(&state.pool, &caller, "更新构建机 AI 账号").await?;

    let existing = sqlx::query(
        "SELECT id::bigint AS id, provider_key, auth_mode, credentials, secret_env_encrypted,
                max_concurrency, egress
         FROM public.chat_aimachineaccount
         WHERE id = $1
         LIMIT 1",
    )
    .bind(account_id)
    .fetch_optional(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询构建机 AI 账号失败：{error}")))?
    .ok_or_else(|| PluginError::not_found("构建机 AI 账号不存在。"))?;

    let provider_key: String = existing.try_get("provider_key").unwrap_or_default();
    let providers = discover_providers(
        &state.pool,
        &state.http_client,
        &state.host_url,
        &state.internal_token,
    )
    .await;
    let metadata = providers.get(&provider_key);

    let mut auth_mode: String = existing.try_get("auth_mode").unwrap_or_default();
    let mut egress: String = existing.try_get("egress").unwrap_or_default();
    let mut max_concurrency: i32 = existing.try_get("max_concurrency").unwrap_or(2);
    let mut credentials: Value = existing.try_get("credentials").unwrap_or_else(|_| json!({}));
    let mut secret_env_encrypted: String = existing
        .try_get("secret_env_encrypted")
        .unwrap_or_default();

    if let Some(new_mode) = payload.get("auth_mode").and_then(Value::as_str) {
        let cleaned = new_mode.trim();
        let allowed_modes: Vec<String> = metadata
            .and_then(|meta| meta.pointer("/auth/modes"))
            .and_then(Value::as_array)
            .map(|items| {
                items
                    .iter()
                    .filter_map(Value::as_str)
                    .map(str::to_string)
                    .collect()
            })
            .filter(|items: &Vec<String>| !items.is_empty())
            .unwrap_or_else(|| ALLOWED_AUTH_MODES.iter().map(|s| (*s).to_string()).collect());
        if !allowed_modes.iter().any(|item| item == cleaned) {
            return Err(PluginError::bad_request(format!(
                "auth_mode 必须是 {} 之一。",
                allowed_modes.join(", ")
            )));
        }
        auth_mode = cleaned.to_string();
    }
    if let Some(new_egress) = payload.get("egress").and_then(Value::as_str) {
        let cleaned = new_egress.trim();
        if !matches!(cleaned, "direct" | "vpn") {
            return Err(PluginError::bad_request("egress 必须是 direct 或 vpn。"));
        }
        egress = cleaned.to_string();
    }
    if let Some(new_concurrency) = payload.get("max_concurrency") {
        let parsed = new_concurrency
            .as_i64()
            .ok_or_else(|| PluginError::bad_request("max_concurrency 必须是整数。"))? as i32;
        if !(1..=64).contains(&parsed) {
            return Err(PluginError::bad_request(
                "max_concurrency 必须在 1 到 64 之间。",
            ));
        }
        max_concurrency = parsed;
    }
    if let Some(new_credentials) = payload.get("credentials") {
        let validated = validate_credentials(Some(new_credentials), metadata, "credentials")?;
        credentials = Value::Object(validated);
    }
    if let Some(raw_secret_env) = payload.get("secret_env") {
        let existing_secrets = if secret_env_encrypted.trim().is_empty() {
            BTreeMap::new()
        } else {
            let decrypted = decrypt_secret_text(
                &state.http_client,
                &state.host_url,
                &state.internal_token,
                &secret_env_encrypted,
            )
            .await?;
            parse_decrypted_secret_env(&decrypted)?
        };
        let allowed_keys: Option<Vec<String>> = metadata.map(|meta| {
            meta.get("secret_env_keys")
                .and_then(Value::as_array)
                .map(|items| {
                    items
                        .iter()
                        .filter_map(Value::as_str)
                        .map(str::to_string)
                        .collect()
                })
                .unwrap_or_default()
        });
        let merged = merge_secret_env(
            Some(raw_secret_env),
            &existing_secrets,
            allowed_keys.as_deref(),
        )?;
        secret_env_encrypted = if merged.is_empty() {
            String::new()
        } else {
            let serialized = serde_json::to_string(&merged).map_err(|error| {
                PluginError::internal(format!("序列化密钥环境变量失败：{error}"))
            })?;
            encrypt_secret_text(
                &state.http_client,
                &state.host_url,
                &state.internal_token,
                &serialized,
            )
            .await?
        };
    }

    let updated = sqlx::query(
        "UPDATE public.chat_aimachineaccount
         SET auth_mode = $2,
             credentials = $3,
             secret_env_encrypted = $4,
             max_concurrency = $5,
             egress = $6,
             updated_at = NOW()
         WHERE id = $1
         RETURNING id::bigint AS id, client_agent_id, provider_key, auth_mode, credentials,
                   secret_env_encrypted, max_concurrency, egress, status, cli_version,
                   checked_at, error, available_models, created_at, updated_at",
    )
    .bind(account_id)
    .bind(&auth_mode)
    .bind(&credentials)
    .bind(&secret_env_encrypted)
    .bind(max_concurrency)
    .bind(&egress)
    .fetch_one(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("更新构建机 AI 账号失败：{error}")))?;

    let mut serialized = serialize_machine_account_rows(&state, &[updated]).await?;
    Ok(Json(serialized.remove(0)))
}

async fn delete_machine_account(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(account_id): Path<i64>,
) -> Result<StatusCode, PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    require_plugin_manage(&state.pool, &caller, "删除构建机 AI 账号").await?;

    let result = sqlx::query("DELETE FROM public.chat_aimachineaccount WHERE id = $1")
        .bind(account_id)
        .execute(&state.pool)
        .await
        .map_err(|error| PluginError::internal(format!("删除构建机 AI 账号失败：{error}")))?;
    if result.rows_affected() == 0 {
        return Err(PluginError::not_found("构建机 AI 账号不存在。"));
    }
    Ok(StatusCode::NO_CONTENT)
}

async fn check_machine_account(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(account_id): Path<i64>,
    payload: Option<Json<Value>>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    require_plugin_manage(&state.pool, &caller, "检测构建机 AI 账号").await?;
    let account = load_machine_account_by_id(&state.pool, account_id)
        .await?
        .ok_or_else(|| PluginError::not_found("构建机 AI 账号不存在。"))?;
    let executable = payload
        .as_ref()
        .and_then(|body| body.0.get("executable"))
        .and_then(Value::as_str)
        .unwrap_or("");
    let result = run_account_check(&state, &account, executable).await?;
    Ok(Json(result))
}

async fn list_machine_account_models(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(account_id): Path<i64>,
    payload: Option<Json<Value>>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    require_plugin_manage(&state.pool, &caller, "获取构建机可用模型列表").await?;
    let account = load_machine_account_by_id(&state.pool, account_id)
        .await?
        .ok_or_else(|| PluginError::not_found("构建机 AI 账号不存在。"))?;
    let executable = payload
        .as_ref()
        .and_then(|body| body.0.get("executable"))
        .and_then(Value::as_str)
        .unwrap_or("");
    let result = run_account_list_models(&state, &account, executable).await?;
    Ok(Json(result))
}

async fn check_agent_for_caller(
    state: &AiPluginState,
    caller: &CallerUser,
    payload: &Value,
) -> Result<Value, PluginError> {
    let agent_id = payload
        .get("agent_id")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    if agent_id.is_empty() {
        return Err(PluginError::bad_request("agent_id 不能为空。"));
    }
    let project_id = payload.get("project_id").and_then(|value| {
        value
            .as_i64()
            .or_else(|| value.as_str().and_then(|text| text.trim().parse::<i64>().ok()))
    });
    let global_config = load_global_ai_config(&state.pool).await?;
    let providers = discover_providers(
        &state.pool,
        &state.http_client,
        &state.host_url,
        &state.internal_token,
    )
    .await;

    let (resolved_agent, project_config) = if let Some(target_project_id) = project_id {
        let _ =
            require_project_action(&state.pool, caller, target_project_id, crate::auth::ACTION_AGENT_RUN)
                .await?;
        let config = load_project_ai_config(&state.pool, target_project_id).await?;
        let agent = resolve_project_agent(&global_config, &config, &agent_id, &providers)
            .map_err(|error| PluginError::not_found(error.message))?;
        (agent, Some(config))
    } else {
        require_plugin_manage(&state.pool, caller, "检测全局 Agent").await?;
        let agent = resolve_global_agent(&global_config, &agent_id, &providers)?;
        (agent, None)
    };

    if !resolved_agent.provider_enabled || !resolved_agent.available {
        return Ok(json!({
            "ok": false,
            "version": "",
            "error": resolved_agent.unavailable_reason
        }));
    }

    let client_agent_id = match payload.get("client_agent_id") {
        None | Some(Value::Null) => None,
        Some(Value::String(text)) if text.trim().is_empty() => None,
        Some(other) => {
            let parsed = other
                .as_i64()
                .or_else(|| other.as_str().and_then(|text| text.trim().parse::<i64>().ok()))
                .ok_or_else(|| PluginError::bad_request("无效的 client_agent_id。"))?;
            Some(parsed as i32)
        }
    };

    let account: Option<MachineAccountRecord> = if let Some(target_client_id) = client_agent_id {
        let found = load_machine_account_by_agent_provider(
            &state.pool,
            target_client_id,
            &resolved_agent.provider_key,
        )
        .await?;
        if found.is_none() {
            return Ok(json!({
                "ok": false,
                "version": "",
                "error": format!(
                    "构建机 #{target_client_id} 未配置厂商 {} 的 AI 账号。",
                    resolved_agent.provider_key
                )
            }));
        }
        found
    } else if let Some(config) = project_config.as_ref() {
        let candidates = eligible_pool_agents(state, config, &resolved_agent.provider_key).await?;
        candidates.into_iter().next()
    } else {
        None
    };

    let Some(target_account) = account else {
        return Ok(json!({
            "ok": false,
            "version": "",
            "error": "请指定已配置该厂商账号的构建机（client_agent_id）。"
        }));
    };
    run_account_check(state, &target_account, &resolved_agent.executable).await
}

async fn check_agent(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Json(payload): Json<Value>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    let result = check_agent_for_caller(&state, &caller, &payload).await?;
    Ok(Json(result))
}

async fn list_agent_models_for_caller(
    state: &AiPluginState,
    caller: &CallerUser,
    payload: &Value,
) -> Result<Value, PluginError> {
    let mut provider_key = payload
        .get("provider")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    let mut resolved_executable = payload
        .get("executable")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    let agent_id = payload
        .get("agent_id")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    let project_id = payload.get("project_id").and_then(|value| {
        value
            .as_i64()
            .or_else(|| value.as_str().and_then(|text| text.trim().parse::<i64>().ok()))
    });

    let global_config = load_global_ai_config(&state.pool).await?;
    let providers = discover_providers(
        &state.pool,
        &state.http_client,
        &state.host_url,
        &state.internal_token,
    )
    .await;

    let project_config = if let Some(target_project_id) = project_id {
        let _ =
            require_project_action(&state.pool, caller, target_project_id, ACTION_AGENT_CHAT)
                .await?;
        let config = load_project_ai_config(&state.pool, target_project_id).await?;
        let agent = resolve_project_agent(&global_config, &config, &agent_id, &providers)
            .map_err(|error| PluginError::bad_request(error.message))?;
        if provider_key.is_empty() {
            provider_key = agent.provider_key;
        }
        if resolved_executable.is_empty() {
            resolved_executable = agent.executable;
        }
        Some(config)
    } else {
        require_plugin_manage(&state.pool, caller, "获取全局 Agent 模型列表").await?;
        if !agent_id.is_empty() {
            let agent = resolve_global_agent(&global_config, &agent_id, &providers)
                .map_err(|error| PluginError::bad_request(error.message))?;
            if provider_key.is_empty() {
                provider_key = agent.provider_key;
            }
            if resolved_executable.is_empty() {
                resolved_executable = agent.executable;
            }
        }
        None
    };

    if provider_key.is_empty() {
        return Ok(json!({
            "models": [],
            "source": "none",
            "error": "缺少厂商标识 provider。"
        }));
    }

    let client_agent_id = match payload.get("client_agent_id") {
        None | Some(Value::Null) => None,
        Some(Value::String(text)) if text.trim().is_empty() => None,
        Some(other) => {
            let parsed = other
                .as_i64()
                .or_else(|| other.as_str().and_then(|text| text.trim().parse::<i64>().ok()))
                .ok_or_else(|| PluginError::bad_request("无效的 client_agent_id。"))?;
            Some(parsed as i32)
        }
    };

    let account = if let Some(target_client_id) = client_agent_id {
        load_machine_account_by_agent_provider(&state.pool, target_client_id, &provider_key).await?
    } else if let Some(config) = project_config.as_ref() {
        eligible_pool_agents(state, config, &provider_key)
            .await?
            .into_iter()
            .next()
    } else {
        None
    };

    let Some(target_account) = account else {
        return Ok(json!({
            "models": [],
            "source": "none",
            "error": "请指定已配置该厂商账号的构建机（client_agent_id）。"
        }));
    };
    run_account_list_models(state, &target_account, &resolved_executable).await
}

async fn list_agent_models(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Json(payload): Json<Value>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    let result = list_agent_models_for_caller(&state, &caller, &payload).await?;
    Ok(Json(result))
}

struct ResolvedAuthTarget {
    client_agent_id: i32,
    provider_key: String,
    plugin_id: String,
    metadata: Value,
    executable: String,
    account: Option<MachineAccountRecord>,
}

async fn resolve_auth_target(
    state: &AiPluginState,
    payload: &Value,
) -> Result<ResolvedAuthTarget, PluginError> {
    let client_agent_id = payload
        .get("client_agent_id")
        .and_then(|value| {
            value
                .as_i64()
                .or_else(|| value.as_str().and_then(|text| text.trim().parse::<i64>().ok()))
        })
        .filter(|id| *id > 0)
        .ok_or_else(|| PluginError::bad_request("必须指定目标构建机 client_agent_id。"))?
        as i32;
    let mut provider_key = payload
        .get("provider")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    let agent_id = payload
        .get("agent_id")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();

    let providers = discover_providers(
        &state.pool,
        &state.http_client,
        &state.host_url,
        &state.internal_token,
    )
    .await;
    let mut executable = String::new();
    if !agent_id.is_empty() {
        let global_config = load_global_ai_config(&state.pool).await?;
        let agent = resolve_global_agent(&global_config, &agent_id, &providers)?;
        if provider_key.is_empty() {
            provider_key = agent.provider_key;
        }
        executable = agent.executable;
    }
    if provider_key.is_empty() {
        return Err(PluginError::bad_request("缺少厂商标识 provider。"));
    }
    let metadata = providers
        .get(&provider_key)
        .cloned()
        .ok_or_else(|| {
            PluginError::service_unavailable(
                "provider_unavailable",
                format!("厂商插件 {provider_key} 未安装或未启用。"),
            )
        })?;
    if executable.is_empty() {
        executable = metadata
            .get("default_executable")
            .and_then(Value::as_str)
            .filter(|value| !value.trim().is_empty())
            .unwrap_or(&provider_key)
            .to_string();
    }
    let plugin_id = resolve_provider_plugin_id(&state.pool, &provider_key).await;
    let account =
        load_machine_account_by_agent_provider(&state.pool, client_agent_id, &provider_key).await?;
    Ok(ResolvedAuthTarget {
        client_agent_id,
        provider_key,
        plugin_id,
        metadata,
        executable,
        account,
    })
}

async fn auth_status(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Json(payload): Json<Value>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    require_plugin_manage(&state.pool, &caller, "查询登录状态").await?;

    let target = resolve_auth_target(&state, &payload).await?;
    let env = if let Some(account) = target.account.as_ref() {
        resolve_account_env(&state, account).await?
    } else {
        BTreeMap::new()
    };
    let vpn_info = if target
        .account
        .as_ref()
        .is_some_and(|account| account.egress == "vpn")
    {
        fetch_vpn_status(
            &state.http_client,
            &state.host_url,
            &state.internal_token,
            target.client_agent_id,
        )
        .await
    } else {
        None
    };

    let mut result = probe_machine_auth_status(
        &state,
        &target.plugin_id,
        &target.provider_key,
        &target.metadata,
        &target.executable,
        target.client_agent_id,
        &env,
    )
    .await;
    if let Some(map) = result.as_object_mut() {
        map.insert("client_agent_id".to_string(), json!(target.client_agent_id));
        map.insert("provider".to_string(), json!(target.provider_key));
        map.insert(
            "home_dir".to_string(),
            json!(format!("~/.tasknexus/ai-auth/{}", target.provider_key)),
        );
        if let Some(vpn) = vpn_info {
            map.insert("vpn".to_string(), vpn);
        }
    }
    Ok(Json(result))
}

async fn auth_logout(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Json(payload): Json<Value>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    require_plugin_manage(&state.pool, &caller, "退出登录").await?;

    let target = resolve_auth_target(&state, &payload).await?;
    let Some(argv) = invoke_provider_auth_logout_command(
        &state.http_client,
        &state.host_url,
        &state.internal_token,
        &target.plugin_id,
        &target.provider_key,
        &target.metadata,
        &target.executable,
    )
    .await
    else {
        return Err(PluginError::bad_request("该厂商插件暂不支持退出登录命令。"));
    };
    let env = if let Some(account) = target.account.as_ref() {
        resolve_account_env(&state, account).await?
    } else {
        BTreeMap::new()
    };
    let output = run_agent_check_command(
        &state.pool,
        &state.http_client,
        &state.host_url,
        &state.internal_token,
        &state.agent_logs_dir,
        target.client_agent_id,
        &target.provider_key,
        &argv,
        "provider_auth",
        &env,
        20,
    )
    .await?;

    if output.ok {
        if let Some(account) = target.account.as_ref() {
            let _ = sqlx::query(
                "UPDATE public.chat_aimachineaccount
                 SET status = 'unknown', error = '', updated_at = NOW()
                 WHERE id = $1",
            )
            .bind(account.id)
            .execute(&state.pool)
            .await;
        }
    }
    let message = strip_ansi(&output.stdout).trim().to_string();
    let error = if output.ok {
        String::new()
    } else {
        let raw_error = if !output.stderr.trim().is_empty() {
            strip_ansi(&output.stderr)
        } else {
            strip_ansi(&output.error)
        };
        let cleaned = raw_error.trim().to_string();
        if cleaned.is_empty() {
            "退出登录失败。".to_string()
        } else {
            cleaned
        }
    };
    Ok(Json(json!({
        "ok": output.ok,
        "message": message,
        "error": error
    })))
}

async fn auth_login_start(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Json(payload): Json<Value>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    require_plugin_manage(&state.pool, &caller, "发起远程终端登录").await?;

    let target = resolve_auth_target(&state, &payload).await?;
    let vpn_info = if target
        .account
        .as_ref()
        .is_some_and(|account| account.egress == "vpn")
    {
        check_vpn_healthy(
            &state.http_client,
            &state.host_url,
            &state.internal_token,
            target.client_agent_id,
        )
        .await?;
        fetch_vpn_status(
            &state.http_client,
            &state.host_url,
            &state.internal_token,
            target.client_agent_id,
        )
        .await
    } else {
        None
    };

    let now = Utc::now();
    {
        let mut sessions = state.auth_sessions.write().await;
        sessions.retain(|_, record| {
            (now - record.created_at).num_seconds() < AUTH_SESSION_TTL_SECONDS
        });
        let has_conflict = sessions.values().any(|record| {
            record.client_agent_id == target.client_agent_id
                && record.provider_key == target.provider_key
                && record.status == "running"
        });
        if has_conflict {
            return Err(PluginError::conflict(
                "conflict",
                "该构建机当前已有正在进行的同厂商登录会话，请等待结束或先取消。",
            ));
        }
    }

    let login_options = payload
        .get("login_options")
        .filter(|value| value.is_object())
        .cloned()
        .unwrap_or_else(|| json!({}));
    let command_spec = invoke_provider_auth_login_command(
        &state.http_client,
        &state.host_url,
        &state.internal_token,
        &target.plugin_id,
        &target.provider_key,
        &target.metadata,
        &target.executable,
        &login_options,
    )
    .await?;

    let mut merged_env = if let Some(account) = target.account.as_ref() {
        resolve_account_env(&state, account).await?
    } else {
        BTreeMap::new()
    };
    merged_env.remove("BROWSER");
    for (key, value) in command_spec.env {
        if key != "BROWSER" {
            merged_env.insert(key, value);
        }
    }

    let session_id = format!("auth-{}", &Uuid::now_v7().simple().to_string()[..20]);
    let home_dir = format!("~/.tasknexus/ai-auth/{}", target.provider_key);
    let rpc_result = invoke_auth_session_rpc(
        &state.http_client,
        &state.host_url,
        &state.internal_token,
        target.client_agent_id,
        "start",
        &json!({
            "session_id": session_id,
            "provider_key": target.provider_key,
            "command": {
                "argv": command_spec.argv,
                "home": home_dir,
                "provider_key": target.provider_key,
                "env": merged_env,
                "timeout_seconds": AUTH_SESSION_DEFAULT_TIMEOUT_SECONDS,
                "use_pty": command_spec.use_pty
            }
        }),
    )
    .await?;

    let initial_status = rpc_result
        .get("status")
        .and_then(Value::as_str)
        .filter(|value| !value.trim().is_empty())
        .unwrap_or("running")
        .to_string();

    {
        let mut sessions = state.auth_sessions.write().await;
        sessions.insert(
            session_id.clone(),
            AuthLoginSessionRecord {
                session_id: session_id.clone(),
                user_id: caller.id,
                client_agent_id: target.client_agent_id,
                provider_key: target.provider_key.clone(),
                plugin_id: target.plugin_id,
                executable: target.executable,
                flow: command_spec.flow.clone(),
                output_text: String::new(),
                agent_offset: 0,
                status: initial_status.clone(),
                created_at: Utc::now(),
            },
        );
    }

    let mut response = json!({
        "session_id": session_id,
        "client_agent_id": target.client_agent_id,
        "provider": target.provider_key,
        "flow": command_spec.flow,
        "status": initial_status,
        "home_dir": home_dir
    });
    if let Some(vpn) = vpn_info {
        response["vpn"] = vpn;
    }
    Ok(Json(response))
}

async fn load_owned_auth_session(
    state: &AiPluginState,
    caller: &CallerUser,
    session_id: &str,
) -> Result<AuthLoginSessionRecord, PluginError> {
    let clean_id = session_id.trim();
    if clean_id.is_empty() {
        return Err(PluginError::bad_request("session_id 不能为空。"));
    }
    let sessions = state.auth_sessions.read().await;
    let record = sessions
        .get(clean_id)
        .cloned()
        .ok_or_else(|| PluginError::not_found("登录会话不存在或已过期。"))?;
    if (Utc::now() - record.created_at).num_seconds() >= AUTH_SESSION_TTL_SECONDS {
        return Err(PluginError::not_found("登录会话不存在或已过期。"));
    }
    if record.user_id != caller.id {
        return Err(PluginError::forbidden("无权访问该登录会话。"));
    }
    Ok(record)
}

#[derive(Deserialize)]
struct AuthLoginPollQuery {
    offset: Option<String>,
}

fn normalize_auth_session_status(raw_status: &str, return_code: Option<i32>) -> String {
    match raw_status.trim().to_ascii_lowercase().as_str() {
        "succeeded" | "success" => "succeeded".to_string(),
        "failed" | "error" => "failed".to_string(),
        "cancelled" | "canceled" => "cancelled".to_string(),
        "timeout" | "timed_out" => "timeout".to_string(),
        "completed" | "exited" | "finished" => {
            if return_code == Some(0) {
                "succeeded".to_string()
            } else {
                "failed".to_string()
            }
        }
        "running" | "started" => "running".to_string(),
        _ => {
            if let Some(code) = return_code {
                if code == 0 {
                    "succeeded".to_string()
                } else {
                    "failed".to_string()
                }
            } else {
                "failed".to_string()
            }
        }
    }
}

async fn auth_login_poll(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(session_id): Path<String>,
    Query(query): Query<AuthLoginPollQuery>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    require_plugin_manage(&state.pool, &caller, "查询登录会话状态").await?;

    let client_offset = match query
        .offset
        .as_deref()
        .map(str::trim)
        .filter(|value| !value.is_empty())
    {
        Some(raw) => raw
            .parse::<usize>()
            .map_err(|_| PluginError::bad_request("offset 必须是非负整数。"))?,
        None => 0,
    };

    let mut session = load_owned_auth_session(&state, &caller, &session_id).await?;
    let snapshot = invoke_auth_session_rpc(
        &state.http_client,
        &state.host_url,
        &state.internal_token,
        session.client_agent_id,
        "poll",
        &json!({
            "session_id": session.session_id,
            "after_seq": session.agent_offset,
            "offset": session.agent_offset
        }),
    )
    .await?;

    if snapshot.get("found").and_then(Value::as_bool) == Some(false)
        || snapshot.get("status").and_then(Value::as_str) == Some("not_found")
    {
        let mut sessions = state.auth_sessions.write().await;
        sessions.remove(&session.session_id);
        return Err(PluginError::not_found("登录会话不存在或已过期。"));
    }

    let new_chunk = snapshot
        .get("output_chunk")
        .and_then(Value::as_str)
        .unwrap_or("");
    let next_agent_offset = snapshot
        .get("next_seq")
        .or_else(|| snapshot.get("next_offset"))
        .and_then(Value::as_u64)
        .map(|value| value as usize)
        .unwrap_or(session.agent_offset);

    let mut full_output = session.output_text.clone();
    full_output.push_str(new_chunk);
    if full_output.len() > AUTH_SESSION_MAX_OUTPUT_CHARS {
        let trim_start = full_output
            .char_indices()
            .rev()
            .take(AUTH_SESSION_MAX_OUTPUT_CHARS)
            .last()
            .map(|(index, _)| index)
            .unwrap_or(0);
        full_output.drain(..trim_start);
    }

    let return_code = snapshot
        .get("return_code")
        .and_then(Value::as_i64)
        .map(|code| code as i32);
    let raw_status = snapshot
        .get("status")
        .and_then(Value::as_str)
        .unwrap_or("failed");
    let session_status = normalize_auth_session_status(raw_status, return_code);
    let error_text = snapshot
        .get("error")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();

    session.output_text = full_output.clone();
    session.agent_offset = next_agent_offset;
    session.status = session_status.clone();
    {
        let mut sessions = state.auth_sessions.write().await;
        sessions.insert(session.session_id.clone(), session.clone());
    }

    let cleaned_output = strip_ansi(&full_output);
    let cleaned_chars: Vec<char> = cleaned_output.chars().collect();
    let client_chunk: String = if client_offset < cleaned_chars.len() {
        cleaned_chars[client_offset..].iter().collect()
    } else {
        String::new()
    };

    let mut hints = extract_generic_auth_hints(&cleaned_output);
    if let Some(custom) = invoke_provider_parse_auth_output(
        &state.http_client,
        &state.host_url,
        &state.internal_token,
        &session.plugin_id,
        &session.provider_key,
        &cleaned_output,
    )
    .await
    {
        if let (Some(hints_map), Some(custom_map)) = (hints.as_object_mut(), custom.as_object()) {
            if let Some(url) = custom_map
                .get("auth_url")
                .and_then(Value::as_str)
                .filter(|value| !value.is_empty())
            {
                hints_map.insert("auth_url".to_string(), Value::String(url.to_string()));
            }
            if let Some(code) = custom_map
                .get("user_code")
                .and_then(Value::as_str)
                .filter(|value| !value.is_empty())
            {
                hints_map.insert("user_code".to_string(), Value::String(code.to_string()));
            }
            if let Some(needs_input) = custom_map.get("needs_input").and_then(Value::as_bool) {
                hints_map.insert("needs_input".to_string(), Value::Bool(needs_input));
            }
            if let Some(prompt_text) = custom_map
                .get("input_prompt")
                .and_then(Value::as_str)
                .filter(|value| !value.is_empty())
            {
                hints_map.insert(
                    "input_prompt".to_string(),
                    Value::String(prompt_text.to_string()),
                );
            }
            if let Some(hint_text) = custom_map
                .get("hint")
                .and_then(Value::as_str)
                .filter(|value| !value.is_empty())
            {
                hints_map.insert("hint".to_string(), Value::String(hint_text.to_string()));
            }
        }
    }

    let safe_auth_url = sanitize_auth_url(
        hints
            .get("auth_url")
            .and_then(Value::as_str)
            .unwrap_or(""),
    );
    let mut response = json!({
        "session_id": session.session_id,
        "client_agent_id": session.client_agent_id,
        "provider": session.provider_key,
        "flow": session.flow,
        "status": session_status,
        "return_code": return_code,
        "error": error_text,
        "output_chunk": client_chunk,
        "next_offset": cleaned_chars.len(),
        "auth_url": safe_auth_url,
        "user_code": hints.get("user_code").and_then(Value::as_str).unwrap_or(""),
        "needs_input": hints.get("needs_input").and_then(Value::as_bool).unwrap_or(false),
        "input_prompt": hints.get("input_prompt").and_then(Value::as_str).unwrap_or(""),
        "hint": hints.get("hint").and_then(Value::as_str).unwrap_or("")
    });

    if session_status == "succeeded" {
        let providers = discover_providers(
            &state.pool,
            &state.http_client,
            &state.host_url,
            &state.internal_token,
        )
        .await;
        if let Some(metadata) = providers.get(&session.provider_key) {
            let account = load_machine_account_by_agent_provider(
                &state.pool,
                session.client_agent_id,
                &session.provider_key,
            )
            .await?;
            let env = if let Some(acc) = account.as_ref() {
                resolve_account_env(&state, acc).await?
            } else {
                BTreeMap::new()
            };
            let auth_status_payload = probe_machine_auth_status(
                &state,
                &session.plugin_id,
                &session.provider_key,
                metadata,
                &session.executable,
                session.client_agent_id,
                &env,
            )
            .await;
            let logged_in = auth_status_payload
                .pointer("/cli_login/logged_in")
                .and_then(Value::as_bool)
                .unwrap_or(false);
            if logged_in {
                if let Some(acc) = account.as_ref() {
                    let _ = sqlx::query(
                        "UPDATE public.chat_aimachineaccount
                         SET status = 'ready', error = '', checked_at = NOW(), updated_at = NOW()
                         WHERE id = $1",
                    )
                    .bind(acc.id)
                    .execute(&state.pool)
                    .await;
                }
            }
            response["auth_status"] = auth_status_payload;
        }
    }

    Ok(Json(response))
}

async fn auth_login_input(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(session_id): Path<String>,
    Json(payload): Json<Value>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    require_plugin_manage(&state.pool, &caller, "提交登录输入").await?;

    let session = load_owned_auth_session(&state, &caller, &session_id).await?;
    let data = payload
        .get("data")
        .and_then(Value::as_str)
        .ok_or_else(|| PluginError::bad_request("缺少 data 字段。"))?;
    if data.contains('\0') {
        return Err(PluginError::bad_request("输入内容不合法。"));
    }
    if data.len() > AUTH_SESSION_MAX_INPUT_BYTES {
        return Err(PluginError::bad_request(format!(
            "输入内容不能超过 {AUTH_SESSION_MAX_INPUT_BYTES} 字节。"
        )));
    }
    let result = invoke_auth_session_rpc(
        &state.http_client,
        &state.host_url,
        &state.internal_token,
        session.client_agent_id,
        "input",
        &json!({
            "session_id": session.session_id,
            "input": data,
            "data": data
        }),
    )
    .await?;
    Ok(Json(result))
}

async fn auth_login_cancel(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(session_id): Path<String>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    require_plugin_manage(&state.pool, &caller, "取消登录会话").await?;

    let session = load_owned_auth_session(&state, &caller, &session_id).await?;
    let _ = invoke_auth_session_rpc(
        &state.http_client,
        &state.host_url,
        &state.internal_token,
        session.client_agent_id,
        "cancel",
        &json!({ "session_id": session.session_id }),
    )
    .await?;
    {
        let mut sessions = state.auth_sessions.write().await;
        if let Some(entry) = sessions.get_mut(&session.session_id) {
            entry.status = "cancelled".to_string();
        }
    }
    Ok(Json(json!({ "cancelled": true })))
}

async fn load_active_run_map(
    pool: &PgPool,
    session_ids: &[i64],
) -> Result<HashMap<i64, i64>, PluginError> {
    if session_ids.is_empty() {
        return Ok(HashMap::new());
    }
    let rows = sqlx::query(
        "SELECT session_id::bigint AS session_id, id::bigint AS run_id
         FROM public.chat_agentrun
         WHERE session_id = ANY($1) AND status IN ('queued', 'running')
         ORDER BY id ASC",
    )
    .bind(session_ids)
    .fetch_all(pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询会话活跃运行记录失败：{error}")))?;

    let mut active = HashMap::new();
    for row in rows {
        let session_id: i64 = row.try_get("session_id").unwrap_or_default();
        let run_id: i64 = row.try_get("run_id").unwrap_or_default();
        active.insert(session_id, run_id);
    }
    Ok(active)
}

async fn list_sessions_for_user(
    pool: &PgPool,
    user_id: i64,
    source_filter: Option<&str>,
    raw_project_id: Option<&str>,
) -> Result<Vec<Value>, PluginError> {
    let project_id = match raw_project_id.map(str::trim).filter(|value| !value.is_empty()) {
        Some(raw) => Some(
            raw.parse::<i32>()
                .map_err(|_| PluginError::bad_request("无效的 project_id。"))?,
        ),
        None => None,
    };

    let rows = sqlx::query(
        "SELECT id::bigint AS id, project_id, agent_id, provider, client_agent_id,
                title, source, model, native_session_id, legacy, external_session_key,
                context_attachments, knowledge_dataset_ids, created_at, updated_at
         FROM public.chat_chatsession
         WHERE user_id = $1
           AND ($2::text IS NULL OR source = $2)
           AND ($3::int4 IS NULL OR project_id = $3)
         ORDER BY updated_at DESC, id DESC",
    )
    .bind(user_id)
    .bind(source_filter)
    .bind(project_id)
    .fetch_all(pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询对话会话列表失败：{error}")))?;

    let session_ids: Vec<i64> = rows
        .iter()
        .map(|row| row.try_get::<i64, _>("id").unwrap_or_default())
        .collect();
    let active_map = load_active_run_map(pool, &session_ids).await?;

    let items: Vec<Value> = rows
        .iter()
        .map(|row| {
            let id: i64 = row.try_get("id").unwrap_or_default();
            serialize_session_row(row, active_map.get(&id).copied())
        })
        .collect();
    Ok(items)
}

async fn list_chat_sessions(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Query(query): Query<OptionalProjectQuery>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    let items = list_sessions_for_user(
        &state.pool,
        caller.id,
        Some("web"),
        query.project_id.as_deref(),
    )
    .await?;
    Ok(Json(Value::Array(items)))
}

async fn list_public_sessions(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Query(query): Query<OptionalProjectQuery>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_pat_caller(&state.pool, &state.internal_token, &headers).await?;
    let items =
        list_sessions_for_user(&state.pool, caller.id, None, query.project_id.as_deref()).await?;
    Ok(Json(Value::Array(items)))
}

#[derive(Deserialize)]
struct CreateSessionPayload {
    #[serde(default, deserialize_with = "deserialize_optional_i64")]
    project_id: Option<i64>,
    #[serde(default)]
    agent_id: String,
    #[serde(default)]
    provider: String,
    #[serde(default)]
    model: String,
    #[serde(default)]
    title: String,
    #[serde(default)]
    source: String,
    #[serde(default)]
    external_session_key: String,
    #[serde(default)]
    knowledge_dataset_ids: Value,
    #[serde(default)]
    context_attachments: Value,
}

async fn create_chat_session(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Json(payload): Json<CreateSessionPayload>,
) -> Result<(StatusCode, Json<Value>), PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    let mut agent_id = payload.agent_id.trim().to_string();
    let mut provider = payload.provider.trim().to_string();
    let mut model = payload.model.trim().to_string();

    if let Some(project_id) = payload.project_id {
        let _ = require_project_action(&state.pool, &caller, project_id, ACTION_AGENT_CHAT).await?;
        let global_config = load_global_ai_config(&state.pool).await?;
        let project_config = load_project_ai_config(&state.pool, project_id).await?;
        let providers = discover_providers(
            &state.pool,
            &state.http_client,
            &state.host_url,
            &state.internal_token,
        )
        .await;
        let agents = resolve_project_agent_list(&global_config, &project_config, &providers);
        if agent_id.is_empty() {
            agent_id = resolve_project_default_agent_id(&project_config, &agents);
        }
        if let Some(resolved) = agents
            .iter()
            .find(|item| item.get("id").and_then(Value::as_str) == Some(agent_id.as_str()))
        {
            if provider.is_empty() {
                provider = resolved
                    .get("provider")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string();
            }
            if model.is_empty() {
                model = resolved
                    .get("default_model")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string();
            }
        }
    }

    let title = if payload.title.trim().is_empty() {
        "New Chat".to_string()
    } else {
        payload.title.trim().chars().take(255).collect()
    };
    let source = if payload.source.trim().is_empty() {
        "web".to_string()
    } else {
        payload.source.trim().to_string()
    };
    let knowledge_dataset_ids = if payload.knowledge_dataset_ids.is_array() {
        payload.knowledge_dataset_ids
    } else {
        json!([])
    };
    let context_attachments = if payload.context_attachments.is_object() {
        payload.context_attachments
    } else {
        json!({})
    };

    let row = sqlx::query(
        "INSERT INTO public.chat_chatsession
         (user_id, project_id, agent_id, provider, client_agent_id, legacy, model,
          native_session_id, working_dir, home_dir, external_session_key,
          knowledge_dataset_ids, context_attachments, source, title, created_at, updated_at)
         VALUES ($1, $2, $3, $4, NULL, false, $5, '', '', '', $6, $7, $8, $9, $10, NOW(), NOW())
         RETURNING id::bigint AS id, project_id, agent_id, provider, client_agent_id,
                   title, source, model, native_session_id, legacy, external_session_key,
                   context_attachments, knowledge_dataset_ids, created_at, updated_at",
    )
    .bind(caller.id)
    .bind(payload.project_id.map(|value| value as i32))
    .bind(&agent_id)
    .bind(&provider)
    .bind(if model.is_empty() { None } else { Some(model) })
    .bind(payload.external_session_key.trim())
    .bind(&knowledge_dataset_ids)
    .bind(&context_attachments)
    .bind(&source)
    .bind(&title)
    .fetch_one(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("创建对话会话失败：{error}")))?;

    Ok((StatusCode::CREATED, Json(serialize_session_row(&row, None))))
}

async fn load_owned_session(
    pool: &PgPool,
    user_id: i64,
    session_id: i64,
    source_filter: Option<&str>,
) -> Result<sqlx::postgres::PgRow, PluginError> {
    sqlx::query(
        "SELECT id::bigint AS id, project_id, agent_id, provider, client_agent_id,
                title, source, model, native_session_id, legacy, external_session_key,
                context_attachments, knowledge_dataset_ids, created_at, updated_at
         FROM public.chat_chatsession
         WHERE id = $1 AND user_id = $2
           AND ($3::text IS NULL OR source = $3)
         LIMIT 1",
    )
    .bind(session_id)
    .bind(user_id)
    .bind(source_filter)
    .fetch_optional(pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询对话会话失败：{error}")))?
    .ok_or_else(|| PluginError::not_found("对话会话不存在。"))
}

async fn get_chat_session(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(session_id): Path<i64>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    let row = load_owned_session(&state.pool, caller.id, session_id, Some("web")).await?;
    let active = load_active_run_map(&state.pool, &[session_id]).await?;
    Ok(Json(serialize_session_row(
        &row,
        active.get(&session_id).copied(),
    )))
}

async fn get_public_session(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(session_id): Path<i64>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_pat_caller(&state.pool, &state.internal_token, &headers).await?;
    let row = load_owned_session(&state.pool, caller.id, session_id, None).await?;
    let active = load_active_run_map(&state.pool, &[session_id]).await?;
    let mut payload = serialize_session_row(&row, active.get(&session_id).copied());
    let message_rows = sqlx::query(
        "SELECT id::bigint AS id, role, content, metadata, created_at
         FROM public.chat_chatmessage
         WHERE session_id = $1
         ORDER BY created_at ASC, id ASC",
    )
    .bind(session_id)
    .fetch_all(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询会话消息失败：{error}")))?;
    let messages: Vec<Value> = message_rows.iter().map(serialize_message_row).collect();
    if let Some(object) = payload.as_object_mut() {
        object.insert("messages".to_string(), Value::Array(messages));
    }
    Ok(Json(payload))
}

async fn list_session_messages(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(session_id): Path<i64>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    let _ = load_owned_session(&state.pool, caller.id, session_id, Some("web")).await?;
    let rows = sqlx::query(
        "SELECT id::bigint AS id, role, content, metadata, created_at
         FROM public.chat_chatmessage
         WHERE session_id = $1
         ORDER BY created_at ASC, id ASC",
    )
    .bind(session_id)
    .fetch_all(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询会话消息失败：{error}")))?;
    let items: Vec<Value> = rows.iter().map(serialize_message_row).collect();
    Ok(Json(Value::Array(items)))
}

async fn rename_session(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(session_id): Path<i64>,
    Json(payload): Json<Value>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    let _ = load_owned_session(&state.pool, caller.id, session_id, Some("web")).await?;
    let title = payload
        .get("title")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    if title.is_empty() {
        return Err(PluginError::bad_request("标题不能为空。"));
    }
    let truncated: String = title.chars().take(255).collect();
    let updated = sqlx::query(
        "UPDATE public.chat_chatsession
         SET title = $2, updated_at = NOW()
         WHERE id = $1
         RETURNING id::bigint AS id, project_id, agent_id, provider, client_agent_id,
                   title, source, model, native_session_id, legacy, external_session_key,
                   context_attachments, knowledge_dataset_ids, created_at, updated_at",
    )
    .bind(session_id)
    .bind(&truncated)
    .fetch_one(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("重命名对话会话失败：{error}")))?;
    let active = load_active_run_map(&state.pool, &[session_id]).await?;
    Ok(Json(serialize_session_row(
        &updated,
        active.get(&session_id).copied(),
    )))
}

async fn delete_session_internal(
    pool: &PgPool,
    user_id: i64,
    session_id: i64,
    source_filter: Option<&str>,
) -> Result<StatusCode, PluginError> {
    let mut transaction = pool
        .begin()
        .await
        .map_err(|error| PluginError::internal(format!("开启删除会话事务失败：{error}")))?;

    let exists: Option<i64> = sqlx::query_scalar(
        "SELECT id::bigint FROM public.chat_chatsession
         WHERE id = $1 AND user_id = $2 AND ($3::text IS NULL OR source = $3)
         FOR UPDATE",
    )
    .bind(session_id)
    .bind(user_id)
    .bind(source_filter)
    .fetch_optional(&mut *transaction)
    .await
    .map_err(|error| PluginError::internal(format!("查询待删除会话失败：{error}")))?;
    if exists.is_none() {
        return Err(PluginError::not_found("对话会话不存在。"));
    }

    let has_active_run: bool = sqlx::query_scalar(
        "SELECT EXISTS(
             SELECT 1 FROM public.chat_agentrun
             WHERE session_id = $1 AND status IN ('queued', 'running')
         )",
    )
    .bind(session_id)
    .fetch_one(&mut *transaction)
    .await
    .map_err(|error| PluginError::internal(format!("检查会话活跃运行状态失败：{error}")))?;
    if has_active_run {
        return Err(PluginError::conflict(
            "session_busy",
            "该会话有进行中的运行，请先停止。",
        ));
    }

    let _ = sqlx::query("DELETE FROM public.chat_pipelinenodesession WHERE session_id = $1")
        .bind(session_id)
        .execute(&mut *transaction)
        .await
        .map_err(|error| PluginError::internal(format!("清理关联流水线会话失败：{error}")))?;
    let _ = sqlx::query(
        "DELETE FROM public.chat_agentrunevent
         WHERE run_id IN (SELECT id FROM public.chat_agentrun WHERE session_id = $1)",
    )
    .bind(session_id)
    .execute(&mut *transaction)
    .await
    .map_err(|error| PluginError::internal(format!("清理会话运行事件失败：{error}")))?;
    let _ = sqlx::query("DELETE FROM public.chat_agentrun WHERE session_id = $1")
        .bind(session_id)
        .execute(&mut *transaction)
        .await
        .map_err(|error| PluginError::internal(format!("清理会话运行记录失败：{error}")))?;
    let _ = sqlx::query("DELETE FROM public.chat_chatmessage WHERE session_id = $1")
        .bind(session_id)
        .execute(&mut *transaction)
        .await
        .map_err(|error| PluginError::internal(format!("清理会话消息失败：{error}")))?;
    let _ = sqlx::query("DELETE FROM public.chat_chatsession WHERE id = $1")
        .bind(session_id)
        .execute(&mut *transaction)
        .await
        .map_err(|error| PluginError::internal(format!("删除对话会话失败：{error}")))?;

    transaction
        .commit()
        .await
        .map_err(|error| PluginError::internal(format!("提交删除会话事务失败：{error}")))?;
    Ok(StatusCode::NO_CONTENT)
}

async fn delete_session(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(session_id): Path<i64>,
) -> Result<StatusCode, PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    delete_session_internal(&state.pool, caller.id, session_id, Some("web")).await
}

async fn delete_public_session(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(session_id): Path<i64>,
) -> Result<StatusCode, PluginError> {
    let caller = resolve_pat_caller(&state.pool, &state.internal_token, &headers).await?;
    delete_session_internal(&state.pool, caller.id, session_id, None).await
}

fn parse_start_run_request_from_json(
    payload: &Value,
    source: &str,
    trusted_internal: bool,
) -> Result<StartRunRequest, PluginError> {
    let object = payload
        .as_object()
        .ok_or_else(|| PluginError::bad_request("请求体必须是 JSON 对象。"))?;
    let project_id = object
        .get("project_id")
        .and_then(|value| {
            value
                .as_i64()
                .or_else(|| value.as_str().and_then(|text| text.trim().parse::<i64>().ok()))
        })
        .ok_or_else(|| PluginError::bad_request("缺少或无效的 project_id。"))?;
    let session_id = object.get("session_id").and_then(|value| {
        value
            .as_i64()
            .or_else(|| value.as_str().and_then(|text| text.trim().parse::<i64>().ok()))
    });
    let timeout_seconds = match object.get("timeout_seconds") {
        None | Some(Value::Null) => None,
        Some(Value::String(text)) if text.trim().is_empty() => None,
        Some(other) => Some(
            other
                .as_i64()
                .or_else(|| other.as_str().and_then(|text| text.trim().parse::<i64>().ok()))
                .ok_or_else(|| PluginError::bad_request("timeout_seconds 必须是正整数。"))?,
        ),
    };
    let knowledge_dataset_ids = match object.get("knowledge_dataset_ids") {
        None | Some(Value::Null) => None,
        Some(Value::Array(items)) => Some(
            items
                .iter()
                .filter_map(|item| {
                    item.as_str()
                        .map(|text| text.trim().to_string())
                        .filter(|text| !text.is_empty())
                })
                .collect(),
        ),
        Some(_) => return Err(PluginError::bad_request("knowledge_dataset_ids 必须是列表。")),
    };

    let resolved_source = if trusted_internal {
        object
            .get("source")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|text| !text.is_empty())
            .unwrap_or(source)
            .to_string()
    } else {
        source.to_string()
    };
    let resolved_quota_pool = if trusted_internal {
        object
            .get("quota_pool")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string()
    } else {
        "user".to_string()
    };

    Ok(StartRunRequest {
        project_id,
        prompt: object
            .get("prompt")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string(),
        agent_id: object
            .get("agent_id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string(),
        session_id,
        external_session_key: object
            .get("external_session_key")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string(),
        native_session_id: object
            .get("native_session_id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string(),
        model: object
            .get("model")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string(),
        execution_mode: object
            .get("execution_mode")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string(),
        reasoning_effort: object
            .get("reasoning_effort")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string(),
        options: object.get("options").filter(|value| !value.is_null()).cloned(),
        source: resolved_source,
        quota_pool: resolved_quota_pool,
        trusted_internal,
        mcp_servers: object
            .get("mcp_servers")
            .filter(|value| !value.is_null())
            .cloned(),
        prompt_prefix: if trusted_internal {
            object
                .get("prompt_prefix")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string()
        } else {
            String::new()
        },
        context_attachments: object
            .get("context_attachments")
            .filter(|value| !value.is_null())
            .cloned(),
        cleanup_handlers: if trusted_internal {
            object
                .get("cleanup_handlers")
                .filter(|value| !value.is_null())
                .cloned()
        } else {
            None
        },
        caller_meta: if trusted_internal {
            object
                .get("caller_meta")
                .filter(|value| !value.is_null())
                .cloned()
        } else {
            None
        },
        timeout_seconds,
        bypass_user_limit: trusted_internal
            && object
                .get("bypass_user_limit")
                .and_then(Value::as_bool)
                .unwrap_or(false),
        knowledge_dataset_ids,
        knowledge_retrieval_mode: object
            .get("knowledge_retrieval_mode")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string(),
        user_message_metadata: if trusted_internal {
            object
                .get("user_message_metadata")
                .filter(|value| !value.is_null())
                .cloned()
        } else {
            None
        },
        defer_cleanup: trusted_internal
            && object
                .get("defer_cleanup")
                .and_then(Value::as_bool)
                .unwrap_or(false),
        execution_target: if trusted_internal {
            object
                .get("execution_target")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string()
        } else {
            String::new()
        },
    })
}

async fn create_chat_run(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Json(payload): Json<Value>,
) -> Result<(StatusCode, Json<Value>), PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    let request = parse_start_run_request_from_json(&payload, "web", false)?;
    let (run, session) = start_run(state, &caller, Some(&headers), request).await?;
    Ok((
        StatusCode::CREATED,
        Json(json!({ "run": run, "session": session })),
    ))
}

async fn create_public_run(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Json(payload): Json<Value>,
) -> Result<(StatusCode, Json<Value>), PluginError> {
    let caller = resolve_pat_caller(&state.pool, &state.internal_token, &headers).await?;
    let request = parse_start_run_request_from_json(&payload, "api", false)?;
    let (run, session) = start_run(state, &caller, Some(&headers), request).await?;
    Ok((
        StatusCode::CREATED,
        Json(json!({ "run": run, "session": session })),
    ))
}

async fn load_owned_run(
    pool: &PgPool,
    caller_id: i64,
    run_id: i64,
) -> Result<Value, PluginError> {
    let row = sqlx::query(
        "SELECT id::bigint AS id, session_id::bigint AS session_id, project_id, agent_id,
                provider, model, source, quota_pool, execution_target, options, status,
                cancel_requested, exit_code, error, usage, last_seq,
                assistant_message_id::bigint AS assistant_message_id, caller_meta,
                created_at, started_at, finished_at
         FROM public.chat_agentrun
         WHERE id = $1 AND user_id = $2
         LIMIT 1",
    )
    .bind(run_id)
    .bind(caller_id)
    .fetch_optional(pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询 Agent 运行记录失败：{error}")))?
    .ok_or_else(|| PluginError::not_found("运行不存在。"))?;
    Ok(serialize_run_row(&row))
}

async fn get_chat_run(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(run_id): Path<i64>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    Ok(Json(load_owned_run(&state.pool, caller.id, run_id).await?))
}

async fn get_public_run(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(run_id): Path<i64>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_pat_caller(&state.pool, &state.internal_token, &headers).await?;
    Ok(Json(load_owned_run(&state.pool, caller.id, run_id).await?))
}

async fn cancel_owned_run(
    state: &AiPluginState,
    caller_id: i64,
    run_id: i64,
) -> Result<Value, PluginError> {
    let _ = load_owned_run(&state.pool, caller_id, run_id).await?;
    cancel_run_by_id(state, run_id)
        .await?
        .ok_or_else(|| PluginError::not_found("运行不存在。"))
}

async fn cancel_chat_run(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(run_id): Path<i64>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    Ok(Json(cancel_owned_run(&state, caller.id, run_id).await?))
}

async fn cancel_public_run(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(run_id): Path<i64>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_pat_caller(&state.pool, &state.internal_token, &headers).await?;
    Ok(Json(cancel_owned_run(&state, caller.id, run_id).await?))
}

#[derive(Deserialize)]
struct StreamEventsQuery {
    after: Option<i32>,
}

fn parse_after_seq(headers: &HeaderMap, query: &StreamEventsQuery) -> i32 {
    headers
        .get("last-event-id")
        .and_then(|value| value.to_str().ok())
        .and_then(|text| text.trim().parse::<i32>().ok())
        .or(query.after)
        .unwrap_or(0)
        .max(0)
}

fn build_live_run_event_stream(
    state: Arc<AiPluginState>,
    run_id: i64,
    after_seq: i32,
) -> Sse<ReceiverStream<Result<Event, Infallible>>> {
    let (sender, receiver) = tokio::sync::mpsc::channel::<Result<Event, Infallible>>(64);
    tokio::spawn(async move {
        let mut notifier_rx = state.run_notifier.subscribe(run_id);
        let mut last_seq = after_seq;
        let started_at = Instant::now();
        let mut last_sent_at = Instant::now();
        if sender
            .send(Ok(Event::default().comment("connected")))
            .await
            .is_err()
        {
            return;
        }
        loop {
            match fetch_events_after(&state.pool, run_id, last_seq, 500).await {
                Ok(events) if !events.is_empty() => {
                    for event in events {
                        let seq = event.get("seq").and_then(Value::as_i64).unwrap_or(0) as i32;
                        let event_type = event
                            .get("type")
                            .and_then(Value::as_str)
                            .unwrap_or("message")
                            .to_string();
                        if seq > last_seq {
                            last_seq = seq;
                        }
                        let sse_event = Event::default()
                            .id(seq.to_string())
                            .event(event_type)
                            .data(event.to_string());
                        if sender.send(Ok(sse_event)).await.is_err() {
                            return;
                        }
                    }
                    last_sent_at = Instant::now();
                    continue;
                }
                Ok(_) => {}
                Err(_) => return,
            }
            let Ok(Some(run_json)) = load_serialized_run(&state.pool, run_id).await else {
                return;
            };
            let status = run_json.get("status").and_then(Value::as_str).unwrap_or("");
            let run_last_seq = run_json
                .get("last_seq")
                .and_then(Value::as_i64)
                .unwrap_or(0) as i32;
            if is_terminal_run_status(status) && run_last_seq <= last_seq {
                let done_event = Event::default()
                    .event("done")
                    .data(json!({ "run": run_json }).to_string());
                let _ = sender.send(Ok(done_event)).await;
                return;
            }
            if started_at.elapsed() >= Duration::from_secs(MAX_STREAM_SECONDS) {
                return;
            }
            let _ = tokio::time::timeout(Duration::from_millis(500), notifier_rx.recv()).await;
            if last_sent_at.elapsed() >= Duration::from_secs(SSE_KEEPALIVE_SECONDS) {
                last_sent_at = Instant::now();
                if sender
                    .send(Ok(Event::default().comment("keepalive")))
                    .await
                    .is_err()
                {
                    return;
                }
            }
        }
    });
    Sse::new(ReceiverStream::new(receiver))
}

async fn stream_run_events(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(run_id): Path<i64>,
    Query(query): Query<StreamEventsQuery>,
) -> Result<Sse<ReceiverStream<Result<Event, Infallible>>>, PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    let _ = load_owned_run(&state.pool, caller.id, run_id).await?;
    let after_seq = parse_after_seq(&headers, &query);
    Ok(build_live_run_event_stream(state, run_id, after_seq))
}

async fn stream_public_run_events(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(run_id): Path<i64>,
    Query(query): Query<StreamEventsQuery>,
) -> Result<Sse<ReceiverStream<Result<Event, Infallible>>>, PluginError> {
    let caller = resolve_pat_caller(&state.pool, &state.internal_token, &headers).await?;
    let _ = load_owned_run(&state.pool, caller.id, run_id).await?;
    let after_seq = parse_after_seq(&headers, &query);
    Ok(build_live_run_event_stream(state, run_id, after_seq))
}

async fn stream_pipeline_run_events(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(run_id): Path<i64>,
    Query(query): Query<StreamEventsQuery>,
) -> Result<Sse<ReceiverStream<Result<Event, Infallible>>>, PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    let _ = authorize_pipeline_run_stream(&state.pool, &caller, run_id).await?;
    let after_seq = parse_after_seq(&headers, &query);
    Ok(build_live_run_event_stream(state, run_id, after_seq))
}

async fn build_invoke_payload(pool: &PgPool, run_id: i64) -> Result<Value, PluginError> {
    let run = load_serialized_run(pool, run_id)
        .await?
        .ok_or_else(|| PluginError::not_found("运行不存在。"))?;
    let session_id = run.get("session_id").and_then(Value::as_i64).unwrap_or(0);
    let session_row = sqlx::query(
        "SELECT id::bigint AS id, project_id, agent_id, provider, client_agent_id,
                title, source, model, native_session_id, legacy, external_session_key,
                context_attachments, knowledge_dataset_ids, created_at, updated_at
         FROM public.chat_chatsession
         WHERE id = $1
         LIMIT 1",
    )
    .bind(session_id)
    .fetch_one(pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询会话信息失败：{error}")))?;
    let active = load_active_run_map(pool, &[session_id]).await?;
    let session = serialize_session_row(&session_row, active.get(&session_id).copied());

    let mut result = json!({
        "run_id": run_id,
        "run": run,
        "session": session
    });
    if let Some(assistant_message_id) = result
        .pointer("/run/assistant_message_id")
        .and_then(Value::as_i64)
    {
        if let Ok(Some(message_row)) = sqlx::query(
            "SELECT id::bigint AS id, role, content, metadata, created_at
             FROM public.chat_chatmessage
             WHERE id = $1
             LIMIT 1",
        )
        .bind(assistant_message_id)
        .fetch_optional(pool)
        .await
        {
            result["message"] = serialize_message_row(&message_row);
        }
    }
    Ok(result)
}

async fn public_invoke_sync(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Json(payload): Json<Value>,
) -> Result<Response, PluginError> {
    let caller = resolve_pat_caller(&state.pool, &state.internal_token, &headers).await?;
    let wait_seconds = match payload.get("wait_seconds") {
        None | Some(Value::Null) => DEFAULT_WAIT_SECONDS,
        Some(Value::Number(number)) => number
            .as_f64()
            .ok_or_else(|| PluginError::bad_request("wait_seconds 必须是数字。"))?,
        Some(Value::String(text)) => text
            .trim()
            .parse::<f64>()
            .map_err(|_| PluginError::bad_request("wait_seconds 必须是数字。"))?,
        Some(_) => return Err(PluginError::bad_request("wait_seconds 必须是数字。")),
    }
    .clamp(0.0, MAX_WAIT_SECONDS);

    let request = parse_start_run_request_from_json(&payload, "api", false)?;
    let (run, _) = start_run(Arc::clone(&state), &caller, Some(&headers), request).await?;
    let run_id = run.get("id").and_then(Value::as_i64).unwrap_or_default();

    let final_run = wait_for_run(&state, run_id, wait_seconds)
        .await?
        .ok_or_else(|| PluginError::not_found("运行不存在。"))?;
    let final_status = final_run
        .get("status")
        .and_then(Value::as_str)
        .unwrap_or("");
    let body = build_invoke_payload(&state.pool, run_id).await?;
    let status_code = if is_terminal_run_status(final_status) {
        StatusCode::OK
    } else {
        StatusCode::ACCEPTED
    };
    Ok((status_code, Json(body)).into_response())
}

pub async fn serialize_pipeline_session_detail(
    state: &AiPluginState,
    caller: &CallerUser,
    session_id: i64,
) -> Result<Value, PluginError> {
    let node_row = sqlx::query(
        "SELECT p.id::bigint AS id, p.session_id::bigint AS session_id, p.project_id, p.task_id,
                p.root_pipeline_id, p.backend_node_id, p.frontend_node_id, p.node_name,
                p.state, p.interactive_mode, p.turn_count, p.human_wait_timeout_seconds,
                p.wait_deadline, p.timeout_action, p.decision_summary, p.decision_comment,
                p.decided_at, p.decision_source, p.capabilities, p.execution_mode,
                p.reasoning_effort, p.current_run_id::bigint AS current_run_id,
                p.decided_by_id::bigint AS decided_by_id, p.created_at, p.updated_at,
                COALESCE(u.username, '') AS decided_by_username,
                COALESCE(u.first_name, '') AS decided_by_first_name,
                COALESCE(u.avatar_file, '') AS decided_by_avatar_file
         FROM public.chat_pipelinenodesession p
         LEFT JOIN public.users_user u ON u.id = p.decided_by_id
         WHERE p.session_id = $1
         LIMIT 1",
    )
    .bind(session_id)
    .fetch_optional(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询流水线 AI 节点会话失败：{error}")))?
    .ok_or_else(|| PluginError::not_found("流水线 AI 节点会话不存在。"))?;

    let project_id: i32 = node_row.try_get("project_id").unwrap_or_default();
    let project_name =
        require_project_action(&state.pool, caller, project_id as i64, ACTION_AGENT_CHAT).await?;
    let can_run = require_project_action(
        &state.pool,
        caller,
        project_id as i64,
        crate::auth::ACTION_AGENT_RUN,
    )
    .await
    .is_ok();

    let session_row = sqlx::query(
        "SELECT id::bigint AS id, project_id, agent_id, provider, client_agent_id,
                title, source, model, native_session_id, legacy, external_session_key,
                context_attachments, knowledge_dataset_ids, created_at, updated_at
         FROM public.chat_chatsession
         WHERE id = $1
         LIMIT 1",
    )
    .bind(session_id)
    .fetch_one(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询关联会话失败：{error}")))?;

    let task_id: i32 = node_row.try_get("task_id").unwrap_or_default();
    let task_info = match sqlx::query(
        "SELECT t.id::bigint AS id, t.name, t.status, t.workflow_id::bigint AS workflow_id,
                COALESCE(w.name, '') AS workflow_name
         FROM public.tasks_taskinstance t
         LEFT JOIN public.workflows_workflowdefinition w ON w.id = t.workflow_id
         WHERE t.id = $1
         LIMIT 1",
    )
    .bind(task_id as i64)
    .fetch_optional(&state.pool)
    .await
    .ok()
    .flatten()
    {
        Some(task_row) => json!({
            "id": task_row.try_get::<i64, _>("id").unwrap_or(task_id as i64),
            "name": task_row.try_get::<String, _>("name").unwrap_or_default(),
            "status": task_row.try_get::<String, _>("status").unwrap_or_default(),
            "workflow_id": task_row.try_get::<Option<i64>, _>("workflow_id").ok().flatten(),
            "workflow_name": task_row.try_get::<String, _>("workflow_name").unwrap_or_default()
        }),
        None => json!({
            "id": task_id,
            "name": "",
            "status": "",
            "workflow_id": null,
            "workflow_name": ""
        }),
    };

    let current_run_id: Option<i64> = node_row.try_get("current_run_id").ok().flatten();
    let current_run_json = if let Some(run_id) = current_run_id {
        load_serialized_run(&state.pool, run_id)
            .await?
            .unwrap_or(Value::Null)
    } else {
        Value::Null
    };
    let is_run_active = current_run_json
        .get("status")
        .and_then(Value::as_str)
        .is_some_and(|status| matches!(status, "queued" | "running"));
    let execution_target = current_run_json
        .get("execution_target")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();

    let message_rows = sqlx::query(
        "SELECT id::bigint AS id, role, content, metadata, created_at
         FROM public.chat_chatmessage
         WHERE session_id = $1
         ORDER BY created_at ASC, id ASC",
    )
    .bind(session_id)
    .fetch_all(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询流水线会话消息失败：{error}")))?;
    let messages: Vec<Value> = message_rows.iter().map(serialize_message_row).collect();

    let global_config = load_global_ai_config(&state.pool).await?;
    let project_config = load_project_ai_config(&state.pool, project_id as i64).await?;
    let providers = discover_providers(
        &state.pool,
        &state.http_client,
        &state.host_url,
        &state.internal_token,
    )
    .await;
    let project_agents = resolve_project_agent_list(&global_config, &project_config, &providers);
    let session_agent_id: String = session_row.try_get("agent_id").unwrap_or_default();
    let agent_info = project_agents
        .into_iter()
        .find(|item| item.get("id").and_then(Value::as_str) == Some(session_agent_id.as_str()))
        .unwrap_or(Value::Null);

    let node_state: String = node_row.try_get("state").unwrap_or_default();
    let wait_deadline: Option<DateTime<Utc>> = node_row.try_get("wait_deadline").ok().flatten();
    let remaining_seconds: Option<i64> = if node_state == "WAITING_HUMAN" {
        wait_deadline.map(|deadline| (deadline - Utc::now()).num_seconds().max(0))
    } else {
        None
    };

    let decided_by = node_row
        .try_get::<Option<i64>, _>("decided_by_id")
        .ok()
        .flatten()
        .map(|decider_id| {
            let username: String = node_row.try_get("decided_by_username").unwrap_or_default();
            let first_name: String = node_row.try_get("decided_by_first_name").unwrap_or_default();
            let avatar_file: String = node_row
                .try_get("decided_by_avatar_file")
                .unwrap_or_default();
            json!({
                "id": decider_id,
                "username": username,
                "display_name": format_user_display_name(&first_name, &username),
                "avatar_url": format_user_avatar_url(decider_id, &avatar_file)
            })
        })
        .unwrap_or(Value::Null);

    let backend_node_id: String = node_row.try_get("backend_node_id").unwrap_or_default();
    let frontend_node_id: String = node_row.try_get("frontend_node_id").unwrap_or_default();
    let raw_node_name: String = node_row.try_get("node_name").unwrap_or_default();
    let node_name = if !raw_node_name.is_empty() {
        raw_node_name
    } else if !frontend_node_id.is_empty() {
        frontend_node_id.clone()
    } else {
        backend_node_id.clone()
    };

    let is_terminal = matches!(
        node_state.as_str(),
        "APPROVED" | "REJECTED" | "COMPLETED" | "FAILED" | "CANCELLED"
    );
    let decided_at: Option<DateTime<Utc>> = node_row.try_get("decided_at").ok().flatten();
    let created_at: Option<DateTime<Utc>> = node_row.try_get("created_at").ok();
    let updated_at: Option<DateTime<Utc>> = node_row.try_get("updated_at").ok();

    Ok(json!({
        "id": node_row.try_get::<i64, _>("id").unwrap_or_default(),
        "session_id": session_id,
        "project_id": project_id,
        "project_name": project_name,
        "task": task_info,
        "node": {
            "backend_node_id": backend_node_id,
            "frontend_node_id": frontend_node_id,
            "name": node_name
        },
        "state": node_state,
        "interactive_mode": node_row.try_get::<String, _>("interactive_mode").unwrap_or_else(|_| "auto".to_string()),
        "turn_count": node_row.try_get::<i32, _>("turn_count").unwrap_or(1),
        "human_wait_timeout_seconds": node_row.try_get::<i32, _>("human_wait_timeout_seconds").unwrap_or(300),
        "wait_deadline": wait_deadline.map(|value| value.to_rfc3339()),
        "remaining_seconds": remaining_seconds,
        "timeout_action": node_row.try_get::<String, _>("timeout_action").unwrap_or_else(|_| "approve_current".to_string()),
        "decision_summary": node_row.try_get::<String, _>("decision_summary").unwrap_or_default(),
        "decision_comment": node_row.try_get::<String, _>("decision_comment").unwrap_or_default(),
        "decision_source": node_row.try_get::<String, _>("decision_source").unwrap_or_default(),
        "decided_by": decided_by,
        "decided_at": decided_at.map(|value| value.to_rfc3339()),
        "capabilities": node_row.try_get::<Value, _>("capabilities").unwrap_or_else(|_| json!([])),
        "execution_mode": node_row.try_get::<String, _>("execution_mode").unwrap_or_default(),
        "reasoning_effort": node_row.try_get::<String, _>("reasoning_effort").unwrap_or_default(),
        "execution_target": execution_target,
        "agent": agent_info,
        "session": serialize_session_row(&session_row, if is_run_active { current_run_id } else { None }),
        "current_run": current_run_json,
        "messages": messages,
        "can_interact": can_run && node_state == "WAITING_HUMAN",
        "can_cancel": can_run && node_state == "RUNNING" && is_run_active,
        "can_run": can_run,
        "read_only": is_terminal || !can_run,
        "created_at": created_at.map(|value| value.to_rfc3339()),
        "updated_at": updated_at.map(|value| value.to_rfc3339())
    }))
}

async fn get_pipeline_session(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(session_id): Path<i64>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    let detail = serialize_pipeline_session_detail(&state, &caller, session_id).await?;
    Ok(Json(detail))
}

async fn post_pipeline_session_message(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(session_id): Path<i64>,
    Json(payload): Json<Value>,
) -> Result<(StatusCode, Json<Value>), PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    let detail = send_pipeline_session_message(state, &caller, session_id, &payload).await?;
    Ok((StatusCode::CREATED, Json(detail)))
}

async fn decide_pipeline_session(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(session_id): Path<i64>,
    Json(payload): Json<Value>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    let action = payload
        .get("action")
        .and_then(Value::as_str)
        .unwrap_or("");
    let comment = payload
        .get("comment")
        .and_then(Value::as_str)
        .unwrap_or("");
    let detail =
        decide_pipeline_session_action(&state, &caller, session_id, action, comment).await?;
    Ok(Json(detail))
}

async fn cancel_pipeline_session_run(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(run_id): Path<i64>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &state.internal_token, &headers).await?;
    let detail = cancel_pipeline_session_run_action(&state, &caller, run_id).await?;
    Ok(Json(detail))
}

async fn internal_execute_agent_run(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Json(body): Json<Value>,
) -> Result<Json<Value>, PluginError> {
    verify_internal_token(&headers, &state.internal_token)?;
    let inputs = body.get("inputs").cloned().unwrap_or_else(|| json!({}));
    let context = body.get("context").cloned().unwrap_or_else(|| json!({}));
    let outputs = execute_ai_agent_run_component(state, &inputs, &context).await?;
    Ok(Json(outputs))
}

#[derive(Deserialize)]
struct ServiceCallBody {
    method: String,
    #[serde(default)]
    payload: Value,
}

fn build_ai_runtime_module_specs(global_config: &Value, payload: &Value) -> Value {
    let agent_value = payload.get("agent").unwrap_or(payload);
    let has_ai_feature = agent_value
        .get("features")
        .and_then(Value::as_array)
        .is_some_and(|items| items.iter().any(|item| item.as_str() == Some("ai")));
    if !has_ai_feature {
        return json!([]);
    }
    let version = global_config
        .pointer("/execution/node_version")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    if version.is_empty() {
        return json!([]);
    }
    let raw_os = agent_value
        .get("os")
        .or_else(|| agent_value.get("platform"))
        .and_then(Value::as_str)
        .unwrap_or("");
    let normalized_os = normalize_agent_os(raw_os);
    let bins = if normalized_os == "windows" {
        json!({ "node": "node.exe", "npm": "npm.cmd" })
    } else {
        json!({ "node": "bin/node", "npm": "bin/npm" })
    };
    json!([{
        "id": "runtime.node",
        "kind": "tool",
        "version": version,
        "requires": [],
        "bins": bins,
        "entry": [],
        "check": ["node", "--version"]
    }])
}

fn build_ai_runtime_module_catalog(global_config: &Value) -> Value {
    let version = global_config
        .pointer("/execution/node_version")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    let default_version = if version.is_empty() {
        DEFAULT_NODE_VERSION.to_string()
    } else {
        version.clone()
    };
    json!([{
        "id": "runtime.node",
        "name": "Node.js 运行时",
        "kind": "tool",
        "source_type": "url",
        "default_version": default_version,
        "configured_version": version,
        "strip_components": 1,
        "urls_by_platform": {
            "windows-x64": "https://nodejs.org/dist/v{version}/node-v{version}-win-x64.zip",
            "linux-x64": "https://nodejs.org/dist/v{version}/node-v{version}-linux-x64.tar.gz",
            "darwin-arm64": "https://nodejs.org/dist/v{version}/node-v{version}-darwin-arm64.tar.gz"
        },
        "bins": { "node": "bin/node" },
        "check": ["node", "--version"]
    }])
}

async fn internal_service_call(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(service_name): Path<String>,
    Json(body): Json<ServiceCallBody>,
) -> Result<Json<Value>, PluginError> {
    verify_internal_token(&headers, &state.internal_token)?;
    let payload_user_id = body
        .payload
        .get("user_id")
        .and_then(|value| value.as_i64().or_else(|| value.as_str().and_then(|text| text.parse().ok())));

    match (service_name.as_str(), body.method.as_str()) {
        ("ai.agents", "list_providers") => {
            let providers = discover_providers(
                &state.pool,
                &state.http_client,
                &state.host_url,
                &state.internal_token,
            )
            .await;
            Ok(Json(Value::Array(providers.into_values().collect())))
        }
        ("ai.agents", "list_agents") => {
            let global_config = load_global_ai_config(&state.pool).await?;
            let providers = discover_providers(
                &state.pool,
                &state.http_client,
                &state.host_url,
                &state.internal_token,
            )
            .await;
            let project_id = body.payload.get("project_id").and_then(Value::as_i64);
            let items = match project_id {
                Some(target_project_id) => {
                    let project_config =
                        load_project_ai_config(&state.pool, target_project_id).await?;
                    resolve_project_agent_list(&global_config, &project_config, &providers)
                }
                None => {
                    let empty = json!({});
                    global_config
                        .get("agents")
                        .and_then(Value::as_array)
                        .map(|raw_agents| {
                            raw_agents
                                .iter()
                                .filter_map(|raw| resolve_agent_public(raw, &empty, &providers))
                                .collect()
                        })
                        .unwrap_or_default()
                }
            };
            Ok(Json(Value::Array(items)))
        }
        ("ai.agents", "default_agent_id") => {
            let project_id = body
                .payload
                .get("project_id")
                .and_then(Value::as_i64)
                .ok_or_else(|| PluginError::bad_request("缺少 project_id 参数。"))?;
            let global_config = load_global_ai_config(&state.pool).await?;
            let project_config = load_project_ai_config(&state.pool, project_id).await?;
            let providers = discover_providers(
                &state.pool,
                &state.http_client,
                &state.host_url,
                &state.internal_token,
            )
            .await;
            let agents = resolve_project_agent_list(&global_config, &project_config, &providers);
            let default_agent_id = resolve_project_default_agent_id(&project_config, &agents);
            Ok(Json(json!({ "default_agent_id": default_agent_id })))
        }
        ("ai.agents", "check_agent") => {
            let caller = resolve_internal_caller(&state.pool, &headers, payload_user_id).await?;
            let result = check_agent_for_caller(&state, &caller, &body.payload).await?;
            Ok(Json(result))
        }
        ("ai.agents", "list_agent_models") => {
            let caller = resolve_internal_caller(&state.pool, &headers, payload_user_id).await?;
            let result = list_agent_models_for_caller(&state, &caller, &body.payload).await?;
            Ok(Json(result))
        }
        ("ai.runtime", "start_run") => {
            let caller = resolve_internal_caller(&state.pool, &headers, payload_user_id).await?;
            let trusted = body
                .payload
                .get("trusted_internal")
                .and_then(Value::as_bool)
                .unwrap_or(true);
            let request = parse_start_run_request_from_json(&body.payload, "service", trusted)?;
            let (run, session) = start_run(state, &caller, Some(&headers), request).await?;
            Ok(Json(json!({ "run": run, "session": session })))
        }
        ("ai.runtime", "get_run") => {
            let run_id = body
                .payload
                .get("run_id")
                .and_then(Value::as_i64)
                .ok_or_else(|| PluginError::bad_request("缺少 run_id 参数。"))?;
            let run = if payload_user_id.is_some() || headers.contains_key("x-tasknexus-user-id") {
                let caller =
                    resolve_internal_caller(&state.pool, &headers, payload_user_id).await?;
                load_owned_run(&state.pool, caller.id, run_id).await?
            } else {
                load_serialized_run(&state.pool, run_id)
                    .await?
                    .ok_or_else(|| PluginError::not_found("运行不存在。"))?
            };
            Ok(Json(run))
        }
        ("ai.runtime", "iter_events") => {
            let run_id = body
                .payload
                .get("run_id")
                .and_then(Value::as_i64)
                .ok_or_else(|| PluginError::bad_request("缺少 run_id 参数。"))?;
            let after_seq = body
                .payload
                .get("after")
                .or_else(|| body.payload.get("after_seq"))
                .and_then(Value::as_i64)
                .unwrap_or(0) as i32;
            let limit = body
                .payload
                .get("limit")
                .and_then(Value::as_i64)
                .unwrap_or(500)
                .clamp(1, 2000);
            let run = if payload_user_id.is_some() || headers.contains_key("x-tasknexus-user-id") {
                let caller =
                    resolve_internal_caller(&state.pool, &headers, payload_user_id).await?;
                load_owned_run(&state.pool, caller.id, run_id).await?
            } else {
                load_serialized_run(&state.pool, run_id)
                    .await?
                    .ok_or_else(|| PluginError::not_found("运行不存在。"))?
            };
            let events = fetch_events_after(&state.pool, run_id, after_seq, limit).await?;
            Ok(Json(json!({
                "run_id": run_id,
                "status": run["status"],
                "last_seq": run["last_seq"],
                "events": events
            })))
        }
        ("ai.runtime", "wait") => {
            let run_id = body
                .payload
                .get("run_id")
                .and_then(Value::as_i64)
                .ok_or_else(|| PluginError::bad_request("缺少 run_id 参数。"))?;
            if payload_user_id.is_some() || headers.contains_key("x-tasknexus-user-id") {
                let caller =
                    resolve_internal_caller(&state.pool, &headers, payload_user_id).await?;
                let _ = load_owned_run(&state.pool, caller.id, run_id).await?;
            }
            let timeout_seconds = body
                .payload
                .get("timeout_seconds")
                .and_then(Value::as_f64)
                .unwrap_or(DEFAULT_WAIT_SECONDS);
            let run = wait_for_run(&state, run_id, timeout_seconds)
                .await?
                .ok_or_else(|| PluginError::not_found("运行不存在。"))?;
            Ok(Json(run))
        }
        ("ai.runtime", "invoke") => {
            let caller = resolve_internal_caller(&state.pool, &headers, payload_user_id).await?;
            let wait_seconds = body
                .payload
                .get("wait_seconds")
                .and_then(Value::as_f64)
                .unwrap_or(DEFAULT_WAIT_SECONDS);
            let trusted = body
                .payload
                .get("trusted_internal")
                .and_then(Value::as_bool)
                .unwrap_or(true);
            let request = parse_start_run_request_from_json(&body.payload, "service", trusted)?;
            let (run, _) =
                start_run(Arc::clone(&state), &caller, Some(&headers), request).await?;
            let run_id = run.get("id").and_then(Value::as_i64).unwrap_or_default();
            let _ = wait_for_run(&state, run_id, wait_seconds).await?;
            let result = build_invoke_payload(&state.pool, run_id).await?;
            Ok(Json(result))
        }
        ("ai.runtime", "get_run_snapshot") => {
            let run_id = body
                .payload
                .get("run_id")
                .and_then(Value::as_i64)
                .ok_or_else(|| PluginError::bad_request("缺少 run_id 参数。"))?;
            let after_seq = body
                .payload
                .get("after_seq")
                .or_else(|| body.payload.get("after"))
                .and_then(Value::as_i64)
                .unwrap_or(0) as i32;
            let snapshot = get_run_snapshot(&state.pool, run_id, after_seq)
                .await?
                .unwrap_or(Value::Null);
            Ok(Json(snapshot))
        }
        ("ai.runtime", "cancel_run") => {
            let caller = resolve_internal_caller(&state.pool, &headers, payload_user_id).await?;
            let run_id = body
                .payload
                .get("run_id")
                .and_then(Value::as_i64)
                .ok_or_else(|| PluginError::bad_request("缺少 run_id 参数。"))?;
            let cancelled = cancel_owned_run(&state, caller.id, run_id).await?;
            Ok(Json(cancelled))
        }
        ("ai.runtime", "cancel_run_by_id") => {
            let run_id = body
                .payload
                .get("run_id")
                .and_then(Value::as_i64)
                .ok_or_else(|| PluginError::bad_request("缺少 run_id 参数。"))?;
            let cancelled = cancel_run_by_id(&state, run_id).await?.is_some();
            Ok(Json(json!({ "cancelled": cancelled, "run_id": run_id })))
        }
        ("ai.pipeline_sessions", "get_node_interaction") => {
            let root_pipeline_id = body
                .payload
                .get("root_pipeline_id")
                .or_else(|| body.payload.get("pipeline_id"))
                .and_then(Value::as_str)
                .unwrap_or("");
            let backend_node_id = body
                .payload
                .get("backend_node_id")
                .or_else(|| body.payload.get("node_id"))
                .and_then(Value::as_str)
                .unwrap_or("");
            let brief =
                get_node_interaction(&state.pool, root_pipeline_id, backend_node_id).await?;
            Ok(Json(brief))
        }
        ("ai.pipeline_sessions", "get_session_interaction") => {
            let session_id = body
                .payload
                .get("session_id")
                .and_then(Value::as_i64)
                .ok_or_else(|| PluginError::bad_request("缺少 session_id 参数。"))?;
            let brief = get_session_interaction(&state.pool, session_id).await?;
            Ok(Json(brief))
        }
        ("ai.pipeline_sessions", "get_task_interaction") => {
            let task_id = body.payload.get("task_id").and_then(Value::as_i64);
            let root_pipeline_id = body
                .payload
                .get("root_pipeline_id")
                .or_else(|| body.payload.get("pipeline_id"))
                .and_then(Value::as_str)
                .unwrap_or("");
            let brief = get_task_interaction(&state.pool, task_id, root_pipeline_id).await?;
            Ok(Json(brief))
        }
        ("ai.pipeline_sessions", "get_detail") => {
            let caller = resolve_internal_caller(&state.pool, &headers, payload_user_id).await?;
            let session_id = body
                .payload
                .get("session_id")
                .and_then(Value::as_i64)
                .ok_or_else(|| PluginError::bad_request("缺少 session_id 参数。"))?;
            let detail = serialize_pipeline_session_detail(&state, &caller, session_id).await?;
            Ok(Json(detail))
        }
        ("ai.pipeline_sessions", "send_message") => {
            let caller = resolve_internal_caller(&state.pool, &headers, payload_user_id).await?;
            let session_id = body
                .payload
                .get("session_id")
                .and_then(Value::as_i64)
                .ok_or_else(|| PluginError::bad_request("缺少 session_id 参数。"))?;
            let detail =
                send_pipeline_session_message(state, &caller, session_id, &body.payload).await?;
            Ok(Json(detail))
        }
        ("ai.pipeline_sessions", "decide") => {
            let caller = resolve_internal_caller(&state.pool, &headers, payload_user_id).await?;
            let session_id = body
                .payload
                .get("session_id")
                .and_then(Value::as_i64)
                .ok_or_else(|| PluginError::bad_request("缺少 session_id 参数。"))?;
            let action = body
                .payload
                .get("action")
                .and_then(Value::as_str)
                .unwrap_or("");
            let comment = body
                .payload
                .get("comment")
                .and_then(Value::as_str)
                .unwrap_or("");
            let detail =
                decide_pipeline_session_action(&state, &caller, session_id, action, comment)
                    .await?;
            Ok(Json(detail))
        }
        ("ai.pipeline_sessions", "respond_interaction") => {
            let caller = resolve_internal_caller(&state.pool, &headers, payload_user_id).await?;
            let action = body
                .payload
                .get("action")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim()
                .to_ascii_lowercase();
            match action.as_str() {
                "approve" | "reject" => {
                    let session_id = body
                        .payload
                        .get("session_id")
                        .and_then(Value::as_i64)
                        .ok_or_else(|| PluginError::bad_request("缺少 session_id 参数。"))?;
                    let comment = body
                        .payload
                        .get("comment")
                        .and_then(Value::as_str)
                        .unwrap_or("");
                    let detail = decide_pipeline_session_action(
                        &state, &caller, session_id, &action, comment,
                    )
                    .await?;
                    Ok(Json(detail))
                }
                "message" | "reply" => {
                    let session_id = body
                        .payload
                        .get("session_id")
                        .and_then(Value::as_i64)
                        .ok_or_else(|| PluginError::bad_request("缺少 session_id 参数。"))?;
                    let detail =
                        send_pipeline_session_message(state, &caller, session_id, &body.payload)
                            .await?;
                    Ok(Json(detail))
                }
                "cancel" => {
                    let run_id = body
                        .payload
                        .get("run_id")
                        .and_then(Value::as_i64)
                        .ok_or_else(|| PluginError::bad_request("缺少 run_id 参数。"))?;
                    let detail =
                        cancel_pipeline_session_run_action(&state, &caller, run_id).await?;
                    Ok(Json(detail))
                }
                _ => Err(PluginError::bad_request(
                    "交互动作必须是 approve、reject、message 或 cancel。",
                )),
            }
        }
        ("ai.pipeline_sessions", "cancel_run") => {
            let caller = resolve_internal_caller(&state.pool, &headers, payload_user_id).await?;
            let run_id = body
                .payload
                .get("run_id")
                .and_then(Value::as_i64)
                .ok_or_else(|| PluginError::bad_request("缺少 run_id 参数。"))?;
            let detail = cancel_pipeline_session_run_action(&state, &caller, run_id).await?;
            Ok(Json(detail))
        }
        ("ai.pipeline_sessions", "cancel_for_pipeline") => {
            let pipeline_id = body
                .payload
                .get("pipeline_id")
                .or_else(|| body.payload.get("root_pipeline_id"))
                .and_then(Value::as_str)
                .unwrap_or("");
            let cancelled = cancel_for_pipeline(&state, pipeline_id).await?;
            Ok(Json(json!({ "ok": true, "cancelled_count": cancelled })))
        }
        ("ai.pipeline_sessions", "authorize_run_stream") => {
            let caller = resolve_internal_caller(&state.pool, &headers, payload_user_id).await?;
            let run_id = body
                .payload
                .get("run_id")
                .and_then(Value::as_i64)
                .ok_or_else(|| PluginError::bad_request("缺少 run_id 参数。"))?;
            let _ = authorize_pipeline_run_stream(&state.pool, &caller, run_id).await?;
            let run = load_serialized_run(&state.pool, run_id)
                .await?
                .ok_or_else(|| PluginError::not_found("运行不存在。"))?;
            Ok(Json(run))
        }
        ("ai.run_cleanup.pipeline_platform_token", "cleanup" | "call") => {
            let deleted = cleanup_pipeline_platform_token(&state.pool, &body.payload).await?;
            Ok(Json(json!({ "ok": true, "deleted": deleted })))
        }
        ("agent.module_provider.ai_runtime", "get_module_catalog") => {
            let global_config = load_global_ai_config(&state.pool).await?;
            Ok(Json(build_ai_runtime_module_catalog(&global_config)))
        }
        ("agent.module_provider.ai_runtime", "get_module_specs") => {
            let global_config = load_global_ai_config(&state.pool).await?;
            Ok(Json(build_ai_runtime_module_specs(
                &global_config,
                &body.payload,
            )))
        }
        ("agent.module_provider.ai_runtime", "set_module_version") => {
            let module_id = body
                .payload
                .get("module_id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim();
            if module_id != "runtime.node" {
                return Err(PluginError::bad_request(format!(
                    "不支持更新模块：{module_id}"
                )));
            }
            let version = body
                .payload
                .get("version")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim()
                .to_string();
            if !version.is_empty() && !is_valid_version(&version) {
                return Err(PluginError::bad_request("版本号格式无效。"));
            }
            let providers = discover_providers(
                &state.pool,
                &state.http_client,
                &state.host_url,
                &state.internal_token,
            )
            .await;

            let mut transaction = state
                .pool
                .begin()
                .await
                .map_err(|error| PluginError::internal(format!("开启更新模块版本事务失败：{error}")))?;
            let existing: Option<Value> = sqlx::query_scalar(
                "SELECT config FROM public.plugin_system_pluginglobalconfig
                 WHERE plugin_id = $1
                 FOR UPDATE",
            )
            .bind(PLUGIN_ID)
            .fetch_optional(&mut *transaction)
            .await
            .map_err(|error| PluginError::internal(format!("锁定全局 AI 配置失败：{error}")))?;

            let mut next_raw = existing
                .and_then(|value| value.as_object().cloned())
                .unwrap_or_default();
            let mut execution_map = next_raw
                .get("execution")
                .and_then(Value::as_object)
                .cloned()
                .unwrap_or_default();
            execution_map.insert("node_version".to_string(), Value::String(version.clone()));
            next_raw.insert("execution".to_string(), Value::Object(execution_map));

            let normalized = normalize_global_config(&Value::Object(next_raw), &providers)?;
            let _ = sqlx::query(
                "INSERT INTO public.plugin_system_pluginglobalconfig
                 (plugin_id, config, secrets, created_at, updated_at)
                 VALUES ($1, $2, '{}'::jsonb, NOW(), NOW())
                 ON CONFLICT (plugin_id) DO UPDATE
                 SET config = EXCLUDED.config, updated_at = NOW()",
            )
            .bind(PLUGIN_ID)
            .bind(&normalized)
            .execute(&mut *transaction)
            .await
            .map_err(|error| PluginError::internal(format!("保存全局 AI 模块版本失败：{error}")))?;
            transaction
                .commit()
                .await
                .map_err(|error| PluginError::internal(format!("提交全局 AI 模块版本失败：{error}")))?;

            let synced = sync_online_ai_agents(&state).await;
            let saved_version = normalized
                .pointer("/execution/node_version")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            Ok(Json(json!({
                "module_id": "runtime.node",
                "version": saved_version,
                "synced_agent_ids": synced
            })))
        }
        _ => Err(PluginError::not_found(format!(
            "AI 插件不支持服务调用：{service_name}.{}",
            body.method
        ))),
    }
}

#[cfg(test)]
mod tests;
