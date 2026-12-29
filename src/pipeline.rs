use std::sync::Arc;
use std::time::Duration;

use base64::Engine;
use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use chrono::{DateTime, Utc};
use rand::RngCore;
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};
use sqlx::{PgPool, Row};

use crate::AiPluginState;
use crate::auth::{
    ACTION_AGENT_CHAT, ACTION_AGENT_RUN, CallerUser, load_user_by_id, require_project_action,
};
use crate::config::{load_global_ai_config, load_project_ai_config, resolve_project_agent};
use crate::error::PluginError;
use crate::executor::{
    StartRunRequest, cancel_run_by_id, cleanup_run_resources, is_active_run_status,
    load_machine_account_by_agent_provider, start_run,
};
use crate::providers::discover_providers;
use crate::runner::{decrypt_secret_text, encrypt_secret_text};

pub const PLATFORM_TOKEN_PREFIX: &str = "tnpat_";
pub const PLATFORM_TOKEN_NAME_PREFIX: &str = "tn-platform-mcp:task:";
pub const DEFAULT_HUMAN_WAIT_TIMEOUT_SECONDS: i32 = 300;
pub const MAX_HUMAN_WAIT_TIMEOUT_SECONDS: i32 = 300;

pub fn extract_decision_signal(content: &str) -> (bool, bool, String) {
    let raw = content.trim();
    if raw.is_empty() {
        return (false, false, String::new());
    }
    let mut candidates: Vec<&str> = vec![raw];

    let mut search = raw;
    while let Some(fence_start) = search.find("```") {
        let after_fence = &search[fence_start + 3..];
        let after_header = if let Some(newline) = after_fence.find('\n') {
            &after_fence[newline + 1..]
        } else {
            break;
        };
        let Some(fence_end) = after_header.find("```") else {
            break;
        };
        let block = after_header[..fence_end].trim();
        if !block.is_empty() {
            candidates.push(block);
        }
        search = &after_header[fence_end + 3..];
    }

    if let (Some(brace_start), Some(brace_end)) = (raw.find('{'), raw.rfind('}')) {
        if brace_end > brace_start {
            candidates.push(&raw[brace_start..=brace_end]);
        }
    }

    for candidate in candidates {
        if let Ok(Value::Object(map)) = serde_json::from_str::<Value>(candidate) {
            let needs_decision = map
                .get("needs_human_decision")
                .and_then(Value::as_bool)
                .unwrap_or(false);
            let summary = map
                .get("decision_summary")
                .or_else(|| map.get("summary"))
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim()
                .to_string();
            return (true, needs_decision, summary);
        }
    }
    (false, false, String::new())
}

pub async fn cleanup_pipeline_platform_token(
    pool: &PgPool,
    payload: &Value,
) -> Result<u64, PluginError> {
    let Some(token_id) = payload
        .get("platform_token_id")
        .and_then(|value| value.as_i64().or_else(|| value.as_str().and_then(|text| text.parse().ok())))
    else {
        return Ok(0);
    };
    let pattern = format!("{PLATFORM_TOKEN_NAME_PREFIX}%");
    let result = sqlx::query(
        "DELETE FROM public.users_personalaccesstoken
         WHERE id = $1 AND name LIKE $2",
    )
    .bind(token_id)
    .bind(pattern)
    .execute(pool)
    .await
    .map_err(|error| PluginError::internal(format!("撤销流水线临时平台令牌失败：{error}")))?;
    Ok(result.rows_affected())
}

pub async fn issue_task_platform_token(
    pool: &PgPool,
    user_id: i64,
    task_id: i64,
    timeout_seconds: i64,
) -> Result<(String, i64), PluginError> {
    let mut random_bytes = [0u8; 32];
    rand::thread_rng().fill_bytes(&mut random_bytes);
    let raw_token = format!(
        "{PLATFORM_TOKEN_PREFIX}{}",
        URL_SAFE_NO_PAD.encode(random_bytes)
    );
    let token_hash = hex::encode(Sha256::digest(raw_token.as_bytes()));
    let token_last4 = raw_token[raw_token.len().saturating_sub(4)..].to_string();
    let name = format!("{PLATFORM_TOKEN_NAME_PREFIX}{task_id}");
    let expires_at = Utc::now() + chrono::Duration::seconds(timeout_seconds + 600);

    let token_id: i64 = sqlx::query_scalar(
        "INSERT INTO public.users_personalaccesstoken
         (user_id, name, token_hash, token_last4, expires_at, created_at)
         VALUES ($1, $2, $3, $4, $5, NOW())
         RETURNING id::bigint",
    )
    .bind(user_id)
    .bind(&name)
    .bind(&token_hash)
    .bind(&token_last4)
    .bind(expires_at)
    .fetch_one(pool)
    .await
    .map_err(|error| PluginError::internal(format!("签发任务临时平台令牌失败：{error}")))?;

    Ok((raw_token, token_id))
}

async fn load_site_url(pool: &PgPool) -> String {
    let config: Option<Value> = sqlx::query_scalar(
        "SELECT config FROM public.platform_config_platformconfig ORDER BY id ASC LIMIT 1",
    )
    .fetch_optional(pool)
    .await
    .ok()
    .flatten();
    config
        .and_then(|value| {
            value
                .get("site_url")
                .or_else(|| value.pointer("/general/site_url"))
                .and_then(Value::as_str)
                .map(|text| text.trim().trim_end_matches('/').to_string())
        })
        .unwrap_or_default()
}

pub async fn cleanup_pipeline_node_session(
    state: &AiPluginState,
    node_session_id: i64,
) -> Result<(), PluginError> {
    let handlers_row: Option<Value> = sqlx::query_scalar(
        "UPDATE public.chat_pipelinenodesession
         SET cleaned_up = true,
             node_runtime_encrypted = '',
             updated_at = NOW()
         WHERE id = $1 AND cleaned_up = false
         RETURNING cleanup_handlers",
    )
    .bind(node_session_id)
    .fetch_optional(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("更新流水线节点清理状态失败：{error}")))?;
    if let Some(handlers) = handlers_row {
        if handlers.as_array().is_some_and(|items| !items.is_empty()) {
            cleanup_run_resources(state, &json!({ "_cleanup_handlers": handlers }), true).await;
        }
    }
    Ok(())
}

