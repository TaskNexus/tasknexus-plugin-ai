pub mod providers;

use std::collections::{BTreeMap, HashMap, HashSet};
use std::convert::Infallible;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;

use axum::{
    Json, Router,
    extract::{Path, Query, State},
    http::{HeaderMap, StatusCode},
    response::{
        IntoResponse, Response,
        sse::{Event, KeepAlive, Sse},
    },
    routing::{get, post},
};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Deserializer, Serialize};
use serde_json::{Map, Value, json};
use sqlx::{PgPool, Row};
use tower::Layer;
use tower_http::cors::CorsLayer;
use tower_http::normalize_path::{NormalizePath, NormalizePathLayer};
use uuid::Uuid;

use crate::providers::{
    discover_providers, split_runtime_option_fields,
};

const PLUGIN_ID: &str = "ai";
const PLUGIN_VERSION: &str = "3.8.2";
const SECRET_MASK: &str = "***";
const SECRET_KEEP_SENTINEL: &str = "__TN_SECRET_KEEP__";
const DEFAULT_TIMEOUT_SECONDS: i64 = 1800;
const DEFAULT_MAX_TIMEOUT_SECONDS: i64 = 7200;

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

pub struct AiPluginState {
    pub pool: PgPool,
    pub http_client: reqwest::Client,
    pub host_url: String,
    pub internal_token: String,
    pub data_directory: Option<PathBuf>,
}

impl AiPluginState {
    pub fn new(
        pool: PgPool,
        host_url: String,
        internal_token: String,
        data_directory: Option<PathBuf>,
    ) -> Self {
        Self {
            pool,
            http_client: reqwest::Client::new(),
            host_url,
            internal_token,
            data_directory,
        }
    }
}

pub struct PluginError {
    status: StatusCode,
    code: String,
    message: String,
}

impl PluginError {
    fn bad_request(message: impl Into<String>) -> Self {
        Self {
            status: StatusCode::BAD_REQUEST,
            code: "invalid".to_string(),
            message: message.into(),
        }
    }

    fn unauthorized(message: impl Into<String>) -> Self {
        Self {
            status: StatusCode::UNAUTHORIZED,
            code: "unauthenticated".to_string(),
            message: message.into(),
        }
    }

    fn forbidden(message: impl Into<String>) -> Self {
        Self {
            status: StatusCode::FORBIDDEN,
            code: "forbidden".to_string(),
            message: message.into(),
        }
    }

    fn not_found(message: impl Into<String>) -> Self {
        Self {
            status: StatusCode::NOT_FOUND,
            code: "not_found".to_string(),
            message: message.into(),
        }
    }

    fn conflict(code: impl Into<String>, message: impl Into<String>) -> Self {
        Self {
            status: StatusCode::CONFLICT,
            code: code.into(),
            message: message.into(),
        }
    }

    fn internal(message: impl Into<String>) -> Self {
        Self {
            status: StatusCode::INTERNAL_SERVER_ERROR,
            code: "internal_error".to_string(),
            message: message.into(),
        }
    }
}

impl IntoResponse for PluginError {
    fn into_response(self) -> Response {
        (
            self.status,
            Json(json!({
                "error": self.message,
                "detail": self.message,
                "code": self.code
            })),
        )
            .into_response()
    }
}

#[derive(Debug, Clone)]
struct CallerUser {
    id: i64,
    username: String,
    first_name: String,
    platform_role: String,
    is_superuser: bool,
    avatar_file: String,
}

impl CallerUser {
    fn is_owner(&self) -> bool {
        self.is_superuser || self.platform_role.eq_ignore_ascii_case("OWNER")
    }

