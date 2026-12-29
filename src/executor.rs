use std::collections::{BTreeMap, HashMap, HashSet};
use std::sync::{Arc, RwLock};
use std::time::{Duration, Instant};

use axum::http::HeaderMap;
use chrono::{DateTime, Utc};
use serde_json::{Map, Value, json};
use sqlx::{PgPool, Row};
use tokio::sync::broadcast;

use crate::AiPluginState;
use crate::auth::{ACTION_AGENT_RUN, CallerUser, require_plugin_manage, require_project_action};
use crate::config::{
    ResolvedAgent, execution_config_from_global, find_dangerous_workspace_mode_reason,
    is_valid_source, load_global_ai_config, load_project_ai_config,
    normalize_execution_agent_ids, resolve_project_agent, validate_mcp_servers,
    validate_model_name, validate_runtime_options,
};
use crate::error::PluginError;
use crate::providers::{
    discover_providers, invoke_provider_auth_status_command, invoke_provider_build_command,
    invoke_provider_create_parse_state, invoke_provider_finalize,
    invoke_provider_list_models_command, invoke_provider_list_models_http_request,
    invoke_provider_parse_auth_status, invoke_provider_parse_models_http_response,
    invoke_provider_parse_models_output, invoke_provider_parse_stdout_line,
    invoke_provider_resolve_presets, invoke_provider_version_command,
    resolve_provider_plugin_id, strip_ansi,
};
use crate::runner::{
    AI_SANDBOX_WORKSPACE, CLIENT_AGENT_TARGET_PREFIX, build_client_agent_launcher,
    cancel_remote_agent_task, check_vpn_healthy, decrypt_secret_text,
    dispatch_streaming_code_task, encrypt_secret_text, fetch_vpn_proxy_env, fetch_vpn_status,
    parse_client_agent_target, run_agent_check_command, run_agent_http_probe,
    stream_agent_task_events, validate_transport_argv, validate_transport_env,
    validate_transport_temp_files,
};

pub const MAX_PROMPT_CHARS: usize = 200_000;
pub const TERMINAL_RUN_STATUSES: [&str; 4] = ["succeeded", "failed", "cancelled", "timeout"];
pub const ACTIVE_RUN_STATUSES: [&str; 2] = ["queued", "running"];
const LEGACY_AUTOMATION_SOURCES: [&str; 3] = ["pipeline", "autotest", "client_agent"];
const HEARTBEAT_INTERVAL_SECONDS: u64 = 10;
const STDERR_TAIL_LIMIT_CHARS: usize = 16 * 1024;

#[derive(Default)]
pub struct RunNotifier {
    channels: RwLock<HashMap<i64, broadcast::Sender<i32>>>,
}

impl RunNotifier {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn subscribe(&self, run_id: i64) -> broadcast::Receiver<i32> {
        let mut guard = self.channels.write().unwrap();
        let sender = guard
            .entry(run_id)
            .or_insert_with(|| broadcast::channel(256).0);
        sender.subscribe()
    }

    pub fn publish(&self, run_id: i64, seq: i32) {
        let guard = self.channels.read().unwrap();
        if let Some(sender) = guard.get(&run_id) {
            let _ = sender.send(seq);
        }
    }

    pub fn remove_if_empty(&self, run_id: i64) {
        let mut guard = self.channels.write().unwrap();
        if let Some(sender) = guard.get(&run_id) {
            if sender.receiver_count() == 0 {
                guard.remove(&run_id);
            }
        }
    }
}

#[derive(Debug, Clone)]
pub struct MachineAccountRecord {
    pub id: i64,
    pub client_agent_id: i32,
    pub provider_key: String,
    pub auth_mode: String,
    pub credentials: Value,
    pub secret_env_encrypted: String,
    pub max_concurrency: i32,
    pub egress: String,
    pub status: String,
    pub cli_version: String,
    pub checked_at: Option<DateTime<Utc>>,
    pub error: String,
    pub available_models: Value,
    pub created_at: Option<DateTime<Utc>>,
    pub updated_at: Option<DateTime<Utc>>,
}

impl MachineAccountRecord {
    pub fn from_row(row: &sqlx::postgres::PgRow) -> Self {
        Self {
            id: row.try_get("id").unwrap_or_default(),
            client_agent_id: row.try_get("client_agent_id").unwrap_or_default(),
            provider_key: row.try_get("provider_key").unwrap_or_default(),
            auth_mode: row
                .try_get("auth_mode")
                .unwrap_or_else(|_| "api_key".to_string()),
            credentials: row.try_get("credentials").unwrap_or_else(|_| json!({})),
            secret_env_encrypted: row.try_get("secret_env_encrypted").unwrap_or_default(),
            max_concurrency: row.try_get("max_concurrency").unwrap_or(2),
            egress: row
                .try_get("egress")
                .unwrap_or_else(|_| "direct".to_string()),
            status: row
                .try_get("status")
                .unwrap_or_else(|_| "unknown".to_string()),
            cli_version: row.try_get("cli_version").unwrap_or_default(),
            checked_at: row.try_get("checked_at").ok().flatten(),
            error: row.try_get("error").unwrap_or_default(),
            available_models: row
                .try_get("available_models")
                .unwrap_or_else(|_| json!([])),
            created_at: row.try_get("created_at").ok(),
            updated_at: row.try_get("updated_at").ok(),
        }
    }

    pub fn home_mode(&self) -> &'static str {
        if self.auth_mode == "browser_oauth" {
            "provider_auth"
        } else {
            "session"
        }
    }
}

#[derive(Debug, Clone)]
pub struct StartRunRequest {
    pub project_id: i64,
    pub prompt: String,
    pub agent_id: String,
    pub session_id: Option<i64>,
    pub external_session_key: String,
    pub native_session_id: String,
    pub model: String,
    pub execution_mode: String,
    pub reasoning_effort: String,
    pub options: Option<Value>,
    pub source: String,
    pub quota_pool: String,
    pub trusted_internal: bool,
    pub mcp_servers: Option<Value>,
    pub prompt_prefix: String,
    pub context_attachments: Option<Value>,
    pub cleanup_handlers: Option<Value>,
    pub caller_meta: Option<Value>,
    pub timeout_seconds: Option<i64>,
    pub bypass_user_limit: bool,
    pub knowledge_dataset_ids: Option<Vec<String>>,
    pub knowledge_retrieval_mode: String,
    pub user_message_metadata: Option<Value>,
    pub defer_cleanup: bool,
    pub execution_target: String,
}

#[derive(Debug, Default)]
pub struct RunCollector {
    pub deltas: Vec<String>,
    pub thoughts: Vec<String>,
    pub message_text: Option<String>,
    pub tool_calls: Vec<Value>,
    tool_index: HashMap<String, usize>,
    pub usage: Map<String, Value>,
    pub errors: Vec<String>,
    pub native_session_id: String,
}

impl RunCollector {
    pub fn add(&mut self, event: &Value) {
        let event_type = event.get("type").and_then(Value::as_str).unwrap_or("");
        match event_type {
            "session" => {
                if self.native_session_id.is_empty() {
                    if let Some(native_id) = event
                        .get("native_session_id")
                        .and_then(Value::as_str)
                        .map(str::trim)
                        .filter(|value| !value.is_empty())
                    {
                        self.native_session_id = native_id.to_string();
                    }
                }
            }
            "delta" => {
                if let Some(text) = event.get("text").and_then(Value::as_str) {
                    if !text.is_empty() {
                        self.deltas.push(text.to_string());
                    }
                }
            }
            "thought" => {
                if let Some(text) = event.get("text").and_then(Value::as_str) {
                    if !text.is_empty() {
                        self.thoughts.push(text.to_string());
                    }
                }
            }
            "message" => {
                let text = event
                    .get("text")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string();
                self.message_text = Some(text);
            }
            "tool_call" => {
                let call_id = event
                    .get("id")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string();
                let name = event
                    .get("name")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string();
                let input = event.get("input").cloned().unwrap_or(Value::Null);
                let position = self.tool_calls.len();
                self.tool_calls.push(json!({
                    "id": call_id,
                    "name": name,
                    "input": input,
                    "output": null,
                    "is_error": false
                }));
                if !call_id.is_empty() {
                    self.tool_index.insert(call_id, position);
                }
            }
            "tool_result" => {
                let call_id = event
                    .get("id")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string();
                let output = event.get("output").cloned().unwrap_or(Value::Null);
                let is_error = event
                    .get("is_error")
                    .and_then(Value::as_bool)
                    .unwrap_or(false);
                if let Some(&position) = self.tool_index.get(&call_id) {
                    if let Some(object) = self
                        .tool_calls
                        .get_mut(position)
                        .and_then(Value::as_object_mut)
                    {
                        object.insert("output".to_string(), output);
                        object.insert("is_error".to_string(), Value::Bool(is_error));
                    }
                } else {
                    self.tool_calls.push(json!({
                        "id": call_id,
                        "name": "",
                        "input": null,
                        "output": output,
                        "is_error": is_error
                    }));
                }
            }
            "usage" => {
                if let Some(object) = event.as_object() {
                    for (key, value) in object {
                        if key != "type" && !value.is_null() {
                            self.usage.insert(key.clone(), value.clone());
                        }
                    }
                }
            }
            "error" => {
                let message = event
                    .get("message")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string();
                self.errors.push(message);
            }
            _ => {}
        }
    }

    pub fn text(&self) -> String {
        let joined = self.deltas.concat();
        let message_text = self.message_text.as_deref().unwrap_or("");
        if joined.trim().is_empty() {
            return message_text.to_string();
        }
        if !message_text.is_empty() {
            if message_text.starts_with(&joined) && message_text.len() > joined.len() {
                return message_text.to_string();
            }
            if let Some(last_delta) = self.deltas.last() {
                let stripped_tail = last_delta.trim_start_matches(['\r', '\n']);
                if !stripped_tail.is_empty()
                    && message_text.starts_with(stripped_tail)
                    && message_text.len() > stripped_tail.len()
                {
                    let leading_len = last_delta.len() - stripped_tail.len();
                    let leading_whitespace = &last_delta[..leading_len];
                    let prefix = self.deltas[..self.deltas.len() - 1].concat();
                    return format!("{prefix}{leading_whitespace}{message_text}");
                }
            }
        }
        joined
    }
}

pub fn event_payload_without_type(event: &Value) -> Value {
    let mut payload = Map::new();
    if let Some(object) = event.as_object() {
        for (key, value) in object {
            if key != "type" {
                payload.insert(key.clone(), value.clone());
            }
        }
    }
    Value::Object(payload)
}

pub fn is_terminal_run_status(status: &str) -> bool {
    TERMINAL_RUN_STATUSES.contains(&status)
}

pub fn is_active_run_status(status: &str) -> bool {
    ACTIVE_RUN_STATUSES.contains(&status)
}

pub fn parse_decrypted_secret_env(raw_json: &str) -> Result<BTreeMap<String, String>, PluginError> {
    let trimmed = raw_json.trim();
    if trimmed.is_empty() {
        return Ok(BTreeMap::new());
    }
    let parsed: Value = serde_json::from_str(trimmed)
        .map_err(|error| PluginError::internal(format!("解析已解密密钥环境变量失败：{error}")))?;
    let object = parsed
        .as_object()
        .ok_or_else(|| PluginError::internal("已解密密钥环境变量格式不是 JSON 对象。"))?;
    let mut result = BTreeMap::new();
    for (key, value) in object {
        let text = match value {
            Value::String(inner) => inner.clone(),
            Value::Null => String::new(),
            other => other.to_string(),
        };
        if !text.is_empty() {
            result.insert(key.clone(), text);
        }
    }
    Ok(result)
}

pub async fn decrypt_account_secret_env(
    state: &AiPluginState,
    account: &MachineAccountRecord,
) -> Result<BTreeMap<String, String>, PluginError> {
    if account.secret_env_encrypted.trim().is_empty() {
        return Ok(BTreeMap::new());
    }
    let plaintext = decrypt_secret_text(
        &state.http_client,
        &state.host_url,
        &state.internal_token,
        &account.secret_env_encrypted,
    )
    .await?;
    parse_decrypted_secret_env(&plaintext)
}

pub async fn resolve_account_env(
    state: &AiPluginState,
    account: &MachineAccountRecord,
) -> Result<BTreeMap<String, String>, PluginError> {
    let mut env = BTreeMap::new();
    if let Some(credentials) = account.credentials.as_object() {
        for (key, value) in credentials {
            let text = match value {
                Value::String(inner) => inner.clone(),
                Value::Null => String::new(),
                other => other.to_string(),
            };
            if !text.is_empty() {
                env.insert(key.clone(), text);
            }
        }
    }
    let secret_env = decrypt_account_secret_env(state, account).await?;
    for (key, value) in secret_env {
        env.insert(key, value);
    }
    if account.egress == "vpn" {
        let proxy_env = fetch_vpn_proxy_env(
            &state.http_client,
            &state.host_url,
            &state.internal_token,
            account.client_agent_id,
        )
        .await?;
        for (key, value) in proxy_env {
            env.insert(key, value);
        }
    }
    Ok(env)
}