pub async fn cancel_for_pipeline(
    state: &AiPluginState,
    pipeline_id: &str,
) -> Result<i64, PluginError> {
    let clean_id = pipeline_id.trim();
    if clean_id.is_empty() {
        return Ok(0);
    }
    let rows = sqlx::query(
        "SELECT p.id::bigint AS id, p.current_run_id::bigint AS current_run_id,
                COALESCE(r.status, '') AS run_status
         FROM public.chat_pipelinenodesession p
         LEFT JOIN public.chat_agentrun r ON r.id = p.current_run_id
         WHERE p.root_pipeline_id = $1 AND p.state IN ('RUNNING', 'WAITING_HUMAN')",
    )
    .bind(clean_id)
    .fetch_all(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询活跃流水线节点会话失败：{error}")))?;

    let mut cancelled_count = 0i64;
    for row in rows {
        let node_session_id: i64 = row.try_get("id").unwrap_or_default();
        let current_run_id: Option<i64> = row.try_get("current_run_id").ok().flatten();
        let run_status: String = row.try_get("run_status").unwrap_or_default();
        if let Some(run_id) = current_run_id {
            if is_active_run_status(&run_status) {
                let _ = cancel_run_by_id(state, run_id).await;
            }
        }
        let updated = sqlx::query(
            "UPDATE public.chat_pipelinenodesession
             SET state = 'CANCELLED', wait_deadline = NULL, updated_at = NOW()
             WHERE id = $1 AND state IN ('RUNNING', 'WAITING_HUMAN')",
        )
        .bind(node_session_id)
        .execute(&state.pool)
        .await
        .map_err(|error| PluginError::internal(format!("取消流水线节点会话失败：{error}")))?;
        if updated.rows_affected() > 0 {
            cancelled_count += 1;
        }
        let _ = cleanup_pipeline_node_session(state, node_session_id).await;
    }
    Ok(cancelled_count)
}

pub fn serialize_interaction_brief_row(row: Option<sqlx::postgres::PgRow>) -> Value {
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

pub async fn get_node_interaction(
    pool: &PgPool,
    root_pipeline_id: &str,
    backend_node_id: &str,
) -> Result<Value, PluginError> {
    if root_pipeline_id.trim().is_empty() || backend_node_id.trim().is_empty() {
        return Ok(Value::Null);
    }
    let row = sqlx::query(
        "SELECT session_id::bigint AS session_id, state, wait_deadline,
                decision_summary, decision_comment, decision_source, turn_count
         FROM public.chat_pipelinenodesession
         WHERE root_pipeline_id = $1 AND backend_node_id = $2
         ORDER BY id DESC
         LIMIT 1",
    )
    .bind(root_pipeline_id.trim())
    .bind(backend_node_id.trim())
    .fetch_optional(pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询节点交互状态失败：{error}")))?;
    Ok(serialize_interaction_brief_row(row))
}

pub async fn get_session_interaction(
    pool: &PgPool,
    session_id: i64,
) -> Result<Value, PluginError> {
    let row = sqlx::query(
        "SELECT session_id::bigint AS session_id, state, wait_deadline,
                decision_summary, decision_comment, decision_source, turn_count
         FROM public.chat_pipelinenodesession
         WHERE session_id = $1
         ORDER BY id DESC
         LIMIT 1",
    )
    .bind(session_id)
    .fetch_optional(pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询会话交互状态失败：{error}")))?;
    Ok(serialize_interaction_brief_row(row))
}

pub async fn get_task_interaction(
    pool: &PgPool,
    task_id: Option<i64>,
    root_pipeline_id: &str,
) -> Result<Value, PluginError> {
    if let Some(id) = task_id {
        let row = sqlx::query(
            "SELECT session_id::bigint AS session_id, state, wait_deadline,
                    decision_summary, decision_comment, decision_source, turn_count
             FROM public.chat_pipelinenodesession
             WHERE task_id = $1
             ORDER BY id DESC
             LIMIT 1",
        )
        .bind(id as i32)
        .fetch_optional(pool)
        .await
        .map_err(|error| PluginError::internal(format!("按任务查询交互状态失败：{error}")))?;
        if row.is_some() {
            return Ok(serialize_interaction_brief_row(row));
        }
    }
    let clean_pipeline = root_pipeline_id.trim();
    if !clean_pipeline.is_empty() {
        let row = sqlx::query(
            "SELECT session_id::bigint AS session_id, state, wait_deadline,
                    decision_summary, decision_comment, decision_source, turn_count
             FROM public.chat_pipelinenodesession
             WHERE root_pipeline_id = $1
             ORDER BY id DESC
             LIMIT 1",
        )
        .bind(clean_pipeline)
        .fetch_optional(pool)
        .await
        .map_err(|error| PluginError::internal(format!("按流水线查询交互状态失败：{error}")))?;
        return Ok(serialize_interaction_brief_row(row));
    }
    Ok(Value::Null)
}

pub async fn authorize_pipeline_run_stream(
    pool: &PgPool,
    caller: &CallerUser,
    run_id: i64,
) -> Result<i64, PluginError> {
    let project_id: Option<i32> = sqlx::query_scalar(
        "SELECT p.project_id
         FROM public.chat_agentrun r
         JOIN public.chat_pipelinenodesession p ON p.session_id = r.session_id
         WHERE r.id = $1
         LIMIT 1",
    )
    .bind(run_id)
    .fetch_optional(pool)
    .await
    .map_err(|error| PluginError::internal(format!("校验流水线运行权限失败：{error}")))?;
    let target_project =
        project_id.ok_or_else(|| PluginError::not_found("运行不属于流水线节点会话。"))?;
    let _ = require_project_action(pool, caller, target_project as i64, ACTION_AGENT_CHAT).await?;
    Ok(target_project as i64)
}

pub async fn send_pipeline_session_message(
    state: Arc<AiPluginState>,
    caller: &CallerUser,
    session_id: i64,
    payload: &Value,
) -> Result<Value, PluginError> {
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
        "SELECT p.id::bigint AS id, p.project_id, p.task_id, p.root_pipeline_id,
                p.backend_node_id, p.state, p.node_runtime_encrypted, p.execution_mode,
                p.reasoning_effort, p.timeout_seconds, s.agent_id, s.model,
                s.user_id::bigint AS owner_id
         FROM public.chat_pipelinenodesession p
         JOIN public.chat_chatsession s ON s.id = p.session_id
         WHERE p.session_id = $1
         LIMIT 1",
    )
    .bind(session_id)
    .fetch_optional(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询流水线节点会话失败：{error}")))?
    .ok_or_else(|| PluginError::not_found("流水线 AI 节点会话不存在。"))?;

    let node_session_id: i64 = node_row.try_get("id").unwrap_or_default();
    let project_id: i32 = node_row.try_get("project_id").unwrap_or_default();
    let _ = require_project_action(&state.pool, caller, project_id as i64, ACTION_AGENT_RUN).await?;

    let session_agent_id: String = node_row.try_get("agent_id").unwrap_or_default();
    let requested_agent_id = payload
        .get("agent_id")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    if !requested_agent_id.is_empty() && requested_agent_id != session_agent_id {
        return Err(PluginError::with_code(
            axum::http::StatusCode::BAD_REQUEST,
            "agent_switch_forbidden",
            "当前节点会话已绑定固定 Agent，运行期多轮对话不允许切换 Agent。",
        ));
    }

    let current_state: String = node_row.try_get("state").unwrap_or_default();
    if current_state != "WAITING_HUMAN" {
        return Err(PluginError::conflict(
            "invalid_state",
            "当前节点未处于等待人工确认状态，无法继续发言。",
        ));
    }

    let node_runtime_encrypted: String =
        node_row.try_get("node_runtime_encrypted").unwrap_or_default();
    let (mcp_servers, pinned_target, workspace_id) = if !node_runtime_encrypted.trim().is_empty() {
        let decrypted = decrypt_secret_text(
            &state.http_client,
            &state.host_url,
            &state.internal_token,
            &node_runtime_encrypted,
        )
        .await?;
        let parsed: Value = serde_json::from_str(&decrypted)
            .map_err(|error| PluginError::internal(format!("解析节点运行期上下文失败：{error}")))?;
        (
            parsed.get("mcp_servers").cloned(),
            parsed
                .get("execution_target")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim()
                .to_string(),
            parsed.get("workspace_id").and_then(Value::as_i64),
        )
    } else {
        (None, String::new(), None)
    };

    let requested_target = payload
        .get("execution_target")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    if !requested_target.is_empty() && !pinned_target.is_empty() && requested_target != pinned_target
    {
        return Err(PluginError::with_code(
            axum::http::StatusCode::BAD_REQUEST,
            "execution_target_switch_forbidden",
            "当前节点会话已绑定固定执行目标，运行期多轮对话不允许切换执行目标。",
        ));
    }

    let owner_id: i64 = node_row.try_get("owner_id").unwrap_or(caller.id);
    let session_owner = load_user_by_id(&state.pool, owner_id, None).await?;

    let mut followup_meta = json!({
        "pipeline_id": node_row.try_get::<String, _>("root_pipeline_id").unwrap_or_default(),
        "task_id": node_row.try_get::<i32, _>("task_id").unwrap_or_default(),
        "node_id": node_row.try_get::<String, _>("backend_node_id").unwrap_or_default(),
        "pipeline_node_session_id": node_session_id
    });
    if let Some(ws_id) = workspace_id {
        followup_meta["workspace_id"] = json!(ws_id);
    }

    let commenter = json!({
        "id": caller.id,
        "username": caller.username,
        "display_name": crate::format_user_display_name(&caller.first_name, &caller.username),
        "avatar_url": crate::format_user_avatar_url(caller.id, &caller.avatar_file)
    });

    let requested_model = payload
        .get("model")
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim();
    let session_model: String = node_row
        .try_get::<Option<String>, _>("model")
        .ok()
        .flatten()
        .unwrap_or_default();
    let model = if !requested_model.is_empty() {
        requested_model.to_string()
    } else {
        session_model
    };
    let execution_mode: String = node_row.try_get("execution_mode").unwrap_or_default();
    let reasoning_effort = payload
        .get("reasoning_effort")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|text| !text.is_empty())
        .map(str::to_string)
        .unwrap_or_else(|| node_row.try_get("reasoning_effort").unwrap_or_default());
    let timeout_seconds: Option<i64> = node_row
        .try_get::<Option<i32>, _>("timeout_seconds")
        .ok()
        .flatten()
        .map(|value| value as i64);

    let (run, _) = start_run(
        Arc::clone(&state),
        &session_owner,
        None,
        StartRunRequest {
            project_id: project_id as i64,
            prompt,
            agent_id: String::new(),
            session_id: Some(session_id),
            external_session_key: String::new(),
            native_session_id: String::new(),
            model,
            execution_mode,
            reasoning_effort,
            options: None,
            source: "pipeline".to_string(),
            quota_pool: "automation".to_string(),
            trusted_internal: true,
            mcp_servers,
            prompt_prefix: String::new(),
            context_attachments: None,
            cleanup_handlers: None,
            caller_meta: Some(followup_meta),
            timeout_seconds,
            bypass_user_limit: true,
            knowledge_dataset_ids: None,
            knowledge_retrieval_mode: String::new(),
            user_message_metadata: Some(json!({ "commented_by": commenter })),
            defer_cleanup: true,
            execution_target: pinned_target,
        },
    )
    .await?;

    let run_id = run.get("id").and_then(Value::as_i64);
    let _ = sqlx::query(
        "UPDATE public.chat_pipelinenodesession
         SET state = 'RUNNING',
             current_run_id = $2,
             turn_count = turn_count + 1,
             wait_deadline = NULL,
             updated_at = NOW()
         WHERE session_id = $1",
    )
    .bind(session_id)
    .bind(run_id)
    .execute(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("更新流水线节点会话状态失败：{error}")))?;

    let mut detail = crate::serialize_pipeline_session_detail(&state, caller, session_id).await?;
    if let Some(object) = detail.as_object_mut() {
        object.insert("run".to_string(), run);
    }
    Ok(detail)
}

pub async fn decide_pipeline_session_action(
    state: &AiPluginState,
    caller: &CallerUser,
    session_id: i64,
    action: &str,
    comment: &str,
) -> Result<Value, PluginError> {
    let next_state = match action.trim().to_ascii_lowercase().as_str() {
        "approve" => "APPROVED",
        "reject" => "REJECTED",
        _ => return Err(PluginError::bad_request("决策动作必须是 approve 或 reject。")),
    };

    let node_row = sqlx::query(
        "SELECT project_id, state FROM public.chat_pipelinenodesession WHERE session_id = $1 LIMIT 1",
    )
    .bind(session_id)
    .fetch_optional(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询流水线节点会话失败：{error}")))?
    .ok_or_else(|| PluginError::not_found("流水线 AI 节点会话不存在。"))?;

    let project_id: i32 = node_row.try_get("project_id").unwrap_or_default();
    let _ = require_project_action(&state.pool, caller, project_id as i64, ACTION_AGENT_RUN).await?;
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
    .bind(comment.trim())
    .bind(caller.id)
    .execute(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("提交流水线节点决策失败：{error}")))?;

    crate::serialize_pipeline_session_detail(state, caller, session_id).await
}

pub async fn cancel_pipeline_session_run_action(
    state: &AiPluginState,
    caller: &CallerUser,
    run_id: i64,
) -> Result<Value, PluginError> {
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
    let _ = require_project_action(&state.pool, caller, project_id as i64, ACTION_AGENT_RUN).await?;

    let _ = cancel_run_by_id(state, run_id).await?;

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

    crate::serialize_pipeline_session_detail(state, caller, session_id).await
}

fn input_str(inputs: &Value, key: &str) -> String {
    match inputs.get(key) {
        Some(Value::String(text)) => text.trim().to_string(),
        Some(Value::Number(number)) => number.to_string(),
        Some(Value::Bool(flag)) => flag.to_string(),
        _ => String::new(),
    }
}

fn input_bool(inputs: &Value, key: &str, default_value: bool) -> bool {
    match inputs.get(key) {
        None | Some(Value::Null) => default_value,
        Some(Value::Bool(flag)) => *flag,
        Some(Value::String(text)) => {
            let trimmed = text.trim();
            if trimmed.is_empty() {
                default_value
            } else {
                matches!(
                    trimmed.to_ascii_lowercase().as_str(),
                    "1" | "true" | "yes" | "on"
                )
            }
        }
        Some(Value::Number(number)) => number.as_i64().is_some_and(|value| value != 0),
        _ => default_value,
    }
}

fn input_optional_int(inputs: &Value, key: &str) -> Result<Option<i64>, PluginError> {
    match inputs.get(key) {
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
                    .map_err(|_| PluginError::bad_request(format!("节点输入参数 {key} 必须是整数。")))
            }
        }
        _ => Err(PluginError::bad_request(format!(
            "节点输入参数 {key} 必须是整数。"
        ))),
    }
}

