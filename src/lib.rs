use std::convert::Infallible;
use std::path::PathBuf;
use std::sync::Arc;
use std::sync::atomic::{AtomicI64, Ordering};

use axum::{
    Json, Router,
    extract::{Path, Query, State},
    http::StatusCode,
    response::{
        IntoResponse, Response,
        sse::{Event, KeepAlive, Sse},
    },
    routing::{get, patch, post},
};
use chrono::{DateTime, Utc};
use dashmap::DashMap;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use tower::Layer;
use tower_http::cors::CorsLayer;
use tower_http::normalize_path::{NormalizePath, NormalizePathLayer};
use uuid::Uuid;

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

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ChatSessionRecord {
    pub id: i64,
    pub project_id: String,
    pub agent_id: String,
    pub provider: String,
    pub model: String,
    pub title: String,
    pub source: String,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ChatMessageRecord {
    pub id: i64,
    pub session: i64,
    pub role: String,
    pub content: String,
    pub metadata: Value,
    pub created_at: DateTime<Utc>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct AgentRunRecord {
    pub id: i64,
    pub session: i64,
    pub project_id: String,
    pub agent_id: String,
    pub provider: String,
    pub model: String,
    pub status: String,
    pub content: String,
    pub error: String,
    pub created_at: DateTime<Utc>,
    pub finished_at: Option<DateTime<Utc>>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct MachineAccountRecord {
    pub id: i64,
    pub client_agent_id: String,
    pub provider_key: String,
    pub auth_mode: String,
    pub max_concurrency: u32,
    pub egress: String,
    pub status: String,
    pub cli_version: String,
    pub available_models: Vec<String>,
    pub updated_at: DateTime<Utc>,
}

pub struct AiPluginState {
    pub data_dir: Option<PathBuf>,
    pub sessions: DashMap<i64, ChatSessionRecord>,
    pub messages: DashMap<i64, Vec<ChatMessageRecord>>,
    pub runs: DashMap<i64, AgentRunRecord>,
    pub pipeline_sessions: DashMap<i64, Value>,
    pub machine_accounts: DashMap<i64, MachineAccountRecord>,
    next_id: AtomicI64,
}

impl Default for AiPluginState {
    fn default() -> Self {
        Self::new(None)
    }
}

impl AiPluginState {
    pub fn new(data_dir: Option<PathBuf>) -> Self {
        Self {
            data_dir,
            sessions: DashMap::new(),
            messages: DashMap::new(),
            runs: DashMap::new(),
            pipeline_sessions: DashMap::new(),
            machine_accounts: DashMap::new(),
            next_id: AtomicI64::new(1),
        }
    }

    fn alloc_id(&self) -> i64 {
        self.next_id.fetch_add(1, Ordering::SeqCst)
    }
}

pub fn build_router(state: Arc<AiPluginState>) -> Router {
    Router::new()
        .route("/_internal/health", get(internal_health))
        .route(
            "/_internal/components/ai_agent_run/execute",
            post(internal_execute_agent_run),
        )
        .route("/api/chat/projects", get(list_chat_projects))
        .route("/api/chat/sessions", get(list_chat_sessions))
        .route("/api/chat/{session_id}/messages", get(list_session_messages))
        .route(
            "/api/chat/{session_id}/session",
            patch(rename_session).delete(delete_session),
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
            post(cancel_chat_run),
        )
        .route("/api/public/ai/agents", get(list_agents))
        .route("/api/public/ai/runs", post(create_chat_run))
        .route("/api/public/ai/runs/{run_id}", get(get_chat_run))
        .route("/api/public/ai/runs/{run_id}/cancel", post(cancel_chat_run))
        .route("/api/public/ai/sessions", get(list_chat_sessions))
        .route(
            "/api/public/ai/sessions/{session_id}",
            get(list_session_messages).delete(delete_session),
        )
        .route("/api/stream/ai/runs/{run_id}/events", get(stream_run_events))
        .route(
            "/api/stream/ai/pipeline-sessions/runs/{run_id}/events",
            get(stream_run_events),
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
    Json(json!({ "ok": true, "plugin_id": "ai", "version": "3.8.1" }))
}

async fn list_chat_projects() -> Json<Value> {
    Json(json!([]))
}

#[derive(Deserialize)]
struct SessionFilterQuery {
    project_id: Option<String>,
}

async fn list_chat_sessions(
    State(state): State<Arc<AiPluginState>>,
    Query(query): Query<SessionFilterQuery>,
) -> Json<Value> {
    let mut items: Vec<ChatSessionRecord> = state
        .sessions
        .iter()
        .filter(|entry| {
            query
                .project_id
                .as_deref()
                .is_none_or(|pid| entry.project_id == pid)
        })
        .map(|entry| entry.clone())
        .collect();
    items.sort_by(|left, right| right.id.cmp(&left.id));
    Json(serde_json::to_value(items).unwrap())
}

async fn list_session_messages(
    State(state): State<Arc<AiPluginState>>,
    Path(session_id): Path<i64>,
) -> Json<Value> {
    let items = state
        .messages
        .get(&session_id)
        .map(|entry| entry.clone())
        .unwrap_or_default();
    Json(serde_json::to_value(items).unwrap())
}

async fn rename_session(
    State(state): State<Arc<AiPluginState>>,
    Path(session_id): Path<i64>,
    Json(payload): Json<Value>,
) -> Response {
    let Some(mut entry) = state.sessions.get_mut(&session_id) else {
        return (
            StatusCode::NOT_FOUND,
            Json(json!({ "detail": "对话会话不存在" })),
        )
            .into_response();
    };
    if let Some(title) = payload.get("title").and_then(Value::as_str) {
        entry.title = title.to_string();
        entry.updated_at = Utc::now();
    }
    Json(serde_json::to_value(entry.clone()).unwrap()).into_response()
}

async fn delete_session(
    State(state): State<Arc<AiPluginState>>,
    Path(session_id): Path<i64>,
) -> StatusCode {
    state.sessions.remove(&session_id);
    state.messages.remove(&session_id);
    StatusCode::NO_CONTENT
}

#[derive(Deserialize)]
struct CreateRunPayload {
    #[serde(default)]
    project_id: String,
    #[serde(default = "default_agent_id")]
    agent_id: String,
    prompt: String,
    session_id: Option<i64>,
    #[serde(default)]
    model: String,
    #[serde(default)]
    provider: String,
}

fn default_agent_id() -> String {
    "default".to_string()
}

async fn create_chat_run(
    State(state): State<Arc<AiPluginState>>,
    Json(payload): Json<CreateRunPayload>,
) -> (StatusCode, Json<Value>) {
    let now = Utc::now();
    let provider = if payload.provider.is_empty() {
        "claude".to_string()
    } else {
        payload.provider
    };
    let model = if payload.model.is_empty() {
        "sonnet".to_string()
    } else {
        payload.model
    };
    let session = if let Some(existing_id) = payload.session_id {
        state
            .sessions
            .get(&existing_id)
            .map(|entry| entry.clone())
            .unwrap_or_else(|| ChatSessionRecord {
                id: existing_id,
                project_id: payload.project_id.clone(),
                agent_id: payload.agent_id.clone(),
                provider: provider.clone(),
                model: model.clone(),
                title: payload.prompt.chars().take(48).collect(),
                source: "web".to_string(),
                created_at: now,
                updated_at: now,
            })
    } else {
        let new_id = state.alloc_id();
        let created = ChatSessionRecord {
            id: new_id,
            project_id: payload.project_id.clone(),
            agent_id: payload.agent_id.clone(),
            provider: provider.clone(),
            model: model.clone(),
            title: payload.prompt.chars().take(48).collect(),
            source: "web".to_string(),
            created_at: now,
            updated_at: now,
        };
        state.sessions.insert(new_id, created.clone());
        created
    };

    let user_msg_id = state.alloc_id();
    let assistant_msg_id = state.alloc_id();
    let reply_text = format!("已由 {provider}/{model} 接收并记录任务：{}", payload.prompt);
    let mut msg_list = state.messages.entry(session.id).or_default();
    msg_list.push(ChatMessageRecord {
        id: user_msg_id,
        session: session.id,
        role: "user".to_string(),
        content: payload.prompt,
        metadata: json!({}),
        created_at: now,
    });
    msg_list.push(ChatMessageRecord {
        id: assistant_msg_id,
        session: session.id,
        role: "assistant".to_string(),
        content: reply_text.clone(),
        metadata: json!({ "provider": provider, "model": model }),
        created_at: Utc::now(),
    });
    drop(msg_list);

    let run_id = state.alloc_id();
    let run = AgentRunRecord {
        id: run_id,
        session: session.id,
        project_id: payload.project_id,
        agent_id: payload.agent_id,
        provider,
        model,
        status: "succeeded".to_string(),
        content: reply_text,
        error: String::new(),
        created_at: now,
        finished_at: Some(Utc::now()),
    };
    state.runs.insert(run_id, run.clone());
    (
        StatusCode::CREATED,
        Json(json!({ "run": run, "session": session })),
    )
}

async fn get_chat_run(
    State(state): State<Arc<AiPluginState>>,
    Path(run_id): Path<i64>,
) -> Response {
    match state.runs.get(&run_id) {
        Some(run) => Json(serde_json::to_value(run.clone()).unwrap()).into_response(),
        None => (
            StatusCode::NOT_FOUND,
            Json(json!({ "detail": "Agent 运行记录不存在" })),
        )
            .into_response(),
    }
}

async fn cancel_chat_run(
    State(state): State<Arc<AiPluginState>>,
    Path(run_id): Path<i64>,
) -> Response {
    let Some(mut entry) = state.runs.get_mut(&run_id) else {
        return (
            StatusCode::NOT_FOUND,
            Json(json!({ "detail": "Agent 运行记录不存在" })),
        )
            .into_response();
    };
    entry.status = "cancelled".to_string();
    entry.finished_at = Some(Utc::now());
    Json(serde_json::to_value(entry.clone()).unwrap()).into_response()
}

async fn stream_run_events(
    State(state): State<Arc<AiPluginState>>,
    Path(run_id): Path<i64>,
) -> Sse<impl futures::Stream<Item = Result<Event, Infallible>>> {
    let content = state
        .runs
        .get(&run_id)
        .map(|entry| entry.content.clone())
        .unwrap_or_default();
    let stream = futures::stream::iter(vec![
        Ok(Event::default().id("1").data(
            json!({
                "seq": 1,
                "type": "text_delta",
                "payload": { "text": content }
            })
            .to_string(),
        )),
        Ok(Event::default().event("done").data(
            json!({ "run_id": run_id, "status": "succeeded" }).to_string(),
        )),
    ]);
    Sse::new(stream).keep_alive(KeepAlive::default())
}

async fn public_invoke_sync(
    State(state): State<Arc<AiPluginState>>,
    Json(payload): Json<CreateRunPayload>,
) -> (StatusCode, Json<Value>) {
    let (_, Json(created)) = create_chat_run(State(state), Json(payload)).await;
    (StatusCode::OK, Json(created))
}

async fn list_providers() -> Json<Value> {
    Json(json!([
        { "provider": "antigravity", "display_name": "Antigravity" },
        { "provider": "claude", "display_name": "Claude Code" },
        { "provider": "codebuddy", "display_name": "CodeBuddy" },
        { "provider": "codex", "display_name": "Codex" },
        { "provider": "cursor", "display_name": "Cursor" },
        { "provider": "deepseek", "display_name": "DeepSeek" },
        { "provider": "gemini", "display_name": "Gemini" },
        { "provider": "kiro", "display_name": "Kiro" }
    ]))
}

async fn list_agents() -> Json<Value> {
    Json(json!([]))
}

async fn check_agent() -> Json<Value> {
    Json(json!({ "ok": true, "status": "ready" }))
}

async fn list_agent_models() -> Json<Value> {
    Json(json!({ "models": ["sonnet", "opus", "gemini-2.5-pro", "deepseek-chat"], "source": "default", "error": "" }))
}

async fn auth_status() -> Json<Value> {
    Json(json!({ "authenticated": false }))
}

async fn auth_logout() -> Json<Value> {
    Json(json!({ "ok": true }))
}

async fn auth_login_start() -> Json<Value> {
    Json(json!({ "session_id": Uuid::now_v7().to_string(), "status": "running" }))
}

async fn auth_login_poll(Path(session_id): Path<String>) -> Json<Value> {
    Json(json!({ "session_id": session_id, "status": "running", "output": "", "offset": 0 }))
}

async fn auth_login_input(Path(session_id): Path<String>) -> Json<Value> {
    Json(json!({ "session_id": session_id, "ok": true }))
}

async fn auth_login_cancel(Path(session_id): Path<String>) -> Json<Value> {
    Json(json!({ "session_id": session_id, "status": "cancelled" }))
}

async fn list_machine_account_agents() -> Json<Value> {
    Json(json!([]))
}

async fn list_machine_accounts(State(state): State<Arc<AiPluginState>>) -> Json<Value> {
    let items: Vec<MachineAccountRecord> = state
        .machine_accounts
        .iter()
        .map(|entry| entry.clone())
        .collect();
    Json(serde_json::to_value(items).unwrap())
}

#[derive(Deserialize)]
struct CreateMachineAccountPayload {
    client_agent_id: String,
    provider_key: String,
    #[serde(default = "default_auth_mode")]
    auth_mode: String,
    #[serde(default = "default_concurrency")]
    max_concurrency: u32,
    #[serde(default = "default_egress")]
    egress: String,
}

fn default_auth_mode() -> String {
    "api_key".to_string()
}

fn default_concurrency() -> u32 {
    2
}

fn default_egress() -> String {
    "direct".to_string()
}

async fn create_machine_account(
    State(state): State<Arc<AiPluginState>>,
    Json(payload): Json<CreateMachineAccountPayload>,
) -> (StatusCode, Json<Value>) {
    let id = state.alloc_id();
    let account = MachineAccountRecord {
        id,
        client_agent_id: payload.client_agent_id,
        provider_key: payload.provider_key,
        auth_mode: payload.auth_mode,
        max_concurrency: payload.max_concurrency,
        egress: payload.egress,
        status: "ready".to_string(),
        cli_version: String::new(),
        available_models: Vec::new(),
        updated_at: Utc::now(),
    };
    state.machine_accounts.insert(id, account.clone());
    (StatusCode::CREATED, Json(serde_json::to_value(account).unwrap()))
}

async fn get_machine_account(
    State(state): State<Arc<AiPluginState>>,
    Path(account_id): Path<i64>,
) -> Response {
    match state.machine_accounts.get(&account_id) {
        Some(account) => Json(serde_json::to_value(account.clone()).unwrap()).into_response(),
        None => (
            StatusCode::NOT_FOUND,
            Json(json!({ "detail": "AI 机器账号不存在" })),
        )
            .into_response(),
    }
}

async fn update_machine_account(
    State(state): State<Arc<AiPluginState>>,
    Path(account_id): Path<i64>,
    Json(payload): Json<Value>,
) -> Response {
    let Some(mut entry) = state.machine_accounts.get_mut(&account_id) else {
        return (
            StatusCode::NOT_FOUND,
            Json(json!({ "detail": "AI 机器账号不存在" })),
        )
            .into_response();
    };
    if let Some(mode) = payload.get("auth_mode").and_then(Value::as_str) {
        entry.auth_mode = mode.to_string();
    }
    if let Some(egress) = payload.get("egress").and_then(Value::as_str) {
        entry.egress = egress.to_string();
    }
    entry.updated_at = Utc::now();
    Json(serde_json::to_value(entry.clone()).unwrap()).into_response()
}

async fn delete_machine_account(
    State(state): State<Arc<AiPluginState>>,
    Path(account_id): Path<i64>,
) -> StatusCode {
    state.machine_accounts.remove(&account_id);
    StatusCode::NO_CONTENT
}

async fn check_machine_account(Path(account_id): Path<i64>) -> Json<Value> {
    Json(json!({ "id": account_id, "status": "ready", "ok": true }))
}

async fn list_machine_account_models() -> Json<Value> {
    list_agent_models().await
}

async fn get_pipeline_session(
    State(state): State<Arc<AiPluginState>>,
    Path(session_id): Path<i64>,
) -> Response {
    match state.pipeline_sessions.get(&session_id) {
        Some(session) => Json(session.clone()).into_response(),
        None => (
            StatusCode::NOT_FOUND,
            Json(json!({ "detail": "工作流 AI 会话不存在" })),
        )
            .into_response(),
    }
}

async fn post_pipeline_session_message(
    State(state): State<Arc<AiPluginState>>,
    Path(session_id): Path<i64>,
    Json(payload): Json<Value>,
) -> (StatusCode, Json<Value>) {
    let updated = json!({
        "session_id": session_id,
        "state": "RUNNING",
        "last_prompt": payload.get("prompt").cloned().unwrap_or_else(|| json!(""))
    });
    state.pipeline_sessions.insert(session_id, updated.clone());
    (StatusCode::CREATED, Json(updated))
}

async fn decide_pipeline_session(
    State(state): State<Arc<AiPluginState>>,
    Path(session_id): Path<i64>,
    Json(payload): Json<Value>,
) -> Json<Value> {
    let action = payload
        .get("action")
        .and_then(Value::as_str)
        .unwrap_or("approve");
    let next_state = if action == "approve" {
        "APPROVED"
    } else {
        "REJECTED"
    };
    let updated = json!({
        "session_id": session_id,
        "state": next_state,
        "decision_comment": payload.get("comment").and_then(Value::as_str).unwrap_or("")
    });
    state.pipeline_sessions.insert(session_id, updated.clone());
    Json(updated)
}

async fn internal_execute_agent_run(
    State(state): State<Arc<AiPluginState>>,
    Json(body): Json<Value>,
) -> (StatusCode, Json<Value>) {
    let inputs = body.get("inputs").cloned().unwrap_or_else(|| json!({}));
    let prompt = inputs
        .get("prompt")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_string();
    let (_, Json(created)) = create_chat_run(
        State(state),
        Json(CreateRunPayload {
            project_id: inputs
                .get("project_id")
                .and_then(Value::as_str)
                .unwrap_or_default()
                .to_string(),
            agent_id: inputs
                .get("agent_id")
                .and_then(Value::as_str)
                .unwrap_or("default")
                .to_string(),
            prompt,
            session_id: None,
            model: inputs
                .get("model")
                .and_then(Value::as_str)
                .unwrap_or("sonnet")
                .to_string(),
            provider: inputs
                .get("provider")
                .and_then(Value::as_str)
                .unwrap_or("claude")
                .to_string(),
        }),
    )
    .await;
    (
        StatusCode::OK,
        Json(json!({
            "run_id": created["run"]["id"],
            "session_id": created["session"]["id"],
            "status": "succeeded",
            "content": created["run"]["content"]
        })),
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::body::Body;
    use axum::http::Request;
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
        let seq = session
            .record_tool_checkpoint("k8s_list_pods".to_string(), json!({}), json!({}), true, 100)
            .unwrap();
        assert_eq!(seq, 1);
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

    #[tokio::test]
    async fn runs_chat_sse_and_pipeline_agent_component() {
        let state = Arc::new(AiPluginState::new(None));
        let service = build_service(state);

        let run_res = service
            .clone()
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/chat/runs/")
                    .header("content-type", "application/json")
                    .body(Body::from(
                        json!({ "project_id": "1", "prompt": "总结变更" }).to_string(),
                    ))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(run_res.status(), StatusCode::CREATED);
        let bytes = axum::body::to_bytes(run_res.into_body(), usize::MAX)
            .await
            .unwrap();
        let body: Value = serde_json::from_slice(&bytes).unwrap();
        let run_id = body["run"]["id"].as_i64().unwrap();

        let sse_res = service
            .oneshot(
                Request::builder()
                    .method("GET")
                    .uri(format!("/api/stream/ai/runs/{run_id}/events/"))
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(sse_res.status(), StatusCode::OK);
        let sse_text = String::from_utf8(
            axum::body::to_bytes(sse_res.into_body(), usize::MAX)
                .await
                .unwrap()
                .to_vec(),
        )
        .unwrap();
        assert!(sse_text.contains("text_delta"));
        assert!(sse_text.contains("event: done"));
    }
}