pub async fn load_machine_account_by_id(
    pool: &PgPool,
    account_id: i64,
) -> Result<Option<MachineAccountRecord>, PluginError> {
    let row = sqlx::query(
        "SELECT id::bigint AS id, client_agent_id, provider_key, auth_mode, credentials,
                secret_env_encrypted, max_concurrency, egress, status, cli_version,
                checked_at, error, available_models, created_at, updated_at
         FROM public.chat_aimachineaccount
         WHERE id = $1
         LIMIT 1",
    )
    .bind(account_id)
    .fetch_optional(pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询构建机 AI 账号失败：{error}")))?;
    Ok(row.as_ref().map(MachineAccountRecord::from_row))
}

pub async fn load_machine_account_by_agent_provider(
    pool: &PgPool,
    client_agent_id: i32,
    provider_key: &str,
) -> Result<Option<MachineAccountRecord>, PluginError> {
    let row = sqlx::query(
        "SELECT id::bigint AS id, client_agent_id, provider_key, auth_mode, credentials,
                secret_env_encrypted, max_concurrency, egress, status, cli_version,
                checked_at, error, available_models, created_at, updated_at
         FROM public.chat_aimachineaccount
         WHERE client_agent_id = $1 AND provider_key = $2
         LIMIT 1",
    )
    .bind(client_agent_id)
    .bind(provider_key)
    .fetch_optional(pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询构建机 AI 账号失败：{error}")))?;
    Ok(row.as_ref().map(MachineAccountRecord::from_row))
}

async fn load_agent_runtime_state(
    pool: &PgPool,
    client_agent_id: i32,
) -> Result<Option<(String, String, Value)>, PluginError> {
    let row = sqlx::query(
        "SELECT name, status, COALESCE(modules_state, '[]'::jsonb) AS modules_state
         FROM public.client_agents_clientagent
         WHERE id = $1 AND revoked_at IS NULL
         LIMIT 1",
    )
    .bind(client_agent_id as i64)
    .fetch_optional(pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询构建机状态失败：{error}")))?;
    Ok(row.map(|record| {
        (
            record.try_get("name").unwrap_or_default(),
            record.try_get("status").unwrap_or_default(),
            record
                .try_get("modules_state")
                .unwrap_or_else(|_| json!([])),
        )
    }))
}

fn is_module_ready(modules_state: &Value, module_id: &str) -> bool {
    let Some(items) = modules_state.as_array() else {
        return false;
    };
    items.iter().any(|entry| {
        entry.get("id").and_then(Value::as_str) == Some(module_id)
            && entry
                .get("state")
                .and_then(Value::as_str)
                .is_some_and(|state| state.eq_ignore_ascii_case("ready"))
    })
}

async fn active_run_count_for_agent(
    pool: &PgPool,
    client_agent_id: i32,
    provider_key: &str,
) -> Result<i64, PluginError> {
    let prefix = format!("client_agent:{client_agent_id}:%");
    sqlx::query_scalar(
        "SELECT COUNT(*)::bigint
         FROM public.chat_agentrun
         WHERE status IN ('queued', 'running')
           AND provider = $1
           AND execution_target LIKE $2",
    )
    .bind(provider_key)
    .bind(prefix)
    .fetch_one(pool)
    .await
    .map_err(|error| PluginError::internal(format!("统计构建机活跃运行数失败：{error}")))
}

pub async fn eligible_pool_agents(
    state: &AiPluginState,
    project_config: &Value,
    provider_key: &str,
) -> Result<Vec<MachineAccountRecord>, PluginError> {
    let pool_ids = normalize_execution_agent_ids(project_config.get("execution_agent_ids"))?;
    if pool_ids.is_empty() {
        return Ok(Vec::new());
    }
    let module_id = format!("ai.{provider_key}");
    let mut candidates = Vec::new();
    for agent_id in pool_ids {
        let Some(account) =
            load_machine_account_by_agent_provider(&state.pool, agent_id as i32, provider_key)
                .await?
        else {
            continue;
        };
        let Some((_, status, modules_state)) =
            load_agent_runtime_state(&state.pool, agent_id as i32).await?
        else {
            continue;
        };
        if status != "ONLINE" || !is_module_ready(&modules_state, &module_id) {
            continue;
        }
        if account.egress == "vpn"
            && check_vpn_healthy(
                &state.http_client,
                &state.host_url,
                &state.internal_token,
                account.client_agent_id,
            )
            .await
            .is_err()
        {
            continue;
        }
        candidates.push(account);
    }
    Ok(candidates)
}

async fn select_execution_target(
    state: &AiPluginState,
    project_config: &Value,
    provider_key: &str,
    session_client_agent_id: Option<i32>,
    workspace_target: Option<(i32, String)>,
) -> Result<(String, MachineAccountRecord), PluginError> {
    if let Some((agent_id, workspace_name)) = workspace_target {
        let agent_info = load_agent_runtime_state(&state.pool, agent_id).await?;
        if agent_info
            .as_ref()
            .is_none_or(|(_, status, _)| status != "ONLINE")
        {
            return Err(PluginError::service_unavailable(
                "agent_offline",
                format!("工作区所在构建机 #{agent_id} 当前离线。"),
            ));
        }
        let account = load_machine_account_by_agent_provider(&state.pool, agent_id, provider_key)
            .await?
            .ok_or_else(|| {
                PluginError::with_code(
                    axum::http::StatusCode::BAD_REQUEST,
                    "account_missing",
                    format!("构建机 #{agent_id} 未配置厂商 {provider_key} 的 AI 账号。"),
                )
            })?;
        if account.egress == "vpn" {
            check_vpn_healthy(
                &state.http_client,
                &state.host_url,
                &state.internal_token,
                agent_id,
            )
            .await?;
        }
        return Ok((format!("client_agent:{agent_id}:{workspace_name}"), account));
    }

    if let Some(pinned_agent_id) = session_client_agent_id {
        let Some((agent_name, status, modules_state)) =
            load_agent_runtime_state(&state.pool, pinned_agent_id).await?
        else {
            return Err(PluginError::service_unavailable(
                "agent_offline",
                "会话绑定的构建机离线。",
            ));
        };
        if status != "ONLINE" {
            return Err(PluginError::service_unavailable(
                "agent_offline",
                "会话绑定的构建机离线。",
            ));
        }
        let module_id = format!("ai.{provider_key}");
        if !is_module_ready(&modules_state, &module_id) {
            return Err(PluginError::service_unavailable(
                "module_not_ready",
                format!("构建机 {agent_name} 未安装或未就绪模块 {module_id}。"),
            ));
        }
        let account =
            load_machine_account_by_agent_provider(&state.pool, pinned_agent_id, provider_key)
                .await?
                .ok_or_else(|| {
                    PluginError::with_code(
                        axum::http::StatusCode::BAD_REQUEST,
                        "account_missing",
                        format!("构建机 #{pinned_agent_id} 未配置厂商 {provider_key} 的 AI 账号。"),
                    )
                })?;
        if account.egress == "vpn" {
            check_vpn_healthy(
                &state.http_client,
                &state.host_url,
                &state.internal_token,
                pinned_agent_id,
            )
            .await?;
        }
        let active_count =
            active_run_count_for_agent(&state.pool, pinned_agent_id, provider_key).await?;
        if active_count >= account.max_concurrency as i64 {
            return Err(PluginError::too_many_requests(
                "会话绑定构建机的 AI 账号并发已满，请稍后再试。",
            ));
        }
        return Ok((
            format!("client_agent:{pinned_agent_id}:{AI_SANDBOX_WORKSPACE}"),
            account,
        ));
    }

    let candidates = eligible_pool_agents(state, project_config, provider_key).await?;
    if candidates.is_empty() {
        return Err(PluginError::service_unavailable(
            "no_execution_agent",
            "项目 AI 执行 Agent 池中没有可用的构建机。",
        ));
    }
    let mut best: Option<(i64, i32, MachineAccountRecord)> = None;
    for account in candidates {
        let active_count =
            active_run_count_for_agent(&state.pool, account.client_agent_id, provider_key).await?;
        if active_count >= account.max_concurrency as i64 {
            continue;
        }
        let candidate_rank = (active_count, account.client_agent_id);
        let should_replace = best
            .as_ref()
            .is_none_or(|(best_count, best_id, _)| candidate_rank < (*best_count, *best_id));
        if should_replace {
            best = Some((active_count, account.client_agent_id, account));
        }
    }
    let Some((_, chosen_id, chosen_account)) = best else {
        return Err(PluginError::too_many_requests("AI 执行 Agent 池并发已满。"));
    };
    Ok((
        format!("client_agent:{chosen_id}:{AI_SANDBOX_WORKSPACE}"),
        chosen_account,
    ))
}

fn normalize_cleanup_handlers(raw: Option<&Value>) -> Result<Vec<Value>, PluginError> {
    let Some(value) = raw else {
        return Ok(Vec::new());
    };
    if value.is_null() || value.as_str() == Some("") {
        return Ok(Vec::new());
    }
    let items = value
        .as_array()
        .ok_or_else(|| PluginError::bad_request("cleanup_handlers 必须是列表。"))?;
    let mut result = Vec::with_capacity(items.len());
    for (index, item) in items.iter().enumerate() {
        let object = item
            .as_object()
            .ok_or_else(|| PluginError::bad_request(format!("cleanup_handlers[{index}] 必须是对象。")))?;
        let handler = object
            .get("handler")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        if !is_valid_source(handler) {
            return Err(PluginError::bad_request(format!(
                "cleanup_handlers[{index}].handler 不合法。"
            )));
        }
        let payload = match object.get("payload") {
            None | Some(Value::Null) => json!({}),
            Some(Value::Object(map)) => Value::Object(map.clone()),
            _ => {
                return Err(PluginError::bad_request(format!(
                    "cleanup_handlers[{index}].payload 必须是对象。"
                )));
            }
        };
        result.push(json!({ "handler": handler, "payload": payload }));
    }
    Ok(result)
}

fn normalize_context_attachments(
    raw_attachments: Option<&Value>,
    knowledge_dataset_ids: Option<&[String]>,
    knowledge_retrieval_mode: &str,
) -> Result<Option<Map<String, Value>>, PluginError> {
    let has_explicit = raw_attachments.is_some();
    let has_legacy_kb =
        knowledge_dataset_ids.is_some() || !knowledge_retrieval_mode.trim().is_empty();
    if !has_explicit && !has_legacy_kb {
        return Ok(None);
    }
    let mut normalized = Map::new();
    if let Some(raw) = raw_attachments {
        let object = raw
            .as_object()
            .ok_or_else(|| PluginError::bad_request("context_attachments 必须是对象。"))?;
        for (raw_key, raw_value) in object {
            let key = raw_key.trim();
            if !is_valid_source(key) {
                return Err(PluginError::bad_request(format!(
                    "context_attachments 键名不合法：'{key}'。"
                )));
            }
            if raw_value.is_null()
                || raw_value.as_object().is_some_and(Map::is_empty)
            {
                continue;
            }
            let entry_object = raw_value.as_object().ok_or_else(|| {
                PluginError::bad_request(format!("context_attachments.{key} 必须是对象。"))
            })?;
            normalized.insert(key.to_string(), Value::Object(entry_object.clone()));
        }
    }
    if has_legacy_kb {
        let mut kb_entry = normalized
            .get("knowledge")
            .and_then(Value::as_object)
            .cloned()
            .unwrap_or_default();
        if let Some(ids) = knowledge_dataset_ids {
            let mut deduped = Vec::new();
            let mut seen = HashSet::new();
            for item in ids {
                let cleaned = item.trim();
                if !cleaned.is_empty() && seen.insert(cleaned.to_string()) {
                    deduped.push(Value::String(cleaned.to_string()));
                }
            }
            kb_entry.insert("dataset_ids".to_string(), Value::Array(deduped));
        }
        let mode = knowledge_retrieval_mode.trim();
        if !mode.is_empty() {
            kb_entry.insert("retrieval_mode".to_string(), Value::String(mode.to_string()));
        }
        let has_datasets = kb_entry
            .get("dataset_ids")
            .and_then(Value::as_array)
            .is_some_and(|items| !items.is_empty());
        if has_datasets {
            normalized.insert("knowledge".to_string(), Value::Object(kb_entry));
        } else {
            normalized.remove("knowledge");
        }
    }
    Ok(Some(normalized))
}

async fn call_context_provider_prepare_run(
    state: &AiPluginState,
    caller: &CallerUser,
    headers: Option<&HeaderMap>,
    provider_key: &str,
    project_id: i64,
    prompt: &str,
    agent_meta: &Value,
    config: &Value,
    timeout_seconds: i64,
) -> Option<Value> {
    let trimmed_host = state.host_url.trim().trim_end_matches('/');
    if trimmed_host.is_empty() {
        return None;
    }
    let url = format!(
        "{trimmed_host}/_internal/host/services/ai.context_provider.{provider_key}/call"
    );
    let mut request = state
        .http_client
        .post(&url)
        .timeout(Duration::from_secs(15))
        .header("x-tasknexus-user-id", caller.id.to_string());
    if !state.internal_token.trim().is_empty() {
        request = request.header("x-tasknexus-plugin-token", state.internal_token.trim());
    }
    if let Some(raw_headers) = headers {
        if let Some(username) = raw_headers
            .get("x-tasknexus-username")
            .and_then(|value| value.to_str().ok())
        {
            request = request.header("x-tasknexus-username", username);
        }
        if let Some(role) = raw_headers
            .get("x-tasknexus-role")
            .and_then(|value| value.to_str().ok())
        {
            request = request.header("x-tasknexus-role", role);
        }
    }
    let response = request
        .json(&json!({
            "method": "prepare_run",
            "payload": {
                "user_id": caller.id,
                "project_id": project_id,
                "prompt": prompt,
                "agent_meta": agent_meta,
                "config": config,
                "timeout_seconds": timeout_seconds
            }
        }))
        .send()
        .await
        .ok()?;
    if !response.status().is_success() {
        return None;
    }
    response.json::<Value>().await.ok().filter(Value::is_object)
}

pub async fn cleanup_run_resources(state: &AiPluginState, caller_meta: &Value, force: bool) {
    let Some(meta_object) = caller_meta.as_object() else {
        return;
    };
    if !force && meta_object.get("_defer_cleanup").and_then(Value::as_bool) == Some(true) {
        return;
    }
    let Some(handlers) = meta_object
        .get("_cleanup_handlers")
        .and_then(Value::as_array)
    else {
        return;
    };
    for entry in handlers {
        let Some(entry_object) = entry.as_object() else {
            continue;
        };
        let handler_key = entry_object
            .get("handler")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        let payload = entry_object
            .get("payload")
            .cloned()
            .filter(Value::is_object)
            .unwrap_or_else(|| json!({}));
        if handler_key.is_empty() {
            continue;
        }
        if handler_key == "pipeline_platform_token" {
            let _ = crate::pipeline::cleanup_pipeline_platform_token(&state.pool, &payload).await;
            continue;
        }
        let trimmed_host = state.host_url.trim().trim_end_matches('/');
        if trimmed_host.is_empty() {
            continue;
        }
        let url = format!(
            "{trimmed_host}/_internal/host/services/ai.run_cleanup.{handler_key}/call"
        );
        let mut request = state
            .http_client
            .post(&url)
            .timeout(Duration::from_secs(10));
        if !state.internal_token.trim().is_empty() {
            request = request.header("x-tasknexus-plugin-token", state.internal_token.trim());
        }
        let _ = request
            .json(&json!({ "method": "cleanup", "payload": payload }))
            .send()
            .await;
    }
}

pub async fn start_run(
    state: Arc<AiPluginState>,
    caller: &CallerUser,
    headers: Option<&HeaderMap>,
    request: StartRunRequest,
) -> Result<(Value, Value), PluginError> {
    let clean_source = if request.source.trim().is_empty() {
        "web".to_string()
    } else {
        request.source.trim().to_string()
    };
    if !is_valid_source(&clean_source) {
        return Err(PluginError::bad_request(
            "无效的 source（仅允许小写字母、数字、- 和 _，长度 1-32）。",
        ));
    }

    let clean_quota_pool = if !request.quota_pool.trim().is_empty() {
        let pool_name = request.quota_pool.trim().to_string();
        if !matches!(pool_name.as_str(), "user" | "automation") {
            return Err(PluginError::bad_request("quota_pool 必须是 user 或 automation。"));
        }
        if pool_name == "automation" && !request.trusted_internal {
            return Err(PluginError::forbidden(
                "仅内部可信调用方可使用 automation 配额池。",
            ));
        }
        pool_name
    } else if request.trusted_internal
        && (request.bypass_user_limit || LEGACY_AUTOMATION_SOURCES.contains(&clean_source.as_str()))
    {
        "automation".to_string()
    } else {
        "user".to_string()
    };

    if request.prompt.trim().is_empty() {
        return Err(PluginError::bad_request("prompt 不能为空。"));
    }
    if request.prompt.chars().count() > MAX_PROMPT_CHARS {
        return Err(PluginError::bad_request(format!(
            "prompt 不能超过 {MAX_PROMPT_CHARS} 个字符。"
        )));
    }

    let external_session_key = request.external_session_key.trim().to_string();
    let native_session_id = request.native_session_id.trim().to_string();
    let mode_count = usize::from(request.session_id.is_some())
        + usize::from(!external_session_key.is_empty())
        + usize::from(!native_session_id.is_empty());
    if mode_count > 1 {
        return Err(PluginError::bad_request(
            "session_id、external_session_key、native_session_id 只能三选一。",
        ));
    }

    let mut normalized_mcp_servers = validate_mcp_servers(request.mcp_servers.as_ref())?;
    if !normalized_mcp_servers.is_empty() && !request.trusted_internal {
        require_plugin_manage(&state.pool, caller, "动态挂载 MCP").await?;
    }
    let normalized_cleanup_handlers = if request.trusted_internal {
        normalize_cleanup_handlers(request.cleanup_handlers.as_ref())?
    } else {
        Vec::new()
    };
    let parsed_attachments = normalize_context_attachments(
        request.context_attachments.as_ref(),
        request.knowledge_dataset_ids.as_deref(),
        &request.knowledge_retrieval_mode,
    )?;

    let _ = require_project_action(&state.pool, caller, request.project_id, ACTION_AGENT_RUN).await?;

    let global_config = load_global_ai_config(&state.pool).await?;
    let project_config = load_project_ai_config(&state.pool, request.project_id).await?;
    let execution = execution_config_from_global(&global_config);
    let providers = discover_providers(
        &state.pool,
        &state.http_client,
        &state.host_url,
        &state.internal_token,
    )
    .await;

    let mut clean_caller_meta = Map::new();
    if let Some(meta_object) = request.caller_meta.as_ref().and_then(Value::as_object) {
        for (key, value) in meta_object {
            if !key.starts_with('_') {
                clean_caller_meta.insert(key.clone(), value.clone());
            }
        }
    }
    if let Some(timeout_value) = request.timeout_seconds {
        if timeout_value <= 0 {
            return Err(PluginError::bad_request("timeout_seconds 必须是正整数。"));
        }
        clean_caller_meta.insert(
            "timeout_seconds".to_string(),
            json!(timeout_value.min(execution.max_timeout_seconds)),
        );
    }

    let explicit_target = if request.trusted_internal {
        request.execution_target.trim().to_string()
    } else {
        String::new()
    };
    let workspace_target = if !explicit_target.is_empty() {
        if !explicit_target.starts_with(CLIENT_AGENT_TARGET_PREFIX) {
            return Err(PluginError::bad_request(format!(
                "不支持的执行目标：{explicit_target}"
            )));
        }
        parse_client_agent_target(&explicit_target)?
    } else {
        None
    };

    let mut prepared_cleanup_handlers: Vec<Value> = Vec::new();
    let result = start_run_transactional(
        &state,
        caller,
        headers,
        &request,
        &clean_source,
        &clean_quota_pool,
        &external_session_key,
        &native_session_id,
        &global_config,
        &project_config,
        &execution,
        &providers,
        workspace_target,
        &mut normalized_mcp_servers,
        &normalized_cleanup_handlers,
        &mut prepared_cleanup_handlers,
        parsed_attachments,
        clean_caller_meta,
    )
    .await;

    match result {
        Ok((run_id, run_json, session_json)) => {
            let state_for_spawn = Arc::clone(&state);
            tokio::spawn(async move {
                execute_agent_run(state_for_spawn, run_id).await;
            });
            Ok((run_json, session_json))
        }
        Err(error) => {
            if !prepared_cleanup_handlers.is_empty() {
                cleanup_run_resources(
                    &state,
                    &json!({ "_cleanup_handlers": prepared_cleanup_handlers }),
                    true,
                )
                .await;
            }
            Err(error)
        }
    }
}

#[allow(clippy::too_many_arguments)]
async fn start_run_transactional(
    state: &AiPluginState,
    caller: &CallerUser,
    headers: Option<&HeaderMap>,
    request: &StartRunRequest,
    clean_source: &str,
    clean_quota_pool: &str,
    external_session_key: &str,
    native_session_id: &str,
    global_config: &Value,
    project_config: &Value,
    execution: &crate::config::ExecutionConfig,
    providers: &BTreeMap<String, Value>,
    workspace_target: Option<(i32, String)>,
    normalized_mcp_servers: &mut Vec<Value>,
    normalized_cleanup_handlers: &[Value],
    prepared_cleanup_handlers: &mut Vec<Value>,
    parsed_attachments: Option<Map<String, Value>>,
    mut clean_caller_meta: Map<String, Value>,
) -> Result<(i64, Value, Value), PluginError> {
    let mut transaction = state
        .pool
        .begin()
        .await
        .map_err(|error| PluginError::internal(format!("开启运行事务失败：{error}")))?;

    let requested_agent_id = request.agent_id.trim();
    let session_row = if let Some(target_session_id) = request.session_id {
        let row = sqlx::query(
            "SELECT id::bigint AS id, project_id, agent_id, provider, client_agent_id,
                    title, source, COALESCE(model, '') AS model, native_session_id, legacy,
                    external_session_key, context_attachments, knowledge_dataset_ids,
                    created_at, updated_at
             FROM public.chat_chatsession
             WHERE id = $1 AND user_id = $2 AND project_id = $3
             FOR UPDATE",
        )
        .bind(target_session_id)
        .bind(caller.id)
        .bind(request.project_id as i32)
        .fetch_optional(&mut *transaction)
        .await
        .map_err(|error| PluginError::internal(format!("查询会话失败：{error}")))?
        .ok_or_else(|| PluginError::not_found("会话不存在。"))?;

        let session_source: String = row.try_get("source").unwrap_or_default();
        if clean_source == "web" && session_source != "web" {
            return Err(PluginError::not_found("会话不存在。"));
        }
        let legacy: bool = row.try_get("legacy").unwrap_or(false);
        let stored_agent_id: String = row.try_get("agent_id").unwrap_or_default();
        if legacy || stored_agent_id.is_empty() {
            return Err(PluginError::bad_request("这是旧版会话，只能查看，请新建会话。"));
        }
        if !requested_agent_id.is_empty() && requested_agent_id != stored_agent_id {
            return Err(PluginError::with_code(
                axum::http::StatusCode::BAD_REQUEST,
                "agent_switch_forbidden",
                "会话已绑定其它 Agent，不能切换。",
            ));
        }
        row
    } else {
        let agent = resolve_project_agent(global_config, project_config, requested_agent_id, providers)?;
        let resolved_agent_id = agent.id;
        if !native_session_id.is_empty() {
            let row = sqlx::query(
                "SELECT id::bigint AS id, project_id, agent_id, provider, client_agent_id,
                        title, source, COALESCE(model, '') AS model, native_session_id, legacy,
                        external_session_key, context_attachments, knowledge_dataset_ids,
                        created_at, updated_at
                 FROM public.chat_chatsession
                 WHERE user_id = $1 AND project_id = $2 AND agent_id = $3
                   AND native_session_id = $4
                   AND ($5 <> 'web' OR source = 'web')
                 ORDER BY id DESC
                 LIMIT 1
                 FOR UPDATE",
            )
            .bind(caller.id)
            .bind(request.project_id as i32)
            .bind(&resolved_agent_id)
            .bind(native_session_id)
            .bind(clean_source)
            .fetch_optional(&mut *transaction)
            .await
            .map_err(|error| PluginError::internal(format!("查询原生会话失败：{error}")))?
            .ok_or_else(|| PluginError::not_found("找不到属于你的该原生会话。"))?;
            let legacy: bool = row.try_get("legacy").unwrap_or(false);
            if legacy {
                return Err(PluginError::bad_request("这是旧版会话，只能查看，请新建会话。"));
            }
            row
        } else if !external_session_key.is_empty() {
            let existing = sqlx::query(
                "SELECT id::bigint AS id, project_id, agent_id, provider, client_agent_id,
                        title, source, COALESCE(model, '') AS model, native_session_id, legacy,
                        external_session_key, context_attachments, knowledge_dataset_ids,
                        created_at, updated_at
                 FROM public.chat_chatsession
                 WHERE user_id = $1 AND project_id = $2 AND agent_id = $3
                   AND external_session_key = $4
                 LIMIT 1
                 FOR UPDATE",
            )
            .bind(caller.id)
            .bind(request.project_id as i32)
            .bind(&resolved_agent_id)
            .bind(external_session_key)
            .fetch_optional(&mut *transaction)
            .await
            .map_err(|error| PluginError::internal(format!("查询外部会话键失败：{error}")))?;
            if let Some(row) = existing {
                let session_source: String = row.try_get("source").unwrap_or_default();
                if clean_source == "web" && session_source != "web" {
                    return Err(PluginError::not_found("会话不存在。"));
                }
                let legacy: bool = row.try_get("legacy").unwrap_or(false);
                if legacy {
                    return Err(PluginError::bad_request("这是旧版会话，只能查看，请新建会话。"));
                }
                row
            } else {
                sqlx::query(
                    "INSERT INTO public.chat_chatsession
                     (user_id, project_id, agent_id, provider, client_agent_id, legacy, model,
                      native_session_id, working_dir, home_dir, external_session_key,
                      knowledge_dataset_ids, context_attachments, source, title, created_at, updated_at)
                     VALUES ($1, $2, $3, '', NULL, false, NULL, '', '', '', $4, '[]'::jsonb, '{}'::jsonb, $5, 'New Chat', NOW(), NOW())
                     RETURNING id::bigint AS id, project_id, agent_id, provider, client_agent_id,
                               title, source, COALESCE(model, '') AS model, native_session_id, legacy,
                               external_session_key, context_attachments, knowledge_dataset_ids,
                               created_at, updated_at",
                )
                .bind(caller.id)
                .bind(request.project_id as i32)
                .bind(&resolved_agent_id)
                .bind(external_session_key)
                .bind(clean_source)
                .fetch_one(&mut *transaction)
                .await
                .map_err(|error| PluginError::internal(format!("创建外部会话失败：{error}")))?
            }
        } else {
            sqlx::query(
                "INSERT INTO public.chat_chatsession
                 (user_id, project_id, agent_id, provider, client_agent_id, legacy, model,
                  native_session_id, working_dir, home_dir, external_session_key,
                  knowledge_dataset_ids, context_attachments, source, title, created_at, updated_at)
                 VALUES ($1, $2, $3, '', NULL, false, NULL, '', '', '', '', '[]'::jsonb, '{}'::jsonb, $4, 'New Chat', NOW(), NOW())
                 RETURNING id::bigint AS id, project_id, agent_id, provider, client_agent_id,
                           title, source, COALESCE(model, '') AS model, native_session_id, legacy,
                           external_session_key, context_attachments, knowledge_dataset_ids,
                           created_at, updated_at",
            )
            .bind(caller.id)
            .bind(request.project_id as i32)
            .bind(&resolved_agent_id)
            .bind(clean_source)
            .fetch_one(&mut *transaction)
            .await
            .map_err(|error| PluginError::internal(format!("创建会话失败：{error}")))?
        }
    };

    let session_id: i64 = session_row.try_get("id").unwrap_or_default();
    let session_agent_id: String = session_row.try_get("agent_id").unwrap_or_default();
    let session_provider: String = session_row.try_get("provider").unwrap_or_default();
    let session_client_agent_id: Option<i32> = session_row.try_get("client_agent_id").ok().flatten();
    let session_model: String = session_row.try_get("model").unwrap_or_default();
    let session_title: String = session_row.try_get("title").unwrap_or_default();
    let stored_attachments: Value = session_row
        .try_get("context_attachments")
        .unwrap_or_else(|_| json!({}));
    let stored_kb_ids: Value = session_row
        .try_get("knowledge_dataset_ids")
        .unwrap_or_else(|_| json!([]));

    let agent: ResolvedAgent =
        resolve_project_agent(global_config, project_config, &session_agent_id, providers)?;
    if !agent.available {
        return Err(PluginError::service_unavailable(
            "provider_unavailable",
            agent.unavailable_reason,
        ));
    }

    let (run_target, machine_account) = select_execution_target(
        state,
        project_config,
        &agent.provider_key,
        session_client_agent_id,
        workspace_target,
    )
    .await?;

    if let Some(pinned_id) = session_client_agent_id {
        if pinned_id != machine_account.client_agent_id {
            return Err(PluginError::with_code(
                axum::http::StatusCode::BAD_REQUEST,
                "execution_target_switch_forbidden",
                "当前会话已绑定固定执行目标，多轮对话期间不允许切换执行目标。",
            ));
        }
    }
    if request.session_id.is_some() {
        let previous_target: Option<String> = sqlx::query_scalar(
            "SELECT execution_target FROM public.chat_agentrun
             WHERE session_id = $1
             ORDER BY id DESC
             LIMIT 1",
        )
        .bind(session_id)
        .fetch_optional(&mut *transaction)
        .await
        .map_err(|error| PluginError::internal(format!("查询历史执行目标失败：{error}")))?;
        if let Some(previous) = previous_target.filter(|text| !text.is_empty()) {
            if previous != run_target {
                return Err(PluginError::with_code(
                    axum::http::StatusCode::BAD_REQUEST,
                    "execution_target_switch_forbidden",
                    "当前会话已绑定固定执行目标，多轮对话期间不允许切换执行目标。",
                ));
            }
        }
    }

    let requested_model = if !request.model.trim().is_empty() {
        request.model.trim()
    } else {
        session_model.as_str()
    };
    let resolved_model = agent.resolve_model(requested_model)?;

    let plugin_id = resolve_provider_plugin_id(&state.pool, &agent.provider_key).await;
    let mut resolved_options = agent.runtime_default_options();
    let (preset_options, ignored_presets) = invoke_provider_resolve_presets(
        &state.http_client,
        &state.host_url,
        &state.internal_token,
        &plugin_id,
        &agent.provider_key,
        &agent.metadata,
        &request.execution_mode,
        &request.reasoning_effort,
    )
    .await?;
    if !preset_options.is_empty() {
        let validated_presets = validate_runtime_options(
            Some(&Value::Object(preset_options)),
            Some(&agent.metadata),
            "presets",
        )?;
        for (option_key, option_value) in validated_presets {
            resolved_options.insert(option_key, option_value);
        }
    }
    if let Some(raw_options) = request.options.as_ref() {
        let validated_options =
            validate_runtime_options(Some(raw_options), Some(&agent.metadata), "options")?;
        for (option_key, option_value) in validated_options {
            resolved_options.insert(option_key, option_value);
        }
    }

    let is_trusted_autotest = request.trusted_internal && clean_source == "autotest";
    if !is_trusted_autotest {
        let dangerous_reason = find_dangerous_workspace_mode_reason(
            Some(&agent.metadata),
            &request.execution_mode,
            &resolved_options,
        );
        let allow_dangerous = project_config
            .get("allow_workspace_dangerous_mode")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        if !dangerous_reason.is_empty() && !allow_dangerous {
            return Err(PluginError::forbidden_with_code(
                "workspace_dangerous_mode_forbidden",
                format!(
                    "当前项目未开启「允许在构建机上使用高权限模式」，禁止使用高权限选项（{dangerous_reason}）。请改用 read_only / workspace_edit，或在项目设置 → AI 配置中开启。"
                ),
            ));
        }
    }

    let session_busy: bool = sqlx::query_scalar(
        "SELECT EXISTS(
             SELECT 1 FROM public.chat_agentrun
             WHERE session_id = $1 AND status IN ('queued', 'running')
         )",
    )
    .bind(session_id)
    .fetch_one(&mut *transaction)
    .await
    .map_err(|error| PluginError::internal(format!("检查会话活跃状态失败：{error}")))?;
    if session_busy {
        return Err(PluginError::conflict(
            "session_busy",
            "该会话已有进行中的运行，请等待结束或先停止。",
        ));
    }

    let total_active: i64 = sqlx::query_scalar(
        "SELECT COUNT(*)::bigint FROM public.chat_agentrun WHERE status IN ('queued', 'running')",
    )
    .fetch_one(&mut *transaction)
    .await
    .map_err(|error| PluginError::internal(format!("检查全局并发上限失败：{error}")))?;
    if total_active >= execution.max_concurrency {
        return Err(PluginError::too_many_requests("AI Agent 并发已满，请稍后再试。"));
    }

    if clean_quota_pool == "automation" {
        let project_auto_active: i64 = sqlx::query_scalar(
            "SELECT COUNT(*)::bigint FROM public.chat_agentrun
             WHERE status IN ('queued', 'running')
               AND project_id = $1
               AND quota_pool = 'automation'",
        )
        .bind(request.project_id as i32)
        .fetch_one(&mut *transaction)
        .await
        .map_err(|error| PluginError::internal(format!("检查自动化并发上限失败：{error}")))?;
        if project_auto_active >= execution.max_automation_concurrency {
            return Err(PluginError::too_many_requests(format!(
                "该项目自动化 AI 并发已满（最多 {} 个），请稍后再试。",
                execution.max_automation_concurrency
            )));
        }
    } else {
        let user_active: i64 = sqlx::query_scalar(
            "SELECT COUNT(*)::bigint FROM public.chat_agentrun
             WHERE status IN ('queued', 'running')
               AND user_id = $1
               AND quota_pool = 'user'",
        )
        .bind(caller.id)
        .fetch_one(&mut *transaction)
        .await
        .map_err(|error| PluginError::internal(format!("检查个人并发上限失败：{error}")))?;
        if user_active >= execution.max_runs_per_user {
            return Err(PluginError::too_many_requests(format!(
                "每人最多同时运行 {} 个 Agent，请等待已有运行结束。",
                execution.max_runs_per_user
            )));
        }
    }

    let (next_attachments, next_kb_ids) = if let Some(explicit_attachments) = parsed_attachments {
        let kb_ids = explicit_attachments
            .get("knowledge")
            .and_then(|entry| entry.get("dataset_ids"))
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default();
        (Value::Object(explicit_attachments), Value::Array(kb_ids))
    } else {
        (stored_attachments, stored_kb_ids)
    };

    let mut effective_attachments = next_attachments.as_object().cloned().unwrap_or_default();
    if !effective_attachments.contains_key("knowledge") {
        if let Some(kb_array) = next_kb_ids.as_array().filter(|items| !items.is_empty()) {
            effective_attachments.insert(
                "knowledge".to_string(),
                json!({ "dataset_ids": kb_array }),
            );
        }
    }

    let mut prompt_prefixes = Vec::new();
    if !request.prompt_prefix.trim().is_empty() {
        prompt_prefixes.push(request.prompt_prefix.trim().to_string());
    }
    let mut citations = Vec::new();
    let effective_timeout = clean_caller_meta
        .get("timeout_seconds")
        .and_then(Value::as_i64)
        .unwrap_or(agent.timeout_seconds);

    for (context_key, attachment_config) in &effective_attachments {
        if !attachment_config.is_object()
            || attachment_config.as_object().is_some_and(Map::is_empty)
        {
            continue;
        }
        let Some(prepared) = call_context_provider_prepare_run(
            state,
            caller,
            headers,
            context_key,
            request.project_id,
            &request.prompt,
            &agent.metadata,
            attachment_config,
            effective_timeout,
        )
        .await
        else {
            continue;
        };
        if let Ok(extra_cleanup) = normalize_cleanup_handlers(prepared.get("cleanup_handlers")) {
            prepared_cleanup_handlers.extend(extra_cleanup);
        }
        if let Some(extra_mcp) = prepared.get("mcp_servers") {
            let validated = validate_mcp_servers(Some(extra_mcp))?;
            normalized_mcp_servers.extend(validated);
        }
        if let Some(prefix) = prepared
            .get("prompt_prefix")
            .and_then(Value::as_str)
            .map(str::trim)
            .filter(|text| !text.is_empty())
        {
            prompt_prefixes.push(prefix.to_string());
        }
        if let Some(prepared_citations) = prepared.get("citations").and_then(Value::as_array) {
            for item in prepared_citations {
                if item.is_object() {
                    citations.push(item.clone());
                }
            }
        }
        if let Some(prepared_meta) = prepared.get("meta").and_then(Value::as_object) {
            for (meta_key, meta_value) in prepared_meta {
                if !meta_key.starts_with('_') {
                    clean_caller_meta.insert(meta_key.clone(), meta_value.clone());
                }
            }
        }
    }

    if !normalized_mcp_servers.is_empty() {
        let supports_mcp = agent
            .metadata
            .get("supports_dynamic_mcp")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        if !supports_mcp {
            return Err(PluginError::bad_request(format!(
                "Agent {}（{}）不支持按次动态挂载 MCP 服务。",
                agent.name, agent.provider_key
            )));
        }
        *normalized_mcp_servers =
            validate_mcp_servers(Some(&Value::Array(normalized_mcp_servers.clone())))?;
    }

    if !prompt_prefixes.is_empty() {
        clean_caller_meta.insert(
            "_prompt_prefix".to_string(),
            Value::String(prompt_prefixes.join("\n\n")),
        );
    }
    if !citations.is_empty() {
        clean_caller_meta.insert("_citations".to_string(), Value::Array(citations));
    }
    if !ignored_presets.is_empty() {
        clean_caller_meta.insert("ignored_presets".to_string(), json!(ignored_presets));
    }
    let mut all_cleanup = normalized_cleanup_handlers.to_vec();
    all_cleanup.extend(prepared_cleanup_handlers.iter().cloned());
    if !all_cleanup.is_empty() {
        clean_caller_meta.insert("_cleanup_handlers".to_string(), Value::Array(all_cleanup));
    }
    if request.trusted_internal {
        clean_caller_meta.insert("_trusted_internal".to_string(), Value::Bool(true));
    }
    if request.trusted_internal && request.defer_cleanup {
        clean_caller_meta.insert("_defer_cleanup".to_string(), Value::Bool(true));
    }

    let message_metadata = if request.trusted_internal {
        request
            .user_message_metadata
            .clone()
            .filter(Value::is_object)
            .unwrap_or_else(|| json!({}))
    } else {
        json!({})
    };

    let user_message_id: i64 = sqlx::query_scalar(
        "INSERT INTO public.chat_chatmessage (session_id, role, content, metadata, created_at)
         VALUES ($1, 'user', $2, $3, NOW())
         RETURNING id::bigint",
    )
    .bind(session_id)
    .bind(&request.prompt)
    .bind(&message_metadata)
    .fetch_one(&mut *transaction)
    .await
    .map_err(|error| PluginError::internal(format!("保存用户消息失败：{error}")))?;

    let runtime_secrets_encrypted = if !normalized_mcp_servers.is_empty() {
        let serialized = serde_json::to_string(&json!({
            "mcp_servers": normalized_mcp_servers
        }))
        .map_err(|error| PluginError::internal(format!("序列化运行期密钥失败：{error}")))?;
        encrypt_secret_text(
            &state.http_client,
            &state.host_url,
            &state.internal_token,
            &serialized,
        )
        .await?
    } else {
        String::new()
    };

    let run_row = sqlx::query(
        "INSERT INTO public.chat_agentrun
         (session_id, user_id, project_id, agent_id, provider, model, source, quota_pool,
          options, status, cancel_requested, exit_code, error, usage, last_seq,
          user_message_id, assistant_message_id, heartbeat_at, caller_meta, execution_target,
          runtime_secrets_encrypted, created_at, started_at, finished_at)
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, 'queued', false, NULL, '', '{}'::jsonb, 0,
                 $10, NULL, NULL, $11, $12, $13, NOW(), NULL, NULL)
         RETURNING id::bigint AS id, session_id::bigint AS session_id, project_id, agent_id,
                   provider, model, source, quota_pool, execution_target, options, status,
                   cancel_requested, exit_code, error, usage, last_seq,
                   assistant_message_id::bigint AS assistant_message_id, caller_meta,
                   created_at, started_at, finished_at",
    )
    .bind(session_id)
    .bind(caller.id)
    .bind(request.project_id as i32)
    .bind(&agent.id)
    .bind(&agent.provider_key)
    .bind(&resolved_model)
    .bind(clean_source)
    .bind(clean_quota_pool)
    .bind(Value::Object(resolved_options))
    .bind(user_message_id)
    .bind(Value::Object(clean_caller_meta))
    .bind(&run_target)
    .bind(&runtime_secrets_encrypted)
    .fetch_one(&mut *transaction)
    .await
    .map_err(|error| PluginError::internal(format!("创建 Agent 运行记录失败：{error}")))?;

    let run_id: i64 = run_row.try_get("id").unwrap_or_default();
    let next_provider = if session_provider.is_empty() {
        agent.provider_key.clone()
    } else {
        session_provider
    };
    let next_client_agent_id = session_client_agent_id.unwrap_or(machine_account.client_agent_id);
    let next_title = if session_title.is_empty() || session_title == "New Chat" {
        crate::title_from_prompt(&request.prompt)
    } else {
        session_title
    };

    let updated_session = sqlx::query(
        "UPDATE public.chat_chatsession
         SET provider = $2,
             client_agent_id = $3,
             model = $4,
             title = $5,
             context_attachments = $6,
             knowledge_dataset_ids = $7,
             updated_at = NOW()
         WHERE id = $1
         RETURNING id::bigint AS id, project_id, agent_id, provider, client_agent_id,
                   title, source, model, native_session_id, legacy, external_session_key,
                   context_attachments, knowledge_dataset_ids, created_at, updated_at",
    )
    .bind(session_id)
    .bind(&next_provider)
    .bind(next_client_agent_id)
    .bind(if resolved_model.is_empty() {
        None
    } else {
        Some(resolved_model)
    })
    .bind(&next_title)
    .bind(&next_attachments)
    .bind(&next_kb_ids)
    .fetch_one(&mut *transaction)
    .await
    .map_err(|error| PluginError::internal(format!("更新会话环境绑定失败：{error}")))?;

    transaction
        .commit()
        .await
        .map_err(|error| PluginError::internal(format!("提交运行事务失败：{error}")))?;

    let run_json = crate::serialize_run_row(&run_row);
    let session_json = crate::serialize_session_row(&updated_session, Some(run_id));
    Ok((run_id, run_json, session_json))
}

async fn claim_run(pool: &PgPool, run_id: i64) -> Result<bool, PluginError> {
    let mut transaction = pool
        .begin()
        .await
        .map_err(|error| PluginError::internal(format!("开启认领运行事务失败：{error}")))?;
    let row = sqlx::query(
        "SELECT id::bigint AS id, caller_meta
         FROM public.chat_agentrun
         WHERE id = $1 AND status = 'queued' AND cancel_requested = false
         FOR UPDATE",
    )
    .bind(run_id)
    .fetch_optional(&mut *transaction)
    .await
    .map_err(|error| PluginError::internal(format!("认领运行记录失败：{error}")))?;
    let Some(record) = row else {
        return Ok(false);
    };
    let mut caller_meta = record
        .try_get::<Value, _>("caller_meta")
        .ok()
        .and_then(|value| value.as_object().cloned())
        .unwrap_or_default();
    caller_meta.insert("_worker_epoch".to_string(), json!(1));
    caller_meta.insert("_flushed_event_index".to_string(), json!(0));
    let _ = sqlx::query(
        "UPDATE public.chat_agentrun
         SET status = 'running',
             started_at = NOW(),
             heartbeat_at = NOW(),
             caller_meta = $2
         WHERE id = $1",
    )
    .bind(run_id)
    .bind(Value::Object(caller_meta))
    .execute(&mut *transaction)
    .await
    .map_err(|error| PluginError::internal(format!("更新运行中状态失败：{error}")))?;
    transaction
        .commit()
        .await
        .map_err(|error| PluginError::internal(format!("提交认领运行事务失败：{error}")))?;
    Ok(true)
}

pub async fn append_run_event(
    state: &AiPluginState,
    run_id: i64,
    event_type: &str,
    payload: &Value,
) -> Result<i32, PluginError> {
    let mut transaction = state
        .pool
        .begin()
        .await
        .map_err(|error| PluginError::internal(format!("开启事件写入事务失败：{error}")))?;
    let last_seq: Option<i32> = sqlx::query_scalar(
        "SELECT last_seq FROM public.chat_agentrun WHERE id = $1 FOR UPDATE",
    )
    .bind(run_id)
    .fetch_optional(&mut *transaction)
    .await
    .map_err(|error| PluginError::internal(format!("锁定运行记录写入事件失败：{error}")))?;
    let Some(current_seq) = last_seq else {
        return Ok(0);
    };
    let next_seq = current_seq + 1;
    let _ = sqlx::query(
        "INSERT INTO public.chat_agentrunevent (run_id, seq, type, payload, created_at)
         VALUES ($1, $2, $3, $4, NOW())",
    )
    .bind(run_id)
    .bind(next_seq)
    .bind(event_type)
    .bind(payload)
    .execute(&mut *transaction)
    .await
    .map_err(|error| PluginError::internal(format!("写入运行事件失败：{error}")))?;
    let _ = sqlx::query(
        "UPDATE public.chat_agentrun
         SET last_seq = $2, heartbeat_at = NOW()
         WHERE id = $1",
    )
    .bind(run_id)
    .bind(next_seq)
    .execute(&mut *transaction)
    .await
    .map_err(|error| PluginError::internal(format!("更新运行事件序号失败：{error}")))?;
    transaction
        .commit()
        .await
        .map_err(|error| PluginError::internal(format!("提交运行事件事务失败：{error}")))?;
    state.run_notifier.publish(run_id, next_seq);
    Ok(next_seq)
}

async fn persist_agent_task_id(
    pool: &PgPool,
    run_id: i64,
    agent_task_id: i64,
) -> Result<(), PluginError> {
    let mut transaction = pool
        .begin()
        .await
        .map_err(|error| PluginError::internal(format!("开启记录远端任务事务失败：{error}")))?;
    let row = sqlx::query(
        "SELECT caller_meta FROM public.chat_agentrun WHERE id = $1 FOR UPDATE",
    )
    .bind(run_id)
    .fetch_optional(&mut *transaction)
    .await
    .map_err(|error| PluginError::internal(format!("查询运行记录失败：{error}")))?;
    if let Some(record) = row {
        let mut meta = record
            .try_get::<Value, _>("caller_meta")
            .ok()
            .and_then(|value| value.as_object().cloned())
            .unwrap_or_default();
        meta.insert("_agent_task_id".to_string(), json!(agent_task_id));
        let _ = sqlx::query(
            "UPDATE public.chat_agentrun
             SET caller_meta = $2, heartbeat_at = NOW()
             WHERE id = $1",
        )
        .bind(run_id)
        .bind(Value::Object(meta))
        .execute(&mut *transaction)
        .await
        .map_err(|error| PluginError::internal(format!("保存远端任务标识失败：{error}")))?;
    }
    transaction
        .commit()
        .await
        .map_err(|error| PluginError::internal(format!("提交远端任务标识失败：{error}")))?;
    Ok(())
}

pub async fn execute_agent_run(state: Arc<AiPluginState>, run_id: i64) {
    let claimed = match claim_run(&state.pool, run_id).await {
        Ok(value) => value,
        Err(_) => return,
    };
    if !claimed {
        return;
    }
    let _ = append_run_event(&state, run_id, "status", &json!({ "status": "running" })).await;

    let run_row = match sqlx::query(
        "SELECT r.id::bigint AS id, r.session_id::bigint AS session_id, r.project_id, r.agent_id,
                r.provider, r.model, r.source, r.options, r.caller_meta, r.execution_target,
                r.runtime_secrets_encrypted, COALESCE(m.content, '') AS prompt,
                COALESCE(s.native_session_id, '') AS native_session_id
         FROM public.chat_agentrun r
         JOIN public.chat_chatsession s ON s.id = r.session_id
         LEFT JOIN public.chat_chatmessage m ON m.id = r.user_message_id
         WHERE r.id = $1
         LIMIT 1",
    )
    .bind(run_id)
    .fetch_optional(&state.pool)
    .await
    {
        Ok(Some(row)) => row,
        _ => return,
    };

    let session_id: i64 = run_row.try_get("session_id").unwrap_or_default();
    let project_id: i32 = run_row.try_get("project_id").unwrap_or_default();
    let agent_id: String = run_row.try_get("agent_id").unwrap_or_default();
    let model: String = run_row.try_get("model").unwrap_or_default();
    let source: String = run_row.try_get("source").unwrap_or_default();
    let run_options: Value = run_row.try_get("options").unwrap_or_else(|_| json!({}));
    let caller_meta: Value = run_row.try_get("caller_meta").unwrap_or_else(|_| json!({}));
    let execution_target: String = run_row.try_get("execution_target").unwrap_or_default();
    let runtime_secrets_encrypted: String = run_row
        .try_get("runtime_secrets_encrypted")
        .unwrap_or_default();
    let base_prompt: String = run_row.try_get("prompt").unwrap_or_default();
    let mut current_native_session_id: String =
        run_row.try_get("native_session_id").unwrap_or_default();

    let mut collector = RunCollector::default();
    let mut exit_info: Option<Value> = None;
    let mut transport_error = String::new();
    let mut stderr_tail = String::new();

    let execution_result: Result<(), PluginError> = async {
        let global_config = load_global_ai_config(&state.pool).await?;
        let project_config = load_project_ai_config(&state.pool, project_id as i64).await?;
        let execution = execution_config_from_global(&global_config);
        let providers = discover_providers(
            &state.pool,
            &state.http_client,
            &state.host_url,
            &state.internal_token,
        )
        .await;
        let agent = resolve_project_agent(&global_config, &project_config, &agent_id, &providers)?;
        if !agent.available {
            return Err(PluginError::service_unavailable(
                "provider_unavailable",
                agent.unavailable_reason,
            ));
        }

        let prompt_prefix = caller_meta
            .get("_prompt_prefix")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        let prompt = if prompt_prefix.is_empty() {
            base_prompt.clone()
        } else {
            format!("{prompt_prefix}\n\n{base_prompt}")
        };

        let Some((client_agent_id, workspace_name)) =
            parse_client_agent_target(&execution_target)?
        else {
            return Err(PluginError::bad_request(
                "无效的执行目标，仅支持通过 TaskNexus Agent 执行。",
            ));
        };

        let account =
            load_machine_account_by_agent_provider(&state.pool, client_agent_id, &agent.provider_key)
                .await?
                .ok_or_else(|| {
                    PluginError::bad_request(format!(
                        "构建机 #{client_agent_id} 未配置厂商 {} 的 AI 账号。",
                        agent.provider_key
                    ))
                })?;

        if account.egress == "vpn" {
            check_vpn_healthy(
                &state.http_client,
                &state.host_url,
                &state.internal_token,
                client_agent_id,
            )
            .await?;
        }

        let mcp_servers: Vec<Value> = if !runtime_secrets_encrypted.trim().is_empty() {
            let decrypted = decrypt_secret_text(
                &state.http_client,
                &state.host_url,
                &state.internal_token,
                &runtime_secrets_encrypted,
            )
            .await?;
            let parsed: Value = serde_json::from_str(&decrypted)
                .map_err(|error| PluginError::internal(format!("解析运行期密钥载荷失败：{error}")))?;
            parsed
                .get("mcp_servers")
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_default()
        } else {
            Vec::new()
        };

        let mut effective_options = agent.options.clone();
        if let Some(run_opt_map) = run_options.as_object() {
            for (option_key, option_value) in run_opt_map {
                effective_options.insert(option_key.clone(), option_value.clone());
            }
        }
        let is_trusted_autotest =
            caller_meta.get("_trusted_internal").and_then(Value::as_bool) == Some(true)
                && source == "autotest";
        if !is_trusted_autotest {
            let dangerous_reason =
                find_dangerous_workspace_mode_reason(Some(&agent.metadata), "", &effective_options);
            let allow_dangerous = project_config
                .get("allow_workspace_dangerous_mode")
                .and_then(Value::as_bool)
                .unwrap_or(false);
            if !dangerous_reason.is_empty() && !allow_dangerous {
                return Err(PluginError::forbidden_with_code(
                    "workspace_dangerous_mode_forbidden",
                    format!(
                        "当前项目未开启「允许在构建机上使用高权限模式」，禁止使用高权限选项（{dangerous_reason}）。"
                    ),
                ));
            }
        }

        let plugin_id = resolve_provider_plugin_id(&state.pool, &agent.provider_key).await;
        let build_request = json!({
            "prompt": prompt,
            "executable": agent.executable,
            "model": model,
            "native_session_id": current_native_session_id,
            "extra_args": agent.extra_args,
            "options": Value::Object(effective_options),
            "mcp_servers": mcp_servers,
            "runtime_dir": "__TN_RUNTIME_DIR__"
        });
        let built_command = invoke_provider_build_command(
            &state.http_client,
            &state.host_url,
            &state.internal_token,
            &plugin_id,
            &agent.provider_key,
            &build_request,
        )
        .await?;

        let mut run_env = agent.env.clone();
        let account_env = resolve_account_env(&state, &account).await?;
        for (key, value) in account_env {
            run_env.insert(key, value);
        }
        for (key, value) in built_command.env {
            run_env.insert(key, value);
        }

        let clean_argv = validate_transport_argv(&built_command.argv)?;
        let clean_env = validate_transport_env(&run_env)?;
        let clean_temp_files = validate_transport_temp_files(&built_command.temp_files)?;

        let override_timeout = caller_meta.get("timeout_seconds").and_then(Value::as_i64);
        let effective_timeout = override_timeout
            .map(|value| value.min(execution.max_timeout_seconds))
            .unwrap_or(agent.timeout_seconds);
        let cwd_mode = if workspace_name == AI_SANDBOX_WORKSPACE {
            "session_sandbox"
        } else {
            "workspace"
        };
        let home_mode = account.home_mode();
        let (code_content, dispatch_env) = build_client_agent_launcher(
            &run_id.to_string(),
            &session_id.to_string(),
            &workspace_name,
            &agent.provider_key,
            &clean_argv,
            built_command.stdin.as_deref(),
            &clean_env,
            &clean_temp_files,
            effective_timeout,
            cwd_mode,
            home_mode,
        )?;

        let mut parse_state = invoke_provider_create_parse_state(
            &state.http_client,
            &state.host_url,
            &state.internal_token,
            &plugin_id,
            &agent.provider_key,
        )
        .await;

        let workspace_id = caller_meta.get("workspace_id").and_then(Value::as_i64);
        let pipeline_id = caller_meta
            .get("pipeline_id")
            .and_then(Value::as_str)
            .unwrap_or("");
        let dispatched = dispatch_streaming_code_task(
            &state.http_client,
            &state.host_url,
            &state.internal_token,
            client_agent_id,
            &workspace_name,
            workspace_id,
            pipeline_id,
            &code_content,
            &dispatch_env,
            effective_timeout,
        )
        .await?;

        persist_agent_task_id(&state.pool, run_id, dispatched.task_id).await?;

        let (stop_tx, mut stop_rx) = tokio::sync::oneshot::channel::<()>();
        let heartbeat_state = Arc::clone(&state);
        let dispatched_task_id = dispatched.task_id;
        let heartbeat_handle = tokio::spawn(async move {
            let mut cancel_sent = false;
            let mut ticker = tokio::time::interval(Duration::from_secs(HEARTBEAT_INTERVAL_SECONDS));
            ticker.tick().await;
            loop {
                tokio::select! {
                    _ = &mut stop_rx => break,
                    _ = ticker.tick() => {
                        let row = sqlx::query(
                            "SELECT status, cancel_requested FROM public.chat_agentrun WHERE id = $1 LIMIT 1",
                        )
                        .bind(run_id)
                        .fetch_optional(&heartbeat_state.pool)
                        .await
                        .ok()
                        .flatten();
                        let Some(record) = row else {
                            break;
                        };
                        let status: String = record.try_get("status").unwrap_or_default();
                        if status != "running" {
                            break;
                        }
                        let _ = sqlx::query(
                            "UPDATE public.chat_agentrun SET heartbeat_at = NOW() WHERE id = $1 AND status = 'running'",
                        )
                        .bind(run_id)
                        .execute(&heartbeat_state.pool)
                        .await;
                        let cancel_requested: bool = record.try_get("cancel_requested").unwrap_or(false);
                        if cancel_requested && !cancel_sent {
                            cancel_sent = true;
                            let _ = cancel_remote_agent_task(
                                &heartbeat_state.pool,
                                &heartbeat_state.http_client,
                                &heartbeat_state.host_url,
                                &heartbeat_state.internal_token,
                                client_agent_id,
                                dispatched_task_id,
                            )
                            .await;
                        }
                    }
                }
            }
        });

        let (event_sender, mut event_receiver) = tokio::sync::mpsc::channel::<Value>(128);
        let producer = stream_agent_task_events(
            &state.pool,
            &state.agent_logs_dir,
            &dispatched,
            effective_timeout,
            event_sender,
        );
        let consumer = async {
            while let Some(item) = event_receiver.recv().await {
                match item.get("type").and_then(Value::as_str) {
                    Some("stdout") => {
                        let line = item.get("line").and_then(Value::as_str).unwrap_or("");
                        let events = invoke_provider_parse_stdout_line(
                            &state.http_client,
                            &state.host_url,
                            &state.internal_token,
                            &plugin_id,
                            &agent.provider_key,
                            line,
                            &mut parse_state,
                        )
                        .await;
                        for event in events {
                            handle_parsed_event(
                                &state,
                                run_id,
                                session_id,
                                &mut current_native_session_id,
                                &mut collector,
                                &event,
                            )
                            .await?;
                        }
                    }
                    Some("stderr") => {
                        let line = item.get("line").and_then(Value::as_str).unwrap_or("");
                        stderr_tail.push_str(line);
                        stderr_tail.push('\n');
                        if stderr_tail.len() > STDERR_TAIL_LIMIT_CHARS {
                            let trim_start = stderr_tail
                                .char_indices()
                                .rev()
                                .take(STDERR_TAIL_LIMIT_CHARS)
                                .last()
                                .map(|(index, _)| index)
                                .unwrap_or(0);
                            stderr_tail.drain(..trim_start);
                        }
                    }
                    Some("exit") => {
                        exit_info = Some(item);
                    }
                    Some("error") => {
                        transport_error = item
                            .get("message")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_string();
                    }
                    _ => {}
                }
            }
            Ok::<(), PluginError>(())
        };
        let (producer_result, consumer_result) = tokio::join!(producer, consumer);

        let _ = stop_tx.send(());
        let _ = heartbeat_handle.await;
        producer_result?;
        consumer_result?;

        let final_stderr = exit_info
            .as_ref()
            .and_then(|info| info.get("stderr_tail"))
            .and_then(Value::as_str)
            .filter(|text| !text.is_empty())
            .unwrap_or(&stderr_tail)
            .to_string();
        let return_code = exit_info
            .as_ref()
            .and_then(|info| info.get("return_code"))
            .and_then(Value::as_i64)
            .map(|code| code as i32)
            .unwrap_or(-1);
        let finalized_events = invoke_provider_finalize(
            &state.http_client,
            &state.host_url,
            &state.internal_token,
            &plugin_id,
            &agent.provider_key,
            return_code,
            &final_stderr,
            &mut parse_state,
        )
        .await;
        for event in finalized_events {
            handle_parsed_event(
                &state,
                run_id,
                session_id,
                &mut current_native_session_id,
                &mut collector,
                &event,
            )
            .await?;
        }

        Ok(())
    }
    .await;

    if let Err(error) = execution_result {
        transport_error = error.message;
    }

    complete_agent_run(
        &state,
        run_id,
        session_id,
        &current_native_session_id,
        &collector,
        exit_info.as_ref(),
        &transport_error,
    )
    .await;
}

async fn handle_parsed_event(
    state: &AiPluginState,
    run_id: i64,
    session_id: i64,
    current_native_session_id: &mut String,
    collector: &mut RunCollector,
    event: &Value,
) -> Result<(), PluginError> {
    collector.add(event);
    let event_type = event.get("type").and_then(Value::as_str).unwrap_or("");
    if event_type == "session" {
        let native_id = event
            .get("native_session_id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim();
        if !native_id.is_empty() && current_native_session_id.is_empty() {
            *current_native_session_id = native_id.to_string();
            let _ = sqlx::query(
                "UPDATE public.chat_chatsession
                 SET native_session_id = $2
                 WHERE id = $1 AND native_session_id = ''",
            )
            .bind(session_id)
            .bind(native_id)
            .execute(&state.pool)
            .await;
        }
    }
    let payload = event_payload_without_type(event);
    let _ = append_run_event(state, run_id, event_type, &payload).await?;
    Ok(())
}

async fn complete_agent_run(
    state: &AiPluginState,
    run_id: i64,
    session_id: i64,
    current_native_session_id: &str,
    collector: &RunCollector,
    exit_info: Option<&Value>,
    transport_error: &str,
) {
    let row = match sqlx::query(
        "SELECT status, cancel_requested, caller_meta FROM public.chat_agentrun WHERE id = $1 LIMIT 1",
    )
    .bind(run_id)
    .fetch_optional(&state.pool)
    .await
    {
        Ok(Some(record)) => record,
        _ => return,
    };
    let current_status: String = row.try_get("status").unwrap_or_default();
    if current_status != "running" {
        return;
    }
    let cancel_requested: bool = row.try_get("cancel_requested").unwrap_or(false);
    let current_meta: Value = row.try_get("caller_meta").unwrap_or_else(|_| json!({}));

    let return_code = exit_info
        .and_then(|info| info.get("return_code"))
        .and_then(Value::as_i64)
        .map(|code| code as i32);
    let exit_cancelled = exit_info
        .and_then(|info| info.get("cancelled"))
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let exit_timed_out = exit_info
        .and_then(|info| info.get("timed_out"))
        .and_then(Value::as_bool)
        .unwrap_or(false);

    let mut already_emitted = false;
    let (status, error_message) = if exit_cancelled || cancel_requested {
        ("cancelled", "已取消。".to_string())
    } else if exit_timed_out {
        ("timeout", "运行超时，已终止。".to_string())
    } else if !transport_error.is_empty() {
        ("failed", transport_error.to_string())
    } else if !matches!(return_code, Some(0) | None) || !collector.errors.is_empty() {
        let emitted: Vec<&str> = collector
            .errors
            .iter()
            .map(String::as_str)
            .filter(|text| !text.is_empty())
            .collect();
        if !emitted.is_empty() {
            already_emitted = true;
            ("failed", emitted.join("\n"))
        } else {
            (
                "failed",
                format!("进程退出码 {}。", return_code.unwrap_or(-1)),
            )
        }
    } else if return_code.is_none() {
        ("failed", "构建机代理没有返回退出信息。".to_string())
    } else {
        ("succeeded", String::new())
    };

    if !error_message.is_empty() && status != "succeeded" && !already_emitted {
        let _ = append_run_event(state, run_id, "error", &json!({ "message": error_message })).await;
    }

    let text = collector.text();
    let native_id = if !current_native_session_id.is_empty() {
        current_native_session_id.to_string()
    } else {
        collector.native_session_id.clone()
    };
    let mut metadata = json!({
        "run_id": run_id,
        "tool_calls": collector.tool_calls,
        "thoughts": collector.thoughts.concat(),
        "usage": Value::Object(collector.usage.clone()),
        "native_session_id": native_id,
        "status": status
    });
    if let Some(citations) = current_meta
        .get("_citations")
        .and_then(Value::as_array)
        .filter(|items| !items.is_empty())
    {
        if let Some(map) = metadata.as_object_mut() {
            map.insert("citations".to_string(), Value::Array(citations.clone()));
        }
    }

    let Ok(mut transaction) = state.pool.begin().await else {
        return;
    };
    let locked_meta: Option<(String, Value, i32)> = sqlx::query(
        "SELECT status, caller_meta, last_seq FROM public.chat_agentrun WHERE id = $1 FOR UPDATE",
    )
    .bind(run_id)
    .fetch_optional(&mut *transaction)
    .await
    .ok()
    .flatten()
    .map(|record| {
        (
            record.try_get("status").unwrap_or_default(),
            record.try_get("caller_meta").unwrap_or_else(|_| json!({})),
            record.try_get("last_seq").unwrap_or(0),
        )
    });
    let Some((locked_status, meta_for_cleanup, last_seq)) = locked_meta else {
        return;
    };
    if locked_status != "running" {
        return;
    }

    let (message_role, message_content) = if !text.trim().is_empty() {
        ("assistant", text)
    } else {
        (
            "error",
            if error_message.is_empty() {
                "没有输出。".to_string()
            } else {
                error_message.clone()
            },
        )
    };
    let assistant_message_id: Option<i64> = sqlx::query_scalar(
        "INSERT INTO public.chat_chatmessage (session_id, role, content, metadata, created_at)
         VALUES ($1, $2, $3, $4, NOW())
         RETURNING id::bigint",
    )
    .bind(session_id)
    .bind(message_role)
    .bind(&message_content)
    .bind(&metadata)
    .fetch_optional(&mut *transaction)
    .await
    .ok()
    .flatten();

    let _ = sqlx::query(
        "UPDATE public.chat_agentrun
         SET status = $2,
             error = $3,
             exit_code = $4,
             usage = $5,
             assistant_message_id = $6,
             runtime_secrets_encrypted = '',
             finished_at = NOW(),
             heartbeat_at = NOW()
         WHERE id = $1",
    )
    .bind(run_id)
    .bind(status)
    .bind(&error_message)
    .bind(return_code)
    .bind(Value::Object(collector.usage.clone()))
    .bind(assistant_message_id)
    .execute(&mut *transaction)
    .await;

    let _ = sqlx::query("UPDATE public.chat_chatsession SET updated_at = NOW() WHERE id = $1")
        .bind(session_id)
        .execute(&mut *transaction)
        .await;

    if transaction.commit().await.is_ok() {
        cleanup_run_resources(state, &meta_for_cleanup, false).await;
        state.run_notifier.publish(run_id, last_seq);
    }
}

pub async fn finish_run_terminal(
    state: &AiPluginState,
    run_id: i64,
    status: &str,
    error_message: &str,
    exit_code: Option<i32>,
) -> Result<bool, PluginError> {
    let row = sqlx::query(
        "UPDATE public.chat_agentrun
         SET status = $2,
             error = $3,
             exit_code = COALESCE($4, exit_code),
             runtime_secrets_encrypted = '',
             finished_at = NOW()
         WHERE id = $1 AND status IN ('queued', 'running')
         RETURNING caller_meta, last_seq",
    )
    .bind(run_id)
    .bind(status)
    .bind(error_message)
    .bind(exit_code)
    .fetch_optional(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("终止运行记录失败：{error}")))?;
    let Some(record) = row else {
        return Ok(false);
    };
    let caller_meta: Value = record.try_get("caller_meta").unwrap_or_else(|_| json!({}));
    let last_seq: i32 = record.try_get("last_seq").unwrap_or(0);
    cleanup_run_resources(state, &caller_meta, false).await;
    state.run_notifier.publish(run_id, last_seq);
    Ok(true)
}

pub async fn cancel_on_runner(state: &AiPluginState, run_id: i64) {
    let row = sqlx::query(
        "SELECT execution_target, caller_meta FROM public.chat_agentrun WHERE id = $1 LIMIT 1",
    )
    .bind(run_id)
    .fetch_optional(&state.pool)
    .await
    .ok()
    .flatten();
    let Some(record) = row else {
        return;
    };
    let target: String = record.try_get("execution_target").unwrap_or_default();
    let caller_meta: Value = record.try_get("caller_meta").unwrap_or_else(|_| json!({}));
    let Some((client_agent_id, _)) = parse_client_agent_target(&target).ok().flatten() else {
        return;
    };
    let Some(agent_task_id) = caller_meta.get("_agent_task_id").and_then(Value::as_i64) else {
        return;
    };
    let _ = cancel_remote_agent_task(
        &state.pool,
        &state.http_client,
        &state.host_url,
        &state.internal_token,
        client_agent_id,
        agent_task_id,
    )
    .await;
}

pub async fn cancel_run_by_id(state: &AiPluginState, run_id: i64) -> Result<Option<Value>, PluginError> {
    let row = sqlx::query(
        "SELECT id::bigint AS id, status, caller_meta
         FROM public.chat_agentrun
         WHERE id = $1
         LIMIT 1",
    )
    .bind(run_id)
    .fetch_optional(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询运行记录失败：{error}")))?;
    let Some(record) = row else {
        return Ok(None);
    };
    let status: String = record.try_get("status").unwrap_or_default();
    let caller_meta: Value = record.try_get("caller_meta").unwrap_or_else(|_| json!({}));
    if is_active_run_status(&status) {
        let _ = sqlx::query("UPDATE public.chat_agentrun SET cancel_requested = true WHERE id = $1")
            .bind(run_id)
            .execute(&state.pool)
            .await
            .map_err(|error| PluginError::internal(format!("标记取消运行失败：{error}")))?;
        let cancelled_queued = sqlx::query(
            "UPDATE public.chat_agentrun
             SET status = 'cancelled',
                 error = '已取消。',
                 runtime_secrets_encrypted = '',
                 finished_at = NOW()
             WHERE id = $1 AND status = 'queued'
             RETURNING last_seq",
        )
        .bind(run_id)
        .fetch_optional(&state.pool)
        .await
        .map_err(|error| PluginError::internal(format!("取消排队中运行失败：{error}")))?;
        if let Some(queued_row) = cancelled_queued {
            let last_seq: i32 = queued_row.try_get("last_seq").unwrap_or(0);
            cleanup_run_resources(state, &caller_meta, false).await;
            state.run_notifier.publish(run_id, last_seq);
        } else {
            cancel_on_runner(state, run_id).await;
        }
    }
    let updated = load_serialized_run(&state.pool, run_id).await?;
    Ok(updated)
}

pub async fn load_serialized_run(pool: &PgPool, run_id: i64) -> Result<Option<Value>, PluginError> {
    let row = sqlx::query(
        "SELECT id::bigint AS id, session_id::bigint AS session_id, project_id, agent_id,
                provider, model, source, quota_pool, execution_target, options, status,
                cancel_requested, exit_code, error, usage, last_seq,
                assistant_message_id::bigint AS assistant_message_id, caller_meta,
                created_at, started_at, finished_at
         FROM public.chat_agentrun
         WHERE id = $1
         LIMIT 1",
    )
    .bind(run_id)
    .fetch_optional(pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询运行记录失败：{error}")))?;
    Ok(row.as_ref().map(crate::serialize_run_row))
}

pub async fn fetch_events_after(
    pool: &PgPool,
    run_id: i64,
    after_seq: i32,
    limit: i64,
) -> Result<Vec<Value>, PluginError> {
    let rows = sqlx::query(
        "SELECT seq, type, payload
         FROM public.chat_agentrunevent
         WHERE run_id = $1 AND seq > $2
         ORDER BY seq ASC
         LIMIT $3",
    )
    .bind(run_id)
    .bind(after_seq)
    .bind(limit)
    .fetch_all(pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询运行事件失败：{error}")))?;
    Ok(rows
        .into_iter()
        .map(|row| {
            json!({
                "seq": row.try_get::<i32, _>("seq").unwrap_or_default(),
                "type": row.try_get::<String, _>("type").unwrap_or_default(),
                "payload": row.try_get::<Value, _>("payload").unwrap_or_else(|_| json!({}))
            })
        })
        .collect())
}

pub async fn get_run_snapshot(
    pool: &PgPool,
    run_id: i64,
    after_seq: i32,
) -> Result<Option<Value>, PluginError> {
    let row = sqlx::query(
        "SELECT r.id::bigint AS id, r.session_id::bigint AS session_id, r.agent_id,
                r.provider, r.model, r.status, r.error, r.exit_code, r.usage, r.last_seq,
                COALESCE(m.content, '') AS assistant_content,
                COALESCE(m.metadata, '{}'::jsonb) AS assistant_metadata
         FROM public.chat_agentrun r
         LEFT JOIN public.chat_chatmessage m ON m.id = r.assistant_message_id
         WHERE r.id = $1
         LIMIT 1",
    )
    .bind(run_id)
    .fetch_optional(pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询运行快照失败：{error}")))?;
    let Some(record) = row else {
        return Ok(None);
    };
    let events = fetch_events_after(pool, run_id, after_seq, 500).await?;
    Ok(Some(json!({
        "id": record.try_get::<i64, _>("id").unwrap_or(run_id),
        "session_id": record.try_get::<i64, _>("session_id").unwrap_or_default(),
        "agent_id": record.try_get::<String, _>("agent_id").unwrap_or_default(),
        "provider": record.try_get::<String, _>("provider").unwrap_or_default(),
        "model": record.try_get::<String, _>("model").unwrap_or_default(),
        "status": record.try_get::<String, _>("status").unwrap_or_default(),
        "error": record.try_get::<String, _>("error").unwrap_or_default(),
        "exit_code": record.try_get::<Option<i32>, _>("exit_code").ok().flatten(),
        "usage": record.try_get::<Value, _>("usage").unwrap_or_else(|_| json!({})),
        "last_seq": record.try_get::<i32, _>("last_seq").unwrap_or(0),
        "assistant_content": record.try_get::<String, _>("assistant_content").unwrap_or_default(),
        "assistant_metadata": record.try_get::<Value, _>("assistant_metadata").unwrap_or_else(|_| json!({})),
        "events": events
    })))
}

pub async fn wait_for_run(
    state: &AiPluginState,
    run_id: i64,
    timeout_seconds: f64,
) -> Result<Option<Value>, PluginError> {
    let mut receiver = state.run_notifier.subscribe(run_id);
    let deadline = Instant::now() + Duration::from_secs_f64(timeout_seconds.max(0.0));
    loop {
        let Some(run) = load_serialized_run(&state.pool, run_id).await? else {
            return Ok(None);
        };
        let status = run.get("status").and_then(Value::as_str).unwrap_or("");
        if is_terminal_run_status(status) {
            return Ok(Some(run));
        }
        let now = Instant::now();
        if now >= deadline {
            return Ok(Some(run));
        }
        let wait_step = (deadline - now).min(Duration::from_millis(500));
        let _ = tokio::time::timeout(wait_step, receiver.recv()).await;
    }
}

pub async fn probe_machine_auth_status(
    state: &AiPluginState,
    plugin_id: &str,
    provider_key: &str,
    metadata: &Value,
    executable: &str,
    client_agent_id: i32,
    env: &BTreeMap<String, String>,
) -> Value {
    let secret_keys: Vec<String> = metadata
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
    let api_key_configured = secret_keys
        .iter()
        .any(|key| env.get(key).is_some_and(|value| !value.trim().is_empty()));
    let adc_enabled = env
        .get("AGY_ADC_AUTH")
        .is_some_and(|value| matches!(value.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes" | "on"));

    let Some(argv) = invoke_provider_auth_status_command(
        &state.http_client,
        &state.host_url,
        &state.internal_token,
        plugin_id,
        provider_key,
        metadata,
        executable,
    )
    .await
    else {
        return json!({
            "api_key_configured": api_key_configured,
            "adc_enabled": adc_enabled,
            "cli_login": {
                "supported": false,
                "logged_in": false,
                "auth_method": if api_key_configured { "api_key" } else { "none" },
                "account": "",
                "detail": "",
                "error": ""
            }
        });
    };

    let check_result = run_agent_check_command(
        &state.pool,
        &state.http_client,
        &state.host_url,
        &state.internal_token,
        &state.agent_logs_dir,
        client_agent_id,
        provider_key,
        &argv,
        "provider_auth",
        env,
        15,
    )
    .await;

    let output = match check_result {
        Ok(result) => result,
        Err(error) => {
            return json!({
                "api_key_configured": api_key_configured,
                "adc_enabled": adc_enabled,
                "cli_login": {
                    "supported": true,
                    "logged_in": false,
                    "auth_method": "unknown",
                    "account": "",
                    "detail": "",
                    "error": format!("构建机不可用：{}", error.message)
                }
            });
        }
    };

    let return_code = output.return_code.unwrap_or(-1);
    let parsed = invoke_provider_parse_auth_status(
        &state.http_client,
        &state.host_url,
        &state.internal_token,
        plugin_id,
        provider_key,
        return_code,
        &output.stdout,
        &output.stderr,
    )
    .await;

    let cli_login = if let Some(parsed_status) = parsed {
        let logged_in = parsed_status
            .get("logged_in")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        let auth_method = parsed_status
            .get("auth_method")
            .and_then(Value::as_str)
            .filter(|value| !value.is_empty())
            .unwrap_or(if logged_in { "browser_oauth" } else { "none" });
        json!({
            "supported": true,
            "logged_in": logged_in,
            "auth_method": auth_method,
            "account": parsed_status.get("account").and_then(Value::as_str).unwrap_or(""),
            "detail": parsed_status.get("detail").and_then(Value::as_str).unwrap_or(""),
            "error": parsed_status.get("error").and_then(Value::as_str).unwrap_or("")
        })
    } else {
        let fallback_text = if !output.stdout.is_empty() {
            strip_ansi(&output.stdout)
        } else {
            strip_ansi(&output.stderr)
        };
        let detail: String = fallback_text.trim().chars().take(300).collect();
        json!({
            "supported": true,
            "logged_in": output.ok,
            "auth_method": if output.ok { "browser_oauth" } else { "none" },
            "account": "",
            "detail": detail,
            "error": if output.ok { "" } else { output.error.as_str() }
        })
    };

    json!({
        "api_key_configured": api_key_configured,
        "adc_enabled": adc_enabled,
        "cli_login": cli_login
    })
}

pub async fn run_account_check(
    state: &AiPluginState,
    account: &MachineAccountRecord,
    executable_override: &str,
) -> Result<Value, PluginError> {
    let providers = discover_providers(
        &state.pool,
        &state.http_client,
        &state.host_url,
        &state.internal_token,
    )
    .await;
    let Some(metadata) = providers.get(&account.provider_key) else {
        return Err(PluginError::service_unavailable(
            "provider_unavailable",
            format!("厂商插件 {} 未安装或未启用。", account.provider_key),
        ));
    };

    let agent_info = load_agent_runtime_state(&state.pool, account.client_agent_id).await?;
    let online = agent_info
        .as_ref()
        .is_some_and(|(_, status, _)| status == "ONLINE");
    if !online {
        let updated = update_account_check_status(
            state,
            account.id,
            "error",
            &account.cli_version,
            "构建机当前离线。",
        )
        .await?;
        return Ok(json!({
            "ok": false,
            "version": "",
            "error": "构建机当前离线。",
            "account": updated
        }));
    }

    let vpn_info = if account.egress == "vpn" {
        let status_info = fetch_vpn_status(
            &state.http_client,
            &state.host_url,
            &state.internal_token,
            account.client_agent_id,
        )
        .await;
        if let Err(error) = check_vpn_healthy(
            &state.http_client,
            &state.host_url,
            &state.internal_token,
            account.client_agent_id,
        )
        .await
        {
            let updated = update_account_check_status(
                state,
                account.id,
                "error",
                &account.cli_version,
                &error.message,
            )
            .await?;
            return Ok(json!({
                "ok": false,
                "version": "",
                "error": error.message,
                "vpn": status_info,
                "account": updated
            }));
        }
        status_info
    } else {
        None
    };

    let resolved_executable = if !executable_override.trim().is_empty() {
        executable_override.trim().to_string()
    } else {
        metadata
            .get("default_executable")
            .and_then(Value::as_str)
            .filter(|value| !value.trim().is_empty())
            .unwrap_or(&account.provider_key)
            .to_string()
    };

    let env = resolve_account_env(state, account).await?;
    let home_mode = account.home_mode();
    let plugin_id = resolve_provider_plugin_id(&state.pool, &account.provider_key).await;
    let argv = invoke_provider_version_command(
        &state.http_client,
        &state.host_url,
        &state.internal_token,
        &plugin_id,
        &account.provider_key,
        &resolved_executable,
    )
    .await;

    let output = match run_agent_check_command(
        &state.pool,
        &state.http_client,
        &state.host_url,
        &state.internal_token,
        &state.agent_logs_dir,
        account.client_agent_id,
        &account.provider_key,
        &argv,
        home_mode,
        &env,
        20,
    )
    .await
    {
        Ok(result) => result,
        Err(error) => {
            let updated = update_account_check_status(
                state,
                account.id,
                "error",
                &account.cli_version,
                &error.message,
            )
            .await?;
            let mut payload = json!({
                "ok": false,
                "version": "",
                "error": error.message,
                "account": updated
            });
            if let Some(vpn) = vpn_info {
                payload["vpn"] = vpn;
            }
            return Ok(payload);
        }
    };

    let version: String = output
        .stdout
        .trim()
        .lines()
        .next()
        .unwrap_or("")
        .chars()
        .take(128)
        .collect();
    let mut ok = output.ok;
    let mut error_message = if ok {
        String::new()
    } else {
        let raw_error = if !output.error.trim().is_empty() {
            output.error.trim()
        } else {
            output.stderr.trim()
        };
        let chars: Vec<char> = raw_error.chars().collect();
        if chars.len() > 2000 {
            chars[chars.len() - 2000..].iter().collect()
        } else {
            raw_error.to_string()
        }
    };

    let mut auth_status: Option<Value> = None;
    if ok {
        let probed = probe_machine_auth_status(
            state,
            &plugin_id,
            &account.provider_key,
            metadata,
            &resolved_executable,
            account.client_agent_id,
            &env,
        )
        .await;
        let supported = probed
            .pointer("/cli_login/supported")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        let logged_in = probed
            .pointer("/cli_login/logged_in")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        if account.auth_mode == "browser_oauth" && supported && !logged_in {
            ok = false;
            error_message = probed
                .pointer("/cli_login/error")
                .and_then(Value::as_str)
                .filter(|text| !text.is_empty())
                .unwrap_or("OAuth 尚未登录，请发起远程终端登录。")
                .to_string();
        }
        auth_status = Some(probed);
    }

    let next_status = if ok { "ready" } else { "error" };
    let updated =
        update_account_check_status(state, account.id, next_status, &version, &error_message)
            .await?;

    let mut payload = json!({
        "ok": ok,
        "version": version,
        "error": error_message,
        "account": updated
    });
    if let Some(probed) = auth_status {
        payload["auth_status"] = probed;
    }
    if let Some(vpn) = vpn_info {
        payload["vpn"] = vpn;
    }
    Ok(payload)
}

async fn update_account_check_status(
    state: &AiPluginState,
    account_id: i64,
    status: &str,
    cli_version: &str,
    error_message: &str,
) -> Result<Value, PluginError> {
    let row = sqlx::query(
        "UPDATE public.chat_aimachineaccount
         SET status = $2,
             cli_version = $3,
             error = $4,
             checked_at = NOW(),
             updated_at = NOW()
         WHERE id = $1
         RETURNING id::bigint AS id, client_agent_id, provider_key, auth_mode, credentials,
                   secret_env_encrypted, max_concurrency, egress, status, cli_version,
                   checked_at, error, available_models, created_at, updated_at",
    )
    .bind(account_id)
    .bind(status)
    .bind(cli_version)
    .bind(error_message)
    .fetch_one(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("更新构建机检测状态失败：{error}")))?;
    let mut serialized = crate::serialize_machine_account_rows(state, &[row]).await?;
    Ok(serialized.remove(0))
}

fn clean_discovered_models(raw_models: Vec<String>) -> Vec<String> {
    let mut cleaned = Vec::new();
    let mut seen = HashSet::new();
    for item in raw_models {
        if let Ok(valid) = validate_model_name(&item, "model") {
            if !valid.is_empty() && seen.insert(valid.clone()) {
                cleaned.push(valid);
            }
        }
    }
    cleaned
}

pub async fn run_account_list_models(
    state: &AiPluginState,
    account: &MachineAccountRecord,
    executable_override: &str,
) -> Result<Value, PluginError> {
    let providers = discover_providers(
        &state.pool,
        &state.http_client,
        &state.host_url,
        &state.internal_token,
    )
    .await;
    let Some(metadata) = providers.get(&account.provider_key) else {
        return Ok(json!({
            "models": [],
            "source": "none",
            "error": format!("厂商插件 {} 未安装或未启用。", account.provider_key)
        }));
    };
    if metadata.get("supports_model_override").and_then(Value::as_bool) != Some(true) {
        return Ok(json!({
            "models": [],
            "source": "unsupported",
            "error": ""
        }));
    }

    let agent_info = load_agent_runtime_state(&state.pool, account.client_agent_id).await?;
    if agent_info
        .as_ref()
        .is_none_or(|(_, status, _)| status != "ONLINE")
    {
        return Ok(json!({
            "models": [],
            "source": "none",
            "error": "构建机当前离线。"
        }));
    }
    if account.egress == "vpn" {
        if let Err(error) = check_vpn_healthy(
            &state.http_client,
            &state.host_url,
            &state.internal_token,
            account.client_agent_id,
        )
        .await
        {
            return Ok(json!({
                "models": [],
                "source": "none",
                "error": error.message
            }));
        }
    }

    let env = resolve_account_env(state, account).await?;
    let home_mode = account.home_mode();
    let plugin_id = resolve_provider_plugin_id(&state.pool, &account.provider_key).await;
    let mut errors: Vec<String> = Vec::new();

    match invoke_provider_list_models_http_request(
        &state.http_client,
        &state.host_url,
        &state.internal_token,
        &plugin_id,
        &account.provider_key,
        &env,
    )
    .await
    {
        Ok(Some(http_spec)) => {
            let url_text = http_spec
                .get("url")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            let mut probe_headers = BTreeMap::new();
            if let Some(headers_map) = http_spec.get("headers").and_then(Value::as_object) {
                for (key, value) in headers_map {
                    if let Some(text) = value.as_str() {
                        probe_headers.insert(key.clone(), text.to_string());
                    }
                }
            }
            let timeout = http_spec
                .get("timeout_seconds")
                .and_then(Value::as_i64)
                .unwrap_or(15);
            match run_agent_http_probe(
                &state.pool,
                &state.http_client,
                &state.host_url,
                &state.internal_token,
                &state.agent_logs_dir,
                account.client_agent_id,
                &url_text,
                &probe_headers,
                &env,
                timeout,
            )
            .await
            {
                Ok(http_result) if http_result.ok => {
                    let parsed = invoke_provider_parse_models_http_response(
                        &state.http_client,
                        &state.host_url,
                        &state.internal_token,
                        &plugin_id,
                        &account.provider_key,
                        &http_result.body,
                    )
                    .await;
                    let cleaned = clean_discovered_models(parsed);
                    if !cleaned.is_empty() {
                        let _ = sqlx::query(
                            "UPDATE public.chat_aimachineaccount
                             SET available_models = $2, updated_at = NOW()
                             WHERE id = $1",
                        )
                        .bind(account.id)
                        .bind(json!(cleaned))
                        .execute(&state.pool)
                        .await;
                        return Ok(json!({
                            "models": cleaned,
                            "source": "api",
                            "error": ""
                        }));
                    }
                    errors.push("模型列表接口未返回可用模型。".to_string());
                }
                Ok(http_result) => {
                    let detail = if http_result.error.trim().is_empty() {
                        "构建机查询模型列表接口失败。".to_string()
                    } else {
                        http_result.error.trim().chars().take(500).collect()
                    };
                    errors.push(detail);
                }
                Err(error) => errors.push(error.message),
            }
        }
        Ok(None) => {}
        Err(error) => errors.push(error.message),
    }

    let resolved_executable = if !executable_override.trim().is_empty() {
        executable_override.trim().to_string()
    } else {
        metadata
            .get("default_executable")
            .and_then(Value::as_str)
            .filter(|value| !value.trim().is_empty())
            .unwrap_or(&account.provider_key)
            .to_string()
    };

    if let Some(argv) = invoke_provider_list_models_command(
        &state.http_client,
        &state.host_url,
        &state.internal_token,
        &plugin_id,
        &account.provider_key,
        &resolved_executable,
    )
    .await
    {
        match run_agent_check_command(
            &state.pool,
            &state.http_client,
            &state.host_url,
            &state.internal_token,
            &state.agent_logs_dir,
            account.client_agent_id,
            &account.provider_key,
            &argv,
            home_mode,
            &env,
            30,
        )
        .await
        {
            Ok(result) if result.ok => {
                let parsed = invoke_provider_parse_models_output(
                    &state.http_client,
                    &state.host_url,
                    &state.internal_token,
                    &plugin_id,
                    &account.provider_key,
                    &result.stdout,
                    &result.stderr,
                )
                .await;
                let cleaned = clean_discovered_models(parsed);
                if !cleaned.is_empty() {
                    let _ = sqlx::query(
                        "UPDATE public.chat_aimachineaccount
                         SET available_models = $2, updated_at = NOW()
                         WHERE id = $1",
                    )
                    .bind(account.id)
                    .bind(json!(cleaned))
                    .execute(&state.pool)
                    .await;
                    return Ok(json!({
                        "models": cleaned,
                        "source": "cli",
                        "error": ""
                    }));
                }
                errors.push("CLI 未返回可用模型列表。".to_string());
            }
            Ok(result) => {
                let detail = if !result.error.trim().is_empty() {
                    result.error.trim().chars().take(500).collect()
                } else if !result.stderr.trim().is_empty() {
                    result.stderr.trim().chars().take(500).collect()
                } else {
                    "CLI 查询模型列表失败。".to_string()
                };
                errors.push(detail);
            }
            Err(error) => errors.push(error.message),
        }
    }

    let message = errors
        .into_iter()
        .next()
        .unwrap_or_else(|| "该厂商插件未提供模型列表探测能力。".to_string());
    Ok(json!({
        "models": [],
        "source": "none",
        "error": message
    }))
}