fn input_optional_object(inputs: &Value, key: &str) -> Result<Option<Map<String, Value>>, PluginError> {
    match inputs.get(key) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::Object(map)) => Ok(Some(map.clone())),
        Some(Value::String(text)) => {
            let trimmed = text.trim();
            if trimmed.is_empty() {
                return Ok(None);
            }
            let parsed: Value = serde_json::from_str(trimmed)
                .map_err(|_| PluginError::bad_request(format!("{key} 必须是 JSON 对象。")))?;
            parsed
                .as_object()
                .cloned()
                .map(Some)
                .ok_or_else(|| PluginError::bad_request(format!("{key} 必须是 JSON 对象。")))
        }
        _ => Err(PluginError::bad_request(format!("{key} 必须是 JSON 对象。"))),
    }
}

fn input_optional_list(inputs: &Value, key: &str) -> Result<Vec<Value>, PluginError> {
    match inputs.get(key) {
        None | Some(Value::Null) => Ok(Vec::new()),
        Some(Value::Array(items)) => Ok(items.clone()),
        Some(Value::String(text)) => {
            let trimmed = text.trim();
            if trimmed.is_empty() {
                return Ok(Vec::new());
            }
            let parsed: Value = serde_json::from_str(trimmed)
                .map_err(|_| PluginError::bad_request(format!("{key} 必须是 JSON 数组。")))?;
            parsed
                .as_array()
                .cloned()
                .ok_or_else(|| PluginError::bad_request(format!("{key} 必须是 JSON 数组。")))
        }
        _ => Err(PluginError::bad_request(format!("{key} 必须是 JSON 数组。"))),
    }
}