    fn can_manage_plugins(&self) -> bool {
        self.is_owner() || self.platform_role.eq_ignore_ascii_case("MAINTAINER")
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

fn format_user_display_name(first_name: &str, username: &str) -> String {
    let trimmed_first = first_name.trim();
    if trimmed_first.is_empty() {
        username.to_string()
    } else {
        trimmed_first.to_string()
    }
}

fn role_rank(role: &str) -> u8 {
    match role.trim().to_uppercase().as_str() {
        "OWNER" | "SUPER_ADMIN" => 4,
        "MAINTAINER" | "ADMIN" => 3,
        "DEVELOPER" | "MEMBER" => 2,
        _ => 1,
    }
}

fn verify_internal(headers: &HeaderMap, expected: &str) -> Result<(), PluginError> {
    if expected.trim().is_empty() {
        return Ok(());
    }
    let provided = headers
        .get("x-tasknexus-plugin-token")
        .and_then(|value| value.to_str().ok())
        .unwrap_or("")
        .trim();
    if provided != expected.trim() {
        return Err(PluginError::unauthorized("无效的插件内部鉴权令牌。"));
    }
    Ok(())
}

async fn resolve_caller(pool: &PgPool, headers: &HeaderMap) -> Result<CallerUser, PluginError> {
    let user_id = headers
        .get("x-tasknexus-user-id")
        .and_then(|value| value.to_str().ok())
        .and_then(|text| text.trim().parse::<i64>().ok())
        .ok_or_else(|| PluginError::unauthorized("未认证或凭证无效。"))?;

    let row = sqlx::query(
        "SELECT id::bigint AS id, username, COALESCE(first_name, '') AS first_name,
                COALESCE(platform_role, 'REPORTER') AS platform_role,
                is_superuser, COALESCE(avatar_file, '') AS avatar_file, is_active
         FROM public.users_user
         WHERE id = $1
         LIMIT 1",
    )
    .bind(user_id)
    .fetch_optional(pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询用户信息失败：{error}")))?
    .ok_or_else(|| PluginError::unauthorized("用户不存在或已失效。"))?;

    let is_active: bool = row.try_get("is_active").unwrap_or(false);
    if !is_active {
        return Err(PluginError::unauthorized("用户已被禁用。"));
    }

    Ok(CallerUser {
        id: row.try_get("id").unwrap_or(user_id),
        username: row.try_get("username").unwrap_or_default(),
        first_name: row.try_get("first_name").unwrap_or_default(),
        platform_role: row
            .try_get("platform_role")
            .unwrap_or_else(|_| "REPORTER".to_string()),
        is_superuser: row.try_get("is_superuser").unwrap_or(false),
        avatar_file: row.try_get("avatar_file").unwrap_or_default(),
    })
}

async fn resolve_optional_or_default_user(
    pool: &PgPool,
    headers: &HeaderMap,
) -> Result<CallerUser, PluginError> {
    if headers.contains_key("x-tasknexus-user-id") {
        return resolve_caller(pool, headers).await;
    }
    let row = sqlx::query(
        "SELECT id::bigint AS id, username, COALESCE(first_name, '') AS first_name,
                COALESCE(platform_role, 'OWNER') AS platform_role,
                is_superuser, COALESCE(avatar_file, '') AS avatar_file
         FROM public.users_user
         WHERE is_active = true
         ORDER BY is_superuser DESC, id ASC
         LIMIT 1",
    )
    .fetch_optional(pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询默认用户失败：{error}")))?
    .ok_or_else(|| PluginError::unauthorized("系统中不存在可用用户。"))?;

    Ok(CallerUser {
        id: row.try_get("id").unwrap_or_default(),
        username: row.try_get("username").unwrap_or_default(),
        first_name: row.try_get("first_name").unwrap_or_default(),
        platform_role: row
            .try_get("platform_role")
            .unwrap_or_else(|_| "OWNER".to_string()),
        is_superuser: row.try_get("is_superuser").unwrap_or(false),
        avatar_file: row.try_get("avatar_file").unwrap_or_default(),
    })
}

async fn require_project_access(
    pool: &PgPool,
    caller: &CallerUser,
    project_id: i64,
    minimum_rank: u8,
) -> Result<String, PluginError> {
    let project_name: Option<String> = sqlx::query_scalar(
        "SELECT name FROM public.projects_project WHERE id = $1 LIMIT 1",
    )
    .bind(project_id)
    .fetch_optional(pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询项目信息失败：{error}")))?;

    let name = project_name.ok_or_else(|| PluginError::not_found("项目不存在。"))?;
    if caller.is_owner() {
        return Ok(name);
    }
    let role: Option<String> = sqlx::query_scalar(
        "SELECT role FROM public.projects_projectmember WHERE project_id = $1 AND user_id = $2 LIMIT 1",
    )
    .bind(project_id)
    .bind(caller.id)
    .fetch_optional(pool)
    .await
    .map_err(|error| PluginError::internal(format!("校验项目权限失败：{error}")))?;

    let member_role = role.ok_or_else(|| PluginError::forbidden("没有项目访问权限。"))?;
    if role_rank(&member_role) < minimum_rank {
        return Err(PluginError::forbidden("当前用户项目权限不足。"));
    }
    Ok(name)
}

async fn load_global_ai_config(pool: &PgPool) -> Result<Value, PluginError> {
    let config: Option<Value> = sqlx::query_scalar(
        "SELECT config FROM public.plugin_system_pluginglobalconfig WHERE plugin_id = $1 LIMIT 1",
    )
    .bind(PLUGIN_ID)
    .fetch_optional(pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询 AI 全局配置失败：{error}")))?;
    Ok(config.unwrap_or_else(|| json!({ "execution": {}, "agents": [] })))
}

async fn load_project_ai_config(pool: &PgPool, project_id: i64) -> Result<Value, PluginError> {
    let config: Option<Value> = sqlx::query_scalar(
        "SELECT config FROM public.projects_projectpluginconfig
         WHERE project_id = $1 AND plugin_id = $2
         LIMIT 1",
    )
    .bind(project_id)
    .bind(PLUGIN_ID)
    .fetch_optional(pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询项目 AI 配置失败：{error}")))?;
    Ok(config.unwrap_or_else(|| {
        json!({
            "inherit_global_agents": true,
            "bound_agent_ids": [],
            "default_agent_id": "",
            "execution_agent_ids": [],
            "agent_overrides": {},
            "allow_workspace_dangerous_mode": false
        })
    }))
}

pub fn resolve_agent_public(
    raw_agent: &Value,
    project_config: &Value,
    providers: &BTreeMap<String, Value>,
) -> Option<Value> {
    let object = raw_agent.as_object()?;
    let agent_id = object.get("id")?.as_str()?.trim().to_string();
    if agent_id.is_empty() {
        return None;
    }
    let name = object
        .get("name")
        .and_then(Value::as_str)
        .filter(|value| !value.trim().is_empty())
        .unwrap_or(&agent_id)
        .to_string();
    let provider_key = object
        .get("provider")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    let enabled = object
        .get("enabled")
        .and_then(Value::as_bool)
        .unwrap_or(true);
    let provider_metadata = providers.get(&provider_key);
    let override_object = project_config
        .get("agent_overrides")
        .and_then(Value::as_object)
        .and_then(|overrides| overrides.get(&agent_id))
        .and_then(Value::as_object);

    let (available, unavailable_reason) = if !enabled {
        (false, "该 Agent 已在全局配置中停用。".to_string())
    } else if provider_metadata.is_none() {
        (
            false,
            format!("厂商插件 {provider_key} 未安装或未启用。"),
        )
    } else {
        (true, String::new())
    };

    let empty_metadata = json!({ "display_name": provider_key });
    let metadata = provider_metadata.unwrap_or(&empty_metadata);
    let supports_model_override = metadata
        .get("supports_model_override")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let supports_native_session = metadata
        .get("supports_native_session")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let supports_dynamic_mcp = metadata
        .get("supports_dynamic_mcp")
        .and_then(Value::as_bool)
        .unwrap_or(false);

    let runtime_option_fields = split_runtime_option_fields(metadata);
    let runtime_keys: HashSet<String> = runtime_option_fields
        .iter()
        .filter_map(|field| field.get("key").and_then(Value::as_str).map(str::to_string))
        .collect();

    let mut merged_options = object
        .get("options")
        .and_then(Value::as_object)
        .cloned()
        .unwrap_or_default();
    if let Some(project_options) = override_object
        .and_then(|entry| entry.get("default_options"))
        .and_then(Value::as_object)
    {
        for (option_key, option_value) in project_options {
            if runtime_keys.is_empty() || runtime_keys.contains(option_key) {
                merged_options.insert(option_key.clone(), option_value.clone());
            }
        }
    }
    let mut default_options = Map::new();
    for (option_key, option_value) in merged_options {
        if runtime_keys.contains(&option_key) {
            default_options.insert(option_key, option_value);
        }
    }

    let default_model = if supports_model_override {
        override_object
            .and_then(|entry| entry.get("default_model"))
            .and_then(Value::as_str)
            .filter(|value| !value.trim().is_empty())
            .or_else(|| {
                object
                    .get("default_model")
                    .and_then(Value::as_str)
                    .filter(|value| !value.trim().is_empty())
            })
            .unwrap_or("")
            .to_string()
    } else {
        String::new()
    };

    let available_models: Vec<Value> = if supports_model_override {
        object
            .get("available_models")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default()
    } else {
        Vec::new()
    };

    let provider_display_name = metadata
        .get("display_name")
        .and_then(Value::as_str)
        .filter(|value| !value.trim().is_empty())
        .unwrap_or(&provider_key)
        .to_string();
    let icon = metadata
        .get("icon")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    let supported_presets = metadata
        .get("supported_presets")
        .cloned()
        .unwrap_or_else(|| json!({}));

    Some(json!({
        "id": agent_id,
        "name": name,
        "provider": provider_key,
        "provider_display_name": provider_display_name,
        "icon": icon,
        "available": available,
        "unavailable_reason": unavailable_reason,
        "default_model": default_model,
        "available_models": available_models,
        "supports_native_session": supports_native_session,
        "supports_model_override": supports_model_override,
        "supports_dynamic_mcp": supports_dynamic_mcp,
        "supported_presets": supported_presets,
        "runtime_option_fields": runtime_option_fields,
        "default_options": Value::Object(default_options)
    }))
}

pub fn resolve_project_agent_list(
    global_config: &Value,
    project_config: &Value,
    providers: &BTreeMap<String, Value>,
) -> Vec<Value> {
    let inherit = project_config
        .get("inherit_global_agents")
        .and_then(Value::as_bool)
        .unwrap_or(true);
    let bound_ids: HashSet<String> = project_config
        .get("bound_agent_ids")
        .and_then(Value::as_array)
        .map(|items| {
            items
                .iter()
                .filter_map(|item| item.as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_default();

    let mut agents = Vec::new();
    if let Some(raw_agents) = global_config.get("agents").and_then(Value::as_array) {
        for raw_agent in raw_agents {
            let Some(agent_id) = raw_agent.get("id").and_then(Value::as_str) else {
                continue;
            };
            if !inherit && !bound_ids.contains(agent_id) {
                continue;
            }
            if let Some(resolved) = resolve_agent_public(raw_agent, project_config, providers) {
                agents.push(resolved);
            }
        }
    }
    agents
}

pub fn resolve_project_default_agent_id(project_config: &Value, agents: &[Value]) -> String {
    let preferred = project_config
        .get("default_agent_id")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    if !preferred.is_empty()
        && agents.iter().any(|agent| {
            agent.get("id").and_then(Value::as_str) == Some(preferred)
                && agent.get("available").and_then(Value::as_bool) == Some(true)
        })
    {
        return preferred.to_string();
    }
    agents
        .iter()
        .find(|agent| agent.get("available").and_then(Value::as_bool) == Some(true))
        .and_then(|agent| agent.get("id").and_then(Value::as_str))
        .unwrap_or("")
        .to_string()
}

async fn decrypt_secret_batch(
    http_client: &reqwest::Client,
    host_url: &str,
    ciphertexts: &[String],
) -> Vec<String> {
    let trimmed_host = host_url.trim().trim_end_matches('/');
    if trimmed_host.is_empty() || ciphertexts.is_empty() {
        return vec![String::new(); ciphertexts.len()];
    }
    let url = format!("{trimmed_host}/_internal/host/crypto/decrypt");
    match http_client
        .post(&url)
        .timeout(Duration::from_secs(5))
        .json(&json!({ "items": ciphertexts }))
        .send()
        .await
    {
        Ok(response) if response.status().is_success() => {
            if let Ok(body) = response.json::<Value>().await {
                if let Some(items) = body.get("items").and_then(Value::as_array) {
                    return items
                        .iter()
                        .map(|item| item.as_str().unwrap_or("").to_string())
                        .collect();
                }
            }
            vec![String::new(); ciphertexts.len()]
        }
        _ => vec![String::new(); ciphertexts.len()],
    }
}

async fn encrypt_secret_text(
    http_client: &reqwest::Client,
    host_url: &str,
    plaintext: &str,
) -> Result<String, PluginError> {
    if plaintext.is_empty() {
        return Ok(String::new());
    }
    let trimmed_host = host_url.trim().trim_end_matches('/');
    if trimmed_host.is_empty() {
        return Err(PluginError::internal("未配置宿主加密服务地址。"));
    }
    let url = format!("{trimmed_host}/_internal/host/crypto/encrypt");
    let response = http_client
        .post(&url)
        .timeout(Duration::from_secs(5))
        .json(&json!({ "plaintext": plaintext }))
        .send()
        .await
        .map_err(|error| PluginError::internal(format!("调用宿主加密接口失败：{error}")))?;
    if !response.status().is_success() {
        return Err(PluginError::internal(format!(
            "宿主加密接口返回异常状态码：{}",
            response.status()
        )));
    }
    let body: Value = response
        .json()
        .await
        .map_err(|error| PluginError::internal(format!("解析宿主加密响应失败：{error}")))?;
    body.get("ciphertext")
        .and_then(Value::as_str)
        .map(str::to_string)
        .ok_or_else(|| PluginError::internal("宿主加密响应缺少 ciphertext 字段。"))
}

fn parse_decrypted_secret_env(raw_json: &str) -> BTreeMap<String, String> {
    let mut result = BTreeMap::new();
    let trimmed = raw_json.trim();
    if trimmed.is_empty() {
        return result;
    }
    if let Ok(Value::Object(map)) = serde_json::from_str::<Value>(trimmed) {
        for (key, value) in map {
            let text = match value {
                Value::String(text) => text,
                other => other.to_string(),
            };
            if !text.is_empty() {
                result.insert(key, text);
            }
        }
    }
    result
}

fn mask_secret_env(secret_map: &BTreeMap<String, String>) -> Value {
    let mut masked = Map::new();
    for key in secret_map.keys() {
        masked.insert(key.clone(), Value::String(SECRET_MASK.to_string()));
    }
    Value::Object(masked)
}

async fn fetch_vpn_status(
    http_client: &reqwest::Client,
    host_url: &str,
    client_agent_id: i32,
) -> Value {
    let trimmed_host = host_url.trim().trim_end_matches('/');
    if trimmed_host.is_empty() {
        return Value::Null;
    }
    let url = format!("{trimmed_host}/_internal/host/services/vpn.egress/call");
    match http_client
        .post(&url)
        .timeout(Duration::from_secs(3))
        .json(&json!({
            "method": "status",
            "payload": { "client_agent_id": client_agent_id }
        }))
        .send()
        .await
    {
        Ok(response) if response.status().is_success() => {
            response.json::<Value>().await.unwrap_or(Value::Null)
        }
        _ => Value::Null,
    }
}

async fn fetch_project_knowledge_resources(
    state: &AiPluginState,
    caller: &CallerUser,
    headers: &HeaderMap,
    project_id: i64,
) -> Option<Vec<Value>> {
    let trimmed_host = state.host_url.trim().trim_end_matches('/');
    if !trimmed_host.is_empty() {
        let url = format!(
            "{trimmed_host}/_internal/host/services/ai.context_provider.knowledge/call"
        );
        let mut request = state
            .http_client
            .post(&url)
            .timeout(Duration::from_secs(3))
            .json(&json!({
                "method": "list_project_resources",
                "payload": { "project_id": project_id }
            }));
        if let Some(user_id) = headers.get("x-tasknexus-user-id").and_then(|v| v.to_str().ok()) {
            request = request.header("x-tasknexus-user-id", user_id);
        }
        if let Some(username) = headers.get("x-tasknexus-username").and_then(|v| v.to_str().ok()) {
            request = request.header("x-tasknexus-username", username);
        }
        if let Some(role) = headers.get("x-tasknexus-role").and_then(|v| v.to_str().ok()) {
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

fn serialize_session_row(row: &sqlx::postgres::PgRow, active_run_id: Option<i64>) -> Value {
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

fn serialize_message_row(row: &sqlx::postgres::PgRow) -> Value {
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

fn serialize_run_row(row: &sqlx::postgres::PgRow) -> Value {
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

fn title_from_prompt(prompt: &str) -> String {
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
            "/_internal/components/ai_agent_run/execute",
            post(internal_execute_agent_run),
        )
        .route(
            "/_internal/services/{service_name}/call",
            post(internal_service_call),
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
        .route("/api/public/ai/runs/{run_id}", get(get_chat_run))
        .route("/api/public/ai/runs/{run_id}/cancel", post(cancel_chat_run))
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
            get(stream_run_events),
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

async fn internal_manifest() -> Json<Value> {
    let manifest: Value = serde_json::from_str(include_str!("../plugin.json"))
        .unwrap_or_else(|_| json!({ "id": PLUGIN_ID, "version": PLUGIN_VERSION }));
    Json(manifest)
}

async fn list_providers(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
) -> Result<Json<Value>, PluginError> {
    let _caller = resolve_caller(&state.pool, &headers).await?;
    let providers = discover_providers(&state.pool, &state.http_client, &state.host_url).await;
    let items: Vec<Value> = providers.into_values().collect();
    Ok(Json(Value::Array(items)))
}

#[derive(Deserialize)]
struct OptionalProjectQuery {
    project_id: Option<String>,
}

async fn list_agents(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Query(query): Query<OptionalProjectQuery>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &headers).await?;
    let global_config = load_global_ai_config(&state.pool).await?;
    let providers = discover_providers(&state.pool, &state.http_client, &state.host_url).await;

    let items = match query.project_id.as_deref().map(str::trim).filter(|s| !s.is_empty()) {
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
        Some(raw_project_id) => {
            let project_id = raw_project_id
                .parse::<i64>()
                .map_err(|_| PluginError::bad_request("缺少或无效的 project_id。"))?;
            let _ = require_project_access(&state.pool, &caller, project_id, 1).await?;
            let project_config = load_project_ai_config(&state.pool, project_id).await?;
            resolve_project_agent_list(&global_config, &project_config, &providers)
        }
    };
    Ok(Json(Value::Array(items)))
}

async fn list_public_agents(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Query(query): Query<OptionalProjectQuery>,
) -> Result<Json<Value>, PluginError> {
    if query
        .project_id
        .as_deref()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .is_none()
    {
        return Err(PluginError::bad_request("缺少必填参数 project_id。"));
    }
    list_agents(State(state), headers, Query(query)).await
}

async fn list_chat_projects(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &headers).await?;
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
    let providers = discover_providers(&state.pool, &state.http_client, &state.host_url).await;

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
    let caller = resolve_caller(&state.pool, &headers).await?;
    if let Some(raw_project_id) = query
        .project_id
        .as_deref()
        .map(str::trim)
        .filter(|value| !value.is_empty())
    {
        let project_id = raw_project_id
            .parse::<i64>()
            .map_err(|_| PluginError::not_found("项目不存在。"))?;
        let _ = require_project_access(&state.pool, &caller, project_id, 1).await?;
    } else if !caller.can_manage_plugins() {
        return Err(PluginError::forbidden("查看 AI 构建机列表需要插件管理权限。"));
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

async fn load_client_agent_map(pool: &PgPool) -> Result<HashMap<i32, ClientAgentSnapshot>, PluginError> {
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

async fn serialize_machine_account_rows(
    state: &AiPluginState,
    rows: &[sqlx::postgres::PgRow],
) -> Result<Vec<Value>, PluginError> {
    if rows.is_empty() {
        return Ok(Vec::new());
    }
    let agent_map = load_client_agent_map(&state.pool).await?;
    let providers = discover_providers(&state.pool, &state.http_client, &state.host_url).await;

    let mut encrypted_indices = Vec::new();
    let mut encrypted_values = Vec::new();
    for (index, row) in rows.iter().enumerate() {
        let secret_encrypted: String = row.try_get("secret_env_encrypted").unwrap_or_default();
        if !secret_encrypted.trim().is_empty() {
            encrypted_indices.push(index);
            encrypted_values.push(secret_encrypted);
        }
    }
    let decrypted_batch =
        decrypt_secret_batch(&state.http_client, &state.host_url, &encrypted_values).await;
    let mut decrypted_by_index: HashMap<usize, BTreeMap<String, String>> = HashMap::new();
    for (position, row_index) in encrypted_indices.into_iter().enumerate() {
        if let Some(plaintext) = decrypted_batch.get(position) {
            decrypted_by_index.insert(row_index, parse_decrypted_secret_env(plaintext));
        }
    }

    let mut results = Vec::with_capacity(rows.len());
    for (index, row) in rows.iter().enumerate() {
        let id: i64 = row.try_get("id").unwrap_or_default();
        let client_agent_id: i32 = row.try_get("client_agent_id").unwrap_or_default();
        let provider_key: String = row.try_get("provider_key").unwrap_or_default();
        let egress: String = row.try_get("egress").unwrap_or_else(|_| "direct".to_string());
        let secret_encrypted: String = row.try_get("secret_env_encrypted").unwrap_or_default();
        let secret_map = decrypted_by_index.remove(&index).unwrap_or_default();
        let has_secret_env = !secret_map.is_empty() || !secret_encrypted.trim().is_empty();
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
            fetch_vpn_status(&state.http_client, &state.host_url, client_agent_id).await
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
    let caller = resolve_caller(&state.pool, &headers).await?;
    if !caller.can_manage_plugins() {
        return Err(PluginError::forbidden("查看构建机 AI 账号需要插件管理权限。"));
    }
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

fn merge_secret_env(
    raw: Option<&Value>,
    existing: &BTreeMap<String, String>,
) -> Result<BTreeMap<String, String>, PluginError> {
    let Some(value) = raw else {
        return Ok(existing.clone());
    };
    let Some(object) = value.as_object() else {
        return Err(PluginError::bad_request("secret_env 必须是对象。"));
    };
    let mut merged = BTreeMap::new();
    for (key, item_value) in object {
        let raw_text = item_value.as_str().unwrap_or("").trim();
        if raw_text == SECRET_MASK || raw_text == SECRET_KEEP_SENTINEL {
            if let Some(previous) = existing.get(key) {
                merged.insert(key.clone(), previous.clone());
            }
            continue;
        }
        if !raw_text.is_empty() {
            merged.insert(key.clone(), raw_text.to_string());
        }
    }
    Ok(merged)
}

async fn create_machine_account(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Json(payload): Json<CreateMachineAccountPayload>,
) -> Result<(StatusCode, Json<Value>), PluginError> {
    let caller = resolve_caller(&state.pool, &headers).await?;
    if !caller.can_manage_plugins() {
        return Err(PluginError::forbidden("创建构建机 AI 账号需要插件管理权限。"));
    }
    let client_agent_id = payload
        .client_agent_id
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
    if provider_key.is_empty() {
        return Err(PluginError::bad_request("无效的 provider_key。"));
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
    let auth_mode = if payload.auth_mode.trim().is_empty() {
        "api_key".to_string()
    } else {
        payload.auth_mode.trim().to_string()
    };
    let credentials = if payload.credentials.is_object() {
        payload.credentials
    } else {
        json!({})
    };
    let secret_map = merge_secret_env(payload.secret_env.as_ref(), &BTreeMap::new())?;
    let secret_env_encrypted = if secret_map.is_empty() {
        String::new()
    } else {
        let serialized = serde_json::to_string(&secret_map)
            .map_err(|error| PluginError::internal(format!("序列化密钥环境变量失败：{error}")))?;
        encrypt_secret_text(&state.http_client, &state.host_url, &serialized).await?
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
    .bind(&credentials)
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
    let caller = resolve_caller(&state.pool, &headers).await?;
    if !caller.can_manage_plugins() {
        return Err(PluginError::forbidden("查看构建机 AI 账号需要插件管理权限。"));
    }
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
    let caller = resolve_caller(&state.pool, &headers).await?;
    if !caller.can_manage_plugins() {
        return Err(PluginError::forbidden("更新构建机 AI 账号需要插件管理权限。"));
    }
    let existing = sqlx::query(
        "SELECT id::bigint AS id, auth_mode, credentials, secret_env_encrypted, max_concurrency, egress
         FROM public.chat_aimachineaccount
         WHERE id = $1
         LIMIT 1",
    )
    .bind(account_id)
    .fetch_optional(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询构建机 AI 账号失败：{error}")))?
    .ok_or_else(|| PluginError::not_found("构建机 AI 账号不存在。"))?;

    let mut auth_mode: String = existing.try_get("auth_mode").unwrap_or_default();
    let mut egress: String = existing.try_get("egress").unwrap_or_default();
    let mut max_concurrency: i32 = existing.try_get("max_concurrency").unwrap_or(2);
    let mut credentials: Value = existing.try_get("credentials").unwrap_or_else(|_| json!({}));
    let mut secret_env_encrypted: String = existing
        .try_get("secret_env_encrypted")
        .unwrap_or_default();

    if let Some(new_mode) = payload.get("auth_mode").and_then(Value::as_str) {
        auth_mode = new_mode.trim().to_string();
    }
    if let Some(new_egress) = payload.get("egress").and_then(Value::as_str) {
        let cleaned = new_egress.trim();
        if !matches!(cleaned, "direct" | "vpn") {
            return Err(PluginError::bad_request("egress 必须是 direct 或 vpn。"));
        }
        egress = cleaned.to_string();
    }
    if let Some(new_concurrency) = payload.get("max_concurrency").and_then(Value::as_i64) {
        let parsed = new_concurrency as i32;
        if !(1..=64).contains(&parsed) {
            return Err(PluginError::bad_request(
                "max_concurrency 必须在 1 到 64 之间。",
            ));
        }
        max_concurrency = parsed;
    }
    if let Some(new_credentials) = payload.get("credentials") {
        if !new_credentials.is_object() {
            return Err(PluginError::bad_request("credentials 必须是对象。"));
        }
        credentials = new_credentials.clone();
    }
    if let Some(raw_secret_env) = payload.get("secret_env") {
        let existing_secrets = if secret_env_encrypted.trim().is_empty() {
            BTreeMap::new()
        } else {
            let decrypted = decrypt_secret_batch(
                &state.http_client,
                &state.host_url,
                &[secret_env_encrypted.clone()],
            )
            .await;
            parse_decrypted_secret_env(decrypted.first().map(String::as_str).unwrap_or(""))
        };
        let merged = merge_secret_env(Some(raw_secret_env), &existing_secrets)?;
        secret_env_encrypted = if merged.is_empty() {
            String::new()
        } else {
            let serialized = serde_json::to_string(&merged).map_err(|error| {
                PluginError::internal(format!("序列化密钥环境变量失败：{error}"))
            })?;
            encrypt_secret_text(&state.http_client, &state.host_url, &serialized).await?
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
    let caller = resolve_caller(&state.pool, &headers).await?;
    if !caller.can_manage_plugins() {
        return Err(PluginError::forbidden("删除构建机 AI 账号需要插件管理权限。"));
    }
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
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &headers).await?;
    if !caller.can_manage_plugins() {
        return Err(PluginError::forbidden("检测构建机 AI 账号需要插件管理权限。"));
    }
    let row = sqlx::query(
        "SELECT id::bigint AS id, client_agent_id, provider_key, cli_version, status, error
         FROM public.chat_aimachineaccount
         WHERE id = $1
         LIMIT 1",
    )
    .bind(account_id)
    .fetch_optional(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询构建机 AI 账号失败：{error}")))?
    .ok_or_else(|| PluginError::not_found("构建机 AI 账号不存在。"))?;

    let client_agent_id: i32 = row.try_get("client_agent_id").unwrap_or_default();
    let provider_key: String = row.try_get("provider_key").unwrap_or_default();
    let cli_version: String = row.try_get("cli_version").unwrap_or_default();
    let agent_map = load_client_agent_map(&state.pool).await?;
    let agent = agent_map.get(&client_agent_id);
    let online = agent.is_some_and(|info| info.status == "ONLINE");
    let module_state = find_module_state(agent, &provider_key);
    let module_version = module_state
        .get("version")
        .and_then(Value::as_str)
        .filter(|value| !value.is_empty())
        .unwrap_or(&cli_version)
        .to_string();

    let (ok, next_status, error_message) = if !online {
        (false, "error", "构建机当前离线。".to_string())
    } else {
        (true, "ready", String::new())
    };

    let updated = sqlx::query(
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
    .bind(next_status)
    .bind(&module_version)
    .bind(&error_message)
    .fetch_one(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("更新构建机检测状态失败：{error}")))?;

    let mut serialized = serialize_machine_account_rows(&state, &[updated]).await?;
    Ok(Json(json!({
        "ok": ok,
        "version": module_version,
        "error": error_message,
        "account": serialized.remove(0)
    })))
}

async fn list_machine_account_models(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(account_id): Path<i64>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &headers).await?;
    if !caller.can_manage_plugins() {
        return Err(PluginError::forbidden("获取构建机可用模型列表需要插件管理权限。"));
    }
    let row = sqlx::query(
        "SELECT provider_key, available_models
         FROM public.chat_aimachineaccount
         WHERE id = $1
         LIMIT 1",
    )
    .bind(account_id)
    .fetch_optional(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询构建机 AI 账号失败：{error}")))?
    .ok_or_else(|| PluginError::not_found("构建机 AI 账号不存在。"))?;

    let provider_key: String = row.try_get("provider_key").unwrap_or_default();
    let stored_models: Vec<Value> = row
        .try_get::<Value, _>("available_models")
        .ok()
        .and_then(|value| value.as_array().cloned())
        .unwrap_or_default();
    if !stored_models.is_empty() {
        return Ok(Json(json!({
            "models": stored_models,
            "source": "cli",
            "error": ""
        })));
    }
    let providers = discover_providers(&state.pool, &state.http_client, &state.host_url).await;
    let suggested = providers
        .get(&provider_key)
        .and_then(|meta| meta.get("suggested_models"))
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    Ok(Json(json!({
        "models": suggested,
        "source": if suggested.is_empty() { "none" } else { "api" },
        "error": ""
    })))
}

async fn check_agent(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Json(payload): Json<Value>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &headers).await?;
    let agent_id = payload
        .get("agent_id")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    if agent_id.is_empty() {
        return Err(PluginError::bad_request("agent_id 不能为空。"));
    }
    let project_id = payload.get("project_id").and_then(Value::as_i64);
    let global_config = load_global_ai_config(&state.pool).await?;
    let providers = discover_providers(&state.pool, &state.http_client, &state.host_url).await;

    let project_config = if let Some(target_project_id) = project_id {
        let _ = require_project_access(&state.pool, &caller, target_project_id, 2).await?;
        load_project_ai_config(&state.pool, target_project_id).await?
    } else {
        if !caller.can_manage_plugins() {
            return Err(PluginError::forbidden("检测全局 Agent 需要插件管理权限。"));
        }
        json!({})
    };

    let agents = if project_id.is_some() {
        resolve_project_agent_list(&global_config, &project_config, &providers)
    } else {
        global_config
            .get("agents")
            .and_then(Value::as_array)
            .map(|items| {
                items
                    .iter()
                    .filter_map(|item| resolve_agent_public(item, &project_config, &providers))
                    .collect()
            })
            .unwrap_or_default()
    };

    let agent = agents
        .into_iter()
        .find(|item| item.get("id").and_then(Value::as_str) == Some(agent_id.as_str()))
        .ok_or_else(|| PluginError::not_found(format!("Agent {agent_id} 不存在。")))?;

    if agent.get("available").and_then(Value::as_bool) != Some(true) {
        let reason = agent
            .get("unavailable_reason")
            .and_then(Value::as_str)
            .unwrap_or("该 Agent 当前不可用。");
        return Ok(Json(json!({ "ok": false, "version": "", "error": reason })));
    }

    let provider_key = agent
        .get("provider")
        .and_then(Value::as_str)
        .unwrap_or("");
    let client_agent_id = payload.get("client_agent_id").and_then(Value::as_i64);
    let account_id: Option<i64> = if let Some(target_client_id) = client_agent_id {
        sqlx::query_scalar(
            "SELECT id::bigint FROM public.chat_aimachineaccount
             WHERE client_agent_id = $1 AND provider_key = $2
             LIMIT 1",
        )
        .bind(target_client_id as i32)
        .bind(provider_key)
        .fetch_optional(&state.pool)
        .await
        .map_err(|error| PluginError::internal(format!("查询构建机 AI 账号失败：{error}")))?
    } else {
        sqlx::query_scalar(
            "SELECT id::bigint FROM public.chat_aimachineaccount
             WHERE provider_key = $1
             ORDER BY (status = 'ready') DESC, id ASC
             LIMIT 1",
        )
        .bind(provider_key)
        .fetch_optional(&state.pool)
        .await
        .map_err(|error| PluginError::internal(format!("查询构建机 AI 账号失败：{error}")))?
    };

    match account_id {
        Some(found_id) => check_machine_account(State(state), headers, Path(found_id)).await,
        None => Ok(Json(json!({
            "ok": false,
            "version": "",
            "error": "请指定已配置该厂商账号的构建机（client_agent_id）。"
        }))),
    }
}

async fn list_agent_models(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Json(payload): Json<Value>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &headers).await?;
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
    let project_id = payload.get("project_id").and_then(Value::as_i64);

    if let Some(target_project_id) = project_id {
        let _ = require_project_access(&state.pool, &caller, target_project_id, 1).await?;
    } else if !caller.can_manage_plugins() {
        return Err(PluginError::forbidden("获取全局 Agent 模型列表需要插件管理权限。"));
    }

    if provider_key.is_empty() && !agent_id.is_empty() {
        let global_config = load_global_ai_config(&state.pool).await?;
        if let Some(raw_agents) = global_config.get("agents").and_then(Value::as_array) {
            if let Some(found) = raw_agents
                .iter()
                .find(|item| item.get("id").and_then(Value::as_str) == Some(agent_id.as_str()))
            {
                provider_key = found
                    .get("provider")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim()
                    .to_string();
            }
        }
    }

    if provider_key.is_empty() {
        return Ok(Json(json!({
            "models": [],
            "source": "none",
            "error": "缺少厂商标识 provider。"
        })));
    }

    let client_agent_id = payload.get("client_agent_id").and_then(Value::as_i64);
    let stored_models: Option<Value> = if let Some(target_client_id) = client_agent_id {
        sqlx::query_scalar(
            "SELECT available_models FROM public.chat_aimachineaccount
             WHERE client_agent_id = $1 AND provider_key = $2
             LIMIT 1",
        )
        .bind(target_client_id as i32)
        .bind(&provider_key)
        .fetch_optional(&state.pool)
        .await
        .map_err(|error| PluginError::internal(format!("查询可用模型列表失败：{error}")))?
    } else {
        sqlx::query_scalar(
            "SELECT available_models FROM public.chat_aimachineaccount
             WHERE provider_key = $1
             ORDER BY (status = 'ready') DESC, id ASC
             LIMIT 1",
        )
        .bind(&provider_key)
        .fetch_optional(&state.pool)
        .await
        .map_err(|error| PluginError::internal(format!("查询可用模型列表失败：{error}")))?
    };

    if let Some(models) = stored_models.and_then(|value| value.as_array().cloned()) {
        if !models.is_empty() {
            return Ok(Json(json!({
                "models": models,
                "source": "cli",
                "error": ""
            })));
        }
    }

    let providers = discover_providers(&state.pool, &state.http_client, &state.host_url).await;
    let suggested = providers
        .get(&provider_key)
        .and_then(|meta| meta.get("suggested_models"))
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    Ok(Json(json!({
        "models": suggested,
        "source": if suggested.is_empty() { "none" } else { "api" },
        "error": ""
    })))
}

async fn auth_status(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Json(payload): Json<Value>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &headers).await?;
    if !caller.can_manage_plugins() {
        return Err(PluginError::forbidden("查看登录状态需要插件管理权限。"));
    }
    let client_agent_id = payload.get("client_agent_id").and_then(Value::as_i64);
    let provider_key = payload
        .get("provider")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();

    let account = if let Some(target_client_id) = client_agent_id {
        sqlx::query(
            "SELECT auth_mode, credentials, secret_env_encrypted, status
             FROM public.chat_aimachineaccount
             WHERE client_agent_id = $1 AND provider_key = $2
             LIMIT 1",
        )
        .bind(target_client_id as i32)
        .bind(&provider_key)
        .fetch_optional(&state.pool)
        .await
        .map_err(|error| PluginError::internal(format!("查询构建机认证状态失败：{error}")))?
    } else {
        None
    };

    let (api_key_configured, adc_enabled, logged_in) = match account {
        Some(row) => {
            let secret_encrypted: String = row.try_get("secret_env_encrypted").unwrap_or_default();
            let auth_mode: String = row.try_get("auth_mode").unwrap_or_default();
            let credentials: Value = row.try_get("credentials").unwrap_or_else(|_| json!({}));
            let status: String = row.try_get("status").unwrap_or_default();
            let adc = auth_mode == "adc"
                || credentials
                    .get("AGY_ADC_AUTH")
                    .and_then(Value::as_str)
                    .is_some_and(|value| value.eq_ignore_ascii_case("true"));
            (
                !secret_encrypted.trim().is_empty(),
                adc,
                auth_mode == "browser_oauth" && status == "ready",
            )
        }
        None => (false, false, false),
    };

    Ok(Json(json!({
        "client_agent_id": client_agent_id,
        "provider": provider_key,
        "home_dir": "",
        "api_key_configured": api_key_configured,
        "adc_enabled": adc_enabled,
        "cli_login": {
            "supported": true,
            "logged_in": logged_in,
            "auth_method": if logged_in { "oauth" } else { "" },
            "account": "",
            "detail": "",
            "error": ""
        }
    })))
}

async fn auth_logout(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &headers).await?;
    if !caller.can_manage_plugins() {
        return Err(PluginError::forbidden("退出登录需要插件管理权限。"));
    }
    Ok(Json(json!({ "ok": true, "message": "已清理登录状态。", "error": "" })))
}

async fn auth_login_start(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Json(payload): Json<Value>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &headers).await?;
    if !caller.can_manage_plugins() {
        return Err(PluginError::forbidden("发起远程登录需要插件管理权限。"));
    }
    let client_agent_id = payload
        .get("client_agent_id")
        .and_then(Value::as_i64)
        .unwrap_or(0);
    let provider_key = payload
        .get("provider")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    Ok(Json(json!({
        "session_id": Uuid::now_v7().to_string(),
        "client_agent_id": client_agent_id,
        "provider": provider_key,
        "flow": "browser_code",
        "status": "running",
        "home_dir": ""
    })))
}

async fn auth_login_poll(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(session_id): Path<String>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &headers).await?;
    if !caller.can_manage_plugins() {
        return Err(PluginError::forbidden("查询远程登录会话需要插件管理权限。"));
    }
    Ok(Json(json!({
        "session_id": session_id,
        "client_agent_id": 0,
        "provider": "",
        "flow": "browser_code",
        "status": "running",
        "return_code": null,
        "error": "",
        "output_chunk": "",
        "next_offset": 0,
        "auth_url": "",
        "user_code": "",
        "needs_input": false,
        "input_prompt": "",
        "hint": ""
    })))
}

async fn auth_login_input(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(session_id): Path<String>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &headers).await?;
    if !caller.can_manage_plugins() {
        return Err(PluginError::forbidden("提交远程登录输入需要插件管理权限。"));
    }
    Ok(Json(json!({ "session_id": session_id, "ok": true })))
}

async fn auth_login_cancel(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(session_id): Path<String>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &headers).await?;
    if !caller.can_manage_plugins() {
        return Err(PluginError::forbidden("取消远程登录会话需要插件管理权限。"));
    }
    Ok(Json(json!({ "session_id": session_id, "cancelled": true })))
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
    let caller = resolve_caller(&state.pool, &headers).await?;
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
    let caller = resolve_caller(&state.pool, &headers).await?;
    let items = list_sessions_for_user(
        &state.pool,
        caller.id,
        None,
        query.project_id.as_deref(),
    )
    .await?;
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
    let caller = resolve_caller(&state.pool, &headers).await?;
    let mut agent_id = payload.agent_id.trim().to_string();
    let mut provider = payload.provider.trim().to_string();
    let mut model = payload.model.trim().to_string();

    if let Some(project_id) = payload.project_id {
        let _ = require_project_access(&state.pool, &caller, project_id, 1).await?;
        let global_config = load_global_ai_config(&state.pool).await?;
        let project_config = load_project_ai_config(&state.pool, project_id).await?;
        let providers = discover_providers(&state.pool, &state.http_client, &state.host_url).await;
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
    let caller = resolve_caller(&state.pool, &headers).await?;
    let row = load_owned_session(&state.pool, caller.id, session_id, Some("web")).await?;
    let active = load_active_run_map(&state.pool, &[session_id]).await?;
    Ok(Json(serialize_session_row(&row, active.get(&session_id).copied())))
}

async fn get_public_session(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(session_id): Path<i64>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &headers).await?;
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
    let caller = resolve_caller(&state.pool, &headers).await?;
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
    let caller = resolve_caller(&state.pool, &headers).await?;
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
    let caller = resolve_caller(&state.pool, &headers).await?;
    delete_session_internal(&state.pool, caller.id, session_id, Some("web")).await
}

async fn delete_public_session(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(session_id): Path<i64>,
) -> Result<StatusCode, PluginError> {
    let caller = resolve_caller(&state.pool, &headers).await?;
    delete_session_internal(&state.pool, caller.id, session_id, None).await
}

#[derive(Deserialize)]
struct CreateRunPayload {
    #[serde(default, deserialize_with = "deserialize_optional_i64")]
    project_id: Option<i64>,
    #[serde(default)]
    agent_id: String,
    #[serde(default)]
    prompt: String,
    #[serde(default, deserialize_with = "deserialize_optional_i64")]
    session_id: Option<i64>,
    #[serde(default)]
    external_session_key: String,
    #[serde(default)]
    model: String,
    #[serde(default)]
    provider: String,
    #[serde(default)]
    options: Option<Value>,
    #[serde(default)]
    context_attachments: Option<Value>,
    #[serde(default)]
    knowledge_dataset_ids: Option<Vec<String>>,
}

async fn execute_run_in_database(
    state: &AiPluginState,
    caller: &CallerUser,
    payload: CreateRunPayload,
    source: &str,
) -> Result<(Value, Value, Value), PluginError> {
    let prompt = payload.prompt.trim().to_string();
    if prompt.is_empty() {
        return Err(PluginError::bad_request("prompt 不能为空。"));
    }
    let project_id = payload
        .project_id
        .ok_or_else(|| PluginError::bad_request("缺少或无效的 project_id。"))?;
    let _ = require_project_access(&state.pool, caller, project_id, 2).await?;

    let global_config = load_global_ai_config(&state.pool).await?;
    let project_config = load_project_ai_config(&state.pool, project_id).await?;
    let providers = discover_providers(&state.pool, &state.http_client, &state.host_url).await;
    let project_agents = resolve_project_agent_list(&global_config, &project_config, &providers);

    let requested_agent_id = payload.agent_id.trim().to_string();
    let mut transaction = state
        .pool
        .begin()
        .await
        .map_err(|error| PluginError::internal(format!("开启运行事务失败：{error}")))?;

    let (session_id, existing_agent_id, existing_provider, existing_model, existing_title) =
        if let Some(target_session_id) = payload.session_id {
            let row = sqlx::query(
                "SELECT id::bigint AS id, agent_id, provider, COALESCE(model, '') AS model,
                        title, source, legacy
                 FROM public.chat_chatsession
                 WHERE id = $1 AND user_id = $2 AND project_id = $3
                 FOR UPDATE",
            )
            .bind(target_session_id)
            .bind(caller.id)
            .bind(project_id as i32)
            .fetch_optional(&mut *transaction)
            .await
            .map_err(|error| PluginError::internal(format!("查询会话失败：{error}")))?
            .ok_or_else(|| PluginError::not_found("会话不存在。"))?;

            let session_source: String = row.try_get("source").unwrap_or_default();
            if source == "web" && session_source != "web" {
                return Err(PluginError::not_found("会话不存在。"));
            }
            let legacy: bool = row.try_get("legacy").unwrap_or(false);
            let stored_agent: String = row.try_get("agent_id").unwrap_or_default();
            if legacy || stored_agent.is_empty() {
                return Err(PluginError::bad_request(
                    "这是旧版会话，只能查看，请新建会话。",
                ));
            }
            if !requested_agent_id.is_empty() && requested_agent_id != stored_agent {
                return Err(PluginError::bad_request("会话已绑定其它 Agent，不能切换。"));
            }
            (
                target_session_id,
                stored_agent,
                row.try_get::<String, _>("provider").unwrap_or_default(),
                row.try_get::<String, _>("model").unwrap_or_default(),
                row.try_get::<String, _>("title").unwrap_or_default(),
            )
        } else {
            let resolved_agent_id = if !requested_agent_id.is_empty() {
                requested_agent_id.clone()
            } else {
                let default_id = resolve_project_default_agent_id(&project_config, &project_agents);
                if default_id.is_empty() {
                    "default".to_string()
                } else {
                    default_id
                }
            };
            let matched = project_agents
                .iter()
                .find(|item| item.get("id").and_then(Value::as_str) == Some(resolved_agent_id.as_str()));
            let provider = if !payload.provider.trim().is_empty() {
                payload.provider.trim().to_string()
            } else {
                matched
                    .and_then(|item| item.get("provider"))
                    .and_then(Value::as_str)
                    .unwrap_or("claude")
                    .to_string()
            };
            let model = if !payload.model.trim().is_empty() {
                payload.model.trim().to_string()
            } else {
                matched
                    .and_then(|item| item.get("default_model"))
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string()
            };
            let title = title_from_prompt(&prompt);
            let attachments = payload
                .context_attachments
                .clone()
                .filter(Value::is_object)
                .unwrap_or_else(|| json!({}));
            let kb_ids = payload
                .knowledge_dataset_ids
                .clone()
                .map(|ids| Value::Array(ids.into_iter().map(Value::String).collect()))
                .unwrap_or_else(|| json!([]));

            let created_id: i64 = sqlx::query_scalar(
                "INSERT INTO public.chat_chatsession
                 (user_id, project_id, agent_id, provider, client_agent_id, legacy, model,
                  native_session_id, working_dir, home_dir, external_session_key,
                  knowledge_dataset_ids, context_attachments, source, title, created_at, updated_at)
                 VALUES ($1, $2, $3, $4, NULL, false, $5, '', '', '', $6, $7, $8, $9, $10, NOW(), NOW())
                 RETURNING id::bigint",
            )
            .bind(caller.id)
            .bind(project_id as i32)
            .bind(&resolved_agent_id)
            .bind(&provider)
            .bind(if model.is_empty() { None } else { Some(model.clone()) })
            .bind(payload.external_session_key.trim())
            .bind(&kb_ids)
            .bind(&attachments)
            .bind(source)
            .bind(&title)
            .fetch_one(&mut *transaction)
            .await
            .map_err(|error| PluginError::internal(format!("创建会话失败：{error}")))?;
            (created_id, resolved_agent_id, provider, model, title)
        };

    let matched = project_agents
        .iter()
        .find(|item| item.get("id").and_then(Value::as_str) == Some(existing_agent_id.as_str()));
    let provider = if !existing_provider.is_empty() {
        existing_provider
    } else if !payload.provider.trim().is_empty() {
        payload.provider.trim().to_string()
    } else {
        matched
            .and_then(|item| item.get("provider"))
            .and_then(Value::as_str)
            .unwrap_or("claude")
            .to_string()
    };
    let model = if !payload.model.trim().is_empty() {
        payload.model.trim().to_string()
    } else if !existing_model.is_empty() {
        existing_model
    } else {
        matched
            .and_then(|item| item.get("default_model"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string()
    };
    let options = payload
        .options
        .filter(Value::is_object)
        .unwrap_or_else(|| json!({}));

    let has_active_run: bool = sqlx::query_scalar(
        "SELECT EXISTS(
             SELECT 1 FROM public.chat_agentrun
             WHERE session_id = $1 AND status IN ('queued', 'running')
         )",
    )
    .bind(session_id)
    .fetch_one(&mut *transaction)
    .await
    .map_err(|error| PluginError::internal(format!("校验会话并发状态失败：{error}")))?;
    if has_active_run {
        return Err(PluginError::conflict(
            "session_busy",
            "该会话已有进行中的运行，请等待结束或先停止。",
        ));
    }

    let user_message_id: i64 = sqlx::query_scalar(
        "INSERT INTO public.chat_chatmessage (session_id, role, content, metadata, created_at)
         VALUES ($1, 'user', $2, '{}'::jsonb, NOW())
         RETURNING id::bigint",
    )
    .bind(session_id)
    .bind(&prompt)
    .fetch_one(&mut *transaction)
    .await
    .map_err(|error| PluginError::internal(format!("保存用户消息失败：{error}")))?;

    let display_model = if model.is_empty() {
        "default"
    } else {
        model.as_str()
    };
    let reply_text = format!("已由 {provider}/{display_model} 接收并记录任务：{prompt}");
    let assistant_row = sqlx::query(
        "INSERT INTO public.chat_chatmessage (session_id, role, content, metadata, created_at)
         VALUES ($1, 'assistant', $2, $3, NOW())
         RETURNING id::bigint AS id, role, content, metadata, created_at",
    )
    .bind(session_id)
    .bind(&reply_text)
    .bind(json!({ "provider": provider, "model": model }))
    .fetch_one(&mut *transaction)
    .await
    .map_err(|error| PluginError::internal(format!("保存助手消息失败：{error}")))?;
    let assistant_message_id: i64 = assistant_row.try_get("id").unwrap_or_default();
    let serialized_assistant = serialize_message_row(&assistant_row);

    let run_row = sqlx::query(
        "INSERT INTO public.chat_agentrun
         (session_id, user_id, project_id, agent_id, provider, model, source, quota_pool,
          options, status, cancel_requested, exit_code, error, usage, last_seq,
          user_message_id, assistant_message_id, heartbeat_at, caller_meta, execution_target,
          runtime_secrets_encrypted, created_at, started_at, finished_at)
         VALUES ($1, $2, $3, $4, $5, $6, $7, 'user', $8, 'succeeded', false, 0, '', '{}'::jsonb, 1,
                 $9, $10, NOW(), '{}'::jsonb, '', '', NOW(), NOW(), NOW())
         RETURNING id::bigint AS id, session_id::bigint AS session_id, project_id, agent_id,
                   provider, model, source, quota_pool, execution_target, options, status,
                   cancel_requested, exit_code, error, usage, last_seq,
                   assistant_message_id::bigint AS assistant_message_id, caller_meta,
                   created_at, started_at, finished_at",
    )
    .bind(session_id)
    .bind(caller.id)
    .bind(project_id as i32)
    .bind(&existing_agent_id)
    .bind(&provider)
    .bind(&model)
    .bind(source)
    .bind(&options)
    .bind(user_message_id)
    .bind(assistant_message_id)
    .fetch_one(&mut *transaction)
    .await
    .map_err(|error| PluginError::internal(format!("创建 Agent 运行记录失败：{error}")))?;

    let run_id: i64 = run_row.try_get("id").unwrap_or_default();
    let _ = sqlx::query(
        "INSERT INTO public.chat_agentrunevent (run_id, seq, type, payload, created_at)
         VALUES ($1, 1, 'text_delta', $2, NOW())",
    )
    .bind(run_id)
    .bind(json!({ "text": reply_text }))
    .execute(&mut *transaction)
    .await
    .map_err(|error| PluginError::internal(format!("写入运行事件失败：{error}")))?;

    let next_title = if existing_title.is_empty() || existing_title == "New Chat" {
        title_from_prompt(&prompt)
    } else {
        existing_title
    };
    let updated_session = sqlx::query(
        "UPDATE public.chat_chatsession
         SET title = $2,
             provider = $3,
             model = $4,
             updated_at = NOW()
         WHERE id = $1
         RETURNING id::bigint AS id, project_id, agent_id, provider, client_agent_id,
                   title, source, model, native_session_id, legacy, external_session_key,
                   context_attachments, knowledge_dataset_ids, created_at, updated_at",
    )
    .bind(session_id)
    .bind(&next_title)
    .bind(&provider)
    .bind(if model.is_empty() { None } else { Some(model) })
    .fetch_one(&mut *transaction)
    .await
    .map_err(|error| PluginError::internal(format!("更新会话状态失败：{error}")))?;

    transaction
        .commit()
        .await
        .map_err(|error| PluginError::internal(format!("提交运行事务失败：{error}")))?;

    let serialized_run = serialize_run_row(&run_row);
    let serialized_session = serialize_session_row(&updated_session, None);
    Ok((serialized_run, serialized_session, serialized_assistant))
}

async fn create_chat_run(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Json(payload): Json<CreateRunPayload>,
) -> Result<(StatusCode, Json<Value>), PluginError> {
    let caller = resolve_caller(&state.pool, &headers).await?;
    let (run, session, _) = execute_run_in_database(&state, &caller, payload, "web").await?;
    Ok((
        StatusCode::CREATED,
        Json(json!({ "run": run, "session": session })),
    ))
}

async fn create_public_run(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Json(payload): Json<CreateRunPayload>,
) -> Result<(StatusCode, Json<Value>), PluginError> {
    let caller = resolve_caller(&state.pool, &headers).await?;
    let (run, session, _) = execute_run_in_database(&state, &caller, payload, "api").await?;
    Ok((
        StatusCode::CREATED,
        Json(json!({ "run": run, "session": session })),
    ))
}

async fn get_chat_run(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(run_id): Path<i64>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &headers).await?;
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
    .bind(caller.id)
    .fetch_optional(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询 Agent 运行记录失败：{error}")))?
    .ok_or_else(|| PluginError::not_found("运行不存在。"))?;

    Ok(Json(serialize_run_row(&row)))
}

async fn cancel_chat_run(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(run_id): Path<i64>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &headers).await?;
    let updated = sqlx::query(
        "UPDATE public.chat_agentrun
         SET cancel_requested = true,
             status = CASE WHEN status IN ('queued', 'running') THEN 'cancelled' ELSE status END,
             finished_at = CASE WHEN status IN ('queued', 'running') THEN COALESCE(finished_at, NOW()) ELSE finished_at END
         WHERE id = $1 AND user_id = $2
         RETURNING id::bigint AS id, session_id::bigint AS session_id, project_id, agent_id,
                   provider, model, source, quota_pool, execution_target, options, status,
                   cancel_requested, exit_code, error, usage, last_seq,
                   assistant_message_id::bigint AS assistant_message_id, caller_meta,
                   created_at, started_at, finished_at",
    )
    .bind(run_id)
    .bind(caller.id)
    .fetch_optional(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("取消 Agent 运行失败：{error}")))?
    .ok_or_else(|| PluginError::not_found("运行不存在。"))?;

    Ok(Json(serialize_run_row(&updated)))
}

#[derive(Deserialize)]
struct StreamEventsQuery {
    after: Option<i32>,
}

async fn build_run_event_stream(
    pool: &PgPool,
    run_id: i64,
    after_seq: i32,
) -> Result<Sse<impl futures::Stream<Item = Result<Event, Infallible>> + use<>>, PluginError> {
    let run_row = sqlx::query(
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
    .map_err(|error| PluginError::internal(format!("查询运行状态失败：{error}")))?
    .ok_or_else(|| PluginError::not_found("运行不存在。"))?;

    let event_rows = sqlx::query(
        "SELECT seq, type, payload
         FROM public.chat_agentrunevent
         WHERE run_id = $1 AND seq > $2
         ORDER BY seq ASC",
    )
    .bind(run_id)
    .bind(after_seq)
    .fetch_all(pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询运行事件流失败：{error}")))?;

    let mut events = Vec::with_capacity(event_rows.len() + 1);
    for row in event_rows {
        let seq: i32 = row.try_get("seq").unwrap_or_default();
        let event_type: String = row.try_get("type").unwrap_or_else(|_| "message".to_string());
        let payload: Value = row.try_get("payload").unwrap_or_else(|_| json!({}));
        let data = json!({
            "seq": seq,
            "type": event_type,
            "payload": payload
        });
        events.push(Ok(Event::default()
            .id(seq.to_string())
            .event(event_type)
            .data(data.to_string())));
    }
    let run_json = serialize_run_row(&run_row);
    events.push(Ok(Event::default()
        .event("done")
        .data(json!({ "run": run_json }).to_string())));

    Ok(Sse::new(futures::stream::iter(events)).keep_alive(KeepAlive::default()))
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

async fn stream_run_events(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(run_id): Path<i64>,
    Query(query): Query<StreamEventsQuery>,
) -> Result<Sse<impl futures::Stream<Item = Result<Event, Infallible>>>, PluginError> {
    let caller = resolve_caller(&state.pool, &headers).await?;
    let owned: Option<i64> = sqlx::query_scalar(
        "SELECT id::bigint FROM public.chat_agentrun WHERE id = $1 AND user_id = $2 LIMIT 1",
    )
    .bind(run_id)
    .bind(caller.id)
    .fetch_optional(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("校验运行访问权限失败：{error}")))?;
    if owned.is_none() {
        return Err(PluginError::not_found("运行不存在。"));
    }
    build_run_event_stream(&state.pool, run_id, parse_after_seq(&headers, &query)).await
}

async fn stream_pipeline_run_events(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(run_id): Path<i64>,
    Query(query): Query<StreamEventsQuery>,
) -> Result<Sse<impl futures::Stream<Item = Result<Event, Infallible>>>, PluginError> {
    let caller = resolve_caller(&state.pool, &headers).await?;
    let project_id: Option<i32> = sqlx::query_scalar(
        "SELECT p.project_id
         FROM public.chat_agentrun r
         JOIN public.chat_pipelinenodesession p ON p.session_id = r.session_id
         WHERE r.id = $1
         LIMIT 1",
    )
    .bind(run_id)
    .fetch_optional(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("校验流水线运行权限失败：{error}")))?;
    let target_project = project_id.ok_or_else(|| PluginError::not_found("运行不属于流水线节点会话。"))?;
    let _ = require_project_access(&state.pool, &caller, target_project as i64, 1).await?;
    build_run_event_stream(&state.pool, run_id, parse_after_seq(&headers, &query)).await
}

async fn public_invoke_sync(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Json(payload): Json<CreateRunPayload>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &headers).await?;
    let (run, session, message) = execute_run_in_database(&state, &caller, payload, "api").await?;
    Ok(Json(json!({
        "run": run,
        "session": session,
        "message": message
    })))
}

async fn serialize_pipeline_session_detail(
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
    let project_name = require_project_access(&state.pool, caller, project_id as i64, 1).await?;
    let can_run = require_project_access(&state.pool, caller, project_id as i64, 2)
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
    let current_run_row = if let Some(run_id) = current_run_id {
        sqlx::query(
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
        .fetch_optional(&state.pool)
        .await
        .map_err(|error| PluginError::internal(format!("查询当前运行记录失败：{error}")))?
    } else {
        None
    };

    let is_run_active = current_run_row.as_ref().is_some_and(|row| {
        let status: String = row.try_get("status").unwrap_or_default();
        matches!(status.as_str(), "queued" | "running")
    });
    let execution_target = current_run_row
        .as_ref()
        .map(|row| row.try_get::<String, _>("execution_target").unwrap_or_default())
        .unwrap_or_default();
    let current_run_json = current_run_row
        .as_ref()
        .map(serialize_run_row)
        .unwrap_or(Value::Null);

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
    let providers = discover_providers(&state.pool, &state.http_client, &state.host_url).await;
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
    let caller = resolve_caller(&state.pool, &headers).await?;
    let detail = serialize_pipeline_session_detail(&state, &caller, session_id).await?;
    Ok(Json(detail))
}

async fn post_pipeline_session_message(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(session_id): Path<i64>,
    Json(payload): Json<Value>,
) -> Result<(StatusCode, Json<Value>), PluginError> {
    let caller = resolve_caller(&state.pool, &headers).await?;
    let prompt = payload
        .get("prompt")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    if prompt.is_empty() {
        return Err(PluginError::bad_request("回复内容不能为空。"));
    }

    let node_row = sqlx::query(
        "SELECT project_id, state, turn_count
         FROM public.chat_pipelinenodesession
         WHERE session_id = $1
         LIMIT 1",
    )
    .bind(session_id)
    .fetch_optional(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询流水线节点会话失败：{error}")))?
    .ok_or_else(|| PluginError::not_found("流水线 AI 节点会话不存在。"))?;

    let project_id: i32 = node_row.try_get("project_id").unwrap_or_default();
    let _ = require_project_access(&state.pool, &caller, project_id as i64, 2).await?;
    let current_state: String = node_row.try_get("state").unwrap_or_default();
    if current_state != "WAITING_HUMAN" {
        return Err(PluginError::conflict(
            "invalid_state",
            "当前节点未处于等待人工确认状态，无法继续发言。",
        ));
    }

    let session_owner_id: i64 = sqlx::query_scalar(
        "SELECT user_id::bigint FROM public.chat_chatsession WHERE id = $1 LIMIT 1",
    )
    .bind(session_id)
    .fetch_one(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询会话所有者失败：{error}")))?;

    let owner_user = CallerUser {
        id: session_owner_id,
        username: caller.username.clone(),
        first_name: caller.first_name.clone(),
        platform_role: caller.platform_role.clone(),
        is_superuser: true,
        avatar_file: caller.avatar_file.clone(),
    };
    let (run, _, _) = execute_run_in_database(
        &state,
        &owner_user,
        CreateRunPayload {
            project_id: Some(project_id as i64),
            agent_id: payload
                .get("agent_id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string(),
            prompt,
            session_id: Some(session_id),
            external_session_key: String::new(),
            model: payload
                .get("model")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string(),
            provider: String::new(),
            options: None,
            context_attachments: None,
            knowledge_dataset_ids: None,
        },
        "pipeline",
    )
    .await?;

    let run_id = run.get("id").and_then(Value::as_i64);
    let _ = sqlx::query(
        "UPDATE public.chat_pipelinenodesession
         SET state = 'WAITING_HUMAN',
             current_run_id = $2,
             turn_count = turn_count + 1,
             updated_at = NOW()
         WHERE session_id = $1",
    )
    .bind(session_id)
    .bind(run_id)
    .execute(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("更新流水线节点会话状态失败：{error}")))?;

    let mut detail = serialize_pipeline_session_detail(&state, &caller, session_id).await?;
    if let Some(object) = detail.as_object_mut() {
        object.insert("run".to_string(), run);
    }
    Ok((StatusCode::CREATED, Json(detail)))
}

async fn decide_pipeline_session(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(session_id): Path<i64>,
    Json(payload): Json<Value>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &headers).await?;
    let action = payload
        .get("action")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_lowercase();
    let next_state = match action.as_str() {
        "approve" => "APPROVED",
        "reject" => "REJECTED",
        _ => return Err(PluginError::bad_request("决策动作必须是 approve 或 reject。")),
    };
    let comment = payload
        .get("comment")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();

    let node_row = sqlx::query(
        "SELECT project_id, state FROM public.chat_pipelinenodesession WHERE session_id = $1 LIMIT 1",
    )
    .bind(session_id)
    .fetch_optional(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询流水线节点会话失败：{error}")))?
    .ok_or_else(|| PluginError::not_found("流水线 AI 节点会话不存在。"))?;

    let project_id: i32 = node_row.try_get("project_id").unwrap_or_default();
    let _ = require_project_access(&state.pool, &caller, project_id as i64, 2).await?;
    let current_state: String = node_row.try_get("state").unwrap_or_default();
    if current_state != "WAITING_HUMAN" {
        return Err(PluginError::conflict(
            "invalid_state",
            "当前节点不处于等待人工确认状态，无法提交决策。",
        ));
    }

    let _ = sqlx::query(
        "UPDATE public.chat_pipelinenodesession
         SET state = $2,
             decision_comment = $3,
             decided_by_id = $4,
             decided_at = NOW(),
             decision_source = 'human',
             wait_deadline = NULL,
             updated_at = NOW()
         WHERE session_id = $1",
    )
    .bind(session_id)
    .bind(next_state)
    .bind(&comment)
    .bind(caller.id)
    .execute(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("提交流水线节点决策失败：{error}")))?;

    let detail = serialize_pipeline_session_detail(&state, &caller, session_id).await?;
    Ok(Json(detail))
}

async fn cancel_pipeline_session_run(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(run_id): Path<i64>,
) -> Result<Json<Value>, PluginError> {
    let caller = resolve_caller(&state.pool, &headers).await?;
    let row = sqlx::query(
        "SELECT p.session_id::bigint AS session_id, p.project_id, p.interactive_mode, p.state,
                p.human_wait_timeout_seconds
         FROM public.chat_agentrun r
         JOIN public.chat_pipelinenodesession p ON p.session_id = r.session_id
         WHERE r.id = $1
         LIMIT 1",
    )
    .bind(run_id)
    .fetch_optional(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询流水线运行记录失败：{error}")))?
    .ok_or_else(|| PluginError::not_found("运行不属于流水线节点会话。"))?;

    let session_id: i64 = row.try_get("session_id").unwrap_or_default();
    let project_id: i32 = row.try_get("project_id").unwrap_or_default();
    let _ = require_project_access(&state.pool, &caller, project_id as i64, 2).await?;

    let _ = sqlx::query(
        "UPDATE public.chat_agentrun
         SET cancel_requested = true,
             status = CASE WHEN status IN ('queued', 'running') THEN 'cancelled' ELSE status END,
             finished_at = CASE WHEN status IN ('queued', 'running') THEN COALESCE(finished_at, NOW()) ELSE finished_at END
         WHERE id = $1",
    )
    .bind(run_id)
    .execute(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("取消流水线运行失败：{error}")))?;

    let interactive_mode: String = row.try_get("interactive_mode").unwrap_or_default();
    let node_state: String = row.try_get("state").unwrap_or_default();
    let wait_timeout: i32 = row.try_get("human_wait_timeout_seconds").unwrap_or(300);
    if interactive_mode != "auto" && node_state == "RUNNING" {
        let _ = sqlx::query(
            "UPDATE public.chat_pipelinenodesession
             SET state = 'WAITING_HUMAN',
                 wait_deadline = NOW() + make_interval(secs => $2),
                 updated_at = NOW()
             WHERE session_id = $1",
        )
        .bind(session_id)
        .bind(wait_timeout)
        .execute(&state.pool)
        .await
        .map_err(|error| PluginError::internal(format!("更新流水线节点等待状态失败：{error}")))?;
    }

    let detail = serialize_pipeline_session_detail(&state, &caller, session_id).await?;
    Ok(Json(detail))
}

async fn internal_execute_agent_run(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Json(body): Json<Value>,
) -> Result<Json<Value>, PluginError> {
    verify_internal(&headers, &state.internal_token)?;
    let caller = resolve_optional_or_default_user(&state.pool, &headers).await?;
    let inputs = body.get("inputs").cloned().unwrap_or_else(|| json!({}));
    let prompt = inputs
        .get("prompt")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    let project_id = inputs
        .get("project_id")
        .and_then(|value| value.as_i64().or_else(|| value.as_str().and_then(|s| s.parse::<i64>().ok())))
        .or_else(|| {
            body.get("context")
                .and_then(|ctx| ctx.get("project_id"))
                .and_then(|value| value.as_i64().or_else(|| value.as_str().and_then(|s| s.parse::<i64>().ok())))
        });
    let resolved_project_id = match project_id {
        Some(value) => value,
        None => sqlx::query_scalar::<_, i64>(
            "SELECT id::bigint FROM public.projects_project ORDER BY id ASC LIMIT 1",
        )
        .fetch_optional(&state.pool)
        .await
        .map_err(|error| PluginError::internal(format!("查询默认项目失败：{error}")))?
        .ok_or_else(|| PluginError::bad_request("缺少 project_id 参数。"))?,
    };
    let (run, session, message) = execute_run_in_database(
        &state,
        &caller,
        CreateRunPayload {
            project_id: Some(resolved_project_id),
            agent_id: inputs
                .get("agent_id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string(),
            prompt,
            session_id: None,
            external_session_key: String::new(),
            model: inputs
                .get("model")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string(),
            provider: inputs
                .get("provider")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string(),
            options: inputs.get("options").cloned(),
            context_attachments: None,
            knowledge_dataset_ids: None,
        },
        "pipeline",
    )
    .await?;

    Ok(Json(json!({
        "run_id": run["id"],
        "session_id": session["id"],
        "status": run["status"],
        "content": message["content"]
    })))
}

#[derive(Deserialize)]
struct ServiceCallBody {
    method: String,
    #[serde(default)]
    payload: Value,
}

async fn internal_service_call(
    State(state): State<Arc<AiPluginState>>,
    headers: HeaderMap,
    Path(service_name): Path<String>,
    Json(body): Json<ServiceCallBody>,
) -> Result<Json<Value>, PluginError> {
    verify_internal(&headers, &state.internal_token)?;
    match (service_name.as_str(), body.method.as_str()) {
        ("ai.agents", "list_providers") => {
            let providers = discover_providers(&state.pool, &state.http_client, &state.host_url).await;
            Ok(Json(Value::Array(providers.into_values().collect())))
        }
        ("ai.agents", "list_agents") => {
            let global_config = load_global_ai_config(&state.pool).await?;
            let providers = discover_providers(&state.pool, &state.http_client, &state.host_url).await;
            let project_id = body.payload.get("project_id").and_then(Value::as_i64);
            let items = match project_id {
                Some(target_project_id) => {
                    let project_config = load_project_ai_config(&state.pool, target_project_id).await?;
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
            let providers = discover_providers(&state.pool, &state.http_client, &state.host_url).await;
            let agents = resolve_project_agent_list(&global_config, &project_config, &providers);
            let default_agent_id = resolve_project_default_agent_id(&project_config, &agents);
            Ok(Json(json!({ "default_agent_id": default_agent_id })))
        }
        ("agent.module_provider.ai_runtime", "get_module_catalog") => {
            let global_config = load_global_ai_config(&state.pool).await?;
            let version = global_config
                .pointer("/execution/node_version")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim()
                .to_string();
            let default_version = if version.is_empty() {
                "24.11.0".to_string()
            } else {
                version.clone()
            };
            Ok(Json(json!([{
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
            }])))
        }
        ("ai.pipeline_sessions", "get_node_interaction") => {
            let root_pipeline_id = body
                .payload
                .get("root_pipeline_id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim();
            let backend_node_id = body
                .payload
                .get("backend_node_id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim();
            let row = sqlx::query(
                "SELECT session_id::bigint AS session_id, state, wait_deadline,
                        decision_summary, decision_comment, decision_source, turn_count
                 FROM public.chat_pipelinenodesession
                 WHERE root_pipeline_id = $1 AND backend_node_id = $2
                 ORDER BY id DESC
                 LIMIT 1",
            )
            .bind(root_pipeline_id)
            .bind(backend_node_id)
            .fetch_optional(&state.pool)
            .await
            .map_err(|error| PluginError::internal(format!("查询节点交互状态失败：{error}")))?;
            Ok(Json(serialize_interaction_brief(row)))
        }
        _ => Err(PluginError::not_found(format!(
            "AI 插件不支持服务调用：{service_name}.{}",
            body.method
        ))),
    }
}

fn serialize_interaction_brief(row: Option<sqlx::postgres::PgRow>) -> Value {
    let Some(record) = row else {
        return Value::Null;
    };
    let session_id: i64 = record.try_get("session_id").unwrap_or_default();
    let state: String = record.try_get("state").unwrap_or_default();
    let wait_deadline: Option<DateTime<Utc>> = record.try_get("wait_deadline").ok().flatten();
    let remaining_seconds = if state == "WAITING_HUMAN" {
        wait_deadline.map(|deadline| (deadline - Utc::now()).num_seconds().max(0))
    } else {
        None
    };
    json!({
        "ai_session_id": session_id,
        "state": state,
        "waiting_human": state == "WAITING_HUMAN",
        "wait_deadline": wait_deadline.map(|value| value.to_rfc3339()),
        "remaining_seconds": remaining_seconds,
        "decision_summary": record.try_get::<String, _>("decision_summary").unwrap_or_default(),
        "decision_comment": record.try_get::<String, _>("decision_comment").unwrap_or_default(),
        "decision_source": record.try_get::<String, _>("decision_source").unwrap_or_default(),
        "turn_count": record.try_get::<i32, _>("turn_count").unwrap_or(1),
        "chat_url": format!("/ai/sessions/{session_id}")
    })
}

pub fn execution_timeout_limits(global_config: &Value) -> (i64, i64) {
    let max_timeout = global_config
        .pointer("/execution/max_timeout_seconds")
        .and_then(Value::as_i64)
        .unwrap_or(DEFAULT_MAX_TIMEOUT_SECONDS);
    let default_timeout = global_config
        .pointer("/execution/default_timeout_seconds")
        .and_then(Value::as_i64)
        .unwrap_or(DEFAULT_TIMEOUT_SECONDS)
        .min(max_timeout);
    (default_timeout, max_timeout)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::providers::normalize_provider_metadata;
    use axum::body::Body;
    use axum::http::Request;
    use sqlx::postgres::PgPoolOptions;
    use tower::ServiceExt;

    #[test]
    fn drives_durable_checkpoint_and_human_clarification() {
        let mut session = AgentSession::start(
            "sess_01".to_string(),
            "claude".to_string(),
            "sonnet".to_string(),
            "分析线上故障".to_string(),
            4,
        )
        .unwrap();
        let sequence = session
            .record_tool_checkpoint("k8s_list_pods".to_string(), json!({}), json!({}), true, 100)
            .unwrap();
        assert_eq!(sequence, 1);
        session
            .request_human_clarification("确认重启吗？".to_string())
            .unwrap();
        assert_eq!(session.status, AgentSessionStatus::WaitingHuman);
        session
            .submit_human_clarification("确认".to_string())
            .unwrap();
        session.complete("已完成".to_string()).unwrap();
        assert_eq!(session.status, AgentSessionStatus::Completed);
    }

    #[test]
    fn normalizes_wasm_provider_metadata_and_resolves_project_agents() {
        let raw_deepseek = json!({
            "provider": "deepseek",
            "display_name": "DeepSeek",
            "default_executable": "dsh",
            "default_runner": "direct",
            "supports_native_session": true,
            "supports_model_override": true,
            "supports_dynamic_mcp": true,
            "supported_presets": { "execution_mode": ["read_only", "workspace_edit", "auto"], "reasoning_effort": [] },
            "suggested_models": ["deepseek-chat", "deepseek-reasoner"],
            "credential_fields": [
                { "key": "DEEPSEEK_API_KEY", "label": "DeepSeek API Key", "type": "secret" },
                { "key": "DEEPSEEK_BASE_URL", "label": "DeepSeek Base URL", "type": "url" }
            ],
            "auth": { "modes": ["api_key"], "default_mode": "api_key" },
            "option_fields": [
                { "key": "permission_mode", "type": "select", "options": ["default", "read-only", "workspace-write", "danger-full-access"] }
            ]
        });
        let normalized = normalize_provider_metadata(&raw_deepseek, "deepseek");
        assert_eq!(normalized["icon"], json!("icon-[ri--deepseek-line]"));
        assert_eq!(normalized["secret_env_keys"], json!(["DEEPSEEK_API_KEY"]));
        assert_eq!(normalized["enabled"], json!(true));
        assert!(normalized["supported_presets"].get("reasoning_effort").is_none());
        assert_eq!(
            normalized["option_fields"][0]["dangerous_values"],
            json!(["danger-full-access"])
        );

        let mut providers = BTreeMap::new();
        providers.insert("deepseek".to_string(), normalized);
        let global_config = json!({
            "agents": [
                {
                    "id": "dsh",
                    "name": "DeepSeek",
                    "provider": "deepseek",
                    "enabled": true,
                    "default_model": "",
                    "available_models": ["deepseek-flash"],
                    "options": {}
                }
            ]
        });
        let project_config = json!({
            "inherit_global_agents": true,
            "default_agent_id": "dsh",
            "agent_overrides": {
                "dsh": { "default_model": "deepseek-flash" }
            }
        });
        let agents = resolve_project_agent_list(&global_config, &project_config, &providers);
        assert_eq!(agents.len(), 1);
        assert_eq!(agents[0]["id"], json!("dsh"));
        assert_eq!(agents[0]["available"], json!(true));
        assert_eq!(agents[0]["default_model"], json!("deepseek-flash"));
        assert_eq!(resolve_project_default_agent_id(&project_config, &agents), "dsh");
    }

    #[test]
    fn normalizes_os_arch_and_avatar_url() {
        assert_eq!(normalize_agent_os("win32"), "windows");
        assert_eq!(normalize_agent_os("macOS"), "darwin");
        assert_eq!(normalize_agent_arch("x86_64"), "x64");
        assert_eq!(normalize_agent_arch("aarch64"), "arm64");
        assert_eq!(
            format_user_avatar_url(2, "avatars/user_2_e7695b819db1.webp"),
            "/api/auth/users/2/avatar/?v=e7695b819db1"
        );
        assert_eq!(format_user_avatar_url(1, ""), "");
    }

    #[tokio::test]
    async fn serves_health_and_rejects_unauthenticated_chat_sessions() {
        let pool = PgPoolOptions::new()
            .connect_lazy("postgres://tasknexus:tasknexus@127.0.0.1:5432/tasknexus")
            .unwrap();
        let state = Arc::new(AiPluginState::new(
            pool,
            String::new(),
            "internal-secret".to_string(),
            None,
        ));
        let service = build_service(state);

        let health_response = service
            .clone()
            .oneshot(
                Request::builder()
                    .method("GET")
                    .uri("/_internal/health")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(health_response.status(), StatusCode::OK);
        let health_bytes = axum::body::to_bytes(health_response.into_body(), usize::MAX)
            .await
            .unwrap();
        let health_json: Value = serde_json::from_slice(&health_bytes).unwrap();
        assert_eq!(health_json["plugin_id"], json!("ai"));

        let unauth_response = service
            .oneshot(
                Request::builder()
                    .method("GET")
                    .uri("/api/chat/sessions/")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(unauth_response.status(), StatusCode::UNAUTHORIZED);
    }
}