async fn resolve_workspace_for_pipeline(
    pool: &PgPool,
    root_pipeline_id: &str,
    scope_pipeline_id: &str,
) -> Result<Option<(i64, i32, String, String, String)>, PluginError> {
    let row = sqlx::query(
        "SELECT w.id::bigint AS workspace_id, a.id::int4 AS agent_id,
                a.name AS agent_name, a.status AS agent_status, w.name AS workspace_name
         FROM public.client_agents_agentworkspace w
         JOIN public.client_agents_clientagent a ON a.id = w.agent_id
         WHERE a.revoked_at IS NULL
           AND w.status = 'BUSY'
           AND (
               ($1 <> '' AND w.pipeline_id = $1)
               OR ($2 <> '' AND w.pipeline_id = $2)
           )
         ORDER BY w.updated_at DESC, w.id DESC
         LIMIT 1",
    )
    .bind(scope_pipeline_id)
    .bind(root_pipeline_id)
    .fetch_optional(pool)
    .await
    .map_err(|error| PluginError::internal(format!("查询任务关联工作区失败：{error}")))?;
    Ok(row.map(|record| {
        (
            record.try_get("workspace_id").unwrap_or_default(),
            record.try_get("agent_id").unwrap_or_default(),
            record.try_get("agent_name").unwrap_or_default(),
            record.try_get("agent_status").unwrap_or_default(),
            record.try_get("workspace_name").unwrap_or_default(),
        )
    }))
}

async fn issue_autotest_device_lease(
    state: &AiPluginState,
    user_id: i64,
    device_id: i64,
    ttl_seconds: i64,
) -> Result<Value, PluginError> {
    let trimmed_host = state.host_url.trim().trim_end_matches('/');
    if trimmed_host.is_empty() {
        return Err(PluginError::service_unavailable(
            "provider_unavailable",
            "自动化测试插件未启用，无法挂载真机 MCP。",
        ));
    }
    let url = format!("{trimmed_host}/_internal/host/services/autotest.device_mcp/call");
    let mut request = state
        .http_client
        .post(&url)
        .timeout(Duration::from_secs(15))
        .header("x-tasknexus-user-id", user_id.to_string());
    if !state.internal_token.trim().is_empty() {
        request = request.header("x-tasknexus-plugin-token", state.internal_token.trim());
    }
    let response = request
        .json(&json!({
            "method": "issue_lease",
            "payload": {
                "user_id": user_id,
                "device_id": device_id,
                "ttl_seconds": ttl_seconds
            }
        }))
        .send()
        .await
        .map_err(|error| {
            PluginError::service_unavailable(
                "provider_unavailable",
                format!("调用自动化测试真机租约服务失败：{error}"),
            )
        })?;
    if !response.status().is_success() {
        let detail = response.text().await.unwrap_or_default();
        return Err(PluginError::service_unavailable(
            "provider_unavailable",
            format!("签发真机 MCP 租约失败：{detail}"),
        ));
    }
    response
        .json::<Value>()
        .await
        .map_err(|error| PluginError::internal(format!("解析真机 MCP 租约响应失败：{error}")))
}

async fn dispatch_waiting_interaction_hook(
    state: &AiPluginState,
    task_id: i64,
    backend_node_id: &str,
    node_name: &str,
    summary: &str,
    chat_url: &str,
) {
    let trimmed_host = state.host_url.trim().trim_end_matches('/');
    if trimmed_host.is_empty() {
        return;
    }
    let url = format!("{trimmed_host}/_internal/host/tasks/{task_id}/waiting-interaction");
    let mut request = state
        .http_client
        .post(&url)
        .timeout(Duration::from_secs(5));
    if !state.internal_token.trim().is_empty() {
        request = request.header("x-tasknexus-plugin-token", state.internal_token.trim());
    }
    let _ = request
        .json(&json!({
            "task_id": task_id,
            "backend_node_id": backend_node_id,
            "node_name": node_name,
            "summary": summary,
            "chat_url": chat_url
        }))
        .send()
        .await;
}

async fn resolve_latest_assistant_content(pool: &PgPool, session_id: i64, current_run_id: Option<i64>) -> String {
    if let Some(run_id) = current_run_id {
        if let Ok(Some(content)) = sqlx::query_scalar::<_, String>(
            "SELECT m.content
             FROM public.chat_agentrun r
             JOIN public.chat_chatmessage m ON m.id = r.assistant_message_id
             WHERE r.id = $1 AND m.role = 'assistant'
             LIMIT 1",
        )
        .bind(run_id)
        .fetch_optional(pool)
        .await
        {
            if !content.trim().is_empty() {
                return content;
            }
        }
    }
    sqlx::query_scalar::<_, String>(
        "SELECT content FROM public.chat_chatmessage
         WHERE session_id = $1 AND role = 'assistant'
         ORDER BY id DESC
         LIMIT 1",
    )
    .bind(session_id)
    .fetch_optional(pool)
    .await
    .ok()
    .flatten()
    .unwrap_or_default()
}

pub async fn execute_ai_agent_run_component(
    state: Arc<AiPluginState>,
    inputs: &Value,
    context: &Value,
) -> Result<Value, PluginError> {
    let prompt = input_str(inputs, "prompt");
    if prompt.is_empty() {
        return Err(PluginError::bad_request("提示词 prompt 不能为空。"));
    }

    let timeout_seconds = input_optional_int(inputs, "timeout_seconds")?;
    let autotest_device_id = input_optional_int(inputs, "autotest_device_id")?;
    let runtime_options = input_optional_object(inputs, "options")?;
    let custom_mcp_servers = input_optional_list(inputs, "mcp_servers")?;
    let raw_wait = input_optional_int(inputs, "human_wait_timeout_seconds")?;

    let interactive_mode = {
        let value = input_str(inputs, "interactive_mode");
        if value.is_empty() {
            "auto".to_string()
        } else {
            value
        }
    };
    if !matches!(interactive_mode.as_str(), "auto" | "on_decision" | "always") {
        return Err(PluginError::bad_request(format!(
            "无效的人工确认模式 interactive_mode：{interactive_mode}"
        )));
    }

    let timeout_action = {
        let value = input_str(inputs, "timeout_action");
        if value.is_empty() {
            "approve_current".to_string()
        } else {
            value
        }
    };
    if !matches!(timeout_action.as_str(), "approve_current" | "reject") {
        return Err(PluginError::bad_request(format!(
            "无效的超时处理策略 timeout_action：{timeout_action}"
        )));
    }

    let human_wait_timeout = raw_wait
        .map(|value| value.clamp(1, MAX_HUMAN_WAIT_TIMEOUT_SECONDS as i64) as i32)
        .unwrap_or(DEFAULT_HUMAN_WAIT_TIMEOUT_SECONDS);
    let fail_on_error = input_bool(inputs, "fail_on_error", true);

    let root_pipeline_id = context
        .get("root_pipeline_id")
        .or_else(|| context.get("pipeline_id"))
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();
    let scope_pipeline_id = context
        .get("top_pipeline_id")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|value| !value.is_empty())
        .unwrap_or(&root_pipeline_id)
        .to_string();
    let backend_node_id = context
        .get("backend_node_id")
        .or_else(|| context.get("node_id"))
        .or_else(|| inputs.get("node_id"))
        .and_then(Value::as_str)
        .unwrap_or("")
        .trim()
        .to_string();

    let task_row = if !root_pipeline_id.is_empty() {
        sqlx::query(
            "SELECT t.id::bigint AS task_id, w.project_id::bigint AS project_id,
                    t.created_by_id::bigint AS created_by_id, t.execution_data,
                    t.workflow_graph_snapshot
             FROM public.tasks_taskinstance t
             JOIN public.workflows_workflowdefinition w ON w.id = t.workflow_id
             WHERE t.pipeline_id = $1
             LIMIT 1",
        )
        .bind(&root_pipeline_id)
        .fetch_optional(&state.pool)
        .await
        .map_err(|error| PluginError::internal(format!("查询根任务实例失败：{error}")))?
    } else if let Some(task_id) = context
        .get("task_id")
        .and_then(|value| value.as_i64().or_else(|| value.as_str().and_then(|s| s.parse().ok())))
    {
        sqlx::query(
            "SELECT t.id::bigint AS task_id, w.project_id::bigint AS project_id,
                    t.created_by_id::bigint AS created_by_id, t.execution_data,
                    t.workflow_graph_snapshot
             FROM public.tasks_taskinstance t
             JOIN public.workflows_workflowdefinition w ON w.id = t.workflow_id
             WHERE t.id = $1
             LIMIT 1",
        )
        .bind(task_id)
        .fetch_optional(&state.pool)
        .await
        .map_err(|error| PluginError::internal(format!("查询根任务实例失败：{error}")))?
    } else {
        None
    };

    let (task_id, project_id, created_by_id, frontend_node_id, node_name) = match task_row {
        Some(record) => {
            let found_task_id: i64 = record.try_get("task_id").unwrap_or_default();
            let found_project_id: i64 = record.try_get("project_id").unwrap_or_default();
            let found_user_id: i64 = record
                .try_get::<Option<i64>, _>("created_by_id")
                .ok()
                .flatten()
                .ok_or_else(|| PluginError::bad_request("根任务缺少触发用户，无法启动 AI Agent 节点。"))?;
            let execution_data: Value = record
                .try_get("execution_data")
                .unwrap_or_else(|_| json!({}));
            let graph_snapshot: Value = record
                .try_get("workflow_graph_snapshot")
                .unwrap_or_else(|_| json!({}));
            let (front_id, resolved_name) =
                resolve_frontend_node_meta(&execution_data, &graph_snapshot, &backend_node_id);
            (found_task_id, found_project_id, found_user_id, front_id, resolved_name)
        }
        None => {
            let fallback_project = inputs
                .get("project_id")
                .or_else(|| context.get("project_id"))
                .and_then(|value| value.as_i64().or_else(|| value.as_str().and_then(|s| s.parse().ok())))
                .ok_or_else(|| {
                    PluginError::bad_request("未找到所属项目或根任务实例，无法启动 AI Agent 节点。")
                })?;
            let fallback_user = context
                .get("user_id")
                .or_else(|| context.get("created_by_id"))
                .and_then(|value| value.as_i64().or_else(|| value.as_str().and_then(|s| s.parse().ok())))
                .ok_or_else(|| {
                    PluginError::bad_request("根任务缺少触发用户，无法启动 AI Agent 节点。")
                })?;
            let fallback_task = context
                .get("task_id")
                .and_then(Value::as_i64)
                .unwrap_or(0);
            let name = if backend_node_id.is_empty() {
                "AI Agent 节点".to_string()
            } else {
                backend_node_id.clone()
            };
            (fallback_task, fallback_project, fallback_user, backend_node_id.clone(), name)
        }
    };

    let caller = load_user_by_id(&state.pool, created_by_id, None).await?;
    let effective_ttl = timeout_seconds
        .filter(|value| *value > 0)
        .unwrap_or(1800)
        + human_wait_timeout as i64;

    let mut mcp_servers = custom_mcp_servers;
    let mut cleanup_handlers: Vec<Value> = Vec::new();
    let mut capabilities: Vec<String> = Vec::new();
    let mut caller_meta = json!({
        "pipeline_id": root_pipeline_id,
        "task_id": task_id,
        "node_id": backend_node_id
    });

    let run_in_workspace = input_bool(inputs, "run_in_workspace", false)
        || input_bool(inputs, "enable_workspace_mcp", false);
    let requested_agent_id = input_str(inputs, "agent_id");
    let global_config = load_global_ai_config(&state.pool).await?;
    let project_config = load_project_ai_config(&state.pool, project_id).await?;
    let providers = discover_providers(
        &state.pool,
        &state.http_client,
        &state.host_url,
        &state.internal_token,
    )
    .await;

    let mut execution_target = String::new();
    let mut workspace_id: Option<i64> = None;

    let setup_result: Result<(Value, Value), PluginError> = async {
        let resolved_agent =
            resolve_project_agent(&global_config, &project_config, &requested_agent_id, &providers)?;

        if run_in_workspace {
            let Some((ws_id, agent_id, agent_name, agent_status, ws_name)) =
                resolve_workspace_for_pipeline(&state.pool, &root_pipeline_id, &scope_pipeline_id)
                    .await?
            else {
                return Err(PluginError::with_code(
                    axum::http::StatusCode::BAD_REQUEST,
                    "workspace_missing",
                    "当前任务未持有活跃的客户端工作区，无法在客户端工作区本地运行 CLI。",
                ));
            };
            if agent_status != "ONLINE" {
                return Err(PluginError::service_unavailable(
                    "agent_offline",
                    format!("客户端代理 {agent_name} 当前离线，无法执行本地 CLI 任务。"),
                ));
            }
            if load_machine_account_by_agent_provider(
                &state.pool,
                agent_id,
                &resolved_agent.provider_key,
            )
            .await?
            .is_none()
            {
                return Err(PluginError::with_code(
                    axum::http::StatusCode::BAD_REQUEST,
                    "account_missing",
                    format!(
                        "工作区所在构建机 {agent_name} 未配置厂商 {} 的 AI 账号。",
                        resolved_agent.provider_key
                    ),
                ));
            }
            workspace_id = Some(ws_id);
            execution_target = format!("client_agent:{agent_id}:{ws_name}");
            caller_meta["workspace_agent_id"] = json!(agent_id);
            caller_meta["workspace_agent_name"] = json!(agent_name);
            caller_meta["workspace_name"] = json!(ws_name);
            caller_meta["workspace_id"] = json!(ws_id);
            capabilities.push(format!("客户端工作区 CLI ({agent_name}/{ws_name})"));
        }

        if input_bool(inputs, "enable_platform_mcp", false) {
            let site_url = load_site_url(&state.pool).await;
            if site_url.is_empty() {
                return Err(PluginError::with_code(
                    axum::http::StatusCode::BAD_REQUEST,
                    "site_url_missing",
                    "未配置平台对外站点地址（site_url），无法为构建机生成平台 MCP 地址。",
                ));
            }
            let (raw_token, token_id) =
                issue_task_platform_token(&state.pool, caller.id, task_id, effective_ttl).await?;
            caller_meta["platform_token_id"] = json!(token_id);
            cleanup_handlers.push(json!({
                "handler": "pipeline_platform_token",
                "payload": { "platform_token_id": token_id }
            }));
            let mut headers = json!({ "Authorization": format!("Bearer {raw_token}") });
            let platform_mcp_tools = input_str(inputs, "platform_mcp_tools");
            if !platform_mcp_tools.is_empty() {
                headers["X-TaskNexus-MCP-Tools"] = json!(platform_mcp_tools);
            }
            mcp_servers.push(json!({
                "name": "tasknexus",
                "transport": "http",
                "url": format!("{site_url}/mcp"),
                "headers": headers
            }));
            capabilities.push("平台 MCP".to_string());
        }

        if let Some(device_id) = autotest_device_id {
            let lease = issue_autotest_device_lease(
                &state,
                caller.id,
                device_id,
                effective_ttl + 300,
            )
            .await?;
            let lease_id = lease
                .get("lease_id")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            let mcp_url = lease
                .get("mcp_url")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            let token = lease
                .get("token")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_string();
            caller_meta["autotest_device_id"] = json!(device_id);
            caller_meta["autotest_lease_id"] = json!(lease_id);
            cleanup_handlers.push(json!({
                "handler": "autotest",
                "payload": { "lease_id": lease_id }
            }));
            mcp_servers.push(json!({
                "name": "gat",
                "transport": "http",
                "url": mcp_url,
                "headers": { "Authorization": format!("Bearer {token}") }
            }));
            capabilities.push(format!("真机 MCP #{device_id}"));
        }

        let mut execution_mode = input_str(inputs, "execution_mode");
        if run_in_workspace && execution_mode.is_empty() {
            execution_mode = "read_only".to_string();
        }
        let reasoning_effort = input_str(inputs, "reasoning_effort");

        let filtered_runtime_options = if let Some(raw_options) = runtime_options {
            let declared_keys: Vec<String> = resolved_agent
                .metadata
                .get("option_fields")
                .and_then(Value::as_array)
                .map(|fields| {
                    fields
                        .iter()
                        .filter_map(|field| field.get("key").and_then(Value::as_str).map(str::to_string))
                        .collect()
                })
                .unwrap_or_default();
            let mut filtered = Map::new();
            let mut ignored = Vec::new();
            for (option_key, option_value) in raw_options {
                if declared_keys.contains(&option_key) {
                    filtered.insert(option_key, option_value);
                } else {
                    ignored.push(option_key);
                }
            }
            if !ignored.is_empty() {
                caller_meta["ignored_options"] = json!(ignored);
            }
            Some(Value::Object(filtered))
        } else {
            None
        };

        let (run, session) = start_run(
            Arc::clone(&state),
            &caller,
            None,
            StartRunRequest {
                project_id,
                prompt,
                agent_id: requested_agent_id,
                session_id: None,
                external_session_key: input_str(inputs, "external_session_key"),
                native_session_id: String::new(),
                model: input_str(inputs, "model"),
                execution_mode: execution_mode.clone(),
                reasoning_effort: reasoning_effort.clone(),
                options: filtered_runtime_options,
                source: "pipeline".to_string(),
                quota_pool: "automation".to_string(),
                trusted_internal: true,
                mcp_servers: if mcp_servers.is_empty() {
                    None
                } else {
                    Some(Value::Array(mcp_servers.clone()))
                },
                prompt_prefix: String::new(),
                context_attachments: None,
                cleanup_handlers: None,
                caller_meta: Some(caller_meta),
                timeout_seconds,
                bypass_user_limit: true,
                knowledge_dataset_ids: None,
                knowledge_retrieval_mode: String::new(),
                user_message_metadata: None,
                defer_cleanup: true,
                execution_target,
            },
        )
        .await?;

        let session_id = session["id"].as_i64().unwrap_or_default();
        let run_id = run["id"].as_i64().unwrap_or_default();
        let run_target = run["execution_target"].as_str().unwrap_or("").to_string();

        let mut node_runtime_payload = Map::new();
        if !mcp_servers.is_empty() {
            node_runtime_payload.insert("mcp_servers".to_string(), Value::Array(mcp_servers.clone()));
        }
        if !run_target.is_empty() {
            node_runtime_payload.insert("execution_target".to_string(), Value::String(run_target));
        }
        if let Some(ws_id) = workspace_id {
            node_runtime_payload.insert("workspace_id".to_string(), json!(ws_id));
        }
        let node_runtime_encrypted = if !node_runtime_payload.is_empty() {
            let serialized = serde_json::to_string(&Value::Object(node_runtime_payload))
                .map_err(|error| PluginError::internal(format!("序列化节点运行期载荷失败：{error}")))?;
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

        let _ = sqlx::query(
            "INSERT INTO public.chat_pipelinenodesession
             (project_id, task_id, root_pipeline_id, backend_node_id, frontend_node_id, node_name,
              session_id, current_run_id, state, interactive_mode, turn_count,
              human_wait_timeout_seconds, wait_deadline, timeout_action, decision_summary,
              decision_comment, decided_by_id, decided_at, decision_source,
              node_runtime_encrypted, cleanup_handlers, capabilities, execution_mode,
              reasoning_effort, timeout_seconds, cleaned_up, created_at, updated_at)
             VALUES ($1, $2, $3, $4, $5, $6, $7, $8, 'RUNNING', $9, 1, $10, NULL, $11, '', '',
                     NULL, NULL, '', $12, $13, $14, $15, $16, $17, false, NOW(), NOW())
             ON CONFLICT (session_id) DO UPDATE SET
              project_id = EXCLUDED.project_id,
              task_id = EXCLUDED.task_id,
              root_pipeline_id = EXCLUDED.root_pipeline_id,
              backend_node_id = EXCLUDED.backend_node_id,
              frontend_node_id = EXCLUDED.frontend_node_id,
              node_name = EXCLUDED.node_name,
              current_run_id = EXCLUDED.current_run_id,
              state = 'RUNNING',
              interactive_mode = EXCLUDED.interactive_mode,
              turn_count = 1,
              human_wait_timeout_seconds = EXCLUDED.human_wait_timeout_seconds,
              wait_deadline = NULL,
              timeout_action = EXCLUDED.timeout_action,
              decision_summary = '',
              decision_comment = '',
              decided_by_id = NULL,
              decided_at = NULL,
              decision_source = '',
              node_runtime_encrypted = EXCLUDED.node_runtime_encrypted,
              cleanup_handlers = EXCLUDED.cleanup_handlers,
              capabilities = EXCLUDED.capabilities,
              execution_mode = EXCLUDED.execution_mode,
              reasoning_effort = EXCLUDED.reasoning_effort,
              timeout_seconds = EXCLUDED.timeout_seconds,
              cleaned_up = false,
              updated_at = NOW()",
        )
        .bind(project_id as i32)
        .bind(task_id as i32)
        .bind(&root_pipeline_id)
        .bind(&backend_node_id)
        .bind(&frontend_node_id)
        .bind(&node_name)
        .bind(session_id)
        .bind(run_id)
        .bind(&interactive_mode)
        .bind(human_wait_timeout)
        .bind(&timeout_action)
        .bind(&node_runtime_encrypted)
        .bind(Value::Array(cleanup_handlers.clone()))
        .bind(json!(capabilities))
        .bind(&execution_mode)
        .bind(&reasoning_effort)
        .bind(timeout_seconds.map(|value| value as i32))
        .execute(&state.pool)
        .await
        .map_err(|error| PluginError::internal(format!("创建流水线 AI 节点会话失败：{error}")))?;

        Ok((run, session))
    }
    .await;

    let (_, session) = match setup_result {
        Ok(pair) => pair,
        Err(error) => {
            if !cleanup_handlers.is_empty() {
                cleanup_run_resources(
                    &state,
                    &json!({ "_cleanup_handlers": cleanup_handlers }),
                    true,
                )
                .await;
            }
            return Err(error);
        }
    };

    let session_id = session["id"].as_i64().unwrap_or_default();
    drive_pipeline_node_session_to_completion(&state, session_id, fail_on_error).await
}

async fn drive_pipeline_node_session_to_completion(
    state: &AiPluginState,
    session_id: i64,
    fail_on_error: bool,
) -> Result<Value, PluginError> {
    loop {
        let row = sqlx::query(
            "SELECT p.id::bigint AS id, p.task_id, p.backend_node_id, p.node_name, p.state,
                    p.interactive_mode, p.turn_count, p.human_wait_timeout_seconds,
                    p.wait_deadline, p.timeout_action, p.decision_comment, p.decision_source,
                    p.current_run_id::bigint AS current_run_id,
                    COALESCE(s.native_session_id, '') AS native_session_id,
                    COALESCE(r.status, '') AS run_status,
                    COALESCE(r.error, '') AS run_error,
                    COALESCE(r.usage, '{}'::jsonb) AS run_usage
             FROM public.chat_pipelinenodesession p
             JOIN public.chat_chatsession s ON s.id = p.session_id
             LEFT JOIN public.chat_agentrun r ON r.id = p.current_run_id
             WHERE p.session_id = $1
             LIMIT 1",
        )
        .bind(session_id)
        .fetch_optional(&state.pool)
        .await
        .map_err(|error| PluginError::internal(format!("轮询流水线节点会话失败：{error}")))?
        .ok_or_else(|| PluginError::not_found("流水线 AI 节点会话不存在。"))?;

        let node_session_id: i64 = row.try_get("id").unwrap_or_default();
        let task_id: i32 = row.try_get("task_id").unwrap_or_default();
        let backend_node_id: String = row.try_get("backend_node_id").unwrap_or_default();
        let node_name: String = row.try_get("node_name").unwrap_or_default();
        let node_state: String = row.try_get("state").unwrap_or_default();
        let interactive_mode: String = row.try_get("interactive_mode").unwrap_or_default();
        let turn_count: i32 = row.try_get("turn_count").unwrap_or(1);
        let human_wait_timeout: i32 = row.try_get("human_wait_timeout_seconds").unwrap_or(300);
        let wait_deadline: Option<DateTime<Utc>> = row.try_get("wait_deadline").ok().flatten();
        let timeout_action: String = row.try_get("timeout_action").unwrap_or_default();
        let decision_comment: String = row.try_get("decision_comment").unwrap_or_default();
        let decision_source: String = row.try_get("decision_source").unwrap_or_default();
        let current_run_id: Option<i64> = row.try_get("current_run_id").ok().flatten();
        let native_session_id: String = row.try_get("native_session_id").unwrap_or_default();
        let run_status: String = row.try_get("run_status").unwrap_or_default();
        let run_error: String = row.try_get("run_error").unwrap_or_default();
        let run_usage: Value = row.try_get("run_usage").unwrap_or_else(|_| json!({}));

        if matches!(
            node_state.as_str(),
            "APPROVED" | "REJECTED" | "COMPLETED" | "FAILED" | "CANCELLED"
        ) {
            let _ = cleanup_pipeline_node_session(state, node_session_id).await;
            let content =
                resolve_latest_assistant_content(&state.pool, session_id, current_run_id).await;
            let chat_url = format!("/ai/sessions/{session_id}");
            let (final_status, final_error, interaction_state, should_fail) =
                match node_state.as_str() {
                    "APPROVED" => ("succeeded", String::new(), "approved", false),
                    "COMPLETED" => ("succeeded", String::new(), "completed", false),
                    "REJECTED" => {
                        let reason = if !decision_comment.is_empty() {
                            decision_comment.clone()
                        } else if decision_source == "timeout" {
                            "等待人工确认超时，节点按策略驳回。".to_string()
                        } else {
                            "人工审核已驳回当前 AI 方案。".to_string()
                        };
                        ("rejected", reason, "rejected", true)
                    }
                    "CANCELLED" => (
                        "cancelled",
                        "AI 节点会话已取消。".to_string(),
                        "cancelled",
                        true,
                    ),
                    _ => {
                        let reason = if run_error.is_empty() {
                            "AI Agent 运行失败。".to_string()
                        } else {
                            run_error.clone()
                        };
                        let status_text = if run_status.is_empty() {
                            "failed"
                        } else {
                            run_status.as_str()
                        };
                        (status_text, reason, "failed", fail_on_error)
                    }
                };
            if should_fail {
                return Err(PluginError::internal(final_error));
            }
            return Ok(json!({
                "run_id": current_run_id.unwrap_or(0),
                "session_id": session_id,
                "chat_url": chat_url,
                "interaction_state": interaction_state,
                "decision_comment": decision_comment,
                "decision_source": decision_source,
                "turn_count": turn_count,
                "native_session_id": native_session_id,
                "status": final_status,
                "content": content,
                "usage": run_usage,
                "error": final_error
            }));
        }

        if node_state == "WAITING_HUMAN" {
            if let Some(deadline) = wait_deadline {
                if Utc::now() >= deadline {
                    let (next_state, auto_comment) = if timeout_action == "reject" {
                        ("REJECTED", "等待人工确认超时，已按策略自动驳回。")
                    } else {
                        ("APPROVED", "等待人工确认超时，已按当前方案自动通过。")
                    };
                    let _ = sqlx::query(
                        "UPDATE public.chat_pipelinenodesession
                         SET state = $2,
                             decision_comment = $3,
                             decision_source = 'timeout',
                             decided_at = NOW(),
                             wait_deadline = NULL,
                             updated_at = NOW()
                         WHERE id = $1 AND state = 'WAITING_HUMAN'",
                    )
                    .bind(node_session_id)
                    .bind(next_state)
                    .bind(auto_comment)
                    .execute(&state.pool)
                    .await;
                    continue;
                }
            }
            tokio::time::sleep(Duration::from_secs(1)).await;
            continue;
        }

        let Some(active_run_id) = current_run_id else {
            let _ = sqlx::query(
                "UPDATE public.chat_pipelinenodesession SET state = 'FAILED', updated_at = NOW() WHERE id = $1",
            )
            .bind(node_session_id)
            .execute(&state.pool)
            .await;
            continue;
        };

        if is_active_run_status(&run_status) {
            let mut receiver = state.run_notifier.subscribe(active_run_id);
            let _ = tokio::time::timeout(Duration::from_secs(1), receiver.recv()).await;
            continue;
        }

        let content =
            resolve_latest_assistant_content(&state.pool, session_id, Some(active_run_id)).await;
        if run_status != "succeeded" {
            if interactive_mode == "auto" {
                let _ = sqlx::query(
                    "UPDATE public.chat_pipelinenodesession SET state = 'FAILED', updated_at = NOW() WHERE id = $1",
                )
                .bind(node_session_id)
                .execute(&state.pool)
                .await;
                continue;
            }
            let detail = if run_error.is_empty() {
                "可切换模型或补充指令重试，或直接驳回。"
            } else {
                run_error.as_str()
            };
            let summary = format!("本轮 AI 运行未成功（{run_status}）：{detail}");
            enter_waiting_human(
                state,
                node_session_id,
                session_id,
                task_id as i64,
                &backend_node_id,
                &node_name,
                human_wait_timeout,
                &summary,
            )
            .await?;
            continue;
        }

        if interactive_mode == "auto" {
            let _ = sqlx::query(
                "UPDATE public.chat_pipelinenodesession SET state = 'COMPLETED', updated_at = NOW() WHERE id = $1",
            )
            .bind(node_session_id)
            .execute(&state.pool)
            .await;
            continue;
        }

        let (parsed_ok, needs_decision, parsed_summary) = extract_decision_signal(&content);
        if interactive_mode == "always" {
            let summary = if !parsed_summary.is_empty() {
                parsed_summary
            } else if !content.is_empty() {
                content.chars().take(300).collect()
            } else {
                "AI 已产出本轮方案，请进入多轮对话确认或继续讨论。".to_string()
            };
            enter_waiting_human(
                state,
                node_session_id,
                session_id,
                task_id as i64,
                &backend_node_id,
                &node_name,
                human_wait_timeout,
                &summary,
            )
            .await?;
            continue;
        }

        if !parsed_ok {
            enter_waiting_human(
                state,
                node_session_id,
                session_id,
                task_id as i64,
                &backend_node_id,
                &node_name,
                human_wait_timeout,
                "AI 输出未能解析为标准 JSON，请进入多轮对话审阅并确认或补充指令。",
            )
            .await?;
            continue;
        }
        if needs_decision {
            let summary = if !parsed_summary.is_empty() {
                parsed_summary
            } else if !content.is_empty() {
                content.chars().take(300).collect()
            } else {
                "AI 标记当前方案需要人工决策，请进入多轮对话确认。".to_string()
            };
            enter_waiting_human(
                state,
                node_session_id,
                session_id,
                task_id as i64,
                &backend_node_id,
                &node_name,
                human_wait_timeout,
                &summary,
            )
            .await?;
            continue;
        }

        let _ = sqlx::query(
            "UPDATE public.chat_pipelinenodesession SET state = 'COMPLETED', updated_at = NOW() WHERE id = $1",
        )
        .bind(node_session_id)
        .execute(&state.pool)
        .await;
    }
}

#[allow(clippy::too_many_arguments)]
async fn enter_waiting_human(
    state: &AiPluginState,
    node_session_id: i64,
    session_id: i64,
    task_id: i64,
    backend_node_id: &str,
    node_name: &str,
    human_wait_timeout: i32,
    summary: &str,
) -> Result<(), PluginError> {
    let truncated_summary: String = summary.chars().take(2000).collect();
    let _ = sqlx::query(
        "UPDATE public.chat_pipelinenodesession
         SET state = 'WAITING_HUMAN',
             decision_summary = $2,
             wait_deadline = NOW() + make_interval(secs => $3),
             updated_at = NOW()
         WHERE id = $1",
    )
    .bind(node_session_id)
    .bind(&truncated_summary)
    .bind(human_wait_timeout)
    .execute(&state.pool)
    .await
    .map_err(|error| PluginError::internal(format!("进入人工确认状态失败：{error}")))?;

    let chat_url = format!("/ai/sessions/{session_id}");
    if task_id > 0 {
        let display_name = if node_name.is_empty() {
            "AI Agent 节点"
        } else {
            node_name
        };
        dispatch_waiting_interaction_hook(
            state,
            task_id,
            backend_node_id,
            display_name,
            &truncated_summary,
            &chat_url,
        )
        .await;
    }
    Ok(())
}

fn resolve_frontend_node_meta(
    execution_data: &Value,
    graph_snapshot: &Value,
    backend_node_id: &str,
) -> (String, String) {
    let mut frontend_node_id = String::new();
    if let Some(id_map) = execution_data.get("id_map").and_then(Value::as_object) {
        for (front_id, back_id) in id_map {
            if back_id.as_str() == Some(backend_node_id) {
                frontend_node_id = front_id.clone();
                break;
            }
        }
    }
    let mut node_name = String::new();
    if !frontend_node_id.is_empty() {
        if let Some(graphs) = graph_snapshot.get("graphs").and_then(Value::as_object) {
            for graph in graphs.values() {
                if let Some(cells) = graph.get("cells").and_then(Value::as_array) {
                    for cell in cells {
                        if cell.get("id").and_then(Value::as_str) == Some(frontend_node_id.as_str())
                        {
                            if let Some(label) = cell
                                .pointer("/data/label")
                                .and_then(Value::as_str)
                                .map(str::trim)
                                .filter(|value| !value.is_empty())
                            {
                                node_name = label.to_string();
                                break;
                            }
                        }
                    }
                }
                if !node_name.is_empty() {
                    break;
                }
            }
        }
    }
    let resolved_name = if !node_name.is_empty() {
        node_name
    } else if !frontend_node_id.is_empty() {
        frontend_node_id.clone()
    } else {
        backend_node_id.to_string()
    };
    (frontend_node_id, resolved_name)
}
